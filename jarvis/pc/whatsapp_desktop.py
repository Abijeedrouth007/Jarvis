from __future__ import annotations

import hashlib
import os
import re
import sys
import time
from typing import Any, Callable
import urllib.parse

DEFAULT_WHATSAPP_COUNTRY_CODE = "+91"
MIN_WHATSAPP_DIGITS = 8
MAX_WHATSAPP_DIGITS = 15
MAX_WHATSAPP_MESSAGE_CHARS = 4000
DEFAULT_WHATSAPP_FOCUS_TIMEOUT_SECS = 5.0
DEFAULT_WHATSAPP_SETTLE_SECS = 0.8

_SELF_ALIASES = frozenset({"self", "me", "myself", "my number", "my phone", "my whatsapp"})
_NON_DIGIT_RE = re.compile(r"\D+")


def _resolve_default_country_digits(default_country_code: str | None = None) -> str:
    raw = str(
        default_country_code
        or os.getenv("N8N_WHATSAPP_DEFAULT_COUNTRY_CODE")
        or DEFAULT_WHATSAPP_COUNTRY_CODE
    ).strip()
    digits = _NON_DIGIT_RE.sub("", raw)
    return digits or "91"


def hash_whatsapp_target(digits: str) -> str:
    """Return a short non-reversible SHA-256 hash of normalized digits for redacted telemetry."""
    cleaned = _NON_DIGIT_RE.sub("", str(digits or ""))
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]


def normalize_whatsapp_digits(
    raw_to: str,
    *,
    default_country_code: str | None = None,
    memory: Any | None = None,
) -> tuple[str | None, str | None]:
    """Normalize a phone number or saved contact alias into digits-only E.164 (e.g. '916281188133')."""
    cleaned = str(raw_to or "").strip()
    if not cleaned:
        return None, "Please provide a recipient phone number for the WhatsApp draft."

    cc_digits = _resolve_default_country_digits(default_country_code)

    def _to_digits(value: str) -> str | None:
        raw_s = str(value or "").strip()
        if not raw_s:
            return None
        # Reject letters or injection characters inside raw phone strings
        if re.search(r"[a-zA-Z;&|`$<>]", raw_s):
            return None
        stripped = re.sub(r"[\s\-().]+", "", raw_s)
        if stripped.startswith("+"):
            digits = stripped[1:]
        elif stripped.startswith("00") and len(stripped) > 2:
            digits = stripped[2:]
        else:
            digits = stripped
            if len(digits) == 10 and digits.isdigit():
                digits = f"{cc_digits}{digits}"
            elif len(digits) == 11 and digits.startswith("0") and digits.isdigit():
                digits = f"{cc_digits}{digits[1:]}"
        if not digits.isdigit():
            return None
        if not (MIN_WHATSAPP_DIGITS <= len(digits) <= MAX_WHATSAPP_DIGITS):
            return None
        # Guard against common voice-transcription typos on +91 numbers (must be 91 + 10 digits = 12)
        if digits.startswith("91") and len(digits) != 12:
            return None
        return digits

    direct = _to_digits(cleaned)
    if direct is not None:
        return direct, None

    # Resolve saved contact alias via JarvisMemory if available
    lowered = " ".join(cleaned.lower().split())
    candidate = ""
    if memory is not None:
        if lowered in _SELF_ALIASES:
            for key in ("whatsapp.self", "user_phone", "phone_number", "phone", "contact.self"):
                val = str(memory.get_preference(key, "") or "").strip()
                if val:
                    candidate = val
                    break
        else:
            alias = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
            if alias:
                for key in (f"whatsapp.{alias}", f"contact.{alias}"):
                    val = str(memory.get_preference(key, "") or "").strip()
                    if val:
                        candidate = val
                        break
    if candidate:
        resolved = _to_digits(candidate)
        if resolved is not None:
            return resolved, None

    return (
        None,
        f"'{cleaned}' is not a valid WhatsApp phone number. Provide 8-15 digits (e.g., +91 62811 88133).",
    )


def build_whatsapp_draft_uri(
    to: str,
    message: str,
    *,
    default_country_code: str | None = None,
    memory: Any | None = None,
) -> tuple[str, str, str]:
    """Validate recipient & message and return (whatsapp://send URI, digits, target_hash)."""
    digits, err = normalize_whatsapp_digits(
        to,
        default_country_code=default_country_code,
        memory=memory,
    )
    if err or not digits:
        raise ValueError(err or "Invalid WhatsApp recipient.")

    cleaned_msg = str(message or "").strip()
    if not cleaned_msg:
        raise ValueError("Please provide the message text for the WhatsApp draft.")
    if len(cleaned_msg) > MAX_WHATSAPP_MESSAGE_CHARS:
        raise ValueError(
            f"WhatsApp draft message is too long ({len(cleaned_msg)} chars; max {MAX_WHATSAPP_MESSAGE_CHARS})."
        )

    encoded_text = urllib.parse.quote(cleaned_msg, safe="")
    uri = f"whatsapp://send?phone={digits}&text={encoded_text}"
    target_hash = hash_whatsapp_target(digits)
    return uri, digits, target_hash


