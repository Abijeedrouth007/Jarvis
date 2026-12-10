import ctypes
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.pc import cursor_control
from jarvis.pc.cursor_control import (
    CursorAbortedError,
    HARDWAREINPUT,
    INPUT,
    KEYBDINPUT,
    MOUSEINPUT,
    ULONG_PTR,
    is_destructive_target,
    move_cursor_smooth,
    screen_cursor,
)
from jarvis.pc import vision_tools
from jarvis.pc.vision_tools import _encode_png_rgb, locate_screen_target


class TestWin32SendInputStruct(unittest.TestCase):
    def test_input_struct_size_matches_platform_abi(self) -> None:
        expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(INPUT), expected)
        self.assertEqual(ctypes.sizeof(ULONG_PTR), ctypes.sizeof(ctypes.c_void_p))

        # Verify union exposes mi, ki, hi fields cleanly
        inp = INPUT()
        inp.type = 0
        self.assertIsInstance(inp.mi, MOUSEINPUT)
        self.assertIsInstance(inp.ki, KEYBDINPUT)
        self.assertIsInstance(inp.hi, HARDWAREINPUT)


class TestLocateScreenTarget(unittest.TestCase):
    def test_passes_image_before_text_and_converts_box_to_clamped_pixels(self) -> None:
        fake_png = _encode_png_rgb(2, 2, bytes([128, 64, 32] * 4))
        captured_parts: list[dict] = []

        def fake_gemini(parts: list[dict]) -> str:
            captured_parts.extend(parts)
            return json.dumps(
                {
                    "status": "found",
                    "matches": [
                        {
                            "label": "Projects folder",
                            "box_2d": [200, 100, 400, 300],
                            "risk": "safe",
                        }
                    ],
                    "reason": "Visible on desktop",
                }
            )

        res = locate_screen_target(
            "Projects folder",
            screen_capturer=lambda: (fake_png, "image/png", 1920, 1080),
            gemini_caller=fake_gemini,
            window_reader=lambda: {"title": "Desktop", "process": "explorer.exe", "app_hint": "explorer"},
        )

        self.assertEqual(len(captured_parts), 2)
        self.assertIn("inline_data", captured_parts[0])
        self.assertIn("text", captured_parts[1])
        self.assertEqual(captured_parts[0]["inline_data"]["mime_type"], "image/png")

        self.assertEqual(res["status"], "found")
        self.assertEqual(res["screen_size"], (1920, 1080))
        self.assertEqual(len(res["matches"]), 1)
        m = res["matches"][0]
        # Center of [200, 100, 400, 300] is (cx=200/1000, cy=300/1000) -> (384, 324)
        self.assertEqual((m["x"], m["y"]), (384, 324))
        self.assertEqual(m["label"], "Projects folder")
        self.assertEqual(m["risk"], "safe")

    @patch("jarvis.pc.vision_tools.requests.post")
    def test_uses_application_json_response_mime_type_and_strips_fences(self, mock_post: MagicMock) -> None:
        fake_png = _encode_png_rgb(1, 1, bytes([0, 0, 0]))
        fenced = (
            "```json\n"
            '{"status": "found", "matches": [{"label": "Corner", "box_2d": [990, 990, 1200, 1200], "risk": "safe"}], "reason": "ok"}\n'
            "```"
        )
        resp = MagicMock()
        resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": fenced}]}}]}
        mock_post.return_value = resp

        res = locate_screen_target(
            "Corner",
            screen_capturer=lambda: (fake_png, "image/png", 1920, 1080),
            api_key="test-key",
        )

        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        payload = kwargs["json"]
        self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")
        parts = payload["contents"][0]["parts"]
        self.assertIn("inline_data", parts[0])
        self.assertIn("text", parts[1])

        # Clamped to [0, width-1] x [0, height-1]
        self.assertEqual(res["status"], "found")
        m = res["matches"][0]
        self.assertLessEqual(m["x"], 1919)
        self.assertLessEqual(m["y"], 1079)
        self.assertGreaterEqual(m["x"], 0)
        self.assertGreaterEqual(m["y"], 0)

    def test_capture_screen_with_size_enables_dpi_awareness_first(self) -> None:
        order: list[str] = []

        def fake_enable() -> None:
            order.append("dpi")

        def fake_dims() -> tuple[int, int]:
            order.append("dims")
            return (2560, 1440)

        def fake_jpeg(max_dim: int = 1280, quality: int = 75) -> tuple[bytes, str]:
            order.append("capture")
            return (b"\xff\xd8fake", "image/jpeg")

        with (
            patch.object(vision_tools, "enable_dpi_awareness", side_effect=fake_enable),
            patch.object(vision_tools, "get_screen_dimensions", side_effect=fake_dims),
            patch.object(vision_tools, "capture_screen_jpeg", side_effect=fake_jpeg),
        ):
            img, mime, w, h = vision_tools.capture_screen_with_size()

        self.assertEqual(order, ["dpi", "dims", "capture"])
        self.assertEqual((img, mime, w, h), (b"\xff\xd8fake", "image/jpeg", 2560, 1440))


