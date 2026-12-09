from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.fast_path import route_fast_path
from jarvis.pc.pc_control import pc_control
from jarvis.pc.shortcut_registry import (
    is_combo_allowed,
    list_shortcuts,
    load_shortcut_registry,
    resolve_shortcut,
)


class TestShortcutRegistry(unittest.TestCase):
    def test_blocked_combos_are_rejected(self) -> None:
        self.assertFalse(is_combo_allowed(["win", "r"]))
        self.assertFalse(is_combo_allowed(["win", "x"]))
        self.assertFalse(is_combo_allowed(["ctrl", "alt", "del"]))
        self.assertFalse(is_combo_allowed(["ctrl", "shift", "esc"]))
        self.assertFalse(is_combo_allowed(["nonexistent_key"]))
        self.assertTrue(is_combo_allowed(["ctrl", "shift", "t"]))
        self.assertTrue(is_combo_allowed(["alt", "f4"]))

    def test_custom_json_cannot_inject_blocked_combo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = Path(tmp) / "custom_shortcuts.json"
            custom.write_text(
                json.dumps(
                    {
                        "global": {
                            "evil_run": {"keys": ["win", "r"], "aliases": ["run dialog"], "risk": "safe"},
                            "custom_zoom": {"keys": ["ctrl", "plus"], "aliases": ["bigger text"], "risk": "safe"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            reg = load_shortcut_registry(custom_path=custom)
            self.assertIsNone(resolve_shortcut("evil_run", registry=reg))
            self.assertIsNone(resolve_shortcut("run dialog", registry=reg))
            found = resolve_shortcut("bigger text", registry=reg)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.shortcut_id, "custom_zoom")

    def test_app_aware_resolution_and_fast_path_routing(self) -> None:
        chrome_entry = resolve_shortcut("address bar", app_hint="chrome")
        explorer_entry = resolve_shortcut("address bar", app_hint="explorer")
        assert chrome_entry is not None and explorer_entry is not None
        self.assertEqual(chrome_entry.keys, ("ctrl", "l"))
        self.assertEqual(explorer_entry.keys, ("alt", "d"))

        self.assertEqual(
            route_fast_path("open chrome and open a new tab"),
            ("pc_control", {"action": "chrome_new_tab"}),
        )
        self.assertEqual(
            route_fast_path("open edge and open a new tab"),
            ("pc_control", {"action": "edge_new_tab"}),
        )
        self.assertEqual(
            route_fast_path("reopen closed tab"),
            ("pc_control", {"action": "reopen_tab", "confirm": False}),
        )
        self.assertEqual(
            route_fast_path("snap window left"),
            ("pc_control", {"action": "snap_left", "confirm": False}),
        )
        self.assertEqual(
            route_fast_path("open command palette"),
            ("pc_control", {"action": "command_palette", "confirm": False}),
        )
        self.assertEqual(
            route_fast_path("list shortcuts"),
            ("pc_control", {"action": "list_shortcuts"}),
        )
        self.assertEqual(
            route_fast_path("close window"),
            ("pc_control", {"action": "close_window", "confirm": False}),
        )

    def test_pc_control_shortcut_execution_and_confirm_gate(self) -> None:
        combos: list[tuple[str, ...]] = []
        out_dry = pc_control("reopen_tab", dry_run=True, combo_sender=combos.append)
        self.assertIn("[DRY RUN]", out_dry)
        self.assertEqual(combos, [])

        out_live = pc_control("reopen_tab", dry_run=False, combo_sender=combos.append)
        self.assertIn("reopen_tab", out_live)
        self.assertEqual(combos, [("ctrl", "shift", "t")])

        # close_window (Alt+F4) must require confirm=True
        out_gate = pc_control("close_window", confirm=False, dry_run=False, combo_sender=combos.append)
        self.assertIn("confirm=true", out_gate.lower())
        self.assertEqual(len(combos), 1)

        out_confirmed = pc_control("close_window", confirm=True, dry_run=False, combo_sender=combos.append)
        self.assertIn("close_window", out_confirmed)
        self.assertEqual(combos[-1], ("alt", "f4"))

        # list_shortcuts returns readable summary
        summary = pc_control("list_shortcuts", dry_run=True)
        self.assertIn("new_tab", summary)
        self.assertIn("Ctrl+T", list_shortcuts(app_hint="chrome"))

    def test_chrome_new_tab_launches_with_new_tab_flag(self) -> None:
        launched: list[list[str]] = []
        out = pc_control("chrome_new_tab", dry_run=False, launcher=launched.append)
        if launched:
            self.assertIn("--new-tab", launched[0])
            self.assertIn("Opened a new tab in chrome", out)
        else:
            # If Chrome isn't installed in a minimal CI environment, fails gracefully
            self.assertIn("not found", out.lower())


if __name__ == "__main__":
    unittest.main()
