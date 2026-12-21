from __future__ import annotations

import argparse
import asyncio
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from dotenv import load_dotenv

from jarvis.core.busy_mode import format_busy_status, get_busy_mode, set_busy_mode, set_call_mode
from jarvis.core.memory import JarvisMemory
from jarvis.core.skill_author import format_skill_preview
from jarvis.core.skill_registry import SkillRegistry
from jarvis.core.task_orchestrator import (
    TaskOrchestrator,
    make_sync_client_tool_executor,
)
from jarvis.core.tools import VALID_MODES, create_client_tools
from jarvis.core.trace import TraceLogger, is_dry_run_enabled
from jarvis.pc import vision_tools
from jarvis.pc.cursor_control import pop_last_disambiguation_matches
from voice_assistant import (
    MEMORY_PATH,
    TRACE_PATH,
    build_conversation_config,
    parse_text_command,
)

# Win32 SetThreadExecutionState flags
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

MAX_VOICE_DURATION_SECS = 60
MAX_VOICE_FILE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_TELEGRAM_TEXT_CHARS = 3900
DEFAULT_CONFIRM_TTL_SECS = 120.0


def parse_allowed_user_ids(raw: str | None) -> frozenset[int]:
    """Parse comma-separated Telegram numeric user IDs; fail closed (raise ValueError) if empty."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError(
            "TELEGRAM_ALLOWED_USER_IDS is not configured. "
            "Refusing to start Telegram bridge without an explicit single-user allowlist."
        )
    ids: set[int] = set()
    for part in text.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            uid = int(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid Telegram user ID in TELEGRAM_ALLOWED_USER_IDS: {cleaned!r}") from exc
        if uid <= 0:
            raise ValueError(f"Telegram user ID must be positive: {uid}")
        ids.add(uid)
    if not ids:
        raise ValueError("TELEGRAM_ALLOWED_USER_IDS contains no valid numeric user IDs.")
    return frozenset(ids)


def is_authorized_user(user_id: int | None, allowed_ids: frozenset[int]) -> bool:
    """Return True strictly when user_id is an integer present in allowed_ids."""
    if user_id is None or not allowed_ids:
        return False
    return int(user_id) in allowed_ids


def resolve_telegram_gemini_model() -> str:
    """Resolve Gemini model for Telegram routing/STT: GEMINI_TELEGRAM_MODEL -> GEMINI_VISION_MODEL -> GEMINI_MODEL."""
    explicit = (os.getenv("GEMINI_TELEGRAM_MODEL") or "").strip()
    if explicit:
        return explicit
    return vision_tools._resolve_vision_model()


def chunk_telegram_text(text: str, max_chars: int = MAX_TELEGRAM_TEXT_CHARS) -> list[str]:
    """Split a plain-text reply cleanly under Telegram's 4096-char message limit."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ["(empty response)"]
    limit = max(200, min(4000, int(max_chars)))
    if len(cleaned) <= limit:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _needs_confirmation_gate(output: str) -> bool:
    lower = str(output or "").lower()
    return "confirm=true" in lower


_DISAMBIG_RE = re.compile(
    r"I found multiple matches for '[^']+':\s*(.+?)\.\s*Which one should I use\?",
    re.IGNORECASE,
)


def extract_disambiguation_options(output: str) -> list[str]:
    """Parse quoted UIA/Vision disambiguation options from screen_cursor output."""
    m = _DISAMBIG_RE.search(str(output or ""))
    if not m:
        return []
    raw_list = m.group(1)
    return [opt.strip() for opt in re.findall(r"'([^']+)'", raw_list) if opt.strip()][:5]


_SCREENSHOT_REQ_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+)?(?:jarvis[\s,:;!\-]+)?"
    r"(?:please\s+)?"
    r"(?:"
    r"(?:send|show|give|take|capture|grab)(?:\s+me)?\s+(?:a\s+|the\s+)?screenshot(?:\s+of\s+(?:my\s+screen|what(?:'s|\s+is)\s+on\s+my\s+screen|the\s+screen))?"
    r"|screenshot(?:\s+of\s+(?:my\s+screen|what(?:'s|\s+is)\s+on\s+my\s+screen|the\s+screen))?"
    r"|(?:send|show)\s+me\s+(?:a\s+pic(?:ture)?|an?\s+image|a\s+photo)\s+of\s+(?:my\s+screen|what(?:'s|\s+is)\s+on\s+my\s+screen)"
    r"|show(?:\s+me)?\s+(?:my\s+screen|what(?:'s|\s+is)\s+on\s+my\s+screen)"
    r")"
    r"(?:\s+please)?[?.!]*$",
    re.IGNORECASE,
)


def is_screenshot_request(text: str) -> bool:
    """Return True when the user asks to capture and send a local Windows screenshot to Telegram."""
    cleaned = " ".join(str(text or "").strip().split())
    return bool(cleaned and _SCREENSHOT_REQ_RE.match(cleaned))


def _build_active_window_context(window_reader: Callable[[], dict[str, str]] | None = None) -> str:
    """Build a compact live active-window context block for the Telegram Gemini router."""
    reader = window_reader or vision_tools.get_active_window_info
    try:
        info = reader()
    except Exception:
        info = {}
    if not isinstance(info, dict):
        info = {}
    title = str(info.get("title") or "").strip()
    process = str(info.get("process") or "").strip()
    app_hint = str(info.get("app_hint") or "").strip()

    win_desc = "Unknown"
    if title and process:
        win_desc = f'"{title}" ({process}, app={app_hint or "unknown"})'
    elif title or process:
        win_desc = title or process

    return (
        "\n\n[LIVE PC CONTEXT & TELEGRAM TOOL RULES]\n"
        f"- Active foreground window: {win_desc}\n"
        "- To close a browser tab (even if user says 'close the current tab and leave'), call pc_control(action='close_tab') — NEVER use screen_cursor on a tab 'Close' X button.\n"
        "- To open a new browser tab, call pc_control(action='new_tab').\n"
        "- NEVER pass bare pronouns like 'it', 'this', 'that', or 'song' as query to open_website. Resolve the actual song/video name from the active window title or recent chat history, or use screen_cursor to click the visible result.\n"
        "- When the user says 'select first one' / 'click the first video' on a browser search page, call screen_cursor with a clear visual description (e.g. 'first video result') so Vision locates it."
    )