class TestMoveCursorSmooth(unittest.TestCase):
    def test_smooth_glide_reaches_target(self) -> None:
        pos = [100, 100]
        visited: list[tuple[int, int]] = []

        def getter() -> tuple[int, int]:
            return (pos[0], pos[1])

        def setter(nx: int, ny: int) -> None:
            pos[0], pos[1] = nx, ny
            visited.append((nx, ny))

        final_x, final_y = move_cursor_smooth(
            500,
            300,
            duration=0.0,
            steps=10,
            pos_getter=getter,
            pos_setter=setter,
            sleeper=lambda _: None,
        )
        self.assertEqual((final_x, final_y), (500, 300))
        self.assertEqual(len(visited), 10)
        self.assertEqual(visited[-1], (500, 300))

    def test_aborts_on_physical_mouse_divergence(self) -> None:
        pos = [100, 100]
        step_count = 0

        def getter() -> tuple[int, int]:
            return (pos[0], pos[1])

        def setter(nx: int, ny: int) -> None:
            nonlocal step_count
            step_count += 1
            pos[0], pos[1] = nx, ny
            if step_count == 3:
                # Simulate user yanking the physical mouse 120px away
                pos[0] += 120

        with self.assertRaises(CursorAbortedError):
            move_cursor_smooth(
                600,
                400,
                duration=0.0,
                steps=10,
                pos_getter=getter,
                pos_setter=setter,
                sleeper=lambda _: None,
            )

    def test_aborts_on_top_left_failsafe_corner(self) -> None:
        with self.assertRaises(CursorAbortedError):
            move_cursor_smooth(
                500,
                500,
                duration=0.0,
                steps=5,
                pos_getter=lambda: (0, 0),
                pos_setter=lambda _x, _y: None,
                sleeper=lambda _: None,
            )


