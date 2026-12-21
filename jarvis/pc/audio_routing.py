from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
import threading
from typing import Any, Callable

# Core Audio COM GUIDs
_CLSID_MMDEVICE_ENUMERATOR = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IID_IMMDEVICE_ENUMERATOR = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"

# Windows PolicyConfig COM GUIDs (standard Windows 7/10/11 default endpoint switcher)
_CLSID_POLICY_CONFIG_CLIENT = "{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}"
_IID_IPOLICY_CONFIG = "{F8679F50-850A-41CF-9C72-430F290290C8}"
_CLSID_POLICY_CONFIG_VISTA = "{294935CE-F637-4E7C-A41B-AB255460B862}"
_IID_IPOLICY_CONFIG_VISTA = "{568B9108-44BF-40B4-9006-86AFE5B5A620}"

# PKEY_Device_FriendlyName = {a45c254e-df1c-4efd-8020-67d146a850e0}, pid 14
_PKEY_FRIENDLY_NAME_FMTID = "{A45C254E-DF1C-4EFD-8020-67D146A850E0}"
_PKEY_FRIENDLY_NAME_PID = 14

_CLSCTX_ALL = 23
_COINIT_MULTITHREADED = 0x0
_ERENDER = 0
_ECONSOLE = 0
_EMULTIMEDIA = 1
_ECOMMUNICATIONS = 2
_DEVICE_STATE_ACTIVE = 0x00000001
_STGM_READ = 0x00000000
_VT_LPWSTR = 31

_BLUETOOTH_KEYWORDS: tuple[str, ...] = (
    "bluetooth",
    "airpods",
    "earbuds",
    "buds",
    "headphone",
    "headphones",
    "headset",
    "hands-free",
    "hands free",
    "bose",
    "sony",
    "wh-",
    "wf-",
    "jbl",
    "tws",
    "anker",
    "soundcore",
    "boat",
    "oneplus",
    "realme",
    "nothing ear",
    "beats",
    "jabra",
    "sennheiser",
    "skullcandy",
    "marshall",
    "oppo enco",
    "bthhf",
    "bthenum",
)

_SPEAKER_KEYWORDS: tuple[str, ...] = (
    "speaker",
    "speakers",
    "realtek",
    "high definition audio",
    "intel",
    "amd high definition",
    "nvidia",
    "hdmi",
    "displayport",
    "laptop",
    "internal",
    "built-in",
    "monitor",
    "conexant",
    "synaptics",
    "dolby",
    "nahimic",
)

_HOOK_LOCK = threading.Lock()
_OUTPUT_REFRESH_HOOKS: list[Callable[[], None]] = []


def register_audio_output_refresh_hook(hook: Callable[[], None]) -> Callable[[], None]:
    """Register a callback invoked after the default Windows audio output changes (e.g., to rebind sounddevice).

    Returns an unregister function.
    """
    with _HOOK_LOCK:
        if hook not in _OUTPUT_REFRESH_HOOKS:
            _OUTPUT_REFRESH_HOOKS.append(hook)

    def _unregister() -> None:
        with _HOOK_LOCK:
            try:
                _OUTPUT_REFRESH_HOOKS.remove(hook)
            except ValueError:
                pass

    return _unregister


def notify_audio_output_changed() -> int:
    """Invoke all registered live-audio refresh hooks safely. Returns count notified."""
    with _HOOK_LOCK:
        hooks = list(_OUTPUT_REFRESH_HOOKS)
    notified = 0
    for hook in hooks:
        try:
            hook()
            notified += 1
        except Exception:
            pass
    return notified


def classify_audio_device_kind(name: str) -> str:
    """Classify an audio output device name as 'bluetooth', 'speakers', or 'other'."""
    low = str(name or "").strip().lower()
    if not low:
        return "other"
    if any(kw in low for kw in _BLUETOOTH_KEYWORDS):
        return "bluetooth"
    if any(kw in low for kw in _SPEAKER_KEYWORDS):
        return "speakers"
    return "other"