def _match_disambiguation_index(reply_text: str, options: list[str]) -> int | None:
    """Match a user's follow-up text (e.g. 'Search bar' or '2') to a unique disambiguation index."""
    cleaned = " ".join(str(reply_text or "").strip().lower().split())
    if not cleaned or not options:
        return None
    if cleaned.isdigit():
        idx = int(cleaned) - 1
        if 0 <= idx < len(options):
            return idx
        return None
    exact = [i for i, opt in enumerate(options) if opt.lower() == cleaned]
    if len(exact) == 1:
        return exact[0]
    substr = [i for i, opt in enumerate(options) if cleaned in opt.lower()]
    if len(substr) == 1:
        return substr[0]
    reply_tokens = set(re.findall(r"[a-z0-9]+", cleaned))
    if reply_tokens:
        token_hits = [
            i
            for i, opt in enumerate(options)
            if reply_tokens.issubset(set(re.findall(r"[a-z0-9]+", opt.lower())))
        ]
        if len(token_hits) == 1:
            return token_hits[0]
    return None


def match_disambiguation_reply(reply_text: str, options: list[str]) -> str | None:
    """Match a user's follow-up text (e.g. 'Search bar' or '2') to a unique disambiguation option."""
    idx = _match_disambiguation_index(reply_text, options)
    return options[idx] if idx is not None else None


@dataclass(frozen=True)
class PendingDisambiguation:
    token: str
    user_id: int
    action: str
    confirm: bool
    options: tuple[str, ...]
    expires_at: float
    coords: tuple[tuple[int, int] | None, ...] = ()


@dataclass(frozen=True)
class PendingConfirmation:
    token: str
    tool_name: str
    params: dict[str, Any]
    user_id: int
    expires_at: float


class PendingConfirmationStore:
    """Single-use, user-bound, TTL-expiring store for Telegram [Approve]/[Reject] gates."""

    def __init__(
        self,
        *,
        ttl_secs: float = DEFAULT_CONFIRM_TTL_SECS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ttl_secs = max(5.0, float(ttl_secs))
        self._clock = clock or time.monotonic
        self._pending: dict[str, PendingConfirmation] = {}

    def _purge_expired(self) -> None:
        now = self._clock()
        expired = [tok for tok, item in self._pending.items() if now >= item.expires_at]
        for tok in expired:
            self._pending.pop(tok, None)

    def create(self, *, tool_name: str, params: dict[str, Any], user_id: int) -> PendingConfirmation:
        self._purge_expired()
        token = secrets.token_urlsafe(8)
        item = PendingConfirmation(
            token=token,
            tool_name=tool_name,
            params=dict(params),
            user_id=int(user_id),
            expires_at=self._clock() + self._ttl_secs,
        )
        self._pending[token] = item
        return item

    def pop_valid(self, token: str, user_id: int) -> PendingConfirmation | None:
        self._purge_expired()
        item = self._pending.get(token)
        if item is None:
            return None
        if item.user_id != int(user_id):
            return None
        self._pending.pop(token, None)
        return item


class WindowsWakeLock:
    """Context manager using Win32 SetThreadExecutionState so Windows stays awake for Telegram polling."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        state_setter: Callable[[int], int] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self._state_setter = state_setter
        self._active = False

    def _call_set_state(self, flags: int) -> int:
        if self._state_setter is not None:
            return int(self._state_setter(flags))
        if sys.platform != "win32":
            return 0
        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        kernel32.SetThreadExecutionState.restype = wintypes.DWORD
        return int(kernel32.SetThreadExecutionState(wintypes.DWORD(flags)))

    def acquire(self) -> bool:
        if not self.enabled or self._active:
            return False
        try:
            self._call_set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            self._active = True
            return True
        except Exception:
            return False

    def release(self) -> bool:
        if not self._active:
            return False
        try:
            self._call_set_state(ES_CONTINUOUS)
            return True
        except Exception:
            return False
        finally:
            self._active = False

    def __enter__(self) -> "WindowsWakeLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


_TELEGRAM_GEMINI_FALLBACKS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
)


def _telegram_model_chain(primary: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys((primary, *_TELEGRAM_GEMINI_FALLBACKS)))


def _is_retryable_gemini_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in ("429", "resource_exhausted", "503", "unavailable", "timeout", "overloaded", "404", "not_found")
    )


def _format_gemini_error(exc: Exception) -> str:
    msg = redact_secrets(str(exc))
    if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
        return (
            "Gemini free-tier quota is temporarily reached (429). "
            "Direct $0 commands still work right now: 'pc status', 'list files in jarvis', "
            "'schedule', 'weather in <city>', 'notes', 'deep work', 'wrap up', and 'play <song> on youtube music'."
        )
    if "503" in msg or "UNAVAILABLE" in msg:
        return "Gemini is temporarily overloaded (503). Please try again in a moment, or use a direct command like 'pc status'."
    return f"Could not reach Gemini right now ({msg[:140]}). Try a direct command like 'pc status' or 'notes'."


def _transcribe_ogg_with_gemini_sync(audio_bytes: bytes, api_key: str, model: str) -> str:
    """Synchronous Gemini transcription of a Telegram .ogg voice note (run via asyncio.to_thread)."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key, http_options={"timeout": 20_000})
    last_exc: Exception | None = None
    for idx, candidate in enumerate(_telegram_model_chain(model)):
        try:
            resp = client.models.generate_content(
                model=candidate,
                contents=[
                    types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"),
                    "Transcribe this spoken voice message accurately as plain text only. No commentary.",
                ],
            )
            return str(getattr(resp, "text", "") or "").strip()
        except Exception as exc:
            last_exc = exc
            if _is_retryable_gemini_error(exc) and idx < len(_telegram_model_chain(model)) - 1:
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return ""


def _ask_gemini_router_sync(
    user_text: str,
    *,
    system_prompt: str,
    client_tools: Any,
    api_key: str,
    model: str,
    history: list[tuple[str, str]] | None = None,
) -> tuple[str | None, tuple[str, dict[str, Any]] | None]:
    """Synchronous Gemini conversational responder / tool router (run via asyncio.to_thread).

    Returns (reply_text, None) OR (None, (tool_name, tool_args)).
    """
    from google import genai
    from google.genai import types
    from jarvis.channels.gemini_live import build_gemini_tool_declarations

    declarations = build_gemini_tool_declarations(client_tools, include_behavior=False)
    client = genai.Client(api_key=api_key, http_options={"timeout": 20_000})
    config = types.GenerateContentConfig(
        system_instruction=system_prompt,
        tools=[types.Tool(function_declarations=declarations)] if declarations else None,
        temperature=0.2,
        max_output_tokens=800,
    )
    contents: list[Any] = []
    for role, msg_text in (history or [])[-6:]:
        contents.append(types.Content(role=role, parts=[types.Part.from_text(text=msg_text)]))
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_text)]))

    chain = _telegram_model_chain(model)
    last_exc: Exception | None = None
    resp = None
    for idx, candidate in enumerate(chain):
        try:
            resp = client.models.generate_content(
                model=candidate,
                contents=contents,
                config=config,
            )
            break
        except Exception as exc:
            last_exc = exc
            if _is_retryable_gemini_error(exc) and idx < len(chain) - 1:
                continue
            raise
    if resp is None:
        assert last_exc is not None
        raise last_exc
    fn_calls = getattr(resp, "function_calls", None) or []
    if fn_calls:
        first = fn_calls[0]
        name = str(getattr(first, "name", "") or "")
        args = dict(getattr(first, "args", None) or {})
        if name:
            return None, (name, args)
    text = str(getattr(resp, "text", "") or "").strip()
    return text or "I didn't catch that. Try a specific command like 'pc status' or 'list files in jarvis'.", None


