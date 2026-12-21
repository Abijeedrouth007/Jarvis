import io
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PIL import Image

from jarvis.pc.app_agents import resolve_app_agent_hint
from jarvis.pc.cursor_control import screen_cursor
from jarvis.pc.desktop_state import NumberedControl, WindowSummary, capture_desktop_state
from jarvis.pc.som_grounder import locate_via_som, render_som_overlay
from jarvis.pc.uia_locator import UIAElementSnapshot


def _make_blank_jpeg(w: int = 320, h: int = 200) -> bytes:
    img = Image.new("RGB", (w, h), color=(240, 240, 240))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class TestWindowsAwarenessAppAgentsAndSoM(unittest.TestCase):
    def test_desktop_state_captures_windows_controls_and_redacts_sensitive(self) -> None:
        fake_windows = [
            WindowSummary(1, "WhatsApp", "WhatsApp.exe", False, True, (0, 0, 1200, 800)),
            WindowSummary(2, "Jarvis - VS Code", "Code.exe", False, False, (50, 50, 1100, 700)),
        ]
        fake_snaps = [
            UIAElementSnapshot("Send", "Button", (200, 140, 260, 170), False, "foreground"),
            UIAElementSnapshot("Type a message", "Edit", (40, 140, 190, 170), False, "foreground"),
        ]
        state = capture_desktop_state(
            window_lister=lambda: fake_windows,
            active_window_reader=lambda: {"title": "WhatsApp", "process": "WhatsApp.exe", "app_hint": "whatsapp"},
            uia_collector=lambda: fake_snaps,
        )
        self.assertFalse(state.sensitive_redacted)
        self.assertEqual(len(state.controls), 2)
        summary = state.format_summary()
        self.assertIn("[#1] Button 'Send'", summary)
        self.assertIn("WhatsApp", summary)

        # Sensitive password manager window redacts UIA controls
        sens_state = capture_desktop_state(
            window_lister=lambda: fake_windows,
            active_window_reader=lambda: {"title": "1Password Vault", "process": "1password.exe", "app_hint": "other"},
            uia_collector=lambda: fake_snaps,
        )
        self.assertTrue(sens_state.sensitive_redacted)
        self.assertEqual(sens_state.controls, [])
        self.assertIn("redacted", sens_state.format_summary().lower())

    def test_ufo_app_agent_hints(self) -> None:
        s1 = resolve_app_agent_hint("chrome", "open a new tab")
        self.assertIsNotNone(s1)
        self.assertEqual(s1.strategy, "shortcut")
        self.assertEqual(s1.value, "new_tab")

        s2 = resolve_app_agent_hint("whatsapp", "click the chat input box")
        self.assertIsNotNone(s2)
        self.assertEqual(s2.strategy, "uia_hint")
        self.assertEqual(s2.value, "Type a message")

    def test_som_overlay_and_box_id_grounding_with_cursor_control(self) -> None:
        controls = [
            NumberedControl(1, "Search", "Edit", 20, 20, 160, 50),
            NumberedControl(2, "Submit", "Button", 180, 100, 260, 140),
        ]
        raw_jpg = _make_blank_jpeg()
        annotated = render_som_overlay(raw_jpg, controls)
        self.assertGreater(len(annotated), 100)
        self.assertNotEqual(annotated, raw_jpg)

        loc = locate_via_som(
            "Submit button",
            controls=controls,
            screenshot_bytes=raw_jpg,
            vision_selector=lambda _img, _t, legend: (
                {"found": True, "id": 2, "label": "Submit", "confidence": 0.95}
                if "#2: Button 'Submit'" in legend
                else {"found": False}
            ),
        )
        self.assertTrue(loc["found"])
        self.assertEqual(loc["x"], 220)
        self.assertEqual(loc["y"], 120)
        self.assertEqual(loc["source"], "som")

        # Verify screen_cursor uses som_locator when UIA misses (without calling raw vision)
        vision_called = []
        moved = []
        clicked = []
        out = screen_cursor(
            target="Play icon",
            action="click",
            confirm=False,
            dry_run=False,
            uia_locator=lambda _t: {"status": "not_found", "matches": []},
            som_locator=lambda _t: {"found": True, "x": 220, "y": 120, "label": "Play"},
            vision_locator=lambda _t: (vision_called.append(True) or {"status": "not_found", "matches": []}),
            mover=lambda x, y: moved.append((x, y)),
            clicker=lambda act: clicked.append(act),
            window_reader=lambda: {"title": "Browser", "process": "chrome.exe", "app_hint": "chrome"},
            settle_secs=0.0,
        )
        self.assertEqual(vision_called, [])
        self.assertEqual(moved, [(220, 120)])
        self.assertEqual(clicked, ["click"])
        self.assertIn("Clicked", out)


if __name__ == "__main__":
    unittest.main()