def _default_open_uri(uri: str) -> None:
    if sys.platform != "win32":
        raise RuntimeError("WhatsApp Desktop URI launching is only supported on Windows.")
    os.startfile(uri)  # type: ignore[attr-defined]


def _default_read_active_window() -> dict[str, str]:
    from jarvis.pc.vision_tools import get_active_window_info

    try:
        info = get_active_window_info()
    except Exception:
        return {"title": "", "process": "", "app_hint": ""}
    if not isinstance(info, dict):
        return {"title": "", "process": "", "app_hint": ""}
    return {
        "title": str(info.get("title") or "").strip(),
        "process": str(info.get("process") or "").strip(),
        "app_hint": str(info.get("app_hint") or "").strip().lower(),
    }


def _is_whatsapp_window(info: dict[str, str] | None) -> bool:
    if not isinstance(info, dict):
        return False
    proc = str(info.get("process") or "").lower()
    title = str(info.get("title") or "").lower()
    hint = str(info.get("app_hint") or "").lower()
    return "whatsapp" in proc or "whatsapp" in title or hint == "whatsapp"


def _wait_for_whatsapp_foreground(
    *,
    window_reader: Callable[[], dict[str, str]],
    timeout_secs: float = DEFAULT_WHATSAPP_FOCUS_TIMEOUT_SECS,
    poll_interval: float = 0.25,
    sleeper: Callable[[float], None] = time.sleep,
) -> tuple[bool, dict[str, str]]:
    deadline = time.monotonic() + max(0.0, float(timeout_secs))
    last_info = window_reader()
    if _is_whatsapp_window(last_info):
        return True, last_info
    while time.monotonic() < deadline:
        sleeper(min(poll_interval, max(0.0, deadline - time.monotonic())))
        last_info = window_reader()
        if _is_whatsapp_window(last_info):
            return True, last_info
    return False, last_info


def _default_send_enter() -> None:
    from jarvis.pc.shortcut_registry import send_key_combo

    send_key_combo(("enter",))


def _default_cursor_click_send(trace_logger: Any | None = None) -> str:
    from jarvis.pc.cursor_control import screen_cursor

    return screen_cursor(
        target="WhatsApp Send message button",
        action="click",
        confirm=True,
        dry_run=False,
        trace_logger=trace_logger,
    )


def _cursor_result_succeeded(result: str) -> bool:
    low = str(result or "").strip().lower()
    if not low:
        return False
    fail_prefixes = (
        "i couldn't",
        "could not",
        "aborted",
        "blocked",
        "confirmation required",
        "error",
        "sorry",
        "unsupported",
    )
    return not low.startswith(fail_prefixes)


