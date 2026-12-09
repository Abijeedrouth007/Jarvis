from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import re
import sys
import time
from typing import Any, Callable

from jarvis.pc.uia_locator import locate_uia_target
from jarvis.pc.vision_tools import (
    _APP_HINT_LABELS,
    WindowReader,
    enable_dpi_awareness,
    get_active_window_info,
    locate_screen_target,
)

# --- Win32 SendInput structs (64-bit & 32-bit ABI accurate) ---

ULONG_PTR = ctypes.c_size_t

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120

_SM_CXSCREEN = 0
_SM_CYSCREEN = 1


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_u", _INPUT_UNION),
    ]


SUPPORTED_ACTIONS: tuple[str, ...] = (
    "click",
    "double_click",
    "right_click",
    "move",
    "scroll_up",
    "scroll_down",
)

DESTRUCTIVE_KEYWORDS: tuple[str, ...] = (
    "delete",
    "remove",
    "uninstall",
    "format",
    "empty recycle",
    "send",
    "pay",
    "buy",
    "purchase",
    "checkout",
    "shutdown",
    "shut down",
    "restart",
    "sign out",
    "log out",
)

_DESTRUCTIVE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE) for kw in DESTRUCTIVE_KEYWORDS
)

_ACTION_PREVIEW_PHRASE: dict[str, str] = {
    "click": "click",
    "double_click": "double-click",
    "right_click": "right-click",
    "move": "move cursor to",
    "scroll_up": "scroll up on",
    "scroll_down": "scroll down on",
}

_ACTION_PAST_VERB: dict[str, str] = {
    "click": "Clicked",
    "double_click": "Double-clicked",
    "right_click": "Right-clicked",
    "move": "Moved cursor to",
    "scroll_up": "Scrolled up",
    "scroll_down": "Scrolled down",
}


class CursorAbortedError(RuntimeError):
    """Raised when the user physically takes over the mouse or hits the (0, 0) fail-safe corner."""


def _configured_user32() -> Any:
    """Return ctypes.windll.user32 with explicit .argtypes and .restype on all input calls."""
    if sys.platform != "win32":
        raise RuntimeError("Win32 cursor control is only available on Windows.")
    user32 = ctypes.windll.user32
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    return user32


def get_cursor_pos() -> tuple[int, int]:
    """Return current physical cursor coordinates (x, y) via Win32 GetCursorPos."""
    enable_dpi_awareness()
    user32 = _configured_user32()
    pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        raise RuntimeError("GetCursorPos failed.")
    return int(pt.x), int(pt.y)


def set_cursor_pos(x: int, y: int) -> None:
    """Move cursor to physical screen coordinates (x, y) via Win32 SetCursorPos."""
    enable_dpi_awareness()
    user32 = _configured_user32()
    if not user32.SetCursorPos(int(x), int(y)):
        raise RuntimeError(f"SetCursorPos({x}, {y}) failed.")


def _send_mouse_input(flags: int, mouse_data: int = 0) -> None:
    """Dispatch a single Win32 mouse INPUT event via SendInput."""
    enable_dpi_awareness()
    user32 = _configured_user32()
    inp = INPUT(
        type=INPUT_MOUSE,
        mi=MOUSEINPUT(
            dx=0,
            dy=0,
            mouseData=wintypes.DWORD(mouse_data & 0xFFFFFFFF),
            dwFlags=wintypes.DWORD(flags),
            time=0,
            dwExtraInfo=0,
        ),
    )
    sent = int(user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)))
    if sent != 1:
        raise RuntimeError(f"SendInput failed (sent={sent}).")


def perform_click(action: str = "click", *, double_click_interval: float = 0.06) -> None:
    """Perform a left click, double click, or right click at the current cursor position."""
    normalized = _normalize_action(action)
    if normalized == "click":
        _send_mouse_input(MOUSEEVENTF_LEFTDOWN)
        _send_mouse_input(MOUSEEVENTF_LEFTUP)
    elif normalized == "double_click":
        _send_mouse_input(MOUSEEVENTF_LEFTDOWN)
        _send_mouse_input(MOUSEEVENTF_LEFTUP)
        time.sleep(double_click_interval)
        _send_mouse_input(MOUSEEVENTF_LEFTDOWN)
        _send_mouse_input(MOUSEEVENTF_LEFTUP)
    elif normalized == "right_click":
        _send_mouse_input(MOUSEEVENTF_RIGHTDOWN)
        _send_mouse_input(MOUSEEVENTF_RIGHTUP)
    else:
        raise ValueError(f"Unsupported click action: {action}")