def _call_local_launcher(
    action: str,
    *,
    launcher_url: str | None = None,
    launcher_token: str | None = None,
    timeout: float = 3.0,
) -> str:
    """Trigger an action on the local Jarvis background launcher HTTP API."""
    url = (launcher_url if launcher_url is not None else (os.getenv("JARVIS_LAUNCHER_URL") or "")).strip()
    token = (launcher_token if launcher_token is not None else (os.getenv("JARVIS_LAUNCHER_TOKEN") or "")).strip()
    if not url or not token:
        return (
            "Background launcher is not connected. "
            "Start Jarvis using the Desktop shortcut or Windows auto-start launcher to activate voice remotely."
        )
    endpoint = f"{url.rstrip('/')}/api/action"
    payload = json.dumps({"action": action}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Jarvis-Token": token,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return str(data.get("message") or "Done.")
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
            return str(body.get("message") or f"Launcher error (HTTP {exc.code}).")
        except Exception:
            return f"Launcher error (HTTP {exc.code})."
    except Exception as exc:
        return f"Could not reach local Jarvis launcher: {exc}"


class TelegramJarvisBridge:
    """Single-user authorized Telegram bridge reusing Jarvis memory, tools, fast_path, and confirmation gates."""

    def __init__(
        self,
        *,
        allowed_user_ids: frozenset[int],
        memory: JarvisMemory,
        client_tools: Any,
        trace_logger: TraceLogger | None = None,
        mode: str = "all",
        dry_run: bool = False,
        gemini_api_key: str | None = None,
        gemini_model: str | None = None,
        confirmations: PendingConfirmationStore | None = None,
        voice_transcriber: Callable[[bytes], str] | None = None,
        llm_router: Callable[[str], tuple[str | None, tuple[str, dict[str, Any]] | None]] | None = None,
        launcher_action: Callable[[str], str] | None = None,
        screenshot_capturer: Callable[[], tuple[bytes, str, int, int]] | None = None,
        window_reader: Callable[[], dict[str, str]] | None = None,
        orchestrator: TaskOrchestrator | None = None,
    ) -> None:
        if not allowed_user_ids:
            raise ValueError("allowed_user_ids cannot be empty.")
        self.allowed_user_ids = allowed_user_ids
        self.memory = memory
        self.client_tools = client_tools
        self.trace_logger = trace_logger
        self.mode = mode
        self.dry_run = dry_run
        self.gemini_api_key = (gemini_api_key if gemini_api_key is not None else (os.getenv("GEMINI_API_KEY") or "")).strip()
        self.gemini_model = (gemini_model or resolve_telegram_gemini_model()).strip()
        self.confirmations = confirmations or PendingConfirmationStore()
        self.orchestrator = orchestrator or TaskOrchestrator(
            memory=memory,
            trace_logger=trace_logger,
            dry_run=dry_run,
        )
        self._voice_transcriber = voice_transcriber
        self._llm_router = llm_router
        self._launcher_action = launcher_action
        self._screenshot_capturer = screenshot_capturer
        self._window_reader = window_reader
        self._history: list[tuple[str, str]] = []
        self._disambiguations_by_user: dict[int, PendingDisambiguation] = {}
        self._disambiguations_by_token: dict[str, PendingDisambiguation] = {}

    def _record_history(self, user_text: str, reply_text: str) -> None:
        self._history.append(("user", user_text[:500]))
        self._history.append(("model", reply_text[:500]))
        if len(self._history) > 8:
            self._history = self._history[-8:]

    def _check_auth(self, user_id: int | None, context_label: str) -> bool:
        if is_authorized_user(user_id, self.allowed_user_ids):
            return True
        if self.trace_logger is not None:
            self.trace_logger.log(
                "telegram_unauthorized",
                user_id=user_id,
                context=context_label,
            )
        return False

    async def _send_plain(
        self,
        message: Any,
        text: str,
        *,
        reply_markup: Any = None,
    ) -> None:
        chunks = chunk_telegram_text(text)
        for idx, chunk in enumerate(chunks):
            markup = reply_markup if idx == len(chunks) - 1 else None
            await message.reply_text(chunk, parse_mode=None, reply_markup=markup)

    def _build_confirm_keyboard(self, token: str) -> Any:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Approve", callback_data=f"cb:approve:{token}"),
                    InlineKeyboardButton("Reject", callback_data=f"cb:reject:{token}"),
                ]
            ]
        )

    def _build_plan_approval_keyboard(self, plan_id: int, approval_token: str) -> Any:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Approve Plan",
                        callback_data=f"plan:approve:{plan_id}:{approval_token}",
                    ),
                    InlineKeyboardButton(
                        "Reject Plan",
                        callback_data=f"plan:reject:{plan_id}:{approval_token}",
                    ),
                ]
            ]
        )

    def _build_disambiguation_keyboard(self, token: str, options: tuple[str, ...]) -> Any:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        rows = [
            [InlineKeyboardButton(opt[:48], callback_data=f"disamb:{token}:{idx}")]
            for idx, opt in enumerate(options)
        ]
        return InlineKeyboardMarkup(rows)

    def _store_disambiguation(
        self,
        *,
        user_id: int,
        action: str,
        confirm: bool,
        options: list[str],
        coords: list[tuple[int, int] | None] | None = None,
        ttl_secs: float = 90.0,
    ) -> PendingDisambiguation:
        prev = self._disambiguations_by_user.pop(user_id, None)
        if prev is not None:
            self._disambiguations_by_token.pop(prev.token, None)
        token = secrets.token_urlsafe(9)
        norm_coords: tuple[tuple[int, int] | None, ...] = tuple(coords) if coords else ()
        entry = PendingDisambiguation(
            token=token,
            user_id=user_id,
            action=action,
            confirm=confirm,
            options=tuple(options),
            expires_at=time.monotonic() + ttl_secs,
            coords=norm_coords,
        )
        self._disambiguations_by_user[user_id] = entry
        self._disambiguations_by_token[token] = entry
        return entry

    def _pop_disambiguation_by_token(self, token: str, user_id: int) -> PendingDisambiguation | None:
        entry = self._disambiguations_by_token.pop(token, None)
        if entry is None:
            return None
        if self._disambiguations_by_user.get(entry.user_id) is entry:
            self._disambiguations_by_user.pop(entry.user_id, None)
        if entry.user_id != user_id or time.monotonic() > entry.expires_at:
            return None
        return entry

    def _build_disambiguation_params(self, entry: PendingDisambiguation, idx: int) -> dict[str, Any]:
        params: dict[str, Any] = {
            "target": entry.options[idx],
            "action": entry.action,
            "confirm": entry.confirm,
        }
        if 0 <= idx < len(entry.coords) and entry.coords[idx] is not None:
            cx, cy = entry.coords[idx]  # type: ignore[misc]
            params["x"] = int(cx)
            params["y"] = int(cy)
        return params

    def _resolve_pending_disambiguation_text(self, user_id: int, text: str) -> tuple[str, dict[str, Any]] | None:
        entry = self._disambiguations_by_user.get(user_id)
        if entry is None:
            return None
        if time.monotonic() > entry.expires_at:
            self._disambiguations_by_user.pop(user_id, None)
            self._disambiguations_by_token.pop(entry.token, None)
            return None
        idx = _match_disambiguation_index(text, list(entry.options))
        if idx is None:
            return None
        self._disambiguations_by_user.pop(user_id, None)
        self._disambiguations_by_token.pop(entry.token, None)
        return "screen_cursor", self._build_disambiguation_params(entry, idx)

    async def _execute_tool_for_user(
        self,
        *,
        user_id: int,
        tool_name: str,
        params: dict[str, Any],
    ) -> tuple[str, Any]:
        """Run a Jarvis tool and return (plain_text, optional_inline_keyboard)."""
        if not self.client_tools.is_registered(tool_name):
            return f"Tool '{tool_name}' is not available in mode '{self.mode}'.", None

        result = str(await self.client_tools.handle(tool_name, params))
        structured_disamb = pop_last_disambiguation_matches() if tool_name == "screen_cursor" else []
        if _needs_confirmation_gate(result):
            pending = self.confirmations.create(
                tool_name=tool_name,
                params=params,
                user_id=user_id,
            )
            return result, self._build_confirm_keyboard(pending.token)
        if tool_name == "screen_cursor":
            options = extract_disambiguation_options(result)
            if options:
                coords: list[tuple[int, int] | None] = []
                for idx in range(len(options)):
                    if idx < len(structured_disamb) and "x" in structured_disamb[idx] and "y" in structured_disamb[idx]:
                        coords.append((int(structured_disamb[idx]["x"]), int(structured_disamb[idx]["y"])))
                    else:
                        coords.append(None)
                disamb = self._store_disambiguation(
                    user_id=user_id,
                    action=str(params.get("action") or "click"),
                    confirm=bool(params.get("confirm", False)),
                    options=options,
                    coords=coords,
                )
                return result, self._build_disambiguation_keyboard(disamb.token, disamb.options)
        return result, None

    async def _route_and_respond(self, *, user_id: int, text: str) -> tuple[str, Any]:
        cleaned = str(text or "").strip()
        if not cleaned:
            return "Send a command or question (e.g. 'pc status', 'list files in jarvis', or 'schedule').", None

        # 0. Resolve pending cursor disambiguation BEFORE fast_path (prevents 'Search bar' -> web_search('bar'))
        disamb_resolved = self._resolve_pending_disambiguation_text(user_id, cleaned)
        if disamb_resolved is not None:
            tool_name, params = disamb_resolved
            return await self._execute_tool_for_user(
                user_id=user_id, tool_name=tool_name, params=params
            )

        # 1. Zero-cost fast_path / CLI shortcut routing first
        try:
            parsed = parse_text_command(cleaned)
        except (ValueError, json.JSONDecodeError):
            parsed = None
        if parsed is not None:
            tool_name, params = parsed
            return await self._execute_tool_for_user(
                user_id=user_id, tool_name=tool_name, params=params
            )

        # 2. Conversational Gemini router in background thread (never blocks Telegram polling)
        if self._llm_router is not None:
            reply_text, tool_req = await asyncio.to_thread(self._llm_router, cleaned)
        elif self.gemini_api_key:
            system_prompt = build_conversation_config(
                self.memory, mode=self.mode
            ).conversation_config_override["agent"]["prompt"]["prompt"]
            system_prompt = system_prompt + _build_active_window_context(self._window_reader)
            try:
                reply_text, tool_req = await asyncio.to_thread(
                    _ask_gemini_router_sync,
                    cleaned,
                    system_prompt=system_prompt,
                    client_tools=self.client_tools,
                    api_key=self.gemini_api_key,
                    model=self.gemini_model,
                    history=list(self._history),
                )
            except Exception as exc:
                return _format_gemini_error(exc), None
        else:
            return "No direct command matched and GEMINI_API_KEY is not configured.", None

        if tool_req is not None:
            tool_name, params = tool_req
            return await self._execute_tool_for_user(
                user_id=user_id, tool_name=tool_name, params=params
            )
        return str(reply_text or ""), None

    # --- Telegram Handlers ---

    def _build_start_keyboard(self) -> Any:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        busy_state = get_busy_mode(self.memory)
        busy_label = "🔴 Busy Mode: ON" if busy_state["busy"] else "🟢 Busy Mode: OFF"
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🎙️ Voice (Live)", callback_data="ctl:start_voice_live"),
                    InlineKeyboardButton("🔊 Voice (11Labs)", callback_data="ctl:start_voice_elevenlabs"),
                ],
                [
                    InlineKeyboardButton("👂 Wake Standby", callback_data="ctl:start_wake_live"),
                    InlineKeyboardButton("⏹️ Stop Voice", callback_data="ctl:stop_voice"),
                ],
                [
                    InlineKeyboardButton("📊 PC Status", callback_data="ctl:pc_status"),
                    InlineKeyboardButton("📅 Schedule", callback_data="ctl:schedule"),
                ],
                [
                    InlineKeyboardButton(busy_label, callback_data="ctl:toggle_busy"),
                ],
            ]
        )

    @staticmethod
    def _build_busy_keyboard(is_busy: bool, call_mode: str = "elevenlabs") -> Any:
        try:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup

            return InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🔴 Turn Busy ON (0s ring)" if not is_busy else "🔴 Keep Busy ON",
                            callback_data="ctl:busy_on",
                        ),
                        InlineKeyboardButton(
                            "🟢 Turn Busy OFF (15s ring)" if is_busy else "🟢 Keep Busy OFF",
                            callback_data="ctl:busy_off",
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            "📼 Voicemail Switchback (0 tokens)"
                            if call_mode != "voicemail"
                            else "📼 Voicemail Active ✓",
                            callback_data="ctl:callmode_voicemail",
                        ),
                        InlineKeyboardButton(
                            "🤖 ElevenLabs AI"
                            if call_mode != "elevenlabs"
                            else "🤖 ElevenLabs Active ✓",
                            callback_data="ctl:callmode_elevenlabs",
                        ),
                    ],
                ]
            )
        except Exception:
            return None

    async def handle_callmode(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "callmode"):
            return
        raw_text = str(getattr(update.message, "text", "") or "").strip()
        parts = raw_text.split(maxsplit=1)
        sub = parts[1].strip().lower() if len(parts) > 1 else ""

        if sub in {"", "status"}:
            state = get_busy_mode(self.memory)
            await self._send_plain(
                update.message,
                format_busy_status(state) + "\nUse `/callmode voicemail` (0 ElevenLabs tokens) or `/callmode elevenlabs`.",
                reply_markup=self._build_busy_keyboard(bool(state["busy"]), str(state["call_mode"])),
            )
            return

        state, msg = await asyncio.to_thread(
            set_call_mode,
            self.memory,
            mode=sub,
            sync_n8n=True,
            dry_run=self.dry_run,
        )
        if self.trace_logger is not None:
            self.trace_logger.log(
                "telegram_call_mode",
                user_id=int(uid),
                call_mode=str(state["call_mode"]),
            )
        await self._send_plain(
            update.message,
            msg,
            reply_markup=self._build_busy_keyboard(bool(state["busy"]), str(state["call_mode"])),
        )

    async def handle_busy(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "busy"):
            return
        raw_text = str(getattr(update.message, "text", "") or "").strip()
        parts = raw_text.split(maxsplit=2)
        sub = parts[1].strip().lower() if len(parts) > 1 else ""
        reason = parts[2].strip() if len(parts) > 2 else ""

        if sub in {"", "status"}:
            state = get_busy_mode(self.memory)
            await self._send_plain(
                update.message,
                format_busy_status(state) + "\nUse `/busy on [reason]` or `/busy off`.",
                reply_markup=self._build_busy_keyboard(bool(state["busy"]), str(state["call_mode"])),
            )
            return

        if sub in {"on", "true", "1", "enable", "busy"}:
            state, msg = await asyncio.to_thread(
                set_busy_mode,
                self.memory,
                busy=True,
                reason=reason,
                sync_n8n=True,
                dry_run=self.dry_run,
            )
        elif sub in {"off", "false", "0", "disable", "free", "available"}:
            state, msg = await asyncio.to_thread(
                set_busy_mode,
                self.memory,
                busy=False,
                reason="",
                sync_n8n=True,
                dry_run=self.dry_run,
            )
        else:
            # Treat `/busy in a meeting` as `/busy on in a meeting`
            full_reason = " ".join(parts[1:]).strip()
            state, msg = await asyncio.to_thread(
                set_busy_mode,
                self.memory,
                busy=True,
                reason=full_reason,
                sync_n8n=True,
                dry_run=self.dry_run,
            )

        if self.trace_logger is not None:
            self.trace_logger.log(
                "telegram_busy_mode",
                user_id=int(uid),
                busy=bool(state["busy"]),
                reason=str(state.get("reason") or ""),
                ring_seconds=int(state.get("ring_seconds", 0)),
            )
        await self._send_plain(
            update.message,
            msg,
            reply_markup=self._build_busy_keyboard(bool(state["busy"]), str(state["call_mode"])),
        )

    async def handle_start(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        if not self._check_auth(getattr(user, "id", None), "start"):
            return
        await self._send_plain(
            update.message,
            f"Jarvis Control Panel online (mode={self.mode}, dry_run={self.dry_run}).\n"
            "Pick a button below to activate Jarvis or send any text/voice command:",
            reply_markup=self._build_start_keyboard(),
        )

    async def handle_status(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "status"):
            return
        reply, markup = await self._execute_tool_for_user(
            user_id=int(uid), tool_name="pc_control", params={"action": "status"}
        )
        await self._send_plain(update.message, reply, reply_markup=markup)

    async def handle_stop(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "stop"):
            return
        raw_words = set(str(getattr(update.message, "text", "") or "").lower().split())
        runner = self._launcher_action or _call_local_launcher
        if raw_words & {"bridge", "telegram", "all"}:
            action = "stop_all" if "all" in raw_words else "stop_telegram"
            await self._send_plain(
                update.message,
                "Stopping all Jarvis processes..." if action == "stop_all" else "Stopping Telegram Bridge...",
            )
            await asyncio.to_thread(runner, action)
            return
        result = await asyncio.to_thread(runner, "stop_voice")
        await self._send_plain(update.message, result)

    async def _send_local_screenshot(self, message: Any, *, prefix_text: str = "") -> str:
        """Capture the Windows screen locally (zero Gemini calls) and send it as a Telegram photo."""
        if self.dry_run:
            reply = "[DRY RUN] Would capture a local Windows screenshot and send it to Telegram."
            await self._send_plain(message, f"{prefix_text}{reply}" if prefix_text else reply)
            return reply

        capturer = self._screenshot_capturer or (
            lambda: vision_tools.capture_screen_with_size(max_dim=1600, quality=85)
        )
        reader = self._window_reader or vision_tools.get_active_window_info
        try:
            img_bytes, _mime, width, height = await asyncio.to_thread(capturer)
        except Exception as exc:
            err = f"Could not capture local Windows screenshot: {exc}"
            await self._send_plain(message, f"{prefix_text}{err}" if prefix_text else err)
            return err

        try:
            win = await asyncio.to_thread(reader)
        except Exception:
            win = {}
        title = str((win or {}).get("title") or "").strip()
        caption = f"Screen ({width}x{height})"
        if title:
            caption = f"{caption} — {title[:120]}"
        if prefix_text:
            caption = f"{prefix_text.strip()} | {caption}"

        buf = io.BytesIO(img_bytes)
        buf.name = "jarvis_screen.jpg"
        await message.reply_photo(photo=buf, caption=caption[:1000])
        if self.trace_logger is not None:
            self.trace_logger.log("telegram_screenshot", width=width, height=height, window=title[:120])
        return f"Sent local screenshot ({width}x{height})."

    async def handle_screenshot(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "screenshot"):
            return
        reply = await self._send_local_screenshot(update.message)
        if self.trace_logger is not None:
            self.trace_logger.log_transcript("telegram_agent", reply)

    async def handle_plan(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "plan"):
            return
        raw_text = str(getattr(update.message, "text", "") or "").strip()
        parts = raw_text.split(maxsplit=1)
        goal = parts[1].strip() if len(parts) > 1 else ""
        if not goal:
            await self._send_plain(update.message, "Usage: /plan <goal or multi-step task>")
            return
        plan = self.orchestrator.submit_goal(goal=goal, mode=self.mode, async_run=True)
        await self._send_plain(
            update.message,
            f"Started System-2 planning for task plan #{plan['id']}: '{plan['goal']}'. "
            "I'll send the summary card as soon as it's ready.",
        )

        finished = await asyncio.to_thread(self.orchestrator.wait_for_plan, plan["id"], 60.0)
        if finished is None:
            return
        summary = self.orchestrator.format_plan_summary(finished)
        markup = (
            self._build_plan_approval_keyboard(int(finished["id"]), str(finished["approval_token"]))
            if finished.get("status") == "pending_approval"
            else None
        )
        await self._send_plain(update.message, summary, reply_markup=markup)

    def _skill_registry(self) -> SkillRegistry:
        return SkillRegistry(Path(self.memory.path).parent / "skills")

    @staticmethod
    def _build_skill_approval_keyboard(slug: str, version: int) -> Any:
        try:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup

            return InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Approve Skill", callback_data=f"skill:approve:{slug}:{version}"),
                        InlineKeyboardButton("Reject", callback_data=f"skill:reject:{slug}:{version}"),
                    ]
                ]
            )
        except Exception:
            return None

    async def handle_skills(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "skills"):
            return
        reg = self._skill_registry()
        listing = reg.list_skills(mode=self.mode, include_pending=True)
        pending = [s for s in listing["pending"] if s.status == "pending"]
        if pending:
            for skill in pending[:3]:
                preview = format_skill_preview(skill)
                markup = self._build_skill_approval_keyboard(skill.slug, skill.version)
                await self._send_plain(update.message, preview, reply_markup=markup)
            return
        active = listing["active"]
        if not active:
            await self._send_plain(update.message, "No learned skills yet. Ask Jarvis to propose a new skill.")
            return
        lines = [f"- {s.slug} v{s.version} (T{s.tier}, {s.mode}): {s.description}" for s in active[:10]]
        await self._send_plain(update.message, "Active learned skills:\n" + "\n".join(lines))

    async def handle_plans(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "plans"):
            return
        pending = self.memory.list_task_plans(statuses=("pending_approval",), limit=3)
        if pending:
            for plan in pending:
                summary = self.orchestrator.format_plan_summary(plan)
                markup = self._build_plan_approval_keyboard(int(plan["id"]), str(plan["approval_token"]))
                await self._send_plain(update.message, summary, reply_markup=markup)
            return
        recent = self.memory.list_task_plans(limit=5)
        if not recent:
            await self._send_plain(update.message, "No System-2 task plans yet. Use /plan <goal> to create one.")
            return
        lines = [f"#{p['id']} [{p['status']}]: {p['goal']}" for p in recent]
        await self._send_plain(update.message, "Recent task plans:\n" + "\n".join(lines))

    async def handle_text(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "text"):
            return
        text = str(getattr(update.message, "text", "") or "").strip()
        if self.trace_logger is not None:
            self.trace_logger.log_transcript("telegram_user", text)
        if is_screenshot_request(text):
            reply = await self._send_local_screenshot(update.message)
            self._record_history(text, reply)
            if self.trace_logger is not None:
                self.trace_logger.log_transcript("telegram_agent", reply)
            return
        reply, markup = await self._route_and_respond(user_id=int(uid), text=text)
        self._record_history(text, reply)
        if self.trace_logger is not None:
            self.trace_logger.log_transcript("telegram_agent", reply)
        await self._send_plain(update.message, reply, reply_markup=markup)

    async def handle_voice(self, update: Any, context: Any) -> None:
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "voice"):
            return

        voice = getattr(update.message, "voice", None)
        if voice is None:
            return

        duration = int(getattr(voice, "duration", 0) or 0)
        file_size = int(getattr(voice, "file_size", 0) or 0)
        if duration > MAX_VOICE_DURATION_SECS:
            await self._send_plain(
                update.message,
                f"Voice note too long ({duration}s). Maximum allowed is {MAX_VOICE_DURATION_SECS}s.",
            )
            return
        if file_size > MAX_VOICE_FILE_BYTES:
            await self._send_plain(
                update.message,
                "Voice note exceeds the 5 MB safety limit. Please send a shorter clip.",
            )
            return

        tg_file = await voice.get_file()
        audio_bytes = bytes(await tg_file.download_as_bytearray())
        if len(audio_bytes) > MAX_VOICE_FILE_BYTES:
            await self._send_plain(update.message, "Voice note exceeds the 5 MB safety limit.")
            return

        try:
            if self._voice_transcriber is not None:
                transcript = await asyncio.to_thread(self._voice_transcriber, audio_bytes)
            elif self.gemini_api_key:
                transcript = await asyncio.to_thread(
                    _transcribe_ogg_with_gemini_sync,
                    audio_bytes,
                    self.gemini_api_key,
                    self.gemini_model,
                )
            else:
                await self._send_plain(
                    update.message,
                    "Voice transcription requires GEMINI_API_KEY in .env.",
                )
                return
        except Exception as exc:
            await self._send_plain(update.message, f"Could not transcribe voice note: {exc}")
            return

        cleaned = str(transcript or "").strip()
        if not cleaned:
            await self._send_plain(update.message, "I couldn't hear any speech in that voice note.")
            return

        if self.trace_logger is not None:
            self.trace_logger.log_transcript("telegram_voice_user", cleaned)
        if is_screenshot_request(cleaned):
            reply = await self._send_local_screenshot(update.message, prefix_text=f"Heard: {cleaned}")
            self._record_history(cleaned, reply)
            if self.trace_logger is not None:
                self.trace_logger.log_transcript("telegram_agent", reply)
            return
        reply, markup = await self._route_and_respond(user_id=int(uid), text=cleaned)
        self._record_history(cleaned, reply)
        if self.trace_logger is not None:
            self.trace_logger.log_transcript("telegram_agent", reply)
        await self._send_plain(update.message, f"Heard: {cleaned}\n\n{reply}", reply_markup=markup)

    async def handle_callback(self, update: Any, context: Any) -> None:
        query = getattr(update, "callback_query", None)
        if query is None:
            return
        user = getattr(update, "effective_user", None)
        uid = getattr(user, "id", None)
        if not self._check_auth(uid, "callback"):
            return

        # Always acknowledge callback immediately so Telegram removes the loading spinner
        await query.answer()

        data = str(getattr(query, "data", "") or "")
        if data.startswith("ctl:"):
            ctl_action = data.split(":", 1)[1].strip()
            await self._handle_control_callback(query, int(uid), ctl_action)
            return

        if data.startswith("disamb:"):
            parts_d = data.split(":", 2)
            await query.edit_message_reply_markup(reply_markup=None)
            if len(parts_d) != 3 or not parts_d[2].isdigit():
                await query.message.reply_text("Invalid selection.", parse_mode=None)
                return
            entry = self._pop_disambiguation_by_token(parts_d[1], int(uid))
            idx = int(parts_d[2])
            if entry is None or not (0 <= idx < len(entry.options)):
                await query.message.reply_text(
                    "That selection has expired or was already used.",
                    parse_mode=None,
                )
                return
            params = self._build_disambiguation_params(entry, idx)
            reply, markup = await self._execute_tool_for_user(
                user_id=int(uid),
                tool_name="screen_cursor",
                params=params,
            )
            await self._send_plain(query.message, reply, reply_markup=markup)
            return

        if data.startswith("skill:"):
            skill_parts = data.split(":", 3)
            await query.edit_message_reply_markup(reply_markup=None)
            if len(skill_parts) != 4 or skill_parts[1] not in {"approve", "reject"}:
                await query.message.reply_text("Invalid skill callback.", parse_mode=None)
                return
            sk_action, sk_slug, sk_ver_raw = skill_parts[1], skill_parts[2], skill_parts[3]
            reg = self._skill_registry()
            if sk_action == "reject":
                try:
                    _, msg = await asyncio.to_thread(reg.reject, sk_slug)
                except ValueError as exc:
                    msg = str(exc)
            else:
                ver = int(sk_ver_raw) if sk_ver_raw.isdigit() else None
                try:
                    _, msg, _ = await asyncio.to_thread(reg.approve, sk_slug, version=ver)
                except ValueError as exc:
                    msg = str(exc)
            for chunk in chunk_telegram_text(msg):
                await query.message.reply_text(chunk, parse_mode=None)
            return

        if data.startswith("plan:"):
            plan_parts = data.split(":", 3)
            await query.edit_message_reply_markup(reply_markup=None)
            if len(plan_parts) != 4 or plan_parts[1] not in {"approve", "reject"}:
                await query.message.reply_text("Invalid task plan callback.", parse_mode=None)
                return
            plan_action, plan_id_raw, plan_token = plan_parts[1], plan_parts[2], plan_parts[3]
            if plan_action == "reject":
                _, msg, _ = await asyncio.to_thread(
                    self.orchestrator.reject_plan,
                    plan_id_raw,
                    reason="Rejected via Telegram",
                )
                for chunk in chunk_telegram_text(msg):
                    await query.message.reply_text(chunk, parse_mode=None)
                return
            executor = make_sync_client_tool_executor(self.client_tools)
            _, msg, _ = await asyncio.to_thread(
                self.orchestrator.approve_and_execute,
                plan_id_raw,
                tool_executor=executor,
                approval_token=plan_token,
            )
            for chunk in chunk_telegram_text(msg):
                await query.message.reply_text(chunk, parse_mode=None)
            return

        parts = data.split(":", 2)
        if len(parts) != 3 or parts[0] != "cb" or parts[1] not in {"approve", "reject"}:
            await query.edit_message_reply_markup(reply_markup=None)
            return

        decision, token = parts[1], parts[2]
        pending = self.confirmations.pop_valid(token, int(uid))
        await query.edit_message_reply_markup(reply_markup=None)

        if pending is None:
            await query.message.reply_text(
                "This confirmation has expired or was already used.",
                parse_mode=None,
            )
            return

        if decision == "reject":
            if self.trace_logger is not None:
                self.trace_logger.log(
                    "telegram_confirm_rejected",
                    tool=pending.tool_name,
                    user_id=int(uid),
                )
            await query.message.reply_text("Cancelled.", parse_mode=None)
            return

        confirmed_params = dict(pending.params)
        confirmed_params["confirm"] = True
        result = str(await self.client_tools.handle(pending.tool_name, confirmed_params))
        if self.trace_logger is not None:
            self.trace_logger.log(
                "telegram_confirm_approved",
                tool=pending.tool_name,
                user_id=int(uid),
                output=result,
            )
        for chunk in chunk_telegram_text(result):
            await query.message.reply_text(chunk, parse_mode=None)

    async def _handle_control_callback(self, query: Any, user_id: int, ctl_action: str) -> None:
        launcher_actions = {
            "start_voice_live",
            "start_voice_elevenlabs",
            "start_wake_live",
            "start_wake_elevenlabs",
            "stop_voice",
        }
        if ctl_action in launcher_actions:
            runner = self._launcher_action or _call_local_launcher
            result = await asyncio.to_thread(runner, ctl_action)
            if self.trace_logger is not None:
                self.trace_logger.log(
                    "telegram_control_action",
                    action=ctl_action,
                    user_id=user_id,
                    output=result,
                )
            for chunk in chunk_telegram_text(result):
                await query.message.reply_text(chunk, parse_mode=None)
            return

        if ctl_action == "pc_status":
            reply, markup = await self._execute_tool_for_user(
                user_id=user_id, tool_name="pc_control", params={"action": "status"}
            )
            await self._send_plain(query.message, reply, reply_markup=markup)
            return

        if ctl_action == "schedule":
            reply, markup = await self._execute_tool_for_user(
                user_id=user_id, tool_name="get_schedule", params={}
            )
            await self._send_plain(query.message, reply, reply_markup=markup)
            return

        if ctl_action in {"toggle_busy", "busy_on", "busy_off"}:
            current = get_busy_mode(self.memory)
            target_busy = (not bool(current["busy"])) if ctl_action == "toggle_busy" else (ctl_action == "busy_on")
            state, msg = await asyncio.to_thread(
                set_busy_mode,
                self.memory,
                busy=target_busy,
                reason="",
                sync_n8n=True,
                dry_run=self.dry_run,
            )
            if self.trace_logger is not None:
                self.trace_logger.log(
                    "telegram_busy_mode",
                    user_id=user_id,
                    busy=bool(state["busy"]),
                    ring_seconds=int(state.get("ring_seconds", 0)),
                )
            await self._send_plain(
                query.message,
                msg,
                reply_markup=self._build_busy_keyboard(bool(state["busy"]), str(state["call_mode"])),
            )
            return

        if ctl_action in {"callmode_voicemail", "callmode_elevenlabs"}:
            target_mode = "voicemail" if ctl_action == "callmode_voicemail" else "elevenlabs"
            state, msg = await asyncio.to_thread(
                set_call_mode,
                self.memory,
                mode=target_mode,
                sync_n8n=True,
                dry_run=self.dry_run,
            )
            if self.trace_logger is not None:
                self.trace_logger.log(
                    "telegram_call_mode",
                    user_id=user_id,
                    call_mode=str(state["call_mode"]),
                )
            await self._send_plain(
                query.message,
                msg,
                reply_markup=self._build_busy_keyboard(bool(state["busy"]), str(state["call_mode"])),
            )
            return

        await query.message.reply_text("Unknown control button.", parse_mode=None)


