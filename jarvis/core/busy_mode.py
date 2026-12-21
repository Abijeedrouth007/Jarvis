from __future__ import annotations

from datetime import datetime
import os
from typing import Any
from urllib.parse import urlparse

import requests

from jarvis.core.memory import JarvisMemory
from jarvis.core.redactor import redact_secrets

BUSY_PREF_KEY = "call.busy_mode"
BUSY_REASON_PREF_KEY = "call.busy_reason"
BUSY_RING_SECONDS_PREF_KEY = "call.ring_seconds"
BUSY_UPDATED_AT_PREF_KEY = "call.busy_updated_at"
CALL_MODE_PREF_KEY = "call.mode"
CALL_CONTROL_MODE_PREF_KEY = "call.control_mode"
UNREAD_VOICEMAIL_COUNT_PREF_KEY = "call.unread_voicemail_count"

VALID_CALL_MODES = frozenset({"elevenlabs", "voicemail"})
VALID_CALL_CONTROL_MODES = frozenset({"off", "decline_only", "busy_all"})
DEFAULT_CALL_MODE = "elevenlabs"

DEFAULT_AVAILABLE_RING_SECONDS = 15
DEFAULT_BUSY_RING_SECONDS = 0
DEFAULT_SYNC_TIMEOUT_SECS = 6.0

BUSY_GREETING_DEFAULT = (
    "Hi, I'm Jarvis, Abhijith's assistant. "
    "He's unavailable right now — please share your message or say if it's urgent."
)
AVAILABLE_FALLBACK_GREETING = BUSY_GREETING_DEFAULT
VOICEMAIL_PROMPT_DEFAULT = (
    "Hi, I'm Jarvis, Abhijith's assistant. "
    "He's unavailable right now — leave your message after the beep, or say if it's urgent."
)


def _default_available_ring_seconds() -> int:
    raw = (os.getenv("CALL_DEFAULT_RING_SECONDS") or "").strip()
    if raw.isdigit():
        return max(5, min(60, int(raw)))
    return DEFAULT_AVAILABLE_RING_SECONDS


def _default_call_mode() -> str:
    raw = (os.getenv("CALL_DEFAULT_MODE") or "").strip().lower()
    if raw in VALID_CALL_MODES:
        return raw
    return DEFAULT_CALL_MODE


def normalize_call_mode(raw: Any, default: str | None = None) -> str:
    text = str(raw or "").strip().lower()
    if text in {"voicemail", "record", "recording", "fallback", "twilio", "low_token", "low_tokens", "zero_token"}:
        return "voicemail"
    if text in {"elevenlabs", "eleven", "ai", "agent", "interactive", "live"}:
        return "elevenlabs"
    return default if default in VALID_CALL_MODES else _default_call_mode()


def normalize_call_control_mode(raw: Any, *, busy_default: bool = False) -> str:
    text = str(raw or "").strip().lower()
    if text in {"busy_all", "busy", "all", "on", "immediate"}:
        return "busy_all"
    if text in {"decline_only", "decline", "reject", "smart"}:
        return "decline_only"
    if text in {"off", "disabled", "none", "you"}:
        return "off"
    return "busy_all" if busy_default else "off"


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw or "").strip().lower()
    if text in {"1", "true", "yes", "on", "busy", "enable", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "free", "available", "disable", "disabled"}:
        return False
    return default


def resolve_call_busy_webhook_url() -> str | None:
    """Resolve the n8n Busy Mode / Call Mode sync webhook URL.

    Priority:
    1. Explicit N8N_CALL_BUSY_WEBHOOK_URL in env
    2. Derived `<origin>/webhook/jarvis-call-busy` from N8N_WEBHOOK_URL (if configured)
    """
    explicit = (os.getenv("N8N_CALL_BUSY_WEBHOOK_URL") or "").strip()
    if explicit and not explicit.startswith("your_"):
        return explicit

    hub_url = (os.getenv("N8N_WEBHOOK_URL") or "").strip()
    if not hub_url or hub_url.startswith("your_"):
        return None
    parsed = urlparse(hub_url)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/webhook/jarvis-call-busy"
    return None


def build_call_greeting(*, busy: bool, reason: str = "") -> str:
    """Build a short, natural receptionist greeting without leaking sensitive details."""
    clean_reason = " ".join(str(reason or "").strip().split())[:80]
    if busy and clean_reason:
        return (
            f"Hi, I'm Jarvis, Abhijith's assistant. He's busy ({clean_reason}) — "
            "please share your message or say if it's urgent."
        )
    return BUSY_GREETING_DEFAULT