def stage_whatsapp_draft_pc(
    to: str,
    message: str,
    *,
    send: bool = False,
    confirm: bool = False,
    use_cursor: bool = False,
    memory: Any | None = None,
    dry_run: bool = True,
    trace_logger: Any | None = None,
    opener: Callable[[str], None] | None = None,
    window_reader: Callable[[], dict[str, str]] | None = None,
    enter_sender: Callable[[], None] | None = None,
    cursor_sender: Callable[[], str] | None = None,
    sleeper: Callable[[float], None] | None = None,
    focus_timeout_secs: float = DEFAULT_WHATSAPP_FOCUS_TIMEOUT_SECS,
    settle_secs: float = DEFAULT_WHATSAPP_SETTLE_SECS,
    default_country_code: str | None = None,
) -> str:
    """Open a pre-filled WhatsApp Desktop composer, and optionally send ONLY after explicit confirmation.

    - Default (send=False): draft-only; opens whatsapp://send URI without pressing Enter.
    - When send=True and confirm=False: hard Python confirmation gate blocks sending (even in dry-run)
      and asks the user to confirm first.
    - When send=True and confirm=True (live): opens WhatsApp Desktop, verifies WhatsApp is the active
      foreground window (aborting safely if not), then sends via cursor click (use_cursor=True) or Enter.
    - Always logs redacted telemetry only (target_hash, message_len; never raw phone or message text).
    """
    try:
        uri, _digits, target_hash = build_whatsapp_draft_uri(
            to,
            message,
            default_country_code=default_country_code,
            memory=memory,
        )
    except ValueError as exc:
        return str(exc)

    msg_len = len(str(message or "").strip())
    method = "cursor" if use_cursor else "enter"

    # Hard Python confirmation gate for actually sending the message
    if send and not confirm:
        if trace_logger is not None:
            trace_logger.log(
                "whatsapp_send_confirmation_required",
                target_hash=target_hash,
                message_len=msg_len,
                dry_run=dry_run,
                send=True,
                confirmed=False,
                method=method,
            )
        return (
            f"CONFIRMATION REQUIRED: Ready to send WhatsApp message via WhatsApp Desktop "
            f"(target_hash={target_hash}, {msg_len} chars, method={method}). "
            f"Ask the user to confirm, then call stage_whatsapp_draft_pc again with send=True and confirm=True."
        )

    if dry_run:
        if trace_logger is not None:
            trace_logger.log(
                "whatsapp_message_send_preview" if send else "whatsapp_draft_staged",
                target_hash=target_hash,
                message_len=msg_len,
                dry_run=True,
                draft_only=not send,
                send=send,
                confirmed=bool(send and confirm),
                method=method if send else "draft",
            )
        if send:
            return (
                f"[DRY RUN] Would open WhatsApp Desktop and send message "
                f"(target_hash={target_hash}, message_len={msg_len}, method={method}): {uri}"
            )
        return (
            f"[DRY RUN] Would open WhatsApp Desktop draft (target_hash={target_hash}, "
            f"message_len={msg_len}): {uri}"
        )

    effective_opener = opener or _default_open_uri
    try:
        effective_opener(uri)
    except Exception as exc:
        if trace_logger is not None:
            trace_logger.log(
                "whatsapp_draft_error",
                target_hash=target_hash,
                message_len=msg_len,
                dry_run=False,
                send=send,
                error=str(exc)[:180],
            )
        return f"I couldn't open WhatsApp Desktop draft (target_hash={target_hash}): {exc}"

    if not send:
        if trace_logger is not None:
            trace_logger.log(
                "whatsapp_draft_staged",
                target_hash=target_hash,
                message_len=msg_len,
                dry_run=False,
                draft_only=True,
            )
        return (
            f"Opened WhatsApp Desktop draft (target_hash={target_hash}, {msg_len} chars). "
            "Review and press Send when ready."
        )

    # Confirmed live send path: verify WhatsApp is actually focused before clicking/pressing Enter
    effective_window_reader = window_reader or _default_read_active_window
    effective_sleeper = sleeper or time.sleep
    focused, active_info = _wait_for_whatsapp_foreground(
        window_reader=effective_window_reader,
        timeout_secs=focus_timeout_secs,
        sleeper=effective_sleeper,
    )
    if not focused:
        active_proc = str((active_info or {}).get("process") or (active_info or {}).get("title") or "unknown")
        if trace_logger is not None:
            trace_logger.log(
                "whatsapp_send_blocked",
                target_hash=target_hash,
                message_len=msg_len,
                dry_run=False,
                reason="whatsapp_not_focused",
                active_window=active_proc[:80],
            )
        return (
            f"Opened WhatsApp Desktop draft (target_hash={target_hash}), but WhatsApp did not come to the "
            f"foreground (active window: {active_proc}), so I did NOT press Send to avoid typing into the wrong app. "
            f"Focus WhatsApp and use screen_cursor on the Send button or press Send manually."
        )

    if settle_secs > 0:
        effective_sleeper(float(settle_secs))

    # Re-verify foreground right before final send trigger
    if not _is_whatsapp_window(effective_window_reader()):
        if trace_logger is not None:
            trace_logger.log(
                "whatsapp_send_blocked",
                target_hash=target_hash,
                message_len=msg_len,
                dry_run=False,
                reason="focus_lost_before_send",
            )
        return (
            f"Aborted sending WhatsApp message (target_hash={target_hash}) because WhatsApp lost focus "
            f"before I could press Send. The draft is still open for you to review."
        )

    sent_via = "enter"
    if use_cursor:
        effective_cursor_sender = cursor_sender or (lambda: _default_cursor_click_send(trace_logger))
        try:
            cursor_res = effective_cursor_sender()
        except Exception as exc:
            cursor_res = f"Error: {exc}"
        if _cursor_result_succeeded(cursor_res):
            sent_via = "cursor"
        else:
            # Cursor couldn't locate Send button -> safe Enter fallback if WhatsApp is still focused
            if not _is_whatsapp_window(effective_window_reader()):
                return (
                    f"Cursor could not click WhatsApp Send ({cursor_res}) and WhatsApp lost focus; "
                    f"message was left as a draft (target_hash={target_hash})."
                )
            effective_enter_sender = enter_sender or _default_send_enter
            try:
                effective_enter_sender()
                sent_via = "enter_fallback"
            except Exception as exc:
                return f"Opened WhatsApp draft (target_hash={target_hash}), but sending failed: {exc}"
    else:
        effective_enter_sender = enter_sender or _default_send_enter
        try:
            effective_enter_sender()
            sent_via = "enter"
        except Exception as exc:
            if trace_logger is not None:
                trace_logger.log(
                    "whatsapp_send_error",
                    target_hash=target_hash,
                    message_len=msg_len,
                    dry_run=False,
                    error=str(exc)[:180],
                )
            return f"Opened WhatsApp draft (target_hash={target_hash}), but pressing Enter failed: {exc}"

    if trace_logger is not None:
        trace_logger.log(
            "whatsapp_message_sent",
            target_hash=target_hash,
            message_len=msg_len,
            dry_run=False,
            draft_only=False,
            confirmed=True,
            method=sent_via,
        )
    return (
        f"Done. Sent WhatsApp message via WhatsApp Desktop "
        f"(target_hash={target_hash}, {msg_len} chars, method={sent_via})."
    )
