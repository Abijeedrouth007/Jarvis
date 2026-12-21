from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable
from urllib.parse import quote_plus, urlparse
import webbrowser

from jarvis.core.memory import JarvisMemory
from jarvis.integrations.web_lookup import (
    TextSearcher,
    VideoSearcher,
    find_official_homepage,
    find_youtube_music_watch_url,
)
from jarvis.pc.audio_routing import (
    list_audio_output_devices as _default_list_audio_devices,
    select_audio_device,
    set_default_audio_output_device as _default_set_audio_device,
)
from jarvis.pc.shortcut_registry import (
    list_shortcuts as format_shortcuts_list,
    resolve_shortcut,
    send_key_combo,
)

# Characters strictly forbidden in any custom shortcut path or URL.
_FORBIDDEN_PATH_CHARS = set("&|;><^`%\n\r\x00")
_ALLOWED_APP_SUFFIXES = {".exe", ".lnk"}
_HIGH_VOLUME_CONFIRM_THRESHOLD = 80
_PENDING_SITE_TTL_SECS = 120.0
_PENDING_SITE_LOCK = threading.Lock()
# Maps normalized alias -> (validated_https_url, display_title, expires_monotonic)
_PENDING_SITE_CONFIRMATIONS: dict[str, tuple[str, str, float]] = {}

# Built-in allowlisted apps (alias -> candidate executable names / known Windows paths)
BUILTIN_APPS: dict[str, list[str]] = {
    "notepad": ["notepad.exe"],
    "calculator": ["calc.exe"],
    "calc": ["calc.exe"],
    "explorer": ["explorer.exe"],
    "file_explorer": ["explorer.exe"],
    "paint": ["mspaint.exe"],
    "snipping_tool": ["SnippingTool.exe"],
    "vscode": [
        r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
        r"C:\Program Files\Microsoft VS Code\Code.exe",
        "Code.exe",
    ],
    "code": [
        r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
        r"C:\Program Files\Microsoft VS Code\Code.exe",
        "Code.exe",
    ],
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        "chrome.exe",
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "msedge.exe",
    ],
    "spotify": [
        r"%APPDATA%\Spotify\Spotify.exe",
        r"%LOCALAPPDATA%\Microsoft\WindowsApps\Spotify.exe",
        "Spotify.exe",
    ],
    "antigravity": [
        r"%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe",
        r"%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe",
        r"%LOCALAPPDATA%\Programs\Antigravity IDE\Antigravity IDE.exe",
        r"C:\Program Files\Antigravity\Antigravity.exe",
        "Antigravity.exe",
    ],
    "antigravity_ide": [
        r"%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe",
        r"%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe",
        r"%LOCALAPPDATA%\Programs\Antigravity IDE\Antigravity IDE.exe",
        r"C:\Program Files\Antigravity\Antigravity.exe",
        "Antigravity.exe",
    ],
}

# Built-in allowlisted folders
def _builtin_folders() -> dict[str, Path]:
    home = Path.home()

    def _pick_known_folder(name: str) -> Path:
        direct = home / name
        if direct.is_dir():
            return direct
        onedrive = home / "OneDrive" / name
        if onedrive.is_dir():
            return onedrive
        return direct

    return {
        "desktop": _pick_known_folder("Desktop"),
        "documents": _pick_known_folder("Documents"),
        "downloads": _pick_known_folder("Downloads"),
        "pictures": _pick_known_folder("Pictures"),
        "videos": _pick_known_folder("Videos"),
        "music": _pick_known_folder("Music"),
        "jarvis": Path(__file__).resolve().parents[2],
    }


# Built-in allowlisted HTTPS websites
BUILTIN_WEBSITES: dict[str, str] = {
    "google": "https://www.google.com",
    "google_flow": "https://labs.google/fx/tools/flow",
    "github": "https://github.com",
    "youtube": "https://www.youtube.com",
    "youtube_music": "https://music.youtube.com",
    "whatsapp": "https://web.whatsapp.com",
    "gmail": "https://mail.google.com",
    "calendar": "https://calendar.google.com",
    "chatgpt": "https://chatgpt.com",
    "gemini": "https://gemini.google.com/app",
    "linkedin": "https://www.linkedin.com/feed/foryou/",
    "elevenlabs": "https://elevenlabs.io",
    "wikipedia": "https://en.wikipedia.org",
    "my_finance": "https://www.google.com/finance/portfolio/120f5cf3-19b6-4bb2-9033-e683906de557?new=1",
}

BUILTIN_SEARCH_TEMPLATES: dict[str, str] = {
    "youtube_music": "https://music.youtube.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "google": "https://www.google.com/search?q={q}",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search={q}",
    "github": "https://github.com/search?q={q}",
}

# Win32 virtual key codes for media control
_MEDIA_VK_MAP: dict[str, tuple[int, str]] = {
    "media_play_pause": (0xB3, "play/pause media"),
    "media_next": (0xB0, "skip to next track"),
    "media_prev": (0xB1, "go to previous track"),
}


def _normalize_key(raw: str) -> str:
    return raw.strip().lower().replace(" ", "_").replace("-", "_")


def _has_forbidden_chars(text: str) -> bool:
    return any(ch in _FORBIDDEN_PATH_CHARS for ch in text)


def _expand_known_env(raw: str) -> str:
    """Safely expand only standard Windows user profile env vars for built-in app templates."""
    expanded = raw
    for var in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        token = f"%{var}%"
        if token in expanded and os.environ.get(var):
            expanded = expanded.replace(token, os.environ[var])
    return expanded


_BLOCKED_EXECUTABLES: frozenset[str] = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "rundll32.exe",
        "regsvr32.exe",
        "certutil.exe",
        "bitsadmin.exe",
        "bash.exe",
        "wsl.exe",
        "sh.exe",
    }
)


_BLOCKED_LNK_TOKENS: frozenset[str] = frozenset(
    {
        "powershell",
        "pwsh",
        "cmd",
        "command_prompt",
        "terminal",
        "windows_terminal",
        "bash",
        "wsl",
        "regedit",
        "mshta",
        "wscript",
        "cscript",
        "rundll32",
        "uninstall",
        "unins",
        "diskpart",
        "format",
    }
)


def _is_blocked_app_alias(normalized_name: str) -> bool:
    if not normalized_name:
        return True
    if normalized_name in _BLOCKED_LNK_TOKENS or f"{normalized_name}.exe" in _BLOCKED_EXECUTABLES:
        return True
    parts = set(normalized_name.split("_"))
    return bool(parts & _BLOCKED_LNK_TOKENS)