def build_voicemail_prompt(*, busy: bool, reason: str = "") -> str:
    """Build a short Twilio TwiML <Say> prompt (0 ElevenLabs tokens)."""
    clean_reason = " ".join(str(reason or "").strip().split())[:80]
    if busy and clean_reason:
        return (
            f"Hi, I'm Jarvis, Abhijith's assistant. He's busy ({clean_reason}) — "
            "leave your message after the beep, or say if it's urgent."
        )
    return VOICEMAIL_PROMPT_DEFAULT


def get_busy_mode(memory: JarvisMemory) -> dict[str, Any]:
    """Read current persisted Busy Mode & Call Mode state from JarvisMemory."""
    busy = _parse_bool(memory.get_preference(BUSY_PREF_KEY, "false"), default=False)
    reason = str(memory.get_preference(BUSY_REASON_PREF_KEY, "") or "").strip()
    raw_ring = str(memory.get_preference(BUSY_RING_SECONDS_PREF_KEY, "") or "").strip()
    if raw_ring.isdigit():
        ring_seconds = max(0, min(60, int(raw_ring)))
    else:
        ring_seconds = DEFAULT_BUSY_RING_SECONDS if busy else _default_available_ring_seconds()
    call_mode = normalize_call_mode(memory.get_preference(CALL_MODE_PREF_KEY, ""), default=_default_call_mode())
    call_control_mode = normalize_call_control_mode(
        memory.get_preference(CALL_CONTROL_MODE_PREF_KEY, ""),
        busy_default=busy,
    )
    updated_at = str(memory.get_preference(BUSY_UPDATED_AT_PREF_KEY, "") or "").strip()
    active_reason = reason if busy else ""
    return {
        "busy": busy,
        "call_control_mode": call_control_mode,
        "reason": active_reason,
        "ring_seconds": ring_seconds,
        "answer_immediately": busy or ring_seconds == 0,
        "call_mode": call_mode,
        "updated_at": updated_at,
        "greeting": build_call_greeting(busy=busy, reason=active_reason),
        "voicemail_prompt": build_voicemail_prompt(busy=busy, reason=active_reason),
    }


def format_busy_status(state: dict[str, Any], *, sync_note: str = "") -> str:
    """Format a concise spoken/Telegram-friendly Busy Mode & Call Mode summary."""
    busy = bool(state.get("busy"))
    reason = str(state.get("reason") or "").strip()
    ring_seconds = int(state.get("ring_seconds", DEFAULT_BUSY_RING_SECONDS if busy else _default_available_ring_seconds()))
    call_mode = normalize_call_mode(state.get("call_mode"), default=_default_call_mode())
    mode_desc = (
        "Voicemail switchback (Twilio Record + Hangup, 0 ElevenLabs tokens)"
        if call_mode == "voicemail"
        else "ElevenLabs AI Receptionist (auto-fallback to Voicemail if low tokens)"
    )
    if busy:
        reason_part = f" ({reason})" if reason else ""
        base = f"Busy Mode is ON{reason_part}. Jarvis will answer incoming calls immediately (0s ring). Call mode: {mode_desc}."
    else:
        base = f"Busy Mode is OFF. Incoming calls will ring for {ring_seconds}s before Jarvis picks up. Call mode: {mode_desc}."
    if sync_note:
        return f"{base} {sync_note}"
    return base


def _sync_busy_mode_to_n8n(
    state: dict[str, Any],
    *,
    webhook_url: str | None = None,
    webhook_secret: str | None = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_SECS,
) -> tuple[bool, str]:
    """Best-effort sync of Busy Mode & Call Mode state to n8n Cloud so inbound call webhooks stay current even when PC is off."""
    from jarvis.integrations.n8n_bridge import resolve_n8n_webhook_secret, resolve_n8n_webhook_url

    primary_url = (webhook_url or resolve_call_busy_webhook_url() or "").strip()
    fallback_hub_url = (resolve_n8n_webhook_url() or "").strip()
    urls: list[str] = []
    for candidate in (primary_url, fallback_hub_url):
        if candidate and candidate not in urls:
            urls.append(candidate)

    if not urls:
        return False, "(local only — N8N_WEBHOOK_URL not configured)"

    secret = webhook_secret if webhook_secret is not None else resolve_n8n_webhook_secret()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Jarvis-Secret"] = secret

    payload = {
        "action": "set_busy_mode",
        "busy": bool(state["busy"]),
        "call_control_mode": str(state.get("call_control_mode") or ("busy_all" if state["busy"] else "off")),
        "reason": str(state.get("reason") or ""),
        "ring_seconds": int(state.get("ring_seconds", 0)),
        "answer_immediately": bool(state.get("answer_immediately")),
        "call_mode": str(state.get("call_mode") or DEFAULT_CALL_MODE),
        "greeting": str(state.get("greeting") or ""),
        "voicemail_prompt": str(state.get("voicemail_prompt") or ""),
        "updated_at": str(state.get("updated_at") or ""),
    }

    last_err = ""
    for url in urls:
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=max(1.0, float(timeout)))
            if 200 <= resp.status_code < 300:
                return True, "(synced to n8n)"
            last_err = f"HTTP {resp.status_code}"
        except requests.RequestException as exc:
            last_err = redact_secrets(type(exc).__name__)

    return False, f"(saved locally; n8n sync pending: {last_err or 'unreachable'})"


