"""Local allowlisted Windows keyboard shortcut registry for instant (<5ms) offline PC actions."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
from pathlib import Path
import threading
from typing import Any, Callable

SHORTCUTS_JSON_PATH = Path(__file__).resolve().parent / "shortcuts.json"
CUSTOM_SHORTCUTS_JSON_PATH = Path(__file__).resolve().parents[2] / "data" / "custom_shortcuts.json"

# Win32 Virtual-Key codes for safe allowlisted shortcuts
VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "tab": 0x09,
    "enter": 0x0D,
    "esc": 0x1B,
    "space": 0x20,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "f2": 0x71,
    "f4": 0x73,
    "f5": 0x74,
    "f11": 0x7A,
    "plus": 0xBB,
    "minus": 0xBD,
    "oem_3": 0xC0,  # ` / ~ key (VS Code integrated terminal)
    "0": 0x30,
    "1": 0x31,
    "2": 0x32,
    "3": 0x33,
    "4": 0x34,
    "5": 0x35,
    "6": 0x36,
    "7": 0x37,
    "8": 0x38,
    "9": 0x39,
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)},
}

# Combos that are NEVER allowed in the registry (even via custom_shortcuts.json)
BLOCKED_COMBOS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"win", "r"}),
        frozenset({"win", "x"}),
        frozenset({"ctrl", "alt", "del"}),
        frozenset({"ctrl", "alt", "delete"}),
        frozenset({"ctrl", "shift", "esc"}),
    }
)

_KEYEVENTF_KEYUP = 0x0002
_CACHE_LOCK = threading.Lock()
_CACHED_DATA: dict[str, dict[str, "ShortcutEntry"]] | None = None
_CACHED_SIGNATURE: tuple[tuple[str, float | None], ...] | None = None


@dataclass(frozen=True)
class ShortcutEntry:
    scope: str
    shortcut_id: str
    keys: tuple[str, ...]
    description: str
    aliases: tuple[str, ...]
    risk: str = "safe"  # "safe" | "confirm"

    @property
    def combo_label(self) -> str:
        return "+".join(k.upper() if len(k) == 1 else k.capitalize() for k in self.keys)


def _normalize_key_name(key: str) -> str:
    cleaned = str(key or "").strip().lower()
    if cleaned == "control":
        return "ctrl"
    return cleaned


def _normalize_phrase(text: str) -> str:
    return " ".join(str(text or "").strip().lower().replace("_", " ").replace("-", " ").split())


def is_combo_allowed(keys: list[str] | tuple[str, ...]) -> bool:
    """Return True strictly if every key is known in VK_MAP and the combo is not hard-blocked."""
    norm = [_normalize_key_name(k) for k in keys if str(k or "").strip()]
    if not norm:
        return False
    if any(k not in VK_MAP for k in norm):
        return False
    if frozenset(norm) in BLOCKED_COMBOS:
        return False
    return True


def _parse_registry_dict(raw: dict[str, Any]) -> dict[str, dict[str, ShortcutEntry]]:
    parsed: dict[str, dict[str, ShortcutEntry]] = {}
    if not isinstance(raw, dict):
        return parsed
    for scope, entries in raw.items():
        if not isinstance(entries, dict):
            continue
        scope_key = str(scope).strip().lower()
        scope_map = parsed.setdefault(scope_key, {})
        for sid, spec in entries.items():
            if not isinstance(spec, dict):
                continue
            raw_keys = spec.get("keys")
            if not isinstance(raw_keys, list) or not is_combo_allowed(raw_keys):
                continue
            keys = tuple(_normalize_key_name(k) for k in raw_keys)
            risk = str(spec.get("risk") or "safe").strip().lower()
            if risk not in {"safe", "confirm"}:
                risk = "confirm"
            aliases_raw = spec.get("aliases") or []
            aliases = tuple(
                _normalize_phrase(a) for a in aliases_raw if isinstance(a, str) and a.strip()
            )
            desc = str(spec.get("description") or sid).strip()
            norm_id = str(sid).strip().lower()
            scope_map[norm_id] = ShortcutEntry(
                scope=scope_key,
                shortcut_id=norm_id,
                keys=keys,
                description=desc,
                aliases=aliases,
                risk=risk,
            )
    return parsed


def _file_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime if path.exists() else None
    except OSError:
        return None


def load_shortcut_registry(
    *,
    base_path: Path = SHORTCUTS_JSON_PATH,
    custom_path: Path | None = CUSTOM_SHORTCUTS_JSON_PATH,
) -> dict[str, dict[str, ShortcutEntry]]:
    """Load and cache shortcuts from shortcuts.json (+ optional custom_shortcuts.json override)."""
    global _CACHED_DATA, _CACHED_SIGNATURE

    use_cache = base_path == SHORTCUTS_JSON_PATH and custom_path == CUSTOM_SHORTCUTS_JSON_PATH
    sig = (
        (str(base_path), _file_mtime(base_path)),
        (str(custom_path) if custom_path else "", _file_mtime(custom_path) if custom_path else None),
    )

    if use_cache:
        with _CACHE_LOCK:
            if _CACHED_DATA is not None and _CACHED_SIGNATURE == sig:
                return _CACHED_DATA

    merged: dict[str, dict[str, ShortcutEntry]] = {}
    builtin_confirm_keys: set[tuple[str, str]] = set()
    for idx, path in enumerate((base_path, custom_path)):
        if path is None or not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        parsed = _parse_registry_dict(raw)
        for scope, items in parsed.items():
            target_scope = merged.setdefault(scope, {})
            for sid, entry in items.items():
                if idx == 0:
                    if entry.risk == "confirm":
                        builtin_confirm_keys.add((scope, sid))
                    target_scope[sid] = entry
                else:
                    # Custom overrides must never downgrade a built-in 'confirm' shortcut to 'safe'
                    if (scope, sid) in builtin_confirm_keys and entry.risk != "confirm":
                        entry = ShortcutEntry(
                            shortcut_id=entry.shortcut_id,
                            scope=entry.scope,
                            keys=entry.keys,
                            description=entry.description,
                            aliases=entry.aliases,
                            risk="confirm",
                        )
                    target_scope[sid] = entry

    if use_cache:
        with _CACHE_LOCK:
            _CACHED_DATA = merged
            _CACHED_SIGNATURE = sig
    return merged


def resolve_shortcut(
    query: str,
    *,
    app_hint: str | None = None,
    registry: dict[str, dict[str, ShortcutEntry]] | None = None,
) -> ShortcutEntry | None:
    """Resolve a shortcut ID or spoken alias, preferring the active/requested app scope over global."""
    reg = registry if registry is not None else load_shortcut_registry()
    norm_id = str(query or "").strip().lower().replace(" ", "_").replace("-", "_")
    norm_phrase = _normalize_phrase(query)
    if not norm_id and not norm_phrase:
        return None

    scopes_to_check: list[str] = []
    if app_hint:
        hint_key = str(app_hint).strip().lower()
        if hint_key in reg:
            scopes_to_check.append(hint_key)
    if "global" in reg and "global" not in scopes_to_check:
        scopes_to_check.append("global")
    # Also check remaining scopes for unambiguous app-specific shortcuts (e.g. 'command palette')
    for scope in reg:
        if scope not in scopes_to_check:
            scopes_to_check.append(scope)

    # 1. Exact shortcut_id match
    for scope in scopes_to_check:
        if norm_id in reg[scope]:
            return reg[scope][norm_id]

    # 2. Exact alias match
    for scope in scopes_to_check:
        for entry in reg[scope].values():
            if norm_phrase in entry.aliases:
                return entry

    return None


def list_shortcuts(
    *,
    app_hint: str | None = None,
    registry: dict[str, dict[str, ShortcutEntry]] | None = None,
) -> str:
    """Format a compact human-readable list of available shortcuts."""
    reg = registry if registry is not None else load_shortcut_registry()
    scopes: list[str] = []
    if app_hint and app_hint.lower() in reg:
        scopes.append(app_hint.lower())
    if "global" in reg and "global" not in scopes:
        scopes.append("global")
    if not scopes:
        scopes = sorted(reg.keys())

    lines: list[str] = []
    for scope in scopes:
        items = reg.get(scope, {})
        if not items:
            continue
        summary = ", ".join(
            f"{entry.shortcut_id} ({entry.combo_label})"
            for entry in list(items.values())[:12]
        )
        lines.append(f"{scope}: {summary}")
    return "Available shortcuts — " + " | ".join(lines) if lines else "No shortcuts loaded."


def send_key_combo(keys: tuple[str, ...] | list[str]) -> None:
    """Press and release an allowlisted Windows key combo via pure Win32 keybd_event."""
    if not is_combo_allowed(keys):
        raise ValueError(f"Blocked or unsupported key combo: {keys}")
    vk_codes = [VK_MAP[_normalize_key_name(k)] for k in keys]
    user32 = ctypes.windll.user32
    for vk in vk_codes:
        user32.keybd_event(vk, 0, 0, 0)
    for vk in reversed(vk_codes):
        user32.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)