def select_audio_device(
    devices: list[dict[str, Any]],
    target: str,
) -> dict[str, Any] | None:
    """Select the best matching output device for 'bluetooth', 'speakers'/'pc', or a name substring."""
    if not devices:
        return None
    cleaned = str(target or "").strip().lower()
    if not cleaned:
        return None

    if cleaned in {"bluetooth", "bt", "earbuds", "headphones", "headset"}:
        bt_matches = [d for d in devices if classify_audio_device_kind(d.get("name", "")) == "bluetooth"]
        if not bt_matches:
            return None
        # Prefer stereo/A2DP over "Hands-Free" when both exist
        non_hf = [d for d in bt_matches if "hands-free" not in str(d.get("name", "")).lower()]
        return non_hf[0] if non_hf else bt_matches[0]

    if cleaned in {"speakers", "speaker", "pc", "laptop", "pc_speakers", "internal"}:
        sp_matches = [d for d in devices if classify_audio_device_kind(d.get("name", "")) == "speakers"]
        if sp_matches:
            # Prefer built-in speakers / Realtek over HDMI monitors when multiple exist
            primary = [
                d
                for d in sp_matches
                if any(k in str(d.get("name", "")).lower() for k in ("speaker", "realtek", "internal", "laptop"))
            ]
            return primary[0] if primary else sp_matches[0]
        # Fallback: first non-Bluetooth device
        non_bt = [d for d in devices if classify_audio_device_kind(d.get("name", "")) != "bluetooth"]
        return non_bt[0] if non_bt else None

    # Exact or substring match by friendly name
    for d in devices:
        if str(d.get("name", "")).strip().lower() == cleaned:
            return d
    for d in devices:
        if cleaned in str(d.get("name", "")).strip().lower():
            return d
    return None


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [
        ("fmtid", _GUID),
        ("pid", wintypes.DWORD),
    ]


class _PROPVARIANT(ctypes.Structure):
    # Minimal 24-byte (x64) / 16-byte (x86) PROPVARIANT layout for VT_LPWSTR
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("pwszVal", ctypes.c_wchar_p),
        ("extra", ctypes.c_void_p),
    ]


def _guid_from_str(guid_str: str) -> _GUID:
    guid = _GUID()
    hr = ctypes.windll.ole32.IIDFromString(ctypes.c_wchar_p(guid_str), ctypes.byref(guid))
    if hr < 0:
        raise RuntimeError(f"IIDFromString failed for {guid_str} (0x{hr & 0xFFFFFFFF:08X})")
    return guid


def _com_vtable_fn(ptr: ctypes.c_void_p, index: int, restype: Any, *argtypes: Any):
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtable[index])


def _com_release(ptr: ctypes.c_void_p | None) -> None:
    if ptr and ptr.value:
        try:
            release = _com_vtable_fn(ptr, 2, ctypes.c_ulong)
            release(ptr)
        except Exception:
            pass