def set_busy_mode(
    memory: JarvisMemory,
    *,
    busy: bool,
    reason: str = "",
    ring_seconds: int | None = None,
    call_mode: str | None = None,
    call_control_mode: str | None = None,
    sync_n8n: bool = True,
    dry_run: bool = False,
    webhook_url: str | None = None,
    webhook_secret: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Persist Busy Mode (and optional Call Mode / Call Control Mode) in JarvisMemory and sync to Worker/n8n."""
    resolved_cc = (
        normalize_call_control_mode(call_control_mode, busy_default=busy)
        if call_control_mode is not None
        else ("busy_all" if busy else "off")
    )
    effective_busy = True if resolved_cc == "busy_all" else bool(busy and resolved_cc != "off")
    clean_reason = " ".join(str(reason or "").strip().split())[:100] if effective_busy else ""
    if ring_seconds is None:
        effective_ring = DEFAULT_BUSY_RING_SECONDS if effective_busy else _default_available_ring_seconds()
    else:
        effective_ring = max(0, min(60, int(ring_seconds)))

    updated_at = datetime.now().isoformat(timespec="seconds")
    memory.set_preference(BUSY_PREF_KEY, "true" if effective_busy else "false")
    memory.set_preference(CALL_CONTROL_MODE_PREF_KEY, resolved_cc)
    memory.set_preference(BUSY_REASON_PREF_KEY, clean_reason)
    memory.set_preference(BUSY_RING_SECONDS_PREF_KEY, str(effective_ring))
    if call_mode is not None:
        memory.set_preference(CALL_MODE_PREF_KEY, normalize_call_mode(call_mode))
    memory.set_preference(BUSY_UPDATED_AT_PREF_KEY, updated_at)

    state = get_busy_mode(memory)
    sync_note = ""
    if sync_n8n:
        if dry_run:
            sync_note = "(DRY RUN: skipped n8n sync)"
        else:
            _ok, sync_note = _sync_busy_mode_to_n8n(
                state,
                webhook_url=webhook_url,
                webhook_secret=webhook_secret,
            )

    return state, format_busy_status(state, sync_note=sync_note)


def set_call_mode(
    memory: JarvisMemory,
    *,
    mode: str,
    sync_n8n: bool = True,
    dry_run: bool = False,
    webhook_url: str | None = None,
    webhook_secret: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Switch call handling mode between 'elevenlabs' (AI voice) and 'voicemail' (0-token Twilio Record + Hangup)."""
    normalized = normalize_call_mode(mode)
    updated_at = datetime.now().isoformat(timespec="seconds")
    memory.set_preference(CALL_MODE_PREF_KEY, normalized)
    memory.set_preference(BUSY_UPDATED_AT_PREF_KEY, updated_at)

    state = get_busy_mode(memory)
    sync_note = ""
    if sync_n8n:
        if dry_run:
            sync_note = "(DRY RUN: skipped n8n sync)"
        else:
            _ok, sync_note = _sync_busy_mode_to_n8n(
                state,
                webhook_url=webhook_url,
                webhook_secret=webhook_secret,
            )

    if normalized == "voicemail":
        msg = (
            "Switched call mode to Voicemail switchback (Twilio Record + Hangup — 0 ElevenLabs tokens). "
            "Callers will leave a recorded message and receive a polite goodbye."
        )
    else:
        msg = (
            "Switched call mode to ElevenLabs AI Receptionist "
            "(with automatic fallback to Voicemail if credits are low or unavailable)."
        )
    return state, f"{msg} {sync_note}".strip()


def pull_remote_call_state(
    memory: JarvisMemory,
    *,
    webhook_url: str | None = None,
    webhook_secret: str | None = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_SECS,
) -> tuple[bool, dict[str, Any]]:
    """Pull the latest Call Control & Busy Mode state from Cloudflare Worker KV into local JarvisMemory."""
    from jarvis.integrations.n8n_bridge import resolve_n8n_webhook_secret

    url = (webhook_url or resolve_call_busy_webhook_url() or "").strip()
    if not url:
        return False, get_busy_mode(memory)

    secret = webhook_secret if webhook_secret is not None else resolve_n8n_webhook_secret()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Jarvis-Secret"] = secret

    try:
        resp = requests.post(
            url,
            json={"action": "get_busy_mode"},
            headers=headers,
            timeout=max(1.0, float(timeout)),
        )
        if not (200 <= resp.status_code < 300):
            return False, get_busy_mode(memory)
        data = resp.json()
        if not isinstance(data, dict):
            return False, get_busy_mode(memory)
    except (requests.RequestException, ValueError):
        return False, get_busy_mode(memory)

    remote_busy = _parse_bool(data.get("busy"), default=False)
    remote_cc = normalize_call_control_mode(data.get("call_control_mode"), busy_default=remote_busy)
    remote_mode = normalize_call_mode(data.get("call_mode"), default=_default_call_mode())
    remote_reason = str(data.get("reason") or "").strip()[:100] if remote_busy else ""
    raw_ring = data.get("ring_seconds")
    ring_secs = (
        max(0, min(60, int(raw_ring)))
        if isinstance(raw_ring, (int, float)) and not isinstance(raw_ring, bool)
        else (DEFAULT_BUSY_RING_SECONDS if remote_busy else _default_available_ring_seconds())
    )
    updated_at = str(data.get("updated_at") or datetime.now().isoformat(timespec="seconds"))

    memory.set_preference(BUSY_PREF_KEY, "true" if remote_busy else "false")
    memory.set_preference(CALL_CONTROL_MODE_PREF_KEY, remote_cc)
    memory.set_preference(BUSY_REASON_PREF_KEY, remote_reason)
    memory.set_preference(BUSY_RING_SECONDS_PREF_KEY, str(ring_secs))
    memory.set_preference(CALL_MODE_PREF_KEY, remote_mode)
    memory.set_preference(BUSY_UPDATED_AT_PREF_KEY, updated_at)

    # Surface unread voicemails without polluting memory.db notes
    raw_unread_vms = data.get("unread_voicemails")
    unread_voicemails: list[dict[str, Any]] = (
        [dict(item) for item in raw_unread_vms if isinstance(item, dict)][:10]
        if isinstance(raw_unread_vms, list)
        else []
    )
    raw_count = data.get("unread_voicemail_count")
    unread_count = (
        max(0, int(raw_count))
        if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool)
        else len(unread_voicemails)
    )
    memory.set_preference(UNREAD_VOICEMAIL_COUNT_PREF_KEY, str(unread_count))

    result = get_busy_mode(memory)
    result["unread_voicemails"] = unread_voicemails
    result["unread_voicemail_count"] = unread_count
    return True, result


