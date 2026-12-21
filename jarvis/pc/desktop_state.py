"""Windows-MCP + microsoft/UFO HostAgent-style desktop awareness snapshot.

Provides a read-only, secret-scrubbed view of visible Windows top-level windows and
numbered interactive UIA elements (reusing `jarvis.pc.uia_locator.collect_uia_elements`
so there is only ONE UIA owner in the entire codebase — zero COM collisions).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
import sys
from typing import Any, Callable

from jarvis.core.redactor import redact_secrets
from jarvis.pc.uia_locator import UIAElementSnapshot, collect_uia_elements
from jarvis.pc.vision_tools import (
    _is_sensitive_screen_context,
    enable_dpi_awareness,
    get_active_window_info,
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_INTERACTIVE_TYPES: frozenset[str] = frozenset(
    {
        "Button",
        "CheckBox",
        "ComboBox",
        "Edit",
        "Hyperlink",
        "ListItem",
        "MenuItem",
        "RadioButton",
        "SplitButton",
        "TabItem",
        "TreeItem",
        "Slider",
    }
)


@dataclass
class WindowSummary:
    hwnd: int
    title: str
    process: str
    minimized: bool
    active: bool
    rect: tuple[int, int, int, int]


@dataclass
class NumberedControl:
    box_id: int
    name: str
    control_type: str
    left: int
    top: int
    right: int
    bottom: int
    root_name: str = "foreground"

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)


@dataclass
class DesktopState:
    active_window: dict[str, str] = field(default_factory=dict)
    windows: list[WindowSummary] = field(default_factory=list)
    controls: list[NumberedControl] = field(default_factory=list)
    sensitive_redacted: bool = False

    def format_summary(self, *, max_windows: int = 8, max_controls: int = 18) -> str:
        act_title = redact_secrets(str(self.active_window.get("title") or "Unknown"))
        act_proc = str(self.active_window.get("process") or "unknown")
        lines = [f"Active window: {act_title} ({act_proc})"]
        if self.windows:
            win_bits = []
            for w in self.windows[:max_windows]:
                tag = "*" if w.active else ("-" if w.minimized else " ")
                win_bits.append(f"[{tag}] {redact_secrets(w.title)[:50]} ({w.process})")
            lines.append("Open windows: " + "; ".join(win_bits))
        if self.sensitive_redacted:
            lines.append("Interactive controls: redacted (sensitive password/banking/private window active).")
        elif self.controls:
            ctrl_bits = [
                f"[#{c.box_id}] {c.control_type} '{redact_secrets(c.name)[:40]}' @({c.center[0]},{c.center[1]})"
                for c in self.controls[:max_controls]
            ]
            lines.append("Foreground interactive controls: " + "; ".join(ctrl_bits))
        else:
            lines.append("Foreground interactive controls: none detected via UIA.")
        return "\n".join(lines)


def _read_process_name_from_pid(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def list_visible_windows(*, max_windows: int = 20) -> list[WindowSummary]:
    """Enumerate visible top-level Windows windows via pure Win32 ctypes (zero external deps)."""
    if sys.platform != "win32":
        return []
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    fg_hwnd = int(user32.GetForegroundWindow() or 0)
    results: list[WindowSummary] = []

    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if len(results) >= max_windows:
            return False
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = _read_process_name_from_pid(int(pid.value))
        results.append(
            WindowSummary(
                hwnd=int(hwnd),
                title=redact_secrets(title)[:120],
                process=proc_name,
                minimized=bool(user32.IsIconic(hwnd)),
                active=int(hwnd) == fg_hwnd,
                rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
            )
        )
        return True

    user32.EnumWindows(enum_proc(_cb), 0)
    return results


def _elements_to_numbered_controls(
    snapshots: list[UIAElementSnapshot],
    *,
    max_controls: int = 35,
) -> list[NumberedControl]:
    controls: list[NumberedControl] = []
    seen_boxes: set[tuple[int, int, int, int]] = set()
    for snap in snapshots:
        if len(controls) >= max_controls:
            break
        if snap.is_offscreen or snap.width < 8 or snap.height < 8:
            continue
        if snap.control_type not in _INTERACTIVE_TYPES and not snap.name.strip():
            continue
        box = (int(snap.rect[0]), int(snap.rect[1]), int(snap.rect[2]), int(snap.rect[3]))
        if box in seen_boxes:
            continue
        seen_boxes.add(box)
        controls.append(
            NumberedControl(
                box_id=len(controls) + 1,
                name=redact_secrets(snap.name.strip() or snap.control_type)[:80],
                control_type=snap.control_type,
                left=box[0],
                top=box[1],
                right=box[2],
                bottom=box[3],
                root_name=snap.source_root,
            )
        )
    return controls


def capture_desktop_state(
    *,
    max_windows: int = 12,
    max_controls: int = 35,
    window_lister: Callable[[], list[WindowSummary]] | None = None,
    active_window_reader: Callable[[], dict[str, str]] | None = None,
    uia_collector: Callable[[], list[UIAElementSnapshot]] | None = None,
) -> DesktopState:
    """Capture a bounded, secret-safe snapshot of Windows windows + numbered UIA controls."""
    active_info = (active_window_reader or get_active_window_info)() or {}
    windows = (window_lister or (lambda: list_visible_windows(max_windows=max_windows)))()

    if _is_sensitive_screen_context(active_info):
        return DesktopState(
            active_window=active_info,
            windows=windows,
            controls=[],
            sensitive_redacted=True,
        )

    try:
        raw_elements = (uia_collector or collect_uia_elements)()
    except Exception:
        raw_elements = []

    controls = _elements_to_numbered_controls(raw_elements, max_controls=max_controls)
    return DesktopState(
        active_window=active_info,
        windows=windows,
        controls=controls,
        sensitive_redacted=False,
    )