def _read_device_id(device_ptr: ctypes.c_void_p) -> str:
    ole32 = ctypes.windll.ole32
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    get_id = _com_vtable_fn(device_ptr, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
    raw_id = ctypes.c_void_p()
    hr = get_id(device_ptr, ctypes.byref(raw_id))
    if hr < 0 or not raw_id.value:
        return ""
    try:
        return ctypes.wstring_at(raw_id.value)
    finally:
        ole32.CoTaskMemFree(raw_id)


def _read_device_friendly_name(device_ptr: ctypes.c_void_p) -> str:
    ole32 = ctypes.windll.ole32
    ole32.PropVariantClear.argtypes = [ctypes.POINTER(_PROPVARIANT)]
    open_store = _com_vtable_fn(device_ptr, 4, ctypes.c_long, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
    store = ctypes.c_void_p()
    hr = open_store(device_ptr, _STGM_READ, ctypes.byref(store))
    if hr < 0 or not store.value:
        return ""
    try:
        pkey = _PROPERTYKEY(_guid_from_str(_PKEY_FRIENDLY_NAME_FMTID), _PKEY_FRIENDLY_NAME_PID)
        pv = _PROPVARIANT()
        get_value = _com_vtable_fn(
            store, 5, ctypes.c_long, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)
        )
        hr = get_value(store, ctypes.byref(pkey), ctypes.byref(pv))
        if hr < 0:
            return ""
        try:
            if pv.vt == _VT_LPWSTR and pv.pwszVal:
                return str(pv.pwszVal)
            return ""
        finally:
            ole32.PropVariantClear(ctypes.byref(pv))
    finally:
        _com_release(store)


def list_audio_output_devices() -> list[dict[str, Any]]:
    """Enumerate active Windows audio playback (render) devices using pure Win32 COM."""
    if sys.platform != "win32":
        return []
    ole32 = ctypes.windll.ole32
    hr_init = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    should_uninit = hr_init in (0, 1)

    enumerator = ctypes.c_void_p()
    collection = ctypes.c_void_p()
    default_dev = ctypes.c_void_p()
    try:
        clsid = _guid_from_str(_CLSID_MMDEVICE_ENUMERATOR)
        iid = _guid_from_str(_IID_IMMDEVICE_ENUMERATOR)
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid), None, _CLSCTX_ALL, ctypes.byref(iid), ctypes.byref(enumerator)
        )
        if hr < 0 or not enumerator.value:
            raise RuntimeError(f"CoCreateInstance(MMDeviceEnumerator) failed (0x{hr & 0xFFFFFFFF:08X})")

        # Get current default render endpoint ID (vtable index 4: GetDefaultAudioEndpoint)
        default_id = ""
        get_default = _com_vtable_fn(
            enumerator, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
        )
        if get_default(enumerator, _ERENDER, _ECONSOLE, ctypes.byref(default_dev)) >= 0 and default_dev.value:
            default_id = _read_device_id(default_dev)

        # EnumAudioEndpoints (vtable index 3)
        enum_endpoints = _com_vtable_fn(
            enumerator, 3, ctypes.c_long, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
        )
        hr = enum_endpoints(enumerator, _ERENDER, _DEVICE_STATE_ACTIVE, ctypes.byref(collection))
        if hr < 0 or not collection.value:
            raise RuntimeError(f"EnumAudioEndpoints failed (0x{hr & 0xFFFFFFFF:08X})")

        count = wintypes.UINT(0)
        get_count = _com_vtable_fn(collection, 3, ctypes.c_long, ctypes.POINTER(wintypes.UINT))
        hr = get_count(collection, ctypes.byref(count))
        if hr < 0:
            raise RuntimeError(f"IMMDeviceCollection::GetCount failed (0x{hr & 0xFFFFFFFF:08X})")

        item_fn = _com_vtable_fn(collection, 4, ctypes.c_long, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))
        devices: list[dict[str, Any]] = []
        for idx in range(int(count.value)):
            dev = ctypes.c_void_p()
            if item_fn(collection, idx, ctypes.byref(dev)) < 0 or not dev.value:
                continue
            try:
                dev_id = _read_device_id(dev)
                name = _read_device_friendly_name(dev) or dev_id
                if dev_id:
                    devices.append(
                        {
                            "id": dev_id,
                            "name": name,
                            "kind": classify_audio_device_kind(name),
                            "is_default": dev_id == default_id,
                        }
                    )
            finally:
                _com_release(dev)
        return devices
    finally:
        _com_release(default_dev)
        _com_release(collection)
        _com_release(enumerator)
        if should_uninit:
            ole32.CoUninitialize()


def set_default_audio_output_device(device_id: str) -> None:
    """Switch the Windows default playback device (Console, Multimedia, Communications) via IPolicyConfig."""
    if sys.platform != "win32":
        raise RuntimeError("Audio output switching is only supported on Windows.")
    cleaned_id = str(device_id or "").strip()
    if not cleaned_id:
        raise ValueError("Missing audio device ID.")

    ole32 = ctypes.windll.ole32
    hr_init = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    should_uninit = hr_init in (0, 1)

    policy = ctypes.c_void_p()
    try:
        candidates = (
            (_CLSID_POLICY_CONFIG_CLIENT, _IID_IPOLICY_CONFIG),
            (_CLSID_POLICY_CONFIG_VISTA, _IID_IPOLICY_CONFIG_VISTA),
        )
        created = False
        last_hr = 0
        for clsid_str, iid_str in candidates:
            clsid = _guid_from_str(clsid_str)
            iid = _guid_from_str(iid_str)
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid), None, _CLSCTX_ALL, ctypes.byref(iid), ctypes.byref(policy)
            )
            if hr >= 0 and policy.value:
                created = True
                break
            last_hr = hr

        if not created:
            raise RuntimeError(f"CoCreateInstance(IPolicyConfig) failed (0x{last_hr & 0xFFFFFFFF:08X})")

        # IPolicyConfig::SetDefaultEndpoint is vtable index 13 on Windows 7/10/11
        set_default = _com_vtable_fn(policy, 13, ctypes.c_long, ctypes.c_wchar_p, ctypes.c_int)
        for role in (_ECONSOLE, _EMULTIMEDIA, _ECOMMUNICATIONS):
            hr = set_default(policy, ctypes.c_wchar_p(cleaned_id), role)
            if hr < 0:
                raise RuntimeError(f"SetDefaultEndpoint(role={role}) failed (0x{hr & 0xFFFFFFFF:08X})")
    finally:
        _com_release(policy)
        if should_uninit:
            ole32.CoUninitialize()

    notify_audio_output_changed()