def send_pc_heartbeat(
    *,
    drain_queue: bool = False,
    host: str = "windows-pc",
    webhook_url: str | None = None,
    webhook_secret: str | None = None,
    timeout: float = DEFAULT_SYNC_TIMEOUT_SECS,
) -> tuple[bool, list[dict[str, Any]]]:
    """Notify Cloudflare Worker that PC Jarvis is online and optionally drain queued PC commands."""
    from jarvis.integrations.n8n_bridge import resolve_n8n_webhook_secret

    busy_url = (webhook_url or resolve_call_busy_webhook_url() or "").strip()
    if not busy_url:
        return False, []
    parsed = urlparse(busy_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False, []
    hb_url = f"{parsed.scheme}://{parsed.netloc}/webhook/jarvis-pc-heartbeat"

    secret = webhook_secret if webhook_secret is not None else resolve_n8n_webhook_secret()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Jarvis-Secret"] = secret

    try:
        resp = requests.post(
            hb_url,
            json={"host": host, "drain": bool(drain_queue)},
            headers=headers,
            timeout=max(1.0, float(timeout)),
        )
        if not (200 <= resp.status_code < 300):
            return False, []
        data = resp.json()
        queued = data.get("queued_commands") if isinstance(data, dict) else []
        return True, list(queued) if isinstance(queued, list) else []
    except (requests.RequestException, ValueError):
        return False, []
