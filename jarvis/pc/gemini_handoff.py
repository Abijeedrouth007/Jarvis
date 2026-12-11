"""Hardened Stage & Release handoff from Jarvis to Consumer Gemini Task Mode.

Jarvis stays the fast local traffic controller:
  - Builds & redacts a structured Gemini Task brief.
  - Enforces single upfront confirmation, DRY_RUN, taint gate, and 30s idempotency.
  - Opens strictly `https://gemini.google.com/app` (optional GEMINI_BROWSER_PROFILE, shell=False).
  - Re-verifies foreground browser window immediately before clicking, pasting, and submitting.
  - Uses 2-tier fail-closed Task Mode verification (Tier 1 UIA fast-lane -> Tier 2 Vision fallback).
  - Performs clipboard-safe Ctrl+V paste with ~300ms settle delay and plain-text restore.
  - Logs handoff to `data/memory.db` (`gemini_handoffs`) and immediately returns to standby.
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import webbrowser

from jarvis.core.memory import JarvisMemory
from jarvis.core.redactor import redact_secrets
from jarvis.integrations.gemini_reports import validate_report_target
from jarvis.pc.cursor_control import CursorAbortedError, move_cursor_smooth, perform_click
from jarvis.pc.shortcut_registry import send_key_combo
from jarvis.pc.uia_locator import inspect_foreground_gemini_uia
from jarvis.pc.vision_tools import (
    _call_gemini,
    capture_screen_with_size,
    get_active_window_info,
)

GEMINI_APP_URL = "https://gemini.google.com/app"
ALLOWED_BROWSER_EXES = frozenset({"chrome.exe", "msedge.exe", "brave.exe"})
DEFAULT_DEADLINE_SECS = 14.0
DEFAULT_FOCUS_WAIT_SECS = 6.0
DEFAULT_UIA_BUDGET_SECS = 2.0
DEFAULT_VISION_BUDGET_SECS = 4.0
DEFAULT_PASTE_SETTLE_SECS = 0.30
DEFAULT_IDEMPOTENCY_WINDOW_SECS = 30.0

_FORBIDDEN_PROFILE_CHARS = set("&|;><^`%\n\r\x00\"'")
_CF_UNICODETEXT = 13

_CHROME_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    "chrome.exe",
)

_IDEMPOTENCY_LOCK = threading.Lock()
_IDEMPOTENCY_CACHE: dict[str, float] = {}

# Injectable callback types for 100% offline unit testing
BrowserOpener = Callable[[str, str | None], None]
WindowReader = Callable[[], dict[str, str] | None]
UIAFinder = Callable[[float], dict[str, Any] | None]
VisionVerifier = Callable[[float], dict[str, Any] | None]
Clicker = Callable[[int, int], None]
Paster = Callable[[str, bool, Callable[[], bool]], bool]
ClockFn = Callable[[], float]
SleepFn = Callable[[float], None]


def reset_idempotency_cache() -> None:
    """Clear the module-level 30-second duplicate-handoff cache (for tests)."""
    with _IDEMPOTENCY_LOCK:
        _IDEMPOTENCY_CACHE.clear()


def _is_env_truthy(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def resolve_auto_submit(*, requested: bool | None = None, tainted: bool = False) -> bool:
    """Resolve effective auto_submit flag.

    Defaults to False (stage-only). Hard-forces False whenever `tainted=True`,
    even if `JARVIS_GEMINI_AUTO_SUBMIT=true` in `.env` or `requested=True`.
    """
    if tainted:
        return False
    env_enabled = _is_env_truthy("JARVIS_GEMINI_AUTO_SUBMIT", default=False)
    if requested is None:
        return env_enabled
    return bool(requested) and env_enabled


def _sanitize_profile_name(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = str(raw).strip()
    if not cleaned or len(cleaned) > 64:
        return None
    if cleaned.startswith("-") or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        return None
    if any(ch in _FORBIDDEN_PROFILE_CHARS for ch in cleaned):
        return None
    if not re.fullmatch(r"[A-Za-z0-9 _.-]{1,64}", cleaned):
        return None
    return cleaned


def _find_chrome_executable() -> Path | None:
    for template in _CHROME_CANDIDATES:
        expanded = template
        for var in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
            token = f"%{var}%"
            if token in expanded and os.environ.get(var):
                expanded = expanded.replace(token, os.environ[var])
        candidate = Path(expanded)
        if candidate.is_file() and candidate.suffix.lower() == ".exe":
            return candidate.resolve()
        if candidate.name == expanded and expanded.lower().endswith(".exe"):
            found = shutil.which(expanded)
            if found:
                resolved = Path(found).resolve()
                if resolved.is_file():
                    return resolved
    return None


def _default_open_gemini(url: str, profile: str | None = None) -> None:
    """Open strictly GEMINI_APP_URL using optional Chrome profile (shell=False) or default browser."""
    if url != GEMINI_APP_URL:
        raise ValueError(f"Blocked non-Gemini URL: {url!r}")
    safe_profile = _sanitize_profile_name(profile)
    if safe_profile:
        chrome_exe = _find_chrome_executable()
        if chrome_exe is not None:
            subprocess.Popen(
                [str(chrome_exe), f"--profile-directory={safe_profile}", GEMINI_APP_URL],
                shell=False,
            )
            return
    webbrowser.open(GEMINI_APP_URL, new=2)


def _normalize_window(info: dict[str, str] | None) -> tuple[str, str]:
    if not isinstance(info, dict):
        return "", ""
    exe = os.path.basename(str(info.get("process") or "").strip()).lower()
    title = " ".join(str(info.get("title") or "").split()).strip()
    return exe, title


def _is_sign_in_title(title: str) -> bool:
    low = title.lower()
    return (
        "sign in" in low
        or "signin" in low
        or "accounts.google" in low
        or "choose an account" in low
    )


def _is_gemini_foreground(info: dict[str, str] | None) -> tuple[bool, str]:
    """Return (is_valid_gemini_window, reason)."""
    exe, title = _normalize_window(info)
    if not exe and not title:
        return False, "No active foreground window detected."
    if _is_sign_in_title(title):
        return False, f"Google Sign-in screen detected ('{title}')."
    if exe not in ALLOWED_BROWSER_EXES:
        return False, f"Foreground window is '{exe or 'unknown'}', not an allowlisted browser."
    if "gemini" not in title.lower():
        return False, f"Active browser tab '{title}' is not Gemini."
    return True, "ok"


def build_gemini_task_brief(
    goal: str,
    *,
    schedule: str = "",
    output_format: str = "",
    guardrails: str = "",
    context: str = "",
    report_target: str = "",
) -> tuple[str, str, bool]:
    """Draft and secret-scrub a structured Gemini Task Mode brief.

    Returns (redacted_title, redacted_brief, is_scheduled).
    """
    raw_goal = " ".join(str(goal or "").split()).strip()
    if not raw_goal:
        raise ValueError("Goal cannot be empty.")

    safe_goal = redact_secrets(raw_goal)
    safe_schedule = redact_secrets(" ".join(str(schedule or "").split()).strip())
    safe_output = redact_secrets(" ".join(str(output_format or "").split()).strip())
    safe_guardrails = redact_secrets(" ".join(str(guardrails or "").split()).strip())
    safe_context = redact_secrets(str(context or "").strip())
    safe_report = redact_secrets(" ".join(str(report_target or "").split()).strip())

    is_scheduled = bool(safe_schedule) or bool(
        re.search(
            r"\b(?:every|daily|weekly|monthly|each\s+morning|each\s+day|every\s+day|at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?|cron|schedule|recurring)\b",
            safe_goal,
            re.IGNORECASE,
        )
    )

    schedule_line = safe_schedule or (
        "Follow the recurring schedule specified in the objective."
        if is_scheduled
        else "One-time immediate run (no recurring schedule)."
    )
    if safe_output:
        output_line = safe_output
    elif safe_report:
        output_line = f"Concise structured brief with bullet points, formatted for {safe_report}."
    else:
        output_line = "Concise structured summary with key findings, action items, and source links."

    default_guardrails = (
        "Do not send emails/messages, make purchases, or perform destructive actions without explicit confirmation. "
        "Cite sources and keep results concise."
    )
    guardrails_line = f"{safe_guardrails} {default_guardrails}".strip() if safe_guardrails else default_guardrails

    lines = [
        f"Objective: {safe_goal}",
        f"Schedule/Trigger: {schedule_line}",
        f"Output Format: {output_line}",
        f"Guardrails: {guardrails_line}",
    ]
    if safe_context:
        clipped_ctx = safe_context[:1500]
        lines.append(f"Context: {clipped_ctx}")

    brief = redact_secrets("\n".join(lines))
    title = safe_goal[:80].rstrip() + ("..." if len(safe_goal) > 80 else "")
    return title, brief, is_scheduled


def _compute_request_hash(
    *,
    title: str,
    brief: str,
    report_target: str | None,
    auto_submit: bool,
) -> str:
    payload = f"{title.lower()}|{brief.lower()}|{(report_target or '').lower()}|{int(auto_submit)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _check_and_record_idempotency(
    req_hash: str,
    *,
    now: float,
    window_secs: float = DEFAULT_IDEMPOTENCY_WINDOW_SECS,
    store: dict[str, float] | None = None,
) -> tuple[bool, float]:
    """Return (is_duplicate, seconds_remaining). Records hash if not duplicate."""
    target = store if store is not None else _IDEMPOTENCY_CACHE
    with _IDEMPOTENCY_LOCK:
        expired = [k for k, ts in target.items() if (now - ts) >= window_secs]
        for k in expired:
            target.pop(k, None)
        prev = target.get(req_hash)
        if prev is not None and (now - prev) < window_secs:
            return True, max(0.0, window_secs - (now - prev))
        target[req_hash] = now
        return False, 0.0


def _default_click_point(x: int, y: int) -> None:
    move_cursor_smooth(int(x), int(y), duration=0.22, steps=16)
    perform_click("click")


def _win32_open_clipboard_retry(
    user32: Any,
    *,
    retries: int = 8,
    delay_secs: float = 0.025,
    sleeper: SleepFn = time.sleep,
) -> bool:
    for attempt in range(max(1, retries)):
        if user32.OpenClipboard(None):
            return True
        if attempt + 1 < retries:
            sleeper(delay_secs)
    return False


def _win32_read_plain_text_clipboard(*, sleeper: SleepFn = time.sleep) -> str | None:
    """Read CF_UNICODETEXT if present; return None if clipboard has non-text or is empty/locked."""
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    if not _win32_open_clipboard_retry(user32, sleeper=sleeper):
        return None
    try:
        if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return None
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _win32_write_plain_text_clipboard(text: str, *, sleeper: SleepFn = time.sleep) -> None:
    """Write CF_UNICODETEXT with bounded OpenClipboard retry."""
    if sys.platform != "win32":
        raise RuntimeError("Windows clipboard paste is only available on Windows.")
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    encoded = (str(text) + "\x00").encode("utf-16-le")
    if not _win32_open_clipboard_retry(user32, sleeper=sleeper):
        raise RuntimeError("Could not open Windows clipboard (locked by another app).")

    hmem = None
    try:
        if not user32.EmptyClipboard():
            raise RuntimeError("EmptyClipboard failed.")
        hmem = kernel32.GlobalAlloc(0x0002, len(encoded))
        if not hmem:
            raise RuntimeError("GlobalAlloc failed.")
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            raise RuntimeError("GlobalLock failed.")
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(_CF_UNICODETEXT, hmem):
            raise RuntimeError("SetClipboardData failed.")
        hmem = None
    finally:
        if hmem:
            kernel32.GlobalFree(hmem)
        user32.CloseClipboard()


def _default_clipboard_safe_paste(
    text: str,
    auto_submit: bool,
    before_enter_check: Callable[[], bool],
    *,
    settle_secs: float = DEFAULT_PASTE_SETTLE_SECS,
    sleeper: SleepFn = time.sleep,
) -> bool:
    """Clipboard-safe Ctrl+V paste with plain-text save/restore and optional Enter submit.

    Saves previous plain text ONLY if CF_UNICODETEXT was present (avoids clobbering non-text
    with empty string), pastes via Ctrl+V, waits ~300ms for Chrome to read the clipboard,
    restores previous plain text, and (if auto_submit=True) re-verifies focus before Enter.
    Returns True if submitted via Enter, False if staged only.
    """
    prev_text = _win32_read_plain_text_clipboard(sleeper=sleeper)
    _win32_write_plain_text_clipboard(text, sleeper=sleeper)
    try:
        send_key_combo(["ctrl", "v"])
        sleeper(max(0.05, float(settle_secs)))
    finally:
        if prev_text is not None:
            try:
                _win32_write_plain_text_clipboard(prev_text, sleeper=sleeper)
            except Exception:
                pass

    if auto_submit:
        if not before_enter_check():
            raise RuntimeError("Focus shifted away from Gemini immediately before submitting.")
        send_key_combo(["enter"])
        return True
    return False


_VISION_VERIFY_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "is_sign_in_screen": {"type": "BOOLEAN"},
        "task_mode_active": {"type": "BOOLEAN"},
        "task_toggle_x": {"type": "INTEGER"},
        "task_toggle_y": {"type": "INTEGER"},
        "prompt_box_x": {"type": "INTEGER"},
        "prompt_box_y": {"type": "INTEGER"},
        "reason": {"type": "STRING"},
    },
    "required": ["is_sign_in_screen", "task_mode_active"],
}


def _default_vision_verify_gemini(timeout_secs: float = DEFAULT_VISION_BUDGET_SECS) -> dict[str, Any]:
    """Tier-2 Vision fallback: verify Gemini Task mode state & locate toggle/prompt box."""
    img_bytes, mime_type, screen_w, screen_h = capture_screen_with_size(max_dim=1024, quality=70)
    b64 = base64.b64encode(img_bytes).decode("ascii")
    instruction = (
        "Inspect this screenshot of Google Gemini in a browser. Return STRICT JSON only:\n"
        "- is_sign_in_screen: true if Google sign-in / login / account picker is blocking Gemini.\n"
        "- task_mode_active: true ONLY if Gemini's 'Task' / 'Tasks' mode is clearly selected/active.\n"
        "- task_toggle_x, task_toggle_y: normalized 0-1000 center coordinates of the 'Task' / 'Tasks' toggle if visible (else -1).\n"
        "- prompt_box_x, prompt_box_y: normalized 0-1000 center coordinates of the Gemini prompt input box if visible (else -1).\n"
        "- reason: brief 1-sentence explanation."
    )
    parts = [
        {"text": instruction},
        {"inline_data": {"mime_type": mime_type, "data": b64}},
    ]
    raw, err = _call_gemini(
        parts,
        timeout=max(1.0, min(DEFAULT_VISION_BUDGET_SECS, float(timeout_secs))),
        response_mime_type="application/json",
        response_schema=_VISION_VERIFY_SCHEMA,
    )
    if err or not raw:
        return {
            "available": False,
            "is_sign_in_screen": False,
            "task_mode_active": False,
            "task_toggle": None,
            "prompt_box": None,
            "reason": err or "Vision returned empty response.",
        }
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {
            "available": False,
            "is_sign_in_screen": False,
            "task_mode_active": False,
            "task_toggle": None,
            "prompt_box": None,
            "reason": "Vision returned invalid JSON.",
        }

    def _norm_to_px(nx: Any, ny: Any) -> dict[str, int] | None:
        if not isinstance(nx, (int, float)) or not isinstance(ny, (int, float)):
            return None
        if nx < 0 or ny < 0 or nx > 1000 or ny > 1000:
            return None
        return {
            "x": max(0, min(screen_w - 1, int(round((float(nx) / 1000.0) * screen_w)))),
            "y": max(0, min(screen_h - 1, int(round((float(ny) / 1000.0) * screen_h)))),
        }

    return {
        "available": True,
        "is_sign_in_screen": bool(parsed.get("is_sign_in_screen", False)),
        "task_mode_active": bool(parsed.get("task_mode_active", False)),
        "task_toggle": _norm_to_px(parsed.get("task_toggle_x"), parsed.get("task_toggle_y")),
        "prompt_box": _norm_to_px(parsed.get("prompt_box_x"), parsed.get("prompt_box_y")),
        "reason": str(parsed.get("reason") or "ok"),
    }


def list_logged_gemini_handoffs(memory: JarvisMemory | None, *, limit: int = 10) -> str:
    """Format recent Gemini Task Mode handoffs from SQLite for voice/CLI."""
    if memory is None:
        return "No memory store configured for Gemini handoffs."
    rows = memory.list_gemini_handoffs(limit=limit)
    if not rows:
        return "No Gemini task handoffs logged yet."
    parts: list[str] = []
    for r in rows:
        sched = " [scheduled]" if r.get("is_scheduled") else ""
        rep = f" -> {r['report_target']}" if r.get("report_target") else ""
        parts.append(f"#{r['id']} [{r['status']}]{sched}: {r['title']}{rep} ({r['created_at']})")
    return "Gemini handoffs: " + " | ".join(parts)


def handoff_gemini_task(
    goal: str = "",
    *,
    action: str = "handoff",
    handoff_id: int | str | None = None,
    schedule: str = "",
    output_format: str = "",
    guardrails: str = "",
    context: str = "",
    report_target: str = "",
    plan_id: int | None = None,
    confirm: bool = False,
    tainted: bool = False,
    auto_submit: bool | None = None,
    dry_run: bool = False,
    memory: JarvisMemory | None = None,
    trace_logger: Any | None = None,
    # Injectable test/runtime seams (100% offline testable)
    opener: BrowserOpener | None = None,
    window_reader: WindowReader | None = None,
    uia_finder: UIAFinder | None = None,
    vision_verifier: VisionVerifier | None = None,
    clicker: Clicker | None = None,
    paster: Paster | None = None,
    clock: ClockFn | None = None,
    sleeper: SleepFn | None = None,
    idempotency_store: dict[str, float] | None = None,
    deadline_secs: float = DEFAULT_DEADLINE_SECS,
) -> str:
    """Stage (and optionally submit) a structured task brief in Consumer Gemini Task Mode."""
    norm_action = str(action or "handoff").strip().lower()
    if norm_action in {"list", "history", "show"}:
        return list_logged_gemini_handoffs(memory)

    if norm_action in {"link_report", "link"}:
        if memory is None:
            return "Cannot link report target because no memory store is configured."
        raw_hid = str(handoff_id or "").strip()
        if not raw_hid:
            return "Please specify the handoff ID to link (e.g. gtask link 1 gdoc:Morning Brief)."
        raw_target = str(report_target or "").strip()
        try:
            validate_report_target(raw_target)
        except ValueError as exc:
            return f"Invalid report_target: {exc}"
        try:
            updated = memory.link_gemini_handoff_report(raw_hid, raw_target)
        except ValueError as exc:
            return str(exc)
        if updated is None:
            return f"No Gemini handoff matched ID #{raw_hid}."
        return f"Linked Gemini handoff #{updated['id']} ('{updated['title']}') to report target '{updated['report_target']}'."

    if norm_action not in {"handoff", "stage", "submit"}:
        return (
            f"Unknown handoff_gemini_task action '{norm_action}'. "
            "Use 'stage'/'handoff', 'list', or 'link_report'."
        )

    cleaned_goal = " ".join(str(goal or "").split()).strip()
    if not cleaned_goal:
        return "Please tell me the goal you want to hand off to Gemini Task Mode."

    # Validate explicit transport prefixes if report_target is supplied on stage
    raw_rt = str(report_target or "").strip()
    if raw_rt and ":" in raw_rt:
        try:
            validate_report_target(raw_rt)
        except ValueError as exc:
            return f"Invalid report_target: {exc}"

    title, redacted_brief, is_scheduled = build_gemini_task_brief(
        cleaned_goal,
        schedule=schedule,
        output_format=output_format,
        guardrails=guardrails,
        context=context,
        report_target=report_target,
    )
    effective_auto_submit = resolve_auto_submit(requested=auto_submit, tainted=tainted)
    mode_label = "stage & submit" if effective_auto_submit else "stage-only (you press Enter)"
    taint_note = " [tainted: auto-submit forced off]" if tainted else ""
    safe_report_target = redact_secrets(" ".join(str(report_target or "").split()).strip()) or None

    # 1. Upfront confirmation preview (zero browser/UIA/clipboard/DB side effects)
    if not confirm:
        first_line = f"Preview Gemini Task ({mode_label}{taint_note}): {title}"
        second_line = (
            f"Brief ready ({len(redacted_brief)} chars, scheduled={'yes' if is_scheduled else 'no'}). "
            f"Call again with confirm=true to stage in {GEMINI_APP_URL}."
        )
        return f"{first_line}\n{second_line}"

    # 2. DRY_RUN gate (log redacted brief to trace, zero OS/browser/clipboard side effects)
    if dry_run:
        if trace_logger is not None:
            trace_logger.log(
                "gemini_handoff_dry_run",
                url=GEMINI_APP_URL,
                title=title,
                prompt_redacted=redacted_brief,
                is_scheduled=is_scheduled,
                auto_submit=effective_auto_submit,
                tainted=tainted,
                report_target=safe_report_target,
            )
        return (
            f"[DRY RUN] Would open {GEMINI_APP_URL}, verify Task Mode, and {mode_label} brief:\n"
            f"{redacted_brief}"
        )

    # 3. Live Stage & Release execution
    now_fn = clock or time.monotonic
    sleep_fn = sleeper or time.sleep
    open_fn = opener or _default_open_gemini
    win_fn = window_reader or get_active_window_info
    uia_fn = uia_finder or (lambda t: inspect_foreground_gemini_uia(timeout_secs=t))
    vision_fn = vision_verifier or _default_vision_verify_gemini
    click_fn = clicker or _default_click_point
    paste_fn = paster or (
        lambda txt, sub, chk: _default_clipboard_safe_paste(txt, sub, chk, sleeper=sleep_fn)
    )

    start_ts = now_fn()
    deadline = start_ts + max(1.0, float(deadline_secs))

    # 3a. 30-second duplicate-request hash guard
    req_hash = _compute_request_hash(
        title=title,
        brief=redacted_brief,
        report_target=safe_report_target,
        auto_submit=effective_auto_submit,
    )
    is_dup, rem_secs = _check_and_record_idempotency(
        req_hash,
        now=start_ts,
        store=idempotency_store,
    )
    if is_dup:
        return (
            f"Blocked duplicate Gemini handoff for '{title}' "
            f"(already staged within the last 30s; retry in {int(round(rem_secs))}s)."
        )

    def _remaining() -> float:
        return deadline - now_fn()

    def _log_db(status: str) -> dict[str, Any] | None:
        if memory is None:
            return None
        try:
            return memory.log_gemini_handoff(
                title=title,
                prompt_redacted=redacted_brief,
                status=status,
                is_scheduled=is_scheduled,
                plan_id=plan_id,
                report_target=safe_report_target,
            )
        except Exception:
            return None

    def _abort(reason: str) -> str:
        rec = _log_db("aborted")
        if trace_logger is not None:
            trace_logger.log(
                "gemini_handoff_aborted",
                title=title,
                reason=reason,
                handoff_id=rec["id"] if rec else None,
            )
        return f"Aborted Gemini handoff: {reason}"

    def _check_focus() -> tuple[bool, str]:
        try:
            win = win_fn()
        except Exception as exc:
            return False, f"Could not inspect foreground window: {exc}"
        return _is_gemini_foreground(win)

    # 3b. Open strictly hardcoded GEMINI_APP_URL (with optional profile)
    profile = _sanitize_profile_name(os.getenv("GEMINI_BROWSER_PROFILE"))
    try:
        open_fn(GEMINI_APP_URL, profile)
    except Exception as exc:
        return _abort(f"Could not open Gemini in browser ({exc}).")

    # 3c. Wait up to 6s (bounded by 14s total deadline) for Gemini foreground window
    focus_deadline = min(deadline, now_fn() + DEFAULT_FOCUS_WAIT_SECS)
    fg_ok, fg_reason = _check_focus()
    while not fg_ok and now_fn() < focus_deadline:
        if "sign-in" in fg_reason.lower():
            return _abort(f"{fg_reason} Please sign into Gemini in Chrome and try again.")
        sleep_fn(min(0.25, max(0.01, focus_deadline - now_fn())))
        fg_ok, fg_reason = _check_focus()

    if not fg_ok:
        if _remaining() <= 0:
            return _abort("Timed out (14s limit) waiting for Gemini browser window.")
        return _abort(f"{fg_reason} Bring Gemini to the foreground and try again.")

    # 3d. 2-Tier Fail-Closed Task Mode Verification
    task_confirmed = False
    prompt_box: dict[str, Any] | None = None
    verification_tier = "none"

    # Tier 1: UIA Fast-Lane (<=2.0s)
    if _remaining() <= 0:
        return _abort("Timed out (14s limit) before UIA verification.")
    uia_budget = min(DEFAULT_UIA_BUDGET_SECS, _remaining())
    uia_res: dict[str, Any] | None = None
    try:
        uia_res = uia_fn(uia_budget)
    except Exception:
        uia_res = None

    if isinstance(uia_res, dict):
        if uia_res.get("sign_in_detected"):
            return _abort("Google Sign-in screen detected inside Gemini page.")
        if isinstance(uia_res.get("prompt_box"), dict):
            prompt_box = uia_res["prompt_box"]
        toggle = uia_res.get("task_toggle")
        if isinstance(toggle, dict):
            state = toggle.get("is_active")
            if state is True:
                task_confirmed = True
                verification_tier = "uia"
            elif state is False and "x" in toggle and "y" in toggle:
                # Re-verify foreground window immediately before clicking Task toggle
                fg_ok, fg_reason = _check_focus()
                if not fg_ok:
                    return _abort(f"Focus shifted before clicking Task toggle ({fg_reason}).")
                if _remaining() <= 0:
                    return _abort("Timed out (14s limit) before clicking Task toggle.")
                try:
                    click_fn(int(toggle["x"]), int(toggle["y"]))
                except CursorAbortedError as exc:
                    return _abort(f"Physical mouse override detected ({exc}).")
                except Exception as exc:
                    return _abort(f"Failed clicking Task toggle ({exc}).")
                sleep_fn(0.25)
                if _remaining() <= 0:
                    return _abort("Timed out (14s limit) while re-verifying Task mode.")
                try:
                    uia_recheck = uia_fn(min(DEFAULT_UIA_BUDGET_SECS, _remaining()))
                except Exception:
                    uia_recheck = None
                if isinstance(uia_recheck, dict):
                    if uia_recheck.get("sign_in_detected"):
                        return _abort("Google Sign-in screen detected after clicking Task toggle.")
                    if isinstance(uia_recheck.get("prompt_box"), dict):
                        prompt_box = uia_recheck["prompt_box"]
                    re_toggle = uia_recheck.get("task_toggle")
                    if isinstance(re_toggle, dict) and re_toggle.get("is_active") is True:
                        task_confirmed = True
                        verification_tier = "uia"

    # Tier 2: Vision Fallback (<=4.0s) if Tier 1 unavailable or ambiguous
    if not task_confirmed:
        if _remaining() <= 0:
            return _abort("Timed out (14s limit) before Vision fallback verification.")
        vis_budget = min(DEFAULT_VISION_BUDGET_SECS, _remaining())
        try:
            vis_res = vision_fn(vis_budget)
        except Exception as exc:
            vis_res = {"available": False, "reason": str(exc)}

        if isinstance(vis_res, dict):
            if vis_res.get("is_sign_in_screen"):
                return _abort("Google Sign-in screen detected via Vision. Please sign in first.")
            if isinstance(vis_res.get("prompt_box"), dict):
                prompt_box = vis_res["prompt_box"]
            if vis_res.get("task_mode_active") is True:
                task_confirmed = True
                verification_tier = "vision"
            elif isinstance(vis_res.get("task_toggle"), dict):
                vt = vis_res["task_toggle"]
                fg_ok, fg_reason = _check_focus()
                if not fg_ok:
                    return _abort(f"Focus shifted before clicking Vision Task toggle ({fg_reason}).")
                if _remaining() <= 0:
                    return _abort("Timed out (14s limit) before clicking Vision Task toggle.")
                try:
                    click_fn(int(vt["x"]), int(vt["y"]))
                except CursorAbortedError as exc:
                    return _abort(f"Physical mouse override detected ({exc}).")
                except Exception as exc:
                    return _abort(f"Failed clicking Vision Task toggle ({exc}).")
                sleep_fn(0.30)
                if _remaining() <= 0:
                    return _abort("Timed out (14s limit) while re-verifying Task mode via Vision.")
                try:
                    vis_recheck = vision_fn(min(DEFAULT_VISION_BUDGET_SECS, _remaining()))
                except Exception:
                    vis_recheck = None
                if isinstance(vis_recheck, dict):
                    if vis_recheck.get("is_sign_in_screen"):
                        return _abort("Google Sign-in screen detected via Vision after toggle click.")
                    if isinstance(vis_recheck.get("prompt_box"), dict):
                        prompt_box = vis_recheck["prompt_box"]
                    if vis_recheck.get("task_mode_active") is True:
                        task_confirmed = True
                        verification_tier = "vision"

    # Hard Fail-Closed: never paste or submit unless Task mode is confirmed active
    if not task_confirmed:
        return _abort(
            "Could not confirm Gemini Task Mode is active via UIA or Vision. "
            "Stopped before touching clipboard or pasting."
        )

    # 3e. Re-verify foreground window immediately before focusing prompt box & pasting
    if _remaining() <= 0:
        return _abort("Timed out (14s limit) before pasting brief.")
    fg_ok, fg_reason = _check_focus()
    if not fg_ok:
        return _abort(f"Focus shifted before paste ({fg_reason}).")

    if isinstance(prompt_box, dict) and "x" in prompt_box and "y" in prompt_box:
        try:
            click_fn(int(prompt_box["x"]), int(prompt_box["y"]))
        except CursorAbortedError as exc:
            return _abort(f"Physical mouse override detected ({exc}).")
        except Exception as exc:
            return _abort(f"Failed focusing Gemini prompt box ({exc}).")
        fg_ok, fg_reason = _check_focus()
        if not fg_ok:
            return _abort(f"Focus shifted after focusing prompt box ({fg_reason}).")

    def _before_enter_check() -> bool:
        if _remaining() <= 0:
            return False
        ok, _ = _check_focus()
        return ok

    try:
        submitted = bool(paste_fn(redacted_brief, effective_auto_submit, _before_enter_check))
    except Exception as exc:
        return _abort(f"Paste/submit failed ({exc}).")

    final_status = "submitted" if submitted else "staged"
    rec = _log_db(final_status)
    handoff_id = rec["id"] if rec else None
    if trace_logger is not None:
        trace_logger.log(
            "gemini_handoff_complete",
            handoff_id=handoff_id,
            title=title,
            status=final_status,
            verification_tier=verification_tier,
            is_scheduled=is_scheduled,
            tainted=tainted,
            report_target=safe_report_target,
        )

    id_tag = f" #{handoff_id}" if handoff_id is not None else ""
    if submitted:
        return f"Submitted Gemini Task{id_tag} ({title}) via {verification_tier.upper()}. Returning to standby."
    return (
        f"Staged Gemini Task{id_tag} ({title}) in Task Mode via {verification_tier.upper()}. "
        "Review and press Enter when ready."
    )


__all__ = [
    "GEMINI_APP_URL",
    "ALLOWED_BROWSER_EXES",
    "DEFAULT_DEADLINE_SECS",
    "DEFAULT_IDEMPOTENCY_WINDOW_SECS",
    "build_gemini_task_brief",
    "resolve_auto_submit",
    "reset_idempotency_cache",
    "list_logged_gemini_handoffs",
    "handoff_gemini_task",
]
