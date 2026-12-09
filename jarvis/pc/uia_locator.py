"""Local Windows UI Automation (UIA) fast-lane target locator for Jarvis screen_cursor.

Inspects only 3 bounded roots (foreground window, Desktop FolderView, Taskbar) using
pure-Python `comtypes` + `CreateCacheRequest()` (1 cross-process IPC call per node,
0 API calls, <50ms typical). Falls back cleanly to Gemini Vision when a target is not
exposed in the accessibility tree (e.g. unlabeled canvas/image/video controls).
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import re
import sys
import threading
import time
from typing import Any, Callable

from jarvis.pc.vision_tools import enable_dpi_awareness

# COM / UIA constants
_COINIT_MULTITHREADED = 0x0
_RPC_E_CHANGED_MODE = 0x80010106
_GA_ROOT = 2

# UIA Property IDs for CreateCacheRequest
_UIA_BOUNDING_RECTANGLE_PROP_ID = 30001
_UIA_CONTROL_TYPE_PROP_ID = 30003
_UIA_NAME_PROP_ID = 30005
_UIA_IS_OFFSCREEN_PROP_ID = 30022

# UIA ControlType ID -> normalized short label
_CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}

# Desktop/Shell window classes for occlusion verification
_DESKTOP_SHELL_CLASSES = frozenset({"progman", "workerw", "shelldll_defview", "syslistview32"})

# Stopwords stripped when checking non-stopword query token overlap
_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "my",
        "this",
        "that",
        "on",
        "in",
        "at",
        "of",
        "to",
        "for",
        "from",
        "with",
        "window",
        "screen",
        "desktop",
        "browser",
        "app",
        "top",
        "bottom",
        "left",
        "right",
        "corner",
        "side",
        "bar",
        "button",
        "btn",
        "icon",
        "symbol",
        "folder",
        "file",
        "tab",
        "link",
        "menu",
        "option",
        "item",
        "box",
        "field",
        "input",
        "please",
        "click",
        "open",
        "hover",
        "over",
    }
)

# Hint words in user query -> preferred UIA ControlTypes
_CONTROL_TYPE_HINTS: dict[str, frozenset[str]] = {
    "button": frozenset({"Button", "SplitButton", "MenuItem"}),
    "btn": frozenset({"Button", "SplitButton"}),
    "folder": frozenset({"ListItem", "TreeItem", "DataItem"}),
    "file": frozenset({"ListItem", "TreeItem", "DataItem"}),
    "icon": frozenset({"ListItem", "Button", "MenuItem"}),
    "tab": frozenset({"TabItem", "Button"}),
    "link": frozenset({"Hyperlink", "Button"}),
    "menu": frozenset({"MenuItem", "Menu", "Button"}),
    "checkbox": frozenset({"CheckBox"}),
    "check": frozenset({"CheckBox"}),
    "bar": frozenset({"Edit", "ComboBox", "ToolBar"}),
    "input": frozenset({"Edit", "ComboBox"}),
    "field": frozenset({"Edit", "ComboBox"}),
    "box": frozenset({"Edit", "ComboBox", "CheckBox"}),
}

# Curated natural phrases -> (preferred ControlTypes, expected name synonym tokens)
_PHRASE_SYNONYMS: tuple[tuple[tuple[str, ...], frozenset[str], frozenset[str]], ...] = (
    (
        ("address bar", "url bar", "location bar", "omnibox"),
        frozenset({"Edit", "ComboBox"}),
        frozenset({"address", "search", "url", "location", "omnibox"}),
    ),
    (
        ("search bar", "search box", "search field"),
        frozenset({"Edit", "ComboBox"}),
        frozenset({"search", "find", "filter", "address"}),
    ),
    (
        ("close button", "close window"),
        frozenset({"Button"}),
        frozenset({"close"}),
    ),
    (
        ("minimize button", "minimise button"),
        frozenset({"Button"}),
        frozenset({"minimize", "minimise"}),
    ),
    (
        ("maximize button", "maximise button"),
        frozenset({"Button"}),
        frozenset({"maximize", "maximise", "restore"}),
    ),
    (
        (
            "new tab",
            "new tab button",
            "+ symbol",
            "+ button",
            "+ icon",
            "plus symbol",
            "plus button",
            "plus icon",
        ),
        frozenset({"Button", "TabItem"}),
        frozenset({"new tab"}),
    ),
    (
        ("start button", "windows button", "start menu"),
        frozenset({"Button"}),
        frozenset({"start"}),
    ),
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_MIN_MATCH_SCORE = 75
_AMBIGUITY_SCORE_WINDOW = 5

# Thread-safe module-level guard for comtypes.client.GetModule("UIAutomationCore.dll")
_UIA_MODULE_LOCK = threading.Lock()
_UIA_GEN_MOD: Any | None = None


@dataclass(frozen=True)
class UIAElementSnapshot:
    """Lightweight immutable snapshot of a single visible Windows UIA element."""

    name: str
    control_type: str
    rect: tuple[int, int, int, int]  # (left, top, right, bottom)
    is_offscreen: bool = False
    source_root: str = "foreground"  # "foreground" | "desktop" | "taskbar"

    @property
    def width(self) -> int:
        return self.rect[2] - self.rect[0]

    @property
    def height(self) -> int:
        return self.rect[3] - self.rect[1]

    @property
    def center(self) -> tuple[int, int]:
        return (
            (self.rect[0] + self.rect[2]) // 2,
            (self.rect[1] + self.rect[3]) // 2,
        )


ElementCollector = Callable[[int, int, float], list[UIAElementSnapshot]]
DesktopVisibilityChecker = Callable[[int, int], bool]


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _ComThreadScope:
    """Thread-safe COM initializer treating RPC_E_CHANGED_MODE (0x80010106) as non-fatal."""

    def __init__(self, *, ole32: Any | None = None) -> None:
        self._ole32 = ole32
        self._should_uninit = False
        self.hresult: int = 0

    def __enter__(self) -> "_ComThreadScope":
        if self._ole32 is None:
            if sys.platform != "win32":
                return self
            self._ole32 = ctypes.windll.ole32
        self._ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        self._ole32.CoInitializeEx.restype = ctypes.c_long
        self._ole32.CoUninitialize.argtypes = []
        self._ole32.CoUninitialize.restype = None

        hr = int(self._ole32.CoInitializeEx(None, _COINIT_MULTITHREADED))
        self.hresult = hr
        hr_u32 = hr & 0xFFFFFFFF
        if hr in (0, 1):
            self._should_uninit = True
        elif hr_u32 == _RPC_E_CHANGED_MODE:
            # Thread already initialized COM in STA/MTA — safe to proceed without uninitializing
            self._should_uninit = False
        else:
            raise OSError(f"CoInitializeEx failed (HRESULT=0x{hr_u32:08X})")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._should_uninit and self._ole32 is not None:
            try:
                self._ole32.CoUninitialize()
            except Exception:
                pass
            self._should_uninit = False


def _load_uia_module() -> Any:
    """Thread-safely load comtypes UIAutomationCore.dll generated wrapper."""
    global _UIA_GEN_MOD
    if _UIA_GEN_MOD is not None:
        return _UIA_GEN_MOD
    with _UIA_MODULE_LOCK:
        if _UIA_GEN_MOD is not None:
            return _UIA_GEN_MOD
        import comtypes.client  # type: ignore[import-not-found]

        _UIA_GEN_MOD = comtypes.client.GetModule("UIAutomationCore.dll")
        return _UIA_GEN_MOD


def _get_window_class_name(user32: Any, hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW.argtypes = [wintypes.HWND, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    length = int(user32.GetClassNameW(wintypes.HWND(hwnd), buf, 128))
    return buf.value[:length].strip() if length > 0 else ""


def _is_desktop_point_visible(x: int, y: int) -> bool:
    """Return True iff screen point (x, y) is on the Desktop/Shell and NOT occluded by another app."""
    if sys.platform != "win32":
        return True
    try:
        user32 = ctypes.windll.user32
        user32.WindowFromPoint.argtypes = [_POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND

        hwnd = int(user32.WindowFromPoint(_POINT(int(x), int(y))) or 0)
        if not hwnd:
            return False
        direct_cls = _get_window_class_name(user32, hwnd).lower()
        if direct_cls in _DESKTOP_SHELL_CLASSES:
            return True
        root_hwnd = int(user32.GetAncestor(wintypes.HWND(hwnd), _GA_ROOT) or 0)
        root_cls = _get_window_class_name(user32, root_hwnd).lower()
        return root_cls in _DESKTOP_SHELL_CLASSES
    except Exception:
        return False


def _find_desktop_listview_hwnd(user32: Any) -> int:
    """Find Desktop FolderView SysListView32 under Progman or WorkerW."""
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowExW.restype = wintypes.HWND

    progman = int(user32.FindWindowW("Progman", None) or 0)
    if progman:
        defview = int(user32.FindWindowExW(wintypes.HWND(progman), None, "SHELLDLL_DefView", None) or 0)
        if defview:
            lv = int(user32.FindWindowExW(wintypes.HWND(defview), None, "SysListView32", None) or 0)
            if lv:
                return lv

    # Windows 10/11 wallpaper host moves SHELLDLL_DefView under a top-level WorkerW
    worker = 0
    for _ in range(32):
        worker = int(user32.FindWindowExW(None, wintypes.HWND(worker) if worker else None, "WorkerW", None) or 0)
        if not worker:
            break
        defview = int(user32.FindWindowExW(wintypes.HWND(worker), None, "SHELLDLL_DefView", None) or 0)
        if defview:
            lv = int(user32.FindWindowExW(wintypes.HWND(defview), None, "SysListView32", None) or 0)
            if lv:
                return lv
    return 0


def _find_bounded_root_hwnds() -> list[tuple[str, int]]:
    """Return deduplicated (source_root, hwnd) pairs for foreground, desktop FolderView, and taskbar."""
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowW.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND

    roots: list[tuple[str, int]] = []
    seen_hwnds: set[int] = set()

    fg = int(user32.GetForegroundWindow() or 0)
    desktop_lv = _find_desktop_listview_hwnd(user32)
    taskbar = int(user32.FindWindowW("Shell_TrayWnd", None) or 0)

    # If the foreground window IS the Desktop/Progman/WorkerW, walk Desktop FolderView once (avoid double walk)
    fg_cls = _get_window_class_name(user32, fg).lower() if fg else ""
    fg_root = int(user32.GetAncestor(wintypes.HWND(fg), _GA_ROOT) or 0) if fg else 0
    fg_root_cls = _get_window_class_name(user32, fg_root).lower() if fg_root else ""
    fg_is_desktop = fg_cls in _DESKTOP_SHELL_CLASSES or fg_root_cls in _DESKTOP_SHELL_CLASSES

    if fg and not fg_is_desktop and fg != taskbar:
        roots.append(("foreground", fg))
        seen_hwnds.add(fg)

    if desktop_lv and desktop_lv not in seen_hwnds:
        roots.append(("desktop", desktop_lv))
        seen_hwnds.add(desktop_lv)

    if taskbar and taskbar not in seen_hwnds:
        roots.append(("taskbar", taskbar))
        seen_hwnds.add(taskbar)

    return roots


def _extract_cached_snapshot(elem: Any, source_root: str) -> UIAElementSnapshot | None:
    """Safely read pre-fetched Cached* properties from a UIA element without throwing."""
    try:
        is_offscreen = bool(elem.CachedIsOffscreen)
    except Exception:
        is_offscreen = False
    if is_offscreen:
        return None

    try:
        name = str(elem.CachedName or "").strip()
    except Exception:
        name = ""
    if not name:
        return None

    try:
        rect_obj = elem.CachedBoundingRectangle
        left = int(rect_obj.left)
        top = int(rect_obj.top)
        right = int(rect_obj.right)
        bottom = int(rect_obj.bottom)
    except Exception:
        return None

    if right <= left or bottom <= top:
        return None

    try:
        ct_id = int(elem.CachedControlType)
        control_type = _CONTROL_TYPE_NAMES.get(ct_id, f"Control_{ct_id}")
    except Exception:
        control_type = "Custom"

    return UIAElementSnapshot(
        name=name,
        control_type=control_type,
        rect=(left, top, right, bottom),
        is_offscreen=False,
        source_root=source_root,
    )


def collect_uia_elements(
    max_depth: int = 9,
    max_nodes: int = 400,
    timeout_secs: float = 1.5,
) -> list[UIAElementSnapshot]:
    """Traverse the 3 bounded Windows UIA roots using CreateCacheRequest (1 IPC per node)."""
    if sys.platform != "win32":
        return []

    enable_dpi_awareness()
    roots = _find_bounded_root_hwnds()
    if not roots:
        return []

    try:
        uia_mod = _load_uia_module()
        import comtypes.client  # type: ignore[import-not-found]
    except Exception:
        return []

    deadline = time.monotonic() + max(0.1, float(timeout_secs))
    collected: list[UIAElementSnapshot] = []
    visited_nodes = 0

    try:
        with _ComThreadScope():
            uia = comtypes.client.CreateObject(
                uia_mod.CUIAutomation,
                interface=uia_mod.IUIAutomation,
            )
            cache_req = uia.CreateCacheRequest()
            cache_req.AddProperty(_UIA_NAME_PROP_ID)
            cache_req.AddProperty(_UIA_CONTROL_TYPE_PROP_ID)
            cache_req.AddProperty(_UIA_BOUNDING_RECTANGLE_PROP_ID)
            cache_req.AddProperty(_UIA_IS_OFFSCREEN_PROP_ID)
            walker = uia.ControlViewWalker

            for source_root, hwnd in roots:
                if visited_nodes >= max_nodes or time.monotonic() >= deadline:
                    break
                try:
                    root_elem = uia.ElementFromHandleBuildCache(wintypes.HWND(hwnd), cache_req)
                except Exception:
                    continue
                if not root_elem:
                    continue

                queue: deque[tuple[Any, int]] = deque([(root_elem, 0)])
                while queue and visited_nodes < max_nodes and time.monotonic() < deadline:
                    node, depth = queue.popleft()
                    visited_nodes += 1

                    snap = _extract_cached_snapshot(node, source_root)
                    if snap is not None and depth > 0:
                        collected.append(snap)

                    if depth >= max_depth:
                        continue

                    try:
                        child = walker.GetFirstChildElementBuildCache(node, cache_req)
                    except Exception:
                        child = None

                    while child and visited_nodes < max_nodes and time.monotonic() < deadline:
                        queue.append((child, depth + 1))
                        try:
                            child = walker.GetNextSiblingElementBuildCache(child, cache_req)
                        except Exception:
                            break
    except Exception:
        return collected

    return collected


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(str(text or "").lower())


def _extract_query_profile(target: str) -> tuple[str, list[str], set[str], set[str]]:
    """Extract normalized target, meaningful non-stopword tokens, hint ControlTypes, and synonym tokens."""
    norm = " ".join(str(target or "").strip().lower().split())
    all_tokens = _tokenize(norm)
    core_tokens = [t for t in all_tokens if t not in _STOPWORDS]

    preferred_types: set[str] = set()
    for tok in all_tokens:
        if tok in _CONTROL_TYPE_HINTS:
            preferred_types.update(_CONTROL_TYPE_HINTS[tok])

    synonym_tokens: set[str] = set()
    for phrases, types, syns in _PHRASE_SYNONYMS:
        if any(p in norm for p in phrases):
            preferred_types.update(types)
            synonym_tokens.update(syns)
    if norm in {"+", "plus"}:
        preferred_types.update({"Button", "TabItem"})
        synonym_tokens.add("new tab")

    return norm, core_tokens, preferred_types, synonym_tokens


def score_and_match_elements(
    target: str,
    elements: list[UIAElementSnapshot],
    *,
    desktop_visibility_checker: DesktopVisibilityChecker | None = None,
) -> dict[str, Any]:
    """Score UIA element snapshots against `target` with strict >=75 non-stopword overlap."""
    cleaned_target = str(target or "").strip()
    if not cleaned_target:
        return {
            "status": "not_found",
            "matches": [],
            "reason": "No target specified.",
            "locator": "uia",
        }

    norm_query, core_tokens, preferred_types, synonym_tokens = _extract_query_profile(cleaned_target)
    if not core_tokens and not synonym_tokens:
        return {
            "status": "not_found",
            "matches": [],
            "reason": "Target has no specific UIA keywords; falling back to vision.",
            "locator": "uia",
        }

    visibility_check = desktop_visibility_checker or _is_desktop_point_visible
    scored: list[tuple[int, UIAElementSnapshot]] = []

    for elem in elements:
        if elem.is_offscreen or elem.width <= 0 or elem.height <= 0:
            continue
        norm_name = " ".join(elem.name.strip().lower().split())
        if not norm_name:
            continue

        name_tokens = _tokenize(norm_name)
        name_token_set = set(name_tokens)
        core_joined = " ".join(core_tokens)

        base_score = 0
        has_overlap = False

        if norm_name == norm_query:
            base_score = 100
            has_overlap = True
        elif core_joined and norm_name == core_joined:
            base_score = 96
            has_overlap = True
        elif core_joined and norm_name.startswith(core_joined):
            base_score = 88
            has_overlap = True
        elif core_tokens and all(tok in name_token_set for tok in core_tokens):
            base_score = 82
            has_overlap = True
        elif synonym_tokens and (
            any(syn in norm_name for syn in synonym_tokens)
            and (not preferred_types or elem.control_type in preferred_types)
        ):
            base_score = 82
            has_overlap = True
        elif core_joined and len(core_joined) >= 3 and core_joined in norm_name:
            base_score = 76
            has_overlap = True
        elif core_tokens and any(tok in name_token_set for tok in core_tokens):
            # Partial token match: only count when at least half of core tokens match
            matched_cnt = sum(1 for tok in core_tokens if tok in name_token_set)
            if matched_cnt * 2 >= len(core_tokens):
                base_score = 70 + int(10 * (matched_cnt / len(core_tokens)))
                has_overlap = True

        # Safeguard 4: never allow ControlType bonuses alone to match unlabeled elements
        if not has_overlap:
            continue

        total_score = base_score
        if preferred_types and elem.control_type in preferred_types:
            total_score += 5
        if elem.source_root == "foreground":
            total_score += 2

        if total_score < _MIN_MATCH_SCORE:
            continue

        # Safeguard 1: prevent click-through on occluded desktop icons
        if elem.source_root == "desktop":
            cx, cy = elem.center
            if not visibility_check(cx, cy):
                continue

        scored.append((total_score, elem))

    if not scored:
        return {
            "status": "not_found",
            "matches": [],
            "reason": f"No visible Windows UIA element matched '{cleaned_target}'.",
            "locator": "uia",
        }

    scored.sort(key=lambda pair: (-pair[0], pair[1].source_root != "foreground", len(pair[1].name)))
    top_score = scored[0][0]

    # Deduplicate near-identical coordinates (within 8px)
    top_candidates: list[UIAElementSnapshot] = []
    for score, elem in scored:
        if top_score - score > _AMBIGUITY_SCORE_WINDOW:
            break
        cx, cy = elem.center
        if any(abs(cx - prev.center[0]) <= 8 and abs(cy - prev.center[1]) <= 8 for prev in top_candidates):
            continue
        top_candidates.append(elem)
        if len(top_candidates) >= 5:
            break

    matches = [
        {
            "label": elem.name,
            "x": elem.center[0],
            "y": elem.center[1],
            "risk": "safe",
            "control_type": elem.control_type,
            "source": elem.source_root,
        }
        for elem in top_candidates
    ]

    if len(matches) > 1:
        return {
            "status": "ambiguous",
            "matches": matches,
            "reason": f"Multiple visible UIA elements matched '{cleaned_target}'.",
            "locator": "uia",
        }

    return {
        "status": "found",
        "matches": matches,
        "reason": f"Matched UIA {top_candidates[0].control_type} '{top_candidates[0].name}'.",
        "locator": "uia",
    }


def locate_uia_target(
    target: str,
    *,
    max_depth: int = 9,
    max_nodes: int = 400,
    timeout_secs: float = 1.5,
    element_collector: ElementCollector | None = None,
    desktop_visibility_checker: DesktopVisibilityChecker | None = None,
) -> dict[str, Any]:
    """Locate a UI element on screen via local Windows UI Automation (0 API calls)."""
    cleaned_target = str(target or "").strip()
    if not cleaned_target:
        return {
            "status": "not_found",
            "matches": [],
            "reason": "No target specified.",
            "locator": "uia",
        }

    collector = element_collector or collect_uia_elements
    try:
        elements = collector(max_depth, max_nodes, timeout_secs)
    except Exception as exc:
        return {
            "status": "not_found",
            "matches": [],
            "reason": f"UIA traversal unavailable: {exc}",
            "locator": "uia",
        }

    return score_and_match_elements(
        cleaned_target,
        elements,
        desktop_visibility_checker=desktop_visibility_checker,
    )


__all__ = [
    "UIAElementSnapshot",
    "collect_uia_elements",
    "score_and_match_elements",
    "locate_uia_target",
]