class TestScreenCursor(unittest.TestCase):
    def test_dry_run_previews_with_coordinates_and_never_moves_or_clicks(self) -> None:
        mover = MagicMock()
        clicker = MagicMock()
        locator = lambda _t: {
            "status": "found",
            "matches": [{"label": "Projects", "box_2d": [200, 100, 400, 300], "x": 384, "y": 324, "risk": "safe"}],
            "reason": "ok",
        }

        result = screen_cursor(
            "Projects",
            action="double_click",
            dry_run=True,
            locator=locator,
            mover=mover,
            clicker=clicker,
        )
        self.assertIn("[DRY RUN]", result)
        self.assertIn("Projects", result)
        self.assertIn("(384, 324)", result)
        mover.assert_not_called()
        clicker.assert_not_called()

    def test_ambiguous_lists_candidates_without_moving(self) -> None:
        mover = MagicMock()
        clicker = MagicMock()
        locator = lambda _t: {
            "status": "ambiguous",
            "matches": [
                {"label": "Projects (Desktop)", "x": 100, "y": 200, "risk": "safe"},
                {"label": "Projects (Sidebar)", "x": 50, "y": 400, "risk": "safe"},
            ],
            "reason": "Two folders named Projects",
        }

        result = screen_cursor(
            "Projects",
            action="click",
            dry_run=False,
            locator=locator,
            mover=mover,
            clicker=clicker,
        )
        self.assertIn("Projects (Desktop)", result)
        self.assertIn("Projects (Sidebar)", result)
        self.assertIn("Which one", result)
        mover.assert_not_called()
        clicker.assert_not_called()

    def test_not_found_does_not_move_or_click(self) -> None:
        mover = MagicMock()
        clicker = MagicMock()
        locator = lambda _t: {"status": "not_found", "matches": [], "reason": "Not visible"}

        result = screen_cursor(
            "Nonexistent Button",
            action="click",
            dry_run=False,
            locator=locator,
            mover=mover,
            clicker=clicker,
        )
        self.assertIn("couldn't find", result.lower())
        mover.assert_not_called()
        clicker.assert_not_called()

    def test_destructive_gate_blocks_without_confirm_and_executes_with_confirm(self) -> None:
        mover = MagicMock()
        clicker = MagicMock()
        locator_gemini_risk = lambda _t: {
            "status": "found",
            "matches": [{"label": "Archive Item", "x": 400, "y": 500, "risk": "destructive"}],
            "reason": "Irreversible",
        }
        locator_keyword = lambda _t: {
            "status": "found",
            "matches": [{"label": "Empty Recycle Bin", "x": 400, "y": 500, "risk": "safe"}],
            "reason": "Desktop icon",
        }

        r1 = screen_cursor(
            "Archive Item",
            action="click",
            confirm=False,
            dry_run=False,
            locator=locator_gemini_risk,
            mover=mover,
            clicker=clicker,
            settle_secs=0.0,
        )
        self.assertIn("confirm", r1.lower())
        mover.assert_not_called()
        clicker.assert_not_called()

        r2 = screen_cursor(
            "Empty Recycle Bin",
            action="click",
            confirm=False,
            dry_run=False,
            locator=locator_keyword,
            mover=mover,
            clicker=clicker,
            settle_secs=0.0,
        )
        self.assertIn("confirm", r2.lower())
        mover.assert_not_called()
        clicker.assert_not_called()

        r3 = screen_cursor(
            "Empty Recycle Bin",
            action="click",
            confirm=True,
            dry_run=False,
            locator=locator_keyword,
            mover=mover,
            clicker=clicker,
            window_reader=lambda: {"title": "Desktop", "process": "explorer.exe", "app_hint": "explorer"},
            settle_secs=0.0,
        )
        self.assertIn("Clicked 'Empty Recycle Bin'", r3)
        mover.assert_called_once_with(400, 500)
        clicker.assert_called_once_with("click")

    def test_is_destructive_target_keywords(self) -> None:
        for kw in (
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
            "restart",
            "sign out",
            "log out",
        ):
            self.assertTrue(is_destructive_target(kw), f"Expected '{kw}' to be flagged destructive")
        self.assertFalse(is_destructive_target("Projects folder", label="Projects", risk="safe"))

    def test_scroll_up_and_down_without_target_and_with_target(self) -> None:
        scroller = MagicMock()
        mover = MagicMock()

        r_dry = screen_cursor(action="scroll_down", dry_run=True, scroller=scroller)
        self.assertIn("[DRY RUN]", r_dry)
        scroller.assert_not_called()

        r_down = screen_cursor(action="scroll_down", dry_run=False, scroller=scroller)
        self.assertIn("Scrolled down", r_down)
        scroller.assert_called_once_with("down")

        scroller.reset_mock()
        locator = lambda _t: {
            "status": "found",
            "matches": [{"label": "Feed", "x": 800, "y": 500, "risk": "safe"}],
            "reason": "ok",
        }
        r_up = screen_cursor(
            "Feed",
            action="scroll_up",
            dry_run=False,
            locator=locator,
            mover=mover,
            scroller=scroller,
        )
        self.assertIn("Scrolled up", r_up)
        mover.assert_called_once_with(800, 500)
        scroller.assert_called_once_with("up")

    def test_post_click_window_change_reporting(self) -> None:
        mover = MagicMock()
        clicker = MagicMock()
        windows = iter(
            [
                {"title": "Program Manager", "process": "explorer.exe", "app_hint": "explorer"},
                {"title": "Projects", "process": "explorer.exe", "app_hint": "explorer"},
            ]
        )
        locator = lambda _t: {
            "status": "found",
            "matches": [{"label": "Projects", "x": 150, "y": 240, "risk": "safe"}],
            "reason": "ok",
        }

        result = screen_cursor(
            "Projects",
            action="double_click",
            dry_run=False,
            locator=locator,
            mover=mover,
            clicker=clicker,
            window_reader=lambda: next(windows),
            settle_secs=0.0,
        )
        self.assertEqual(result, "Double-clicked 'Projects' — File Explorer opened. What's next?")
        mover.assert_called_once_with(150, 240)
        clicker.assert_called_once_with("double_click")

    def test_cursor_abort_handled_gracefully_without_clicking(self) -> None:
        clicker = MagicMock()
        locator = lambda _t: {
            "status": "found",
            "matches": [{"label": "Settings", "x": 300, "y": 300, "risk": "safe"}],
            "reason": "ok",
        }

        def abort_mover(_x: int, _y: int) -> None:
            raise CursorAbortedError("Mouse moved manually during cursor glide.")

        result = screen_cursor(
            "Settings",
            action="click",
            dry_run=False,
            locator=locator,
            mover=abort_mover,
            clicker=clicker,
            window_reader=lambda: {"title": "Desktop", "process": "explorer.exe", "app_hint": "explorer"},
            settle_secs=0.0,
        )
        self.assertIn("Aborted", result)
        clicker.assert_not_called()

    def test_copy_and_paste_with_prompt_refinement_and_enter(self) -> None:
        copied: list[str] = []
        combos: list[tuple[str, ...]] = []
        moved: list[tuple[int, int]] = []
        clicked: list[str] = []

        fake_refiner = lambda raw, _win: (f"Refined: {raw}", "gemini")
        locator = lambda _t: {
            "status": "found",
            "matches": [{"label": "App description text area", "x": 640, "y": 420, "risk": "safe"}],
            "reason": "ok",
        }

        # 1. Copy-only with refine=True saves refined prompt to clipboard
        r_copy = screen_cursor(
            action="copy",
            text="build a 3D RAG android app",
            refine=True,
            dry_run=False,
            clipboard_writer=copied.append,
            prompt_refiner=fake_refiner,
            window_reader=lambda: {"title": "Google AI Studio", "process": "chrome.exe", "app_hint": "chrome"},
        )
        self.assertIn("Refined prompt", r_copy)
        self.assertEqual(copied, ["Refined: build a 3D RAG android app"])

        # 2. Paste into target text area with refine=True and press_enter=True
        copied.clear()
        r_paste = screen_cursor(
            target="App description text area",
            action="paste",
            text="build a 3D RAG android app",
            refine=True,
            press_enter=True,
            dry_run=False,
            locator=locator,
            mover=lambda x, y: moved.append((x, y)),
            clicker=clicked.append,
            clipboard_writer=copied.append,
            combo_sender=combos.append,
            prompt_refiner=fake_refiner,
            window_reader=lambda: {"title": "Google AI Studio", "process": "chrome.exe", "app_hint": "chrome"},
            settle_secs=0.0,
        )
        self.assertIn("pasted into 'App description text area'", r_paste)
        self.assertIn("pressed Enter", r_paste)
        self.assertEqual(moved, [(640, 420)])
        self.assertEqual(clicked, ["click"])
        self.assertEqual(copied, ["Refined: build a 3D RAG android app"])
        self.assertEqual(combos, [("ctrl", "v"), ("enter",)])

        # 3. Paste existing clipboard into currently focused field (no target, no text)
        combos.clear()
        r_focused = screen_cursor(
            action="paste",
            press_enter=False,
            dry_run=False,
            combo_sender=combos.append,
            settle_secs=0.0,
        )
        self.assertIn("Pasted", r_focused)
        self.assertEqual(combos, [("ctrl", "v")])


if __name__ == "__main__":
    unittest.main()