def _is_transient_network_error(exc: BaseException) -> bool:
    """Return True for transient startup/network errors (e.g. Windows boot before Wi-Fi connects)."""
    if isinstance(exc, (OSError, ConnectionError, TimeoutError)):
        return True
    name = type(exc).__name__.lower()
    transient_names = (
        "networkerror",
        "timedout",
        "connecterror",
        "connecttimeout",
        "readtimeout",
        "remoteprotocolerror",
        "retryerror",
    )
    if any(token in name for token in transient_names):
        return True
    msg = str(exc).lower()
    return any(
        phrase in msg
        for phrase in ("getaddrinfo failed", "name or service not known", "temporary failure in name resolution", "timed out", "connection refused", "network is unreachable")
    )


def run_polling_with_retry(
    build_app: Callable[[], Any],
    *,
    initial_backoff_secs: float = 2.0,
    max_backoff_secs: float = 30.0,
    max_attempts: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Run Telegram polling with exponential backoff on transient startup/network failures."""
    attempt = 0
    backoff = max(0.1, float(initial_backoff_secs))
    cap = max(backoff, float(max_backoff_secs))
    while True:
        attempt += 1
        app = build_app()
        try:
            app.run_polling(drop_pending_updates=True)
            return
        except KeyboardInterrupt:
            return
        except Exception as exc:
            if not _is_transient_network_error(exc):
                raise
            if max_attempts is not None and attempt >= max_attempts:
                raise
            print(
                f"Telegram network unavailable ({type(exc).__name__}: {exc}). "
                f"Retrying in {backoff:.0f}s (attempt {attempt})..."
            )
            sleep_fn(backoff)
            backoff = min(cap, backoff * 2.0)


def main(argv: list[str] | None = None) -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    parser = argparse.ArgumentParser(description="Jarvis Single-User Telegram Mobile Bridge")
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_MODES),
        default="all",
        help="Agent tool profile: 'daily', 'pc', or 'all' (default: all).",
    )
    dry_group = parser.add_mutually_exclusive_group()
    dry_group.add_argument("--dry-run", action="store_true", help="Force DRY_RUN=true.")
    dry_group.add_argument("--live", action="store_true", help="Force DRY_RUN=false.")
    parser.add_argument(
        "--no-wake-lock",
        action="store_true",
        help="Disable Windows SetThreadExecutionState wake-lock.",
    )
    args = parser.parse_args(argv)

    load_dotenv()
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        print("Error: TELEGRAM_BOT_TOKEN is not set in .env.")
        sys.exit(1)

    try:
        allowed_ids = parse_allowed_user_ids(os.getenv("TELEGRAM_ALLOWED_USER_IDS"))
    except ValueError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    if args.dry_run:
        dry_run = True
    elif args.live:
        dry_run = False
    else:
        dry_run = is_dry_run_enabled()

    from telegram.ext import (
        ApplicationBuilder,
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        filters,
    )

    memory = JarvisMemory(MEMORY_PATH, default_user_name="Abhijith")
    trace_logger = TraceLogger(TRACE_PATH)
    client_tools = create_client_tools(
        memory,
        trace_logger=trace_logger,
        dry_run=dry_run,
        mode=args.mode,
        text_mode=True,
    )
    bridge = TelegramJarvisBridge(
        allowed_user_ids=allowed_ids,
        memory=memory,
        client_tools=client_tools,
        trace_logger=trace_logger,
        mode=args.mode,
        dry_run=dry_run,
    )

    def _build_app() -> Any:
        application = ApplicationBuilder().token(token).build()
        application.add_handler(CommandHandler("start", bridge.handle_start))
        application.add_handler(CommandHandler("status", bridge.handle_status))
        application.add_handler(CommandHandler("screenshot", bridge.handle_screenshot))
        application.add_handler(CommandHandler("plan", bridge.handle_plan))
        application.add_handler(CommandHandler("plans", bridge.handle_plans))
        application.add_handler(CommandHandler("skills", bridge.handle_skills))
        application.add_handler(CommandHandler("busy", bridge.handle_busy))
        application.add_handler(CommandHandler("callmode", bridge.handle_callmode))
        application.add_handler(CommandHandler("stop", bridge.handle_stop))
        application.add_handler(CommandHandler("end", bridge.handle_stop))
        application.add_handler(CallbackQueryHandler(bridge.handle_callback))
        application.add_handler(MessageHandler(filters.VOICE, bridge.handle_voice))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bridge.handle_text))
        return application

    print(
        f"Starting Jarvis Telegram Bridge (MODE={args.mode}, DRY_RUN={dry_run}, "
        f"ALLOWED_USERS={len(allowed_ids)}, WAKE_LOCK={not args.no_wake_lock})... "
        "Press Ctrl+C to stop."
    )
    try:
        with WindowsWakeLock(enabled=not args.no_wake_lock):
            run_polling_with_retry(_build_app)
    finally:
        client_tools.stop()
        memory.close()


if __name__ == "__main__":
    main()
