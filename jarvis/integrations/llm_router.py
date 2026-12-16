from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import threading
import time
from typing import Any, Callable, Mapping

import requests

from jarvis.core.redactor import redact_secrets

DEFAULT_ZAI_ENDPOINT = "https://api.z.ai/api/paas/v4/chat/completions"
DEFAULT_ZAI_MODEL = "glm-5.2"
DEFAULT_GEMINI_MODEL = "gemini-flash-latest"
GEMINI_ROUTER_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.5-flash", "gemini-3.5-flash-lite")
DEFAULT_GROQ_ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
DEFAULT_NVIDIA_NIM_ENDPOINT = "https://integrate.api.nvidia.com/v1/chat/completions"
DEFAULT_NVIDIA_NIM_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL = "openrouter/free"
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"

PROFILE_ORDERS: dict[str, tuple[str, ...]] = {
    "planner": ("zai", "gemini", "nvidia_nim", "openrouter", "groq", "ollama"),
    "fast": ("gemini", "groq", "nvidia_nim", "openrouter", "zai", "ollama"),
    "coding": ("zai", "nvidia_nim", "openrouter", "gemini", "ollama"),
}

_COOLDOWN_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True)
class LLMResponse:
    """Normalized response returned by LLMRouter."""

    text: str
    provider: str
    model: str
    reasoning: str = ""
    latency_ms: int = 0
    attempts: tuple[str, ...] = ()


@dataclass
class ProviderAttemptError:
    provider: str
    reason: str
    status_code: int | None = None


class LLMRouterError(RuntimeError):
    """Raised when all configured providers fail or are in cooldown."""

    def __init__(self, message: str, attempts: list[ProviderAttemptError] | None = None) -> None:
        super().__init__(message)
        self.attempts = tuple(attempts or ())


def _collect_numbered_keys(env: Mapping[str, str], base_var: str, max_slots: int = 8) -> list[str]:
    """Collect BASE_VAR, BASE_VAR_2, ..., BASE_VAR_N without duplicates."""
    keys: list[str] = []
    seen: set[str] = set()
    candidates = [base_var] + [f"{base_var}_{idx}" for idx in range(2, max_slots + 1)]
    for var_name in candidates:
        raw = str(env.get(var_name, "") or "").strip()
        if raw and not raw.lower().startswith("your_") and raw not in seen:
            seen.add(raw)
            keys.append(raw)
    return keys