def _safe_shortcut_dirs() -> list[tuple[Path, int]]:
    """Return existing Windows Desktop and Start Menu shortcut directories with max scan depth."""
    home = Path.home()
    candidates: list[tuple[Path, int]] = [
        (home / "Desktop", 1),
        (home / "OneDrive" / "Desktop", 1),
        (Path(r"C:\Users\Public\Desktop"), 1),
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append((Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs", 2))
    programdata = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    candidates.append((Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs", 2))

    seen: set[Path] = set()
    existing: list[tuple[Path, int]] = []
    for path, depth in candidates:
        try:
            if path.is_dir():
                resolved = path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    existing.append((resolved, depth))
        except OSError:
            continue
    return existing


def _discover_desktop_app_shortcut(
    key: str,
    *,
    shortcut_dirs: list[Path] | None = None,
) -> Path | None:
    """Safely locate an installed Desktop or Start Menu .lnk app shortcut matching `key`."""
    if not key or _is_blocked_app_alias(key):
        return None
    compact_key = key.replace("_", "")
    dirs_to_scan: list[tuple[Path, int]] = (
        [(Path(d), 2) for d in shortcut_dirs] if shortcut_dirs is not None else _safe_shortcut_dirs()
    )

    exact_matches: list[Path] = []
    prefix_matches: list[Path] = []

    def _scan(directory: Path, depth: int) -> None:
        if depth <= 0:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_dir() and depth > 1:
                    _scan(entry, depth - 1)
                    continue
                if not entry.is_file() or entry.suffix.lower() != ".lnk":
                    continue
                stem_norm = _normalize_key(entry.stem)
                if not stem_norm or _is_blocked_app_alias(stem_norm):
                    continue
                stem_compact = stem_norm.replace("_", "")
                if stem_norm == key or stem_compact == compact_key:
                    exact_matches.append(entry.resolve())
                elif (
                    len(key) >= 3
                    and (
                        stem_norm.startswith(f"{key}_")
                        or stem_norm.endswith(f"_{key}")
                        or stem_compact.startswith(compact_key)
                    )
                ):
                    prefix_matches.append(entry.resolve())
            except OSError:
                continue

    for base_dir, max_depth in dirs_to_scan:
        _scan(base_dir, max_depth)
        if exact_matches:
            return exact_matches[0]

    if prefix_matches:
        return prefix_matches[0]
    return None


def _validate_app_executable(
    raw_target: str,
    *,
    allow_env_template: bool = False,
    allow_lnk: bool = True,
) -> Path | None:
    """Resolve and validate an executable path (.exe or .lnk) with zero shell execution."""
    cleaned = raw_target.strip().strip('"').strip("'").strip()
    if not cleaned:
        return None
    if allow_env_template:
        cleaned = _expand_known_env(cleaned)
    if _has_forbidden_chars(cleaned):
        return None

    allowed_suffixes = _ALLOWED_APP_SUFFIXES if allow_lnk else frozenset({".exe"})
    candidate = Path(cleaned).expanduser()
    if candidate.is_file() and candidate.suffix.lower() in allowed_suffixes:
        resolved = candidate.resolve()
        if resolved.name.lower() in _BLOCKED_EXECUTABLES:
            return None
        if resolved.suffix.lower() == ".lnk" and _is_blocked_app_alias(_normalize_key(resolved.stem)):
            return None
        return resolved

    # If the user saved an app's install folder (e.g. ...\Programs\antigravity),
    # safely resolve a matching top-level non-blocked .exe inside that directory.
    if candidate.is_dir():
        try:
            dir_resolved = candidate.resolve()
            dir_stem = dir_resolved.name.lower().replace(" ", "").replace("_", "").replace("-", "")
            exe_files = sorted(
                p.resolve()
                for p in dir_resolved.iterdir()
                if p.is_file()
                and p.suffix.lower() == ".exe"
                and p.name.lower() not in _BLOCKED_EXECUTABLES
                and not p.name.lower().startswith(("unins", "update", "setup", "install"))
            )
            for exe in exe_files:
                exe_stem = exe.stem.lower().replace(" ", "").replace("_", "").replace("-", "")
                if exe_stem == dir_stem or (dir_stem and dir_stem in exe_stem):
                    return exe
            if len(exe_files) == 1:
                return exe_files[0]
        except OSError:
            return None

    # Allow bare executable name lookup via PATH (e.g. notepad.exe, calc.exe)
    if candidate.name == cleaned and candidate.suffix.lower() == ".exe":
        if cleaned.lower() in _BLOCKED_EXECUTABLES:
            return None
        found = shutil.which(cleaned)
        if found:
            resolved = Path(found).resolve()
            if (
                resolved.is_file()
                and resolved.suffix.lower() == ".exe"
                and resolved.name.lower() not in _BLOCKED_EXECUTABLES
            ):
                return resolved
    return None


def _validate_folder_path(raw_target: str) -> Path | None:
    """Resolve and validate an existing local directory path."""
    cleaned = raw_target.strip()
    if not cleaned or _has_forbidden_chars(cleaned):
        return None
    try:
        resolved = Path(cleaned).expanduser().resolve()
    except OSError:
        return None
    if resolved.is_dir():
        return resolved
    return None


def _validate_https_url(raw_url: str) -> str | None:
    """Allow only clean public https:// URLs with a valid hostname and no credentials."""
    cleaned = raw_url.strip()
    if not cleaned or any(ch.isspace() or ch in "\x00\n\r" for ch in cleaned):
        return None
    if _has_forbidden_chars(cleaned):
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return None
    if parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return None
    try:
        import ipaddress
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            return None
    except ValueError:
        pass
    return cleaned


def _get_pref_shortcuts(memory: JarvisMemory | None, prefix: str) -> dict[str, str]:
    """Read custom shortcuts from memory.json preferences (e.g. app.*, folder.*, site.*)."""
    if memory is None:
        return {}
    shortcuts: dict[str, str] = {}
    for key, value in memory.get_all_preferences().items():
        lower_key = key.strip().lower()
        if lower_key.startswith(prefix):
            alias = _normalize_key(lower_key[len(prefix) :])
            if alias and str(value).strip():
                shortcuts[alias] = str(value).strip()
    return shortcuts


def _execute_guarded(
    *,
    dry_run: bool,
    description: str,
    action_fn: Callable[[], str],
) -> str:
    """Unified DRY_RUN guardrail wrapper for all side-effecting PC control actions."""
    if dry_run:
        return f"[DRY RUN] Would {description}."
    return action_fn()


# --- Default Windows OS Backends (injectable for 100% offline unit tests) ---


def _default_launch_process(argv: list[str]) -> None:
    """Launch a validated executable/folder with shell=False (never shell=True)."""
    subprocess.Popen(argv, shell=False)


def _default_open_browser(url: str) -> None:
    webbrowser.open(url, new=2)


def _default_send_media_key(vk_code: int) -> None:
    user32 = ctypes.windll.user32
    keyeventf_keyup = 0x0002
    user32.keybd_event(vk_code, 0, 0, 0)
    user32.keybd_event(vk_code, 0, keyeventf_keyup, 0)


def _default_lock_screen() -> None:
    if not ctypes.windll.user32.LockWorkStation():
        raise RuntimeError("Windows LockWorkStation failed.")


def _default_minimize_all() -> None:
    """Minimize all open windows (Win+D) via pure Win32 keybd_event."""
    user32 = ctypes.windll.user32
    vk_lwin = 0x5B
    vk_d = 0x44
    keyeventf_keyup = 0x0002
    user32.keybd_event(vk_lwin, 0, 0, 0)
    user32.keybd_event(vk_d, 0, 0, 0)
    user32.keybd_event(vk_d, 0, keyeventf_keyup, 0)
    user32.keybd_event(vk_lwin, 0, keyeventf_keyup, 0)


def _default_minimize_window() -> None:
    """Minimize only the active foreground window via Win32 ShowWindow(SW_MINIMIZE)."""
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        raise RuntimeError("No active foreground window to minimize.")
    sw_minimize = 6
    user32.ShowWindow(hwnd, sw_minimize)


_BROWSER_CTRL_VK_MAP: dict[str, tuple[int, str, str]] = {
    "new_tab": (0x54, "open a new browser tab (Ctrl+T)", "Opened a new tab."),
    "close_tab": (0x57, "close the current browser tab (Ctrl+W)", "Closed the current tab."),
    "address_bar": (0x4C, "focus the browser address bar (Ctrl+L)", "Focused the address bar."),
    "focus_address_bar": (0x4C, "focus the browser address bar (Ctrl+L)", "Focused the address bar."),
    "select_all": (0x41, "select all content in the active window (Ctrl+A)", "Selected all."),
    "copy": (0x43, "copy the current selection to the clipboard (Ctrl+C)", "Copied selection to clipboard."),
    "copy_selection": (0x43, "copy the current selection to the clipboard (Ctrl+C)", "Copied selection to clipboard."),
    "paste": (0x56, "paste from the clipboard (Ctrl+V)", "Pasted from clipboard."),
    "undo": (0x5A, "undo the last action (Ctrl+Z)", "Undid last action."),
    "redo": (0x59, "redo the last action (Ctrl+Y)", "Redid last action."),
    "find": (0x46, "open find in the active window (Ctrl+F)", "Opened find."),
    "refresh": (0x52, "refresh the active window (Ctrl+R)", "Refreshed."),
    "reload": (0x52, "reload the active window (Ctrl+R)", "Reloaded."),
}


def _default_send_ctrl_key(vk_key: int) -> None:
    """Send Ctrl+<key> via pure Win32 keybd_event."""
    user32 = ctypes.windll.user32
    vk_control = 0x11
    keyeventf_keyup = 0x0002
    user32.keybd_event(vk_control, 0, 0, 0)
    user32.keybd_event(vk_key, 0, 0, 0)
    user32.keybd_event(vk_key, 0, keyeventf_keyup, 0)
    user32.keybd_event(vk_control, 0, keyeventf_keyup, 0)


# --- Windows Core Audio COM via pure ctypes (zero external dependencies) ---


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, guid_str: str) -> "_GUID":
        cleaned = guid_str.strip("{}")
        parts = cleaned.split("-")
        d1 = int(parts[0], 16)
        d2 = int(parts[1], 16)
        d3 = int(parts[2], 16)
        d4_bytes = bytes.fromhex(parts[3] + parts[4])
        return cls(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4_bytes))


_CLSID_MMDeviceEnumerator = _GUID.from_string("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDeviceEnumerator = _GUID.from_string("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_IAudioEndpointVolume = _GUID.from_string("{5CDF2C82-841E-4546-9722-0CF74078229A}")


def _com_vtable_fn(obj_ptr: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any) -> Any:
    vtable = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtable[index])


def _com_release(obj_ptr: ctypes.c_void_p | None) -> None:
    if obj_ptr and obj_ptr.value:
        release = _com_vtable_fn(obj_ptr, 2, wintypes.ULONG)
        release(obj_ptr)


def _with_audio_endpoint(fn: Callable[[ctypes.c_void_p], None]) -> None:
    """Invoke a callback with Windows default render IAudioEndpointVolume COM pointer."""
    ole32 = ctypes.windll.ole32
    coinit_multithreaded = 0x0
    clsctx_all = 23
    erender = 0
    emultimedia = 1
    rpc_e_changed_mode = 0x80010106

    hr_init = ole32.CoInitializeEx(None, coinit_multithreaded)
    should_uninit = hr_init in (0, 1)
    if hr_init not in (0, 1) and (hr_init & 0xFFFFFFFF) != rpc_e_changed_mode:
        raise RuntimeError(f"CoInitializeEx failed (HRESULT=0x{hr_init & 0xFFFFFFFF:08X})")

    enumerator = ctypes.c_void_p()
    device = ctypes.c_void_p()
    endpoint = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(_CLSID_MMDeviceEnumerator),
            None,
            clsctx_all,
            ctypes.byref(_IID_IMMDeviceEnumerator),
            ctypes.byref(enumerator),
        )
        if hr != 0 or not enumerator.value:
            raise RuntimeError(f"CoCreateInstance(MMDeviceEnumerator) failed (0x{hr & 0xFFFFFFFF:08X})")

        get_default = _com_vtable_fn(
            enumerator, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
        )
        hr = get_default(enumerator, erender, emultimedia, ctypes.byref(device))
        if hr != 0 or not device.value:
            raise RuntimeError(f"GetDefaultAudioEndpoint failed (0x{hr & 0xFFFFFFFF:08X})")

        activate = _com_vtable_fn(
            device,
            3,
            ctypes.c_long,
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = activate(device, ctypes.byref(_IID_IAudioEndpointVolume), clsctx_all, None, ctypes.byref(endpoint))
        if hr != 0 or not endpoint.value:
            raise RuntimeError(f"IMMDevice.Activate(IAudioEndpointVolume) failed (0x{hr & 0xFFFFFFFF:08X})")

        fn(endpoint)
    finally:
        _com_release(endpoint)
        _com_release(device)
        _com_release(enumerator)
        if should_uninit:
            ole32.CoUninitialize()


def _default_set_volume(level: int) -> None:
    scalar = max(0.0, min(1.0, float(level) / 100.0))

    def _apply(endpoint: ctypes.c_void_p) -> None:
        set_scalar = _com_vtable_fn(endpoint, 7, ctypes.c_long, ctypes.c_float, ctypes.c_void_p)
        hr = set_scalar(endpoint, ctypes.c_float(scalar), None)
        if hr < 0:
            raise RuntimeError(f"SetMasterVolumeLevelScalar failed (0x{hr & 0xFFFFFFFF:08X})")

    _with_audio_endpoint(_apply)


def _default_set_mute(muted: bool) -> None:
    def _apply(endpoint: ctypes.c_void_p) -> None:
        set_mute = _com_vtable_fn(endpoint, 14, ctypes.c_long, ctypes.c_int, ctypes.c_void_p)
        hr = set_mute(endpoint, 1 if muted else 0, None)
        if hr < 0:
            raise RuntimeError(f"SetMute failed (0x{hr & 0xFFFFFFFF:08X})")

    _with_audio_endpoint(_apply)


# --- Windows System Status via stdlib + ctypes.windll.kernel32 ---


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


def _filetime_to_int(ft: _FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _sample_cpu_percent(interval: float = 0.15) -> float | None:
    kernel32 = ctypes.windll.kernel32
    idle1, kern1, user1 = _FILETIME(), _FILETIME(), _FILETIME()
    idle2, kern2, user2 = _FILETIME(), _FILETIME(), _FILETIME()
    if not kernel32.GetSystemTimes(ctypes.byref(idle1), ctypes.byref(kern1), ctypes.byref(user1)):
        return None
    time.sleep(interval)
    if not kernel32.GetSystemTimes(ctypes.byref(idle2), ctypes.byref(kern2), ctypes.byref(user2)):
        return None
    d_idle = _filetime_to_int(idle2) - _filetime_to_int(idle1)
    d_kern = _filetime_to_int(kern2) - _filetime_to_int(kern1)
    d_user = _filetime_to_int(user2) - _filetime_to_int(user1)
    total = d_kern + d_user
    if total <= 0:
        return 0.0
    busy = max(0, total - d_idle)
    return round((busy / total) * 100.0, 1)


def _default_get_system_status() -> dict[str, Any]:
    kernel32 = ctypes.windll.kernel32

    mem = _MEMORYSTATUSEX()
    mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    ram_used_gb = ram_total_gb = ram_pct = None
    if kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
        gb = 1024**3
        ram_total_gb = round(mem.ullTotalPhys / gb, 1)
        ram_used_gb = round((mem.ullTotalPhys - mem.ullAvailPhys) / gb, 1)
        ram_pct = int(mem.dwMemoryLoad)

    anchor = Path.home().anchor or "C:\\"
    disk = shutil.disk_usage(anchor)
    gb = 1024**3
    disk_free_gb = round(disk.free / gb, 1)
    disk_total_gb = round(disk.total / gb, 1)

    kernel32.GetTickCount64.restype = ctypes.c_uint64
    uptime_secs = int(kernel32.GetTickCount64() // 1000)
    uptime_hours = uptime_secs // 3600
    uptime_mins = (uptime_secs % 3600) // 60

    battery_pct: int | None = None
    plugged_in: bool | None = None
    power = _SYSTEM_POWER_STATUS()
    if kernel32.GetSystemPowerStatus(ctypes.byref(power)):
        if power.BatteryFlag != 128 and power.BatteryLifePercent <= 100:
            battery_pct = int(power.BatteryLifePercent)
            plugged_in = power.ACLineStatus == 1

    cpu_pct = _sample_cpu_percent()

    return {
        "cpu_pct": cpu_pct,
        "ram_used_gb": ram_used_gb,
        "ram_total_gb": ram_total_gb,
        "ram_pct": ram_pct,
        "drive": anchor.rstrip("\\"),
        "disk_free_gb": disk_free_gb,
        "disk_total_gb": disk_total_gb,
        "battery_pct": battery_pct,
        "plugged_in": plugged_in,
        "uptime_hours": uptime_hours,
        "uptime_mins": uptime_mins,
    }


# --- Public Tool Entrypoints ---


def _resolve_app(
    app_name: str,
    memory: JarvisMemory | None = None,
    *,
    shortcut_dirs: list[Path] | None = None,
) -> tuple[str | None, Path | None, list[str]]:
    key = _normalize_key(app_name)
    custom = _get_pref_shortcuts(memory, "app.")
    available = sorted(set(BUILTIN_APPS.keys()) | set(custom.keys()))
    if not key or _is_blocked_app_alias(key):
        return None, None, available

    if key in custom:
        resolved = _validate_app_executable(custom[key], allow_env_template=False, allow_lnk=True)
        if resolved is not None:
            return key, resolved, available
        # If a stale/typo custom override fails validation, fall back to built-in or Desktop shortcut
        if key in BUILTIN_APPS:
            for candidate in BUILTIN_APPS[key]:
                fallback = _validate_app_executable(candidate, allow_env_template=True, allow_lnk=True)
                if fallback is not None:
                    return key, fallback, available
        discovered_custom = _discover_desktop_app_shortcut(key, shortcut_dirs=shortcut_dirs)
        if discovered_custom is not None:
            return key, discovered_custom, available
        return key, None, available

    if key in BUILTIN_APPS:
        for candidate in BUILTIN_APPS[key]:
            resolved = _validate_app_executable(candidate, allow_env_template=True, allow_lnk=True)
            if resolved is not None:
                return key, resolved, available
        discovered_builtin = _discover_desktop_app_shortcut(key, shortcut_dirs=shortcut_dirs)
        if discovered_builtin is not None:
            return key, discovered_builtin, available
        return key, None, available

    # Auto-discover installed Desktop & Start Menu .lnk app shortcuts (safe non-shell apps only)
    discovered = _discover_desktop_app_shortcut(key, shortcut_dirs=shortcut_dirs)
    if discovered is not None:
        return key, discovered, available

    return None, None, available


BUILTIN_APP_URIS: dict[str, str] = {
    "whatsapp": "whatsapp:",
    "whatsapp_desktop": "whatsapp:",
}

BUILTIN_SETTINGS_URIS: dict[str, str] = {
    "sound_settings": "ms-settings:sound",
    "audio_settings": "ms-settings:sound",
    "sound": "ms-settings:sound",
    "bluetooth_settings": "ms-settings:bluetooth",
    "bluetooth": "ms-settings:bluetooth",
    "display_settings": "ms-settings:display",
    "wifi_settings": "ms-settings:network-wifi",
    "network_settings": "ms-settings:network",
    "windows_settings": "ms-settings:",
    "settings": "ms-settings:",
}


def open_app(
    app_name: str,
    memory: JarvisMemory | None = None,
    *,
    dry_run: bool = True,
    launcher: Callable[[list[str]], None] | None = None,
    shortcut_dirs: list[Path] | None = None,
) -> str:
    """Launch an allowlisted Windows application, Desktop/Start Menu .lnk shortcut, or built-in Windows Settings page with shell=False."""
    cleaned = app_name.strip()
    if not cleaned:
        return "Please tell me which app you want to open."

    settings_key = _normalize_key(cleaned)
    if settings_key in BUILTIN_SETTINGS_URIS:
        uri = BUILTIN_SETTINGS_URIS[settings_key]
        if dry_run:
            return f"[DRY RUN] Would open Windows Settings '{settings_key}' ({uri})."
        try:
            if launcher is not None:
                launcher([uri])
            else:
                os.startfile(uri)  # type: ignore[attr-defined]
            return f"Opened {settings_key.replace('_', ' ')}."
        except Exception as exc:
            return f"I couldn't open {settings_key.replace('_', ' ')}: {exc}"

    matched_key, resolved, available = _resolve_app(cleaned, memory, shortcut_dirs=shortcut_dirs)
    if matched_key is None and settings_key in BUILTIN_APP_URIS:
        uri = BUILTIN_APP_URIS[settings_key]
        if dry_run:
            return f"[DRY RUN] Would open desktop app '{settings_key}' ({uri})."
        try:
            if launcher is not None:
                launcher([uri])
            else:
                os.startfile(uri)  # type: ignore[attr-defined]
            return f"Opened app '{settings_key}'."
        except Exception as exc:
            return f"I couldn't open app '{settings_key}': {exc}"
    if matched_key is None:
        sample = ", ".join(available[:10])
        return (
            f"App '{cleaned}' is not on the allowlist. "
            f"Allowed apps include: {sample}. "
            "You can add a custom shortcut via set_preference with key 'app.<name>'."
        )
    if resolved is None:
        return (
            f"App '{matched_key}' is allowlisted, but its executable was not found or failed safety validation."
        )

    argv = ["explorer.exe", str(resolved)] if resolved.suffix.lower() == ".lnk" else [str(resolved)]
    effective_launcher = launcher or _default_launch_process

    def _run() -> str:
        effective_launcher(argv)
        return f"Opened app '{matched_key}'."

    return _execute_guarded(
        dry_run=dry_run,
        description=f"open app '{matched_key}' ({resolved})",
        action_fn=_run,
    )


def _resolve_folder(
    folder_name: str,
    memory: JarvisMemory | None = None,
) -> tuple[str | None, Path | None, list[str]]:
    key = _normalize_key(folder_name)
    builtins = _builtin_folders()
    custom = _get_pref_shortcuts(memory, "folder.")
    available = sorted(set(builtins.keys()) | set(custom.keys()))
    if not key:
        return None, None, available

    if key in custom:
        resolved = _validate_folder_path(custom[key])
        return key, resolved, available

    if key in builtins:
        resolved = _validate_folder_path(str(builtins[key]))
        return key, resolved, available

    return None, None, available


def open_folder(
    folder_name: str,
    memory: JarvisMemory | None = None,
    *,
    dry_run: bool = True,
    launcher: Callable[[list[str]], None] | None = None,
) -> str:
    """Open an allowlisted local folder in File Explorer with shell=False."""
    cleaned = folder_name.strip()
    if not cleaned:
        return "Please tell me which folder you want to open."

    matched_key, resolved, available = _resolve_folder(cleaned, memory)
    if matched_key is None:
        sample = ", ".join(available[:10])
        return (
            f"Folder '{cleaned}' is not on the allowlist. "
            f"Allowed folders include: {sample}. "
            "You can add a custom shortcut via set_preference with key 'folder.<name>'."
        )
    if resolved is None:
        return f"Folder '{matched_key}' does not exist or failed path safety validation."

    effective_launcher = launcher or _default_launch_process

    def _run() -> str:
        effective_launcher(["explorer.exe", str(resolved)])
        return f"Opened folder '{matched_key}'."

    return _execute_guarded(
        dry_run=dry_run,
        description=f"open folder '{matched_key}' ({resolved})",
        action_fn=_run,
    )


_NOISE_DIRS: frozenset[str] = frozenset({".git", "__pycache__", ".venv", "venv", "node_modules"})
_SENSITIVE_EXACT_NAMES: frozenset[str] = frozenset(
    {".env", "token.json", "credentials.json"}
)
_SENSITIVE_SUFFIXES: tuple[str, ...] = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
    ".key",
    ".pem",
    ".pfx",
)


def _is_sensitive_filename(name: str) -> bool:
    """Return True if a filename looks like a secret, credential, or local database file."""
    lower = name.strip().lower()
    if not lower:
        return True
    if lower == ".env.example":
        return False
    if lower in _SENSITIVE_EXACT_NAMES:
        return True
    if lower.startswith(".env.") or lower.startswith("id_rsa"):
        return True
    if any(lower.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES):
        return True
    return False


def list_folder_files(
    folder_name: str,
    memory: JarvisMemory | None = None,
    *,
    max_items: int = 50,
) -> str:
    """Safely list non-sensitive files/subfolders inside an allowlisted folder (read-only)."""
    cleaned = str(folder_name or "").strip()
    if not cleaned:
        return "Please tell me which folder you want to list."

    # Explicitly reject path traversal, separators, and drive letters before allowlist lookup
    if ".." in cleaned or any(ch in cleaned for ch in ("/", "\\", ":")):
        return f"Folder '{cleaned}' is not on the allowlist (path traversal or raw paths are blocked)."

    matched_key, resolved, available = _resolve_folder(cleaned, memory)
    if matched_key is None:
        sample = ", ".join(available[:10])
        return (
            f"Folder '{cleaned}' is not on the allowlist. "
            f"Allowed folders include: {sample}. "
            "You can add a custom shortcut via set_preference with key 'folder.<name>'."
        )
    if resolved is None:
        return f"Folder '{matched_key}' does not exist or failed path safety validation."

    limit = max(1, min(200, int(max_items)))
    resolved_root = resolved.resolve()
    dirs: list[str] = []
    files: list[str] = []

    try:
        entries = list(resolved_root.iterdir())
    except OSError as exc:
        return f"Could not list folder '{matched_key}': {exc}"

    for entry in entries:
        name = entry.name
        lower = name.lower()
        if _is_sensitive_filename(name):
            continue
        # Block symlinks that point outside the allowlisted folder root
        try:
            if entry.is_symlink():
                target = entry.resolve()
                if not target.is_relative_to(resolved_root):
                    continue
        except OSError:
            continue

        try:
            is_dir = entry.is_dir()
        except OSError:
            continue

        if is_dir:
            if lower in _NOISE_DIRS:
                continue
            dirs.append(f"{name}/")
        else:
            files.append(name)

    dirs.sort(key=str.lower)
    files.sort(key=str.lower)
    combined = dirs + files
    if not combined:
        return f"Folder '{matched_key}' has no visible files."

    shown = combined[:limit]
    overflow = len(combined) - len(shown)
    lines = [f"Files in '{matched_key}' ({len(combined)} items):"]
    lines.extend(f"- {item}" for item in shown)
    if overflow > 0:
        lines.append(f"... and {overflow} more item(s).")
    return "\n".join(lines)


def _resolve_website(
    site_name: str,
    memory: JarvisMemory | None = None,
) -> tuple[str | None, str | None, list[str]]:
    key = _normalize_key(site_name)
    custom = _get_pref_shortcuts(memory, "site.")
    available = sorted(set(BUILTIN_WEBSITES.keys()) | set(custom.keys()))
    if not key:
        return None, None, available

    if key in custom:
        validated = _validate_https_url(custom[key])
        return key, validated, available

    if key in BUILTIN_WEBSITES:
        validated = _validate_https_url(BUILTIN_WEBSITES[key])
        return key, validated, available

    return None, None, available


def _cache_pending_website(alias: str, url: str, title: str, *, ttl_secs: float = _PENDING_SITE_TTL_SECS) -> None:
    now = time.monotonic()
    with _PENDING_SITE_LOCK:
        # Prune expired entries opportunistically
        expired = [k for k, (_, _, exp) in _PENDING_SITE_CONFIRMATIONS.items() if exp <= now]
        for k in expired:
            _PENDING_SITE_CONFIRMATIONS.pop(k, None)
        _PENDING_SITE_CONFIRMATIONS[alias] = (url, title, now + ttl_secs)


def _consume_pending_website(alias: str) -> tuple[str, str] | None:
    now = time.monotonic()
    with _PENDING_SITE_LOCK:
        entry = _PENDING_SITE_CONFIRMATIONS.get(alias)
        if entry is None:
            return None
        url, title, exp = entry
        if exp <= now:
            _PENDING_SITE_CONFIRMATIONS.pop(alias, None)
            return None
        _PENDING_SITE_CONFIRMATIONS.pop(alias, None)
        return url, title


def open_website(
    site_name: str,
    memory: JarvisMemory | None = None,
    *,
    query: str = "",
    autoplay: bool = False,
    confirm: bool = False,
    dry_run: bool = True,
    browser_opener: Callable[[str], None] | None = None,
    video_searcher: VideoSearcher | None = None,
    text_searcher: TextSearcher | None = None,
) -> str:
    """Open an allowlisted HTTPS website, auto-play YouTube Music, or confirm-and-save a discovered web app."""
    cleaned = site_name.strip()
    if not cleaned:
        return "Please tell me which website you want to open."

    # Immediately reject explicit raw URLs or forbidden characters before any lookup
    lowered_raw = cleaned.lower()
    if lowered_raw.startswith("https://") and not _has_forbidden_chars(cleaned):
        return (
            f"Website '{cleaned}' is not on the allowlist. "
            f"Save an allowlisted shortcut first via set_preference(key='site.<name>', value='{cleaned}')."
        )
    if _has_forbidden_chars(cleaned) or "://" in lowered_raw or lowered_raw.startswith(("javascript:", "data:", "file:", "http:")):
        return f"Website '{cleaned}' is not on the allowlist and has an invalid URL. Only https:// URLs are allowed."

    matched_key, url, available = _resolve_website(cleaned, memory)
    effective_opener = browser_opener or _default_open_browser

    if matched_key is None:
        alias = _normalize_key(cleaned)
        if not alias or alias in BUILTIN_WEBSITES:
            sample = ", ".join(available[:10])
            return (
                f"Website '{cleaned}' is not on the allowlist. "
                f"Allowed websites include: {sample}. "
                "You can add a custom HTTPS shortcut via set_preference with key 'site.<name>'."
            )

        if confirm:
            cached = _consume_pending_website(alias)
            if cached is None:
                # Require a prior preview so unpreviewed URLs cannot be silently opened & saved
                discovered_url, discovered_title = find_official_homepage(
                    cleaned, text_searcher=text_searcher, timeout=6.0
                )
                validated_preview = _validate_https_url(discovered_url or "")
                if not validated_preview:
                    sample = ", ".join(available[:10])
                    return (
                        f"Website '{cleaned}' is not on the allowlist and no safe https:// homepage was found. "
                        f"Allowed websites include: {sample}."
                    )
                _cache_pending_website(alias, validated_preview, discovered_title or cleaned)
                label = f"{discovered_title} ({validated_preview})" if discovered_title else validated_preview
                return (
                    f"'{cleaned}' is not in your saved websites. I found {label}. "
                    f"Please confirm with the user first, then call open_website(site_name='{cleaned}', confirm=true) "
                    "to open it and save it."
                )
            discovered_url, discovered_title = cached
            validated = _validate_https_url(discovered_url or "")
            if not validated:
                sample = ", ".join(available[:10])
                return (
                    f"Website '{cleaned}' is not on the allowlist and no safe https:// homepage was found. "
                    f"Allowed websites include: {sample}."
                )

            def _run_discovered() -> str:
                effective_opener(validated)
                if memory is not None and alias not in BUILTIN_WEBSITES:
                    memory.set_preference(f"site.{alias}", validated)
                    return f"Opened '{alias}' ({validated}) and saved shortcut site.{alias}."
                return f"Opened website '{alias}' ({validated})."

            return _execute_guarded(
                dry_run=dry_run,
                description=f"open website '{alias}' ({validated}) and save site.{alias}",
                action_fn=_run_discovered,
            )

        # confirm=False -> look up official https:// homepage and preview with 120s TTL cache
        discovered_url, discovered_title = find_official_homepage(
            cleaned, text_searcher=text_searcher, timeout=6.0
        )
        validated = _validate_https_url(discovered_url or "")
        if validated:
            host = (urlparse(validated).hostname or validated).lower()
            _cache_pending_website(alias, validated, discovered_title or host)
            return (
                f"Confirmation required: Website '{cleaned}' is not on the allowlist yet. "
                f"I found {validated} ({discovered_title or host}). "
                f"Please ask the user to confirm before calling open_website again with "
                f"site_name='{cleaned}' and confirm=true to open it and save site.{alias}."
            )

        sample = ", ".join(available[:10])
        return (
            f"Website '{cleaned}' is not on the allowlist. "
            f"Allowed websites include: {sample}. "
            "You can add a custom HTTPS shortcut via set_preference with key 'site.<name>'."
        )

    if url is None:
        return f"Website '{matched_key}' has an invalid URL. Only https:// URLs are allowed."

    cleaned_query = " ".join(str(query or "").split())[:200]
    _PRONOUN_AUTOPLAY_QUERIES = frozenset({"it", "this", "that", "song", "the song", "music", "video", "track"})
    if cleaned_query and autoplay and matched_key in {"youtube_music", "youtube"}:
        if cleaned_query.lower() in _PRONOUN_AUTOPLAY_QUERIES:
            return (
                "Please specify the exact song or video name you want to play "
                "(e.g. 'play paaro by aditya rikhari on youtube music'), "
                "or say 'click <item>' to play something already on screen."
            )

    autoplay_title: str | None = None
    if cleaned_query and autoplay and matched_key in {"youtube_music", "youtube"}:
        watch_url, resolved_title = find_youtube_music_watch_url(
            cleaned_query,
            site_key=matched_key,
            video_searcher=video_searcher,
            timeout=6.0,
        )
        validated_watch = _validate_https_url(watch_url or "")
        if validated_watch:
            url = validated_watch
            autoplay_title = resolved_title or cleaned_query

    if autoplay_title is None and cleaned_query and matched_key in BUILTIN_SEARCH_TEMPLATES:
        encoded = quote_plus(cleaned_query)
        search_url = _validate_https_url(BUILTIN_SEARCH_TEMPLATES[matched_key].format(q=encoded))
        if search_url is None:
            return f"Could not construct a safe search URL for '{matched_key}'."
        url = search_url
    elif autoplay_title is None and cleaned_query and matched_key not in BUILTIN_SEARCH_TEMPLATES:
        return (
            f"Website '{matched_key}' does not support search queries, so I did not open it. "
            f"To search '{cleaned_query}' on Google in a new tab, call open_target(kind='website', name='google', query='{cleaned_query}'). "
            f"Or to discover and confirm the official website for '{cleaned_query}', call open_target(kind='website', name='{cleaned_query}', confirm=false)."
        )

    def _run() -> str:
        effective_opener(url)
        if autoplay_title is not None:
            return f"Playing '{autoplay_title}' on '{matched_key}'."
        if cleaned_query and matched_key in BUILTIN_SEARCH_TEMPLATES:
            return f"Opened '{matched_key}' search for '{cleaned_query}'."
        return f"Opened website '{matched_key}'."

    if autoplay_title is not None:
        desc = f"play '{autoplay_title}' on '{matched_key}' ({url})"
    elif cleaned_query and matched_key in BUILTIN_SEARCH_TEMPLATES:
        desc = f"open '{matched_key}' search for '{cleaned_query}' ({url})"
    else:
        desc = f"open website '{matched_key}' ({url})"
    return _execute_guarded(
        dry_run=dry_run,
        description=desc,
        action_fn=_run,
    )


def format_system_status(stats: dict[str, Any]) -> str:
    parts: list[str] = []
    if stats.get("cpu_pct") is not None:
        parts.append(f"CPU {stats['cpu_pct']}%")
    if stats.get("ram_used_gb") is not None and stats.get("ram_total_gb") is not None:
        parts.append(
            f"RAM {stats['ram_used_gb']}/{stats['ram_total_gb']} GB ({stats.get('ram_pct', 0)}%)"
        )
    if stats.get("disk_free_gb") is not None and stats.get("disk_total_gb") is not None:
        drive = stats.get("drive", "C:")
        parts.append(f"Drive {drive} {stats['disk_free_gb']} GB free of {stats['disk_total_gb']} GB")
    if stats.get("battery_pct") is not None:
        plug = "plugged in" if stats.get("plugged_in") else "on battery"
        parts.append(f"Battery {stats['battery_pct']}% ({plug})")
    if stats.get("uptime_hours") is not None and stats.get("uptime_mins") is not None:
        parts.append(f"Uptime {stats['uptime_hours']}h {stats['uptime_mins']}m")
    if not parts:
        return "System status unavailable."
    return "System status: " + ", ".join(parts) + "."


def _default_read_git_status(repo_path: Path) -> str:
    """Read-only git status summary on an allowlisted directory (shell=False, 5s timeout)."""
    if not repo_path.is_dir():
        return "Git status unavailable (folder does not exist)."
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "status", "--short", "--branch"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except FileNotFoundError:
        return "Git status unavailable (git not installed)."
    except subprocess.TimeoutExpired:
        return "Git status timed out."
    except OSError as exc:
        return f"Git status unavailable ({exc})."

    if proc.returncode != 0:
        return "Not a git repository."

    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    branch = "HEAD"
    changes = 0
    for line in lines:
        if line.startswith("## "):
            raw_branch = line[3:].strip()
            if raw_branch.startswith("No commits yet on "):
                raw_branch = raw_branch[len("No commits yet on ") :].strip()
            branch = raw_branch.split("...", 1)[0].split(" ", 1)[0].strip() or "HEAD"
        else:
            changes += 1

    if changes == 0:
        return f"Git ({branch}): working tree clean"
    return f"Git ({branch}): {changes} uncommitted change(s)"


def pc_control(
    action: str,
    level: int | None = None,
    confirm: bool = False,
    memory: JarvisMemory | None = None,
    *,
    dry_run: bool = True,
    status_reader: Callable[[], dict[str, Any]] | None = None,
    volume_setter: Callable[[int], None] | None = None,
    mute_setter: Callable[[bool], None] | None = None,
    media_sender: Callable[[int], None] | None = None,
    screen_locker: Callable[[], None] | None = None,
    desktop_minimizer: Callable[[], None] | None = None,
    window_minimizer: Callable[[], None] | None = None,
    hotkey_sender: Callable[[int], None] | None = None,
    combo_sender: Callable[[tuple[str, ...]], None] | None = None,
    launcher: Callable[[list[str]], None] | None = None,
    browser_opener: Callable[[str], None] | None = None,
    git_status_reader: Callable[[Path], str] | None = None,
    audio_lister: Callable[[], list[dict[str, Any]]] | None = None,
    audio_switcher: Callable[[str], None] | None = None,
) -> str:
    """Unified safe Windows PC control (status, volume, mute, media, coding_mode, deep_work, wrap_up, minimize_all, lock_screen)."""
    normalized = _normalize_key(action)
    if not normalized:
        return (
            "Please specify a PC control action: status, set_volume, mute, unmute, "
            "media_play_pause, media_next, media_prev, coding_mode, deep_work, wrap_up, minimize_all, or lock_screen."
        )

    effective_status_reader = status_reader or _default_get_system_status
    effective_volume_setter = volume_setter or _default_set_volume
    effective_mute_setter = mute_setter or _default_set_mute
    effective_media_sender = media_sender or _default_send_media_key
    effective_screen_locker = screen_locker or _default_lock_screen
    effective_desktop_minimizer = desktop_minimizer or _default_minimize_all
    effective_window_minimizer = window_minimizer or _default_minimize_window
    effective_hotkey_sender = hotkey_sender or _default_send_ctrl_key
    effective_combo_sender = combo_sender or send_key_combo
    effective_launcher = launcher or _default_launch_process
    effective_git_reader = git_status_reader or _default_read_git_status
    effective_audio_lister = audio_lister or _default_list_audio_devices
    effective_audio_switcher = audio_switcher or _default_set_audio_device

    # Read-only audio device listing
    if normalized in {"list_audio_devices", "audio_devices", "list_audio", "list_audio_outputs"}:
        try:
            devices = effective_audio_lister()
        except Exception as exc:
            return f"Could not list audio output devices: {exc}"
        if not devices:
            return "No active Windows audio output devices found."
        formatted = "; ".join(
            f"{d.get('name', 'Unknown')} [{d.get('kind', 'other')}]"
            + (" (default)" if d.get("is_default") else "")
            for d in devices
        )
        return f"Active audio output devices: {formatted}."

    if normalized in {
        "switch_audio_bluetooth",
        "audio_bluetooth",
        "bluetooth_audio",
        "switch_to_bluetooth",
        "use_bluetooth",
        "bluetooth",
    }:
        try:
            devices = effective_audio_lister()
        except Exception as exc:
            return f"Could not inspect Windows audio devices: {exc}"
        chosen = select_audio_device(devices, "bluetooth")
        if chosen is None:
            names = ", ".join(str(d.get("name", "")) for d in devices) or "none"
            return (
                f"No active Bluetooth audio output device was found (active outputs: {names}). "
                "Make sure your Bluetooth earbuds/headphones are connected in Windows Bluetooth settings."
            )
        dev_id = str(chosen["id"])
        dev_name = str(chosen["name"])

        def _run_bt() -> str:
            effective_audio_switcher(dev_id)
            return f"Switched audio output to Bluetooth: {dev_name}."

        return _execute_guarded(
            dry_run=dry_run,
            description=f"switch audio output to Bluetooth ({dev_name})",
            action_fn=_run_bt,
        )

    if normalized in {
        "switch_audio_speakers",
        "audio_speakers",
        "audio_pc",
        "pc_audio",
        "switch_to_pc",
        "switch_to_speakers",
        "use_speakers",
        "speakers",
    }:
        try:
            devices = effective_audio_lister()
        except Exception as exc:
            return f"Could not inspect Windows audio devices: {exc}"
        chosen = select_audio_device(devices, "speakers")
        if chosen is None:
            names = ", ".join(str(d.get("name", "")) for d in devices) or "none"
            return f"No active PC speaker output device was found (active outputs: {names})."
        dev_id = str(chosen["id"])
        dev_name = str(chosen["name"])

        def _run_speakers() -> str:
            effective_audio_switcher(dev_id)
            return f"Switched audio output to PC speakers: {dev_name}."

        return _execute_guarded(
            dry_run=dry_run,
            description=f"switch audio output to PC speakers ({dev_name})",
            action_fn=_run_speakers,
        )

    # Read-only status runs safely even when DRY_RUN=true
    if normalized in {"status", "system_status", "get_system_status"}:
        stats = effective_status_reader()
        return format_system_status(stats)

    if normalized in {"set_volume", "volume"}:
        if level is None:
            return "Please provide a volume level between 0 and 100."
        clamped = max(0, min(100, int(level)))
        if clamped > _HIGH_VOLUME_CONFIRM_THRESHOLD and not confirm:
            return (
                f"Volume {clamped}% is above {_HIGH_VOLUME_CONFIRM_THRESHOLD}%. "
                f"Please ask the user to confirm before calling pc_control again with "
                f"action='set_volume', level={clamped}, and confirm=true."
            )

        def _run_vol() -> str:
            effective_volume_setter(clamped)
            return f"Set system volume to {clamped}%."

        return _execute_guarded(
            dry_run=dry_run,
            description=f"set system volume to {clamped}%",
            action_fn=_run_vol,
        )

    if normalized == "mute":
        def _run_mute() -> str:
            effective_mute_setter(True)
            return "Muted system audio."

        return _execute_guarded(
            dry_run=dry_run,
            description="mute system audio",
            action_fn=_run_mute,
        )

    if normalized == "unmute":
        def _run_unmute() -> str:
            effective_mute_setter(False)
            return "Unmuted system audio."

        return _execute_guarded(
            dry_run=dry_run,
            description="unmute system audio",
            action_fn=_run_unmute,
        )

    if normalized in _MEDIA_VK_MAP:
        vk_code, label = _MEDIA_VK_MAP[normalized]

        def _run_media() -> str:
            effective_media_sender(vk_code)
            return f"Sent media command: {label}."

        return _execute_guarded(
            dry_run=dry_run,
            description=label,
            action_fn=_run_media,
        )

    if normalized == "coding_mode":
        app_target = (memory.get_preference("coding_app", "vscode") if memory else "vscode").strip() or "vscode"
        folder_target = (memory.get_preference("coding_folder", "jarvis") if memory else "jarvis").strip() or "jarvis"
        site_target = (memory.get_preference("coding_site", "github") if memory else "github").strip() or "github"

        steps = [
            open_app(app_target, memory=memory, dry_run=dry_run, launcher=launcher),
            open_folder(folder_target, memory=memory, dry_run=dry_run, launcher=launcher),
            open_website(site_target, memory=memory, dry_run=dry_run, browser_opener=browser_opener),
        ]
        prefix = "[DRY RUN] Coding mode preview: " if dry_run else "Coding mode ready: "
        return prefix + " | ".join(steps)

    if normalized in {"deep_work", "deep_work_protocol", "focus_mode"}:
        default_mins = 45
        if memory is not None:
            raw_pref = memory.get_preference("coding_focus_minutes", "45").strip()
            try:
                default_mins = int(raw_pref)
            except ValueError:
                default_mins = 45
        minutes = max(5, min(180, int(level) if level is not None else default_mins))

        app_target = (memory.get_preference("coding_app", "vscode") if memory else "vscode").strip() or "vscode"
        folder_target = (memory.get_preference("coding_folder", "jarvis") if memory else "jarvis").strip() or "jarvis"

        def _set_focus_vol() -> str:
            effective_volume_setter(20)
            return "Set system volume to 20%."

        vol_step = _execute_guarded(
            dry_run=dry_run,
            description="set system volume to 20%",
            action_fn=_set_focus_vol,
        )
        steps = [
            open_app(app_target, memory=memory, dry_run=dry_run, launcher=launcher),
            open_folder(folder_target, memory=memory, dry_run=dry_run, launcher=launcher),
            vol_step,
        ]

        focus_until_dt = datetime.now() + timedelta(minutes=minutes)
        focus_until_iso = focus_until_dt.isoformat(timespec="seconds")
        until_hhmm = focus_until_dt.strftime("%H:%M")

        if dry_run:
            return (
                f"[DRY RUN] Deep Work Protocol preview ({minutes}m, until {until_hhmm}): "
                + " | ".join(steps)
            )

        if memory is not None:
            memory.set_preference("coding_focus_until", focus_until_iso)
        return (
            f"Deep Work Protocol active ({minutes}m, until {until_hhmm}): "
            + " | ".join(steps)
        )

    if normalized in {"wrap_up", "wrap_up_protocol", "end_of_day"}:
        folder_target = (memory.get_preference("coding_folder", "jarvis") if memory else "jarvis").strip() or "jarvis"
        _, resolved_folder, _ = _resolve_folder(folder_target, memory)
        if resolved_folder is not None:
            git_summary = effective_git_reader(resolved_folder)
        else:
            git_summary = f"Git status skipped (folder '{folder_target}' unavailable)"

        open_tasks = memory.get_tasks(include_done=False) if memory is not None else []
        open_count = len(open_tasks)
        today_str = datetime.now().strftime("%Y-%m-%d")

        if dry_run:
            return (
                f"[DRY RUN] Wrap-Up Protocol preview: {git_summary}. "
                f"{open_count} open task(s) remaining. "
                "Would log wrap-up note to memory.db and clear focus timer. "
                "Say 'lock the screen' if you want me to lock up."
            )

        if memory is not None:
            memory.set_preference("coding_focus_until", "")
            memory.save_note(
                f"Daily wrap-up ({today_str}): {git_summary}; {open_count} open task(s).",
                durability="durable",
            )
        return (
            f"Wrap-Up complete: {git_summary}. {open_count} open task(s) remaining; "
            "summary logged to memory. Say 'lock the screen' if you want me to lock up."
        )

    if normalized in {"chrome_new_tab", "edge_new_tab"}:
        browser_key = "chrome" if normalized == "chrome_new_tab" else "edge"
        _, resolved_exe, _ = _resolve_app(browser_key, memory)
        if resolved_exe is None:
            return f"Browser '{browser_key}' executable was not found."

        def _run_browser_new_tab() -> str:
            effective_launcher([str(resolved_exe), "--new-tab"])
            return f"Opened a new tab in {browser_key}."

        return _execute_guarded(
            dry_run=dry_run,
            description=f"open a new tab in {browser_key}",
            action_fn=_run_browser_new_tab,
        )

    if normalized == "list_shortcuts":
        return format_shortcuts_list()

    if normalized in {"copy_all", "select_all_and_copy"}:
        def _run_copy_all() -> str:
            effective_hotkey_sender(0x41)  # Ctrl+A
            time.sleep(0.08)
            effective_hotkey_sender(0x43)  # Ctrl+C
            time.sleep(0.08)
            return "Selected all and copied to clipboard."

        return _execute_guarded(
            dry_run=dry_run,
            description="select all and copy to clipboard (Ctrl+A, Ctrl+C)",
            action_fn=_run_copy_all,
        )

    if normalized in _BROWSER_CTRL_VK_MAP:
        vk_key, desc, done_msg = _BROWSER_CTRL_VK_MAP[normalized]

        def _run_browser_key() -> str:
            effective_hotkey_sender(vk_key)
            if hotkey_sender is None and normalized in {"copy", "copy_selection"}:
                time.sleep(0.06)
            return done_msg

        return _execute_guarded(
            dry_run=dry_run,
            description=desc,
            action_fn=_run_browser_key,
        )

    if normalized in {"minimize_window", "minimize_current_window", "minimize_active_window", "minimise_window"}:
        def _run_minimize_window() -> str:
            effective_window_minimizer()
            return "Minimized the active window."

        return _execute_guarded(
            dry_run=dry_run,
            description="minimize the active window",
            action_fn=_run_minimize_window,
        )

    if normalized in {"minimize_all", "show_desktop", "minimize_windows", "minimize"}:
        def _run_minimize() -> str:
            effective_desktop_minimizer()
            return "Minimized all windows."

        return _execute_guarded(
            dry_run=dry_run,
            description="minimize all windows (Win+D)",
            action_fn=_run_minimize,
        )

    if normalized in {"lock", "lock_screen"}:
        if not confirm:
            return (
                "Locking your Windows PC will end your active desktop session. "
                "Please ask the user to confirm before calling pc_control again with "
                "action='lock_screen' and confirm=true."
            )

        def _run_lock() -> str:
            effective_screen_locker()
            return "Locked your Windows PC."

        return _execute_guarded(
            dry_run=dry_run,
            description="lock the Windows PC",
            action_fn=_run_lock,
        )

    # Fallback: check local allowlisted Shortcut Registry (instant offline key combos)
    active_hint: str | None = None
    try:
        from jarvis.pc.vision_tools import get_active_window_info

        win_info = get_active_window_info()
        if isinstance(win_info, dict):
            active_hint = str(win_info.get("app_hint") or "").strip().lower() or None
    except Exception:
        active_hint = None

    shortcut = resolve_shortcut(normalized, app_hint=active_hint)
    if shortcut is not None:
        if shortcut.risk == "confirm" and not confirm:
            return (
                f"Running shortcut '{shortcut.shortcut_id}' ({shortcut.combo_label}: {shortcut.description}) "
                f"requires confirmation. Please ask the user to confirm before calling pc_control again with "
                f"action='{shortcut.shortcut_id}' and confirm=true."
            )

        def _run_shortcut() -> str:
            effective_combo_sender(shortcut.keys)
            return f"Ran shortcut '{shortcut.shortcut_id}' ({shortcut.combo_label}): {shortcut.description}."

        return _execute_guarded(
            dry_run=dry_run,
            description=f"{shortcut.description} ({shortcut.combo_label})",
            action_fn=_run_shortcut,
        )

    return (
        f"Unknown PC control action '{action}'. "
        "Supported actions: status, set_volume, mute, unmute, switch_audio_bluetooth, switch_audio_speakers, list_audio_devices, "
        "media_play_pause, media_next, media_prev, coding_mode, deep_work, wrap_up, "
        "minimize_window, minimize_all, close_window, lock_screen, list_shortcuts, or any allowlisted shortcut."
    )