def perform_scroll(direction: str = "down", *, notches: int = 3) -> None:
    """Scroll vertically at the current cursor position via Win32 MOUSEEVENTF_WHEEL."""
    dir_clean = str(direction or "down").strip().lower()
    delta = WHEEL_DELTA * max(1, int(notches))
    if dir_clean in {"down", "scroll_down"}:
        delta = -delta
    elif dir_clean not in {"up", "scroll_up"}:
        raise ValueError(f"Unsupported scroll direction: {direction}")
    _send_mouse_input(MOUSEEVENTF_WHEEL, mouse_data=delta)


def move_cursor_smooth(
    x: int,
    y: int,
    duration: float = 0.30,
    steps: int = 24,
    *,
    abort_threshold_px: float = 40.0,
    pos_getter: Callable[[], tuple[int, int]] | None = None,
    pos_setter: Callable[[int, int], None] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> tuple[int, int]:
    """Glide cursor to (x, y) using cubic ease-in-out (3t^2 - 2t^3) with physical override abort."""
    getter = pos_getter or get_cursor_pos
    setter = pos_setter or set_cursor_pos
    sleep_fn = sleeper or time.sleep

    target_x, target_y = int(x), int(y)
    total_steps = max(1, int(steps))
    step_delay = max(0.0, float(duration)) / total_steps

    start_x, start_y = getter()
    last_cmd_x, last_cmd_y = int(start_x), int(start_y)

    for step in range(1, total_steps + 1):
        cur_x, cur_y = getter()
        if cur_x == 0 and cur_y == 0:
            raise CursorAbortedError("Cursor hit the (0, 0) fail-safe corner.")
        if math.hypot(cur_x - last_cmd_x, cur_y - last_cmd_y) > abort_threshold_px:
            raise CursorAbortedError("Mouse moved manually during cursor glide.")

        t = step / total_steps
        eased = 3.0 * t * t - 2.0 * t * t * t
        next_x = int(round(start_x + (target_x - start_x) * eased))
        next_y = int(round(start_y + (target_y - start_y) * eased))

        setter(next_x, next_y)
        last_cmd_x, last_cmd_y = next_x, next_y

        if step_delay > 0.0:
            sleep_fn(step_delay)

    return last_cmd_x, last_cmd_y


def _normalize_action(action: str) -> str:
    return str(action or "").strip().lower().replace(" ", "_").replace("-", "_")


def is_destructive_target(target: str, label: str = "", risk: str = "safe") -> bool:
    """Return True if Gemini flagged risk='destructive' or target/label matches sensitive keywords."""
    if str(risk or "").strip().lower() == "destructive":
        return True
    combined = f"{target} {label}".strip()
    if not combined:
        return False
    return any(pat.search(combined) for pat in _DESTRUCTIVE_PATTERNS)


def _safe_read_window(window_reader: WindowReader) -> dict[str, str]:
    try:
        info = window_reader()
    except Exception:
        return {"title": "", "process": "", "app_hint": ""}
    if not isinstance(info, dict):
        return {"title": "", "process": "", "app_hint": ""}
    return {
        "title": str(info.get("title") or "").strip(),
        "process": str(info.get("process") or "").strip(),
        "app_hint": str(info.get("app_hint") or "").strip().lower(),
    }


def _describe_opened_window(before: dict[str, str], after: dict[str, str]) -> str:
    if (after["title"], after["process"]) == (before["title"], before["process"]):
        return ""
    if not after["title"] and not after["process"]:
        return ""
    app_label = _APP_HINT_LABELS.get(after["app_hint"], "")
    if app_label:
        return app_label
    return after["title"] or after["process"]


def screen_cursor(
    target: str = "",
    action: str = "click",
    confirm: bool = False,
    *,
    dry_run: bool = True,
    locator: Callable[[str], dict[str, Any]] | None = None,
    uia_locator: Callable[[str], dict[str, Any]] | None = None,
    vision_locator: Callable[[str], dict[str, Any]] | None = None,
    mover: Callable[[int, int], Any] | None = None,
    clicker: Callable[[str], None] | None = None,
    scroller: Callable[[str], None] | None = None,
    window_reader: WindowReader | None = None,
    trace_logger: Any | None = None,
    settle_secs: float = 0.35,
) -> str:
    """Locate a UI element on screen (local UIA fast-lane first, Vision fallback) and perform a guarded cursor action."""
    normalized = _normalize_action(action)
    if normalized not in SUPPORTED_ACTIONS:
        supported = ", ".join(SUPPORTED_ACTIONS)
        return f"Unsupported cursor action '{action}'. Supported actions: {supported}."

    cleaned_target = str(target or "").strip()
    effective_window_reader = window_reader or get_active_window_info
    effective_mover = mover or move_cursor_smooth
    effective_clicker = clicker or perform_click
    effective_scroller = scroller or perform_scroll

    # Scroll actions work even without a target (at the current cursor position)
    if normalized in {"scroll_up", "scroll_down"} and not cleaned_target:
        direction = "up" if normalized == "scroll_up" else "down"
        if dry_run:
            return f"[DRY RUN] Would scroll {direction} at current cursor position."
        effective_scroller(direction)
        return f"Scrolled {direction}. What's next?"

    if not cleaned_target:
        return "Please tell me what on the screen you want me to target."

    locator_used = "custom"
    if locator is not None:
        location = locator(cleaned_target)
        if isinstance(location, dict) and location.get("locator"):
            locator_used = str(location["locator"])
    else:
        effective_uia = uia_locator or locate_uia_target
        effective_vision = vision_locator or (
            lambda t: locate_screen_target(t, window_reader=effective_window_reader)
        )
        uia_result = effective_uia(cleaned_target)
        uia_status = str((uia_result or {}).get("status") or "not_found").strip().lower()
        if isinstance(uia_result, dict) and uia_status in {"found", "ambiguous"}:
            location = uia_result
            locator_used = str(uia_result.get("locator") or "uia")
        else:
            location = effective_vision(cleaned_target)
            locator_used = str((location or {}).get("locator") or "vision")

    if not isinstance(location, dict):
        if trace_logger is not None:
            trace_logger.log(
                "cursor_locate",
                target=cleaned_target,
                action=normalized,
                locator=locator_used,
                status="error",
            )
        return f"I couldn't locate '{cleaned_target}' right now."

    status = str(location.get("status") or "not_found").strip().lower()
    matches = location.get("matches") or []
    reason = str(location.get("reason") or "").strip()

    if trace_logger is not None:
        trace_logger.log(
            "cursor_locate",
            target=cleaned_target,
            action=normalized,
            locator=locator_used,
            status=status,
        )

    if status == "error":
        return f"I couldn't locate '{cleaned_target}' right now: {reason or 'unknown error'}."

    if status == "ambiguous":
        labels = [
            f"'{str(m.get('label') or cleaned_target).strip()}'"
            for m in matches
            if isinstance(m, dict)
        ]
        if labels:
            choices = ", ".join(labels[:5])
            return f"I found multiple matches for '{cleaned_target}': {choices}. Which one should I use?"
        return f"Multiple elements match '{cleaned_target}'. Please be more specific."

    if status == "not_found" or not matches:
        detail = f" ({reason})" if reason else ""
        return f"I couldn't find '{cleaned_target}' on your screen{detail}."

    match = matches[0]
    label = str(match.get("label") or cleaned_target).strip() or cleaned_target
    x = int(match["x"])
    y = int(match["y"])
    risk = str(match.get("risk") or "safe").strip().lower()

    if is_destructive_target(cleaned_target, label=label, risk=risk) and not confirm:
        return (
            f"'{label}' appears to be a destructive or sensitive action. "
            f"Please ask the user to confirm before calling screen_cursor again with "
            f"target='{cleaned_target}', action='{normalized}', and confirm=true."
        )

    preview_phrase = _ACTION_PREVIEW_PHRASE[normalized]
    if dry_run:
        return f"[DRY RUN] Would {preview_phrase} '{label}' at ({x}, {y})."

    before_win = _safe_read_window(effective_window_reader)
    try:
        effective_mover(x, y)
    except CursorAbortedError as exc:
        return f"Aborted {preview_phrase} '{label}': {exc}"

    past_verb = _ACTION_PAST_VERB[normalized]
    if normalized == "move":
        return f"{past_verb} '{label}'. What's next?"

    if normalized in {"scroll_up", "scroll_down"}:
        direction = "up" if normalized == "scroll_up" else "down"
        effective_scroller(direction)
        return f"{past_verb} on '{label}'. What's next?"

    effective_clicker(normalized)
    if settle_secs > 0:
        time.sleep(settle_secs)

    after_win = _safe_read_window(effective_window_reader)
    opened = _describe_opened_window(before_win, after_win)
    if opened:
        return f"{past_verb} '{label}' — {opened} opened. What's next?"
    return f"{past_verb} '{label}'. What's next?"