def _is_truthy_env(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _build_ollama_endpoint(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    if cleaned.endswith("/v1"):
        return f"{cleaned}/chat/completions"
    return f"{cleaned}/v1/chat/completions"


@dataclass
class _ProviderSpec:
    name: str
    endpoint: str
    model: str
    keys: list[str]
    kind: str  # "openai" | "gemini"
    default_timeout: float = 25.0
    extra_headers: dict[str, str] = field(default_factory=dict)


class LLMRouter:
    """Resilient multi-provider LLM router with key rotation, circuit-breaker cooldowns, and secret redaction.

    Supports:
    - Z.AI GLM-5.2 (OpenAI-compatible endpoint with thinking/reasoning_effort)
    - Google Gemini (generateContent REST endpoint)
    - Groq (emergency/fast fallback)
    - NVIDIA NIM (free-tier OpenAI-compatible endpoint)
    - OpenRouter (free/open-weight OpenAI-compatible endpoint)
    - Local Ollama (opt-in offline fallback when OLLAMA_ENABLED=true or OLLAMA_BASE_URL is set)
    """

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        http_post: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
        cooldown_secs: float = 60.0,
        redact_outbound: bool = True,
    ) -> None:
        self._env = env
        self._http_post = http_post or requests.post
        self._clock = clock or time.monotonic
        self.cooldown_secs = max(1.0, float(cooldown_secs))
        self.redact_outbound = bool(redact_outbound)
        self._lock = threading.Lock()
        # Maps (provider_name, key_index) -> monotonic timestamp when cooldown expires
        self._cooldowns: dict[tuple[str, int], float] = {}

    def _current_env(self) -> Mapping[str, str]:
        return self._env if self._env is not None else os.environ

    def _resolve_specs(self) -> dict[str, _ProviderSpec]:
        env = self._current_env()
        specs: dict[str, _ProviderSpec] = {}

        zai_keys = _collect_numbered_keys(env, "ZAI_API_KEY") or _collect_numbered_keys(env, "Z_AI_API_KEY")
        if zai_keys:
            specs["zai"] = _ProviderSpec(
                name="zai",
                endpoint=(env.get("ZAI_BASE_URL") or DEFAULT_ZAI_ENDPOINT).strip() or DEFAULT_ZAI_ENDPOINT,
                model=(env.get("ZAI_MODEL") or DEFAULT_ZAI_MODEL).strip() or DEFAULT_ZAI_MODEL,
                keys=zai_keys,
                kind="openai",
                default_timeout=45.0,
            )

        gemini_keys = _collect_numbered_keys(env, "GEMINI_API_KEY")
        if gemini_keys:
            gem_model = (
                (env.get("GEMINI_PLANNER_MODEL") or "").strip()
                or (env.get("GEMINI_VISION_MODEL") or "").strip()
                or DEFAULT_GEMINI_MODEL
            )
            specs["gemini"] = _ProviderSpec(
                name="gemini",
                endpoint=f"https://generativelanguage.googleapis.com/v1beta/models/{gem_model}:generateContent",
                model=gem_model,
                keys=gemini_keys,
                kind="gemini",
                default_timeout=20.0,
            )

        groq_keys = _collect_numbered_keys(env, "GROQ_API_KEY")
        if groq_keys:
            specs["groq"] = _ProviderSpec(
                name="groq",
                endpoint=DEFAULT_GROQ_ENDPOINT,
                model=(env.get("GROQ_MODEL") or DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL,
                keys=groq_keys,
                kind="openai",
                default_timeout=12.0,
            )

        nim_keys = _collect_numbered_keys(env, "NVIDIA_NIM_API_KEY")
        if nim_keys:
            specs["nvidia_nim"] = _ProviderSpec(
                name="nvidia_nim",
                endpoint=(env.get("NVIDIA_NIM_BASE_URL") or DEFAULT_NVIDIA_NIM_ENDPOINT).strip()
                or DEFAULT_NVIDIA_NIM_ENDPOINT,
                model=(env.get("NVIDIA_NIM_MODEL") or DEFAULT_NVIDIA_NIM_MODEL).strip()
                or DEFAULT_NVIDIA_NIM_MODEL,
                keys=nim_keys,
                kind="openai",
                default_timeout=30.0,
            )

        openrouter_keys = _collect_numbered_keys(env, "OPENROUTER_API_KEY")
        if openrouter_keys:
            specs["openrouter"] = _ProviderSpec(
                name="openrouter",
                endpoint=(env.get("OPENROUTER_BASE_URL") or DEFAULT_OPENROUTER_ENDPOINT).strip()
                or DEFAULT_OPENROUTER_ENDPOINT,
                model=(env.get("OPENROUTER_MODEL") or DEFAULT_OPENROUTER_MODEL).strip()
                or DEFAULT_OPENROUTER_MODEL,
                keys=openrouter_keys,
                kind="openai",
                default_timeout=25.0,
                extra_headers={"X-Title": "Jarvis Assistant"},
            )

        ollama_url = (env.get("OLLAMA_BASE_URL") or "").strip()
        if ollama_url or _is_truthy_env(env.get("OLLAMA_ENABLED")):
            base = ollama_url or DEFAULT_OLLAMA_BASE_URL
            specs["ollama"] = _ProviderSpec(
                name="ollama",
                endpoint=_build_ollama_endpoint(base),
                model=(env.get("OLLAMA_MODEL") or DEFAULT_OLLAMA_MODEL).strip() or DEFAULT_OLLAMA_MODEL,
                keys=["ollama-local"],
                kind="openai",
                default_timeout=30.0,
            )

        return specs

    def configured_providers(self) -> list[str]:
        """Return names of currently configured providers in default planner order."""
        specs = self._resolve_specs()
        return [name for name in PROFILE_ORDERS["planner"] if name in specs]

    def _is_in_cooldown(self, provider: str, key_index: int) -> bool:
        now = self._clock()
        with self._lock:
            until = self._cooldowns.get((provider, key_index), 0.0)
            if until <= now:
                self._cooldowns.pop((provider, key_index), None)
                return False
            return True

    def _mark_cooldown(self, provider: str, key_index: int, seconds: float | None = None) -> None:
        duration = self.cooldown_secs if seconds is None else max(1.0, float(seconds))
        with self._lock:
            self._cooldowns[(provider, key_index)] = self._clock() + duration

    def reset_cooldowns(self) -> None:
        with self._lock:
            self._cooldowns.clear()

    def _order_for_profile(
        self,
        profile: str,
        explicit_providers: tuple[str, ...] | list[str] | None,
    ) -> list[str]:
        if explicit_providers:
            return [str(p).strip().lower() for p in explicit_providers if str(p).strip()]
        env = self._current_env()
        override = (env.get("JARVIS_LLM_ORDER") or "").strip()
        if override:
            parsed = [p.strip().lower() for p in override.split(",") if p.strip()]
            if parsed:
                return parsed
        return list(PROFILE_ORDERS.get(profile.strip().lower(), PROFILE_ORDERS["planner"]))

    def _call_openai_compatible(
        self,
        spec: _ProviderSpec,
        api_key: str,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        reasoning_effort: str | None,
        json_mode: bool,
        timeout: float,
    ) -> tuple[str, str]:
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})

        payload: dict[str, Any] = {
            "model": spec.model,
            "messages": messages,
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
        }

        if spec.name == "zai":
            env_effort = (self._current_env().get("ZAI_REASONING_EFFORT") or "").strip().lower()
            effort = (reasoning_effort or env_effort or "high").strip().lower()
            if effort in {"low", "medium", "high", "max"}:
                payload["thinking"] = {"type": "enabled"}
                payload["reasoning_effort"] = effort
        elif spec.name == "groq":
            payload.pop("max_tokens", None)
            payload["max_completion_tokens"] = min(int(max_tokens), 1024)
            payload["reasoning_effort"] = "low"

        if json_mode and spec.name in {"zai", "openrouter", "nvidia_nim", "ollama", "groq"}:
            payload["response_format"] = {"type": "json_object"}

        headers: dict[str, str] = {"Content-Type": "application/json", **spec.extra_headers}
        if spec.name != "ollama" and api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        resp = self._http_post(
            spec.endpoint,
            headers=headers,
            json=payload,
            timeout=max(1.0, float(timeout)),
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"{spec.name} returned non-object JSON")
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise ValueError(f"{spec.name} returned empty choices")
        msg = choices[0].get("message") or {}
        if not isinstance(msg, dict):
            raise ValueError(f"{spec.name} returned malformed message")
        content = str(msg.get("content") or "").strip()
        reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
        if not content:
            raise ValueError(f"{spec.name} returned empty message content")
        return content, reasoning

    def _call_gemini(
        self,
        spec: _ProviderSpec,
        api_key: str,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        json_mode: bool,
        timeout: float,
        model_override: str | None = None,
    ) -> tuple[str, str]:
        gen_config: dict[str, Any] = {
            "temperature": float(temperature),
            "maxOutputTokens": int(max_tokens),
        }
        if json_mode:
            gen_config["responseMimeType"] = "application/json"

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_config,
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}

        endpoint = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model_override}:generateContent"
            if model_override
            else spec.endpoint
        )
        resp = self._http_post(
            endpoint,
            headers={"Content-Type": "application/json", "X-goog-api-key": api_key},
            json=payload,
            timeout=max(1.0, float(timeout)),
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("gemini returned non-object JSON")
        candidates = data.get("candidates") or []
        if not candidates or not isinstance(candidates[0], dict):
            raise ValueError("gemini returned empty candidates")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "\n".join(str(p.get("text", "")).strip() for p in parts if p.get("text")).strip()
        if not text:
            raise ValueError("gemini returned empty text")
        return text, ""

    def complete(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        profile: str = "planner",
        providers: tuple[str, ...] | list[str] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        reasoning_effort: str | None = None,
        json_mode: bool = False,
        timeout_budget: float = 45.0,
    ) -> LLMResponse:
        """Execute a completion with automatic multi-key rotation, cooldowns, and provider failover."""
        clean_system = redact_secrets(system_prompt) if self.redact_outbound else str(system_prompt)
        clean_user = redact_secrets(user_prompt) if self.redact_outbound else str(user_prompt)

        specs = self._resolve_specs()
        order = self._order_for_profile(profile, providers)
        deadline = self._clock() + max(2.0, float(timeout_budget))
        attempts: list[ProviderAttemptError] = []
        attempt_labels: list[str] = []

        for provider_name in order:
            spec = specs.get(provider_name)
            if spec is None:
                continue
            for key_idx, api_key in enumerate(spec.keys):
                remaining = deadline - self._clock()
                if remaining <= 0.5:
                    attempts.append(ProviderAttemptError(provider_name, "timeout_budget_exhausted"))
                    break
                if self._is_in_cooldown(provider_name, key_idx):
                    attempts.append(ProviderAttemptError(provider_name, f"cooldown(key#{key_idx + 1})"))
                    continue

                req_timeout = min(spec.default_timeout, remaining)
                started = self._clock()
                attempt_labels.append(f"{provider_name}:{spec.model}")
                try:
                    used_model = spec.model
                    if spec.kind == "gemini":
                        gem_models = tuple(dict.fromkeys((spec.model, *GEMINI_ROUTER_FALLBACK_MODELS)))
                        last_gem_exc: Exception | None = None
                        text = ""
                        reasoning = ""
                        for g_idx, g_model in enumerate(gem_models):
                            rem_g = deadline - self._clock()
                            if g_idx > 0 and rem_g <= 2.0:
                                break
                            g_timeout = min(spec.default_timeout, max(2.0, rem_g))
                            try:
                                text, reasoning = self._call_gemini(
                                    spec,
                                    api_key,
                                    system_prompt=clean_system,
                                    user_prompt=clean_user,
                                    temperature=temperature,
                                    max_tokens=max_tokens,
                                    json_mode=json_mode,
                                    timeout=g_timeout,
                                    model_override=None if g_idx == 0 else g_model,
                                )
                                used_model = g_model
                                last_gem_exc = None
                                break
                            except requests.HTTPError as g_exc:
                                g_status = getattr(getattr(g_exc, "response", None), "status_code", None)
                                last_gem_exc = g_exc
                                if g_status in {500, 502, 503, 504} and g_idx < len(gem_models) - 1:
                                    attempt_labels.append(f"{provider_name}:{g_model}")
                                    continue
                                raise
                            except requests.Timeout as g_exc:
                                last_gem_exc = g_exc
                                if g_idx < len(gem_models) - 1:
                                    attempt_labels.append(f"{provider_name}:{g_model}")
                                    continue
                                raise
                        if last_gem_exc is not None:
                            raise last_gem_exc
                    else:
                        text, reasoning = self._call_openai_compatible(
                            spec,
                            api_key,
                            system_prompt=clean_system,
                            user_prompt=clean_user,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            reasoning_effort=reasoning_effort,
                            json_mode=json_mode,
                            timeout=req_timeout,
                        )
                    elapsed_ms = max(0, int((self._clock() - started) * 1000))
                    return LLMResponse(
                        text=text,
                        provider=provider_name,
                        model=used_model,
                        reasoning=reasoning,
                        latency_ms=elapsed_ms,
                        attempts=tuple(attempt_labels),
                    )
                except requests.HTTPError as exc:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status in {429, 401, 403}:
                        self._mark_cooldown(provider_name, key_idx)
                    elif status in _COOLDOWN_STATUS_CODES:
                        self._mark_cooldown(provider_name, key_idx, seconds=min(self.cooldown_secs, 15.0))
                    attempts.append(
                        ProviderAttemptError(
                            provider_name,
                            f"http_{status or 'error'}",
                            status_code=status,
                        )
                    )
                except (
                    requests.RequestException,
                    ValueError,
                    KeyError,
                    TypeError,
                    AttributeError,
                    json.JSONDecodeError,
                ) as exc:
                    if isinstance(exc, (requests.Timeout, requests.ConnectionError)) or provider_name == "ollama":
                        self._mark_cooldown(provider_name, key_idx, seconds=min(self.cooldown_secs, 15.0))
                    attempts.append(ProviderAttemptError(provider_name, type(exc).__name__))

        if not attempts:
            raise LLMRouterError(
                "No LLM providers are configured. Set ZAI_API_KEY, GEMINI_API_KEY, "
                "NVIDIA_NIM_API_KEY, OPENROUTER_API_KEY, GROQ_API_KEY, or OLLAMA_ENABLED=true.",
                attempts=[],
            )
        summary = ", ".join(f"{a.provider}:{a.reason}" for a in attempts[:6])
        raise LLMRouterError(f"All LLM providers failed ({summary}).", attempts=attempts)
