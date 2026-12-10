from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import requests

from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.pc import cursor_control, uia_locator, vision_tools
from jarvis.pc.uia_locator import UIAElementSnapshot


class UIALocatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.trace_path = self.tmp_dir / "trace.jsonl"
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _read_trace_events(self) -> list[dict]:
        if not self.trace_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.trace_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # --- Fuzzy / ControlType matching & offscreen/zero-area filtering ---

    def test_exact_fuzzy_and_phrase_matching_with_filtering(self) -> None:
        elements = [
            UIAElementSnapshot("Address and search bar", "Edit", (200, 40, 900, 72), False, "foreground"),
            UIAElementSnapshot("Close", "Button", (1880, 0, 1920, 32), False, "foreground"),
            UIAElementSnapshot("Projects", "ListItem", (40, 120, 110, 190), False, "desktop"),
            UIAElementSnapshot("Hidden Button", "Button", (100, 100, 200, 140), True, "foreground"),
            UIAElementSnapshot("Zero Area", "Button", (50, 50, 50, 50), False, "foreground"),
        ]

        res_addr = uia_locator.score_and_match_elements(
            "the address bar",
            elements,
            desktop_visibility_checker=lambda x, y: True,
        )
        self.assertEqual(res_addr["status"], "found")
        self.assertEqual(res_addr["locator"], "uia")
        self.assertEqual(res_addr["matches"][0]["label"], "Address and search bar")
        self.assertEqual((res_addr["matches"][0]["x"], res_addr["matches"][0]["y"]), (550, 56))

        res_close = uia_locator.score_and_match_elements("close button", elements)
        self.assertEqual(res_close["status"], "found")
        self.assertEqual(res_close["matches"][0]["label"], "Close")

        res_folder = uia_locator.score_and_match_elements(
            "Projects folder",
            elements,
            desktop_visibility_checker=lambda x, y: True,
        )
        self.assertEqual(res_folder["status"], "found")
        self.assertEqual(res_folder["matches"][0]["label"], "Projects")

        # Offscreen and zero-area elements must be ignored
        self.assertEqual(uia_locator.score_and_match_elements("Hidden Button", elements)["status"], "not_found")
        self.assertEqual(uia_locator.score_and_match_elements("Zero Area", elements)["status"], "not_found")

    # --- Safeguard 1: Prevent click-through on occluded desktop icons ---

    def test_occluded_desktop_icon_is_rejected(self) -> None:
        elements = [
            UIAElementSnapshot("Projects", "ListItem", (40, 120, 110, 190), False, "desktop"),
        ]
        # Desktop point occluded by a maximized app window -> must NOT match
        occluded = uia_locator.score_and_match_elements(
            "Projects folder",
            elements,
            desktop_visibility_checker=lambda x, y: False,
        )
        self.assertEqual(occluded["status"], "not_found")

        # Desktop point visible -> matches cleanly
        visible = uia_locator.score_and_match_elements(
            "Projects folder",
            elements,
            desktop_visibility_checker=lambda x, y: True,
        )
        self.assertEqual(visible["status"], "found")
        self.assertEqual(visible["matches"][0]["label"], "Projects")

    # --- Safeguard 4: Strict >=75 non-stopword overlap (ControlType alone never hijacks) ---

    def test_control_type_bonus_alone_never_hijacks_unlabeled_target(self) -> None:
        elements = [
            UIAElementSnapshot("Back", "Button", (10, 40, 40, 70), False, "foreground"),
            UIAElementSnapshot("Reload", "Button", (50, 40, 80, 70), False, "foreground"),
        ]
        # Asking for a visual button not in UIA names ("red subscribe button") must NOT match Back/Reload
        res = uia_locator.score_and_match_elements("the red subscribe button", elements)
        self.assertEqual(res["status"], "not_found")

        # Pure stopword phrase ("that button on screen") must fall back to vision
        res2 = uia_locator.score_and_match_elements("that button on screen", elements)
        self.assertEqual(res2["status"], "not_found")

    # --- Ambiguity, destructive confirm gate, DRY_RUN, and 0-API UIA guarantee ---

    def test_uia_ambiguous_does_not_call_vision_or_move_cursor(self) -> None:
        elements = [
            UIAElementSnapshot("Close Tab 1", "Button", (200, 10, 220, 30), False, "foreground"),
            UIAElementSnapshot("Close Tab 2", "Button", (400, 10, 420, 30), False, "foreground"),
        ]
        vision_called = False

        def fail_vision(_t: str) -> dict:
            nonlocal vision_called
            vision_called = True
            return {"status": "not_found", "matches": [], "locator": "vision"}

        moved: list[tuple[int, int]] = []
        out = cursor_control.screen_cursor(
            target="Close Tab",
            action="click",
            dry_run=False,
            uia_locator=lambda t: uia_locator.score_and_match_elements(t, elements),
            vision_locator=fail_vision,
            mover=lambda x, y: moved.append((x, y)),
            trace_logger=self.trace,
        )
        self.assertIn("multiple matches", out.lower())
        self.assertFalse(vision_called)
        self.assertEqual(moved, [])
        events = [e for e in self._read_trace_events() if e.get("event") == "cursor_locate"]
        self.assertEqual(events[-1]["locator"], "uia")
        self.assertEqual(events[-1]["status"], "ambiguous")

    def test_uia_hit_zero_vision_calls_destructive_gate_and_dry_run(self) -> None:
        elements = [
            UIAElementSnapshot("Delete File", "Button", (500, 300, 600, 340), False, "foreground"),
        ]
        vision_calls = {"n": 0}

        def count_vision(_t: str) -> dict:
            vision_calls["n"] += 1
            return {"status": "not_found", "matches": [], "locator": "vision"}

        moved: list[tuple[int, int]] = []
        clicked: list[str] = []

        # 1. Destructive UIA target blocked when confirm=False
        gate = cursor_control.screen_cursor(
            target="Delete File",
            action="click",
            confirm=False,
            dry_run=False,
            uia_locator=lambda t: uia_locator.score_and_match_elements(t, elements),
            vision_locator=count_vision,
            mover=lambda x, y: moved.append((x, y)),
            clicker=clicked.append,
            trace_logger=self.trace,
        )
        self.assertIn("confirm=true", gate)
        self.assertEqual(vision_calls["n"], 0)
        self.assertEqual(moved, [])

        # 2. DRY_RUN=True with confirm=True previews without moving/clicking
        dry_out = cursor_control.screen_cursor(
            target="Delete File",
            action="click",
            confirm=True,
            dry_run=True,
            uia_locator=lambda t: uia_locator.score_and_match_elements(t, elements),
            vision_locator=count_vision,
            mover=lambda x, y: moved.append((x, y)),
            clicker=clicked.append,
            trace_logger=self.trace,
        )
        self.assertIn("[DRY RUN]", dry_out)
        self.assertIn("(550, 320)", dry_out)
        self.assertEqual(vision_calls["n"], 0)
        self.assertEqual(moved, [])

        # 3. Live with confirm=True moves & clicks via UIA with 0 vision calls
        live_out = cursor_control.screen_cursor(
            target="Delete File",
            action="click",
            confirm=True,
            dry_run=False,
            uia_locator=lambda t: uia_locator.score_and_match_elements(t, elements),
            vision_locator=count_vision,
            mover=lambda x, y: moved.append((x, y)),
            clicker=clicked.append,
            window_reader=lambda: {"title": "App", "process": "app.exe", "app_hint": ""},
            settle_secs=0.0,
            trace_logger=self.trace,
        )
        self.assertIn("Clicked 'Delete File'", live_out)
        self.assertEqual(vision_calls["n"], 0)
        self.assertEqual(moved, [(550, 320)])
        self.assertEqual(clicked, ["click"])

    def test_vision_fallback_runs_only_when_uia_not_found_and_logs_locator(self) -> None:
        vision_calls = {"n": 0}

        def fake_vision(t: str) -> dict:
            vision_calls["n"] += 1
            return {
                "status": "found",
                "matches": [{"label": "Play Canvas Icon", "x": 640, "y": 360, "risk": "safe"}],
                "reason": "Found via vision.",
                "locator": "vision",
            }

        out = cursor_control.screen_cursor(
            target="Play Canvas Icon",
            action="move",
            dry_run=True,
            uia_locator=lambda t: {"status": "not_found", "matches": [], "reason": "none", "locator": "uia"},
            vision_locator=fake_vision,
            trace_logger=self.trace,
        )
        self.assertEqual(vision_calls["n"], 1)
        self.assertIn("[DRY RUN] Would move cursor to 'Play Canvas Icon' at (640, 360).", out)
        events = [e for e in self._read_trace_events() if e.get("event") == "cursor_locate"]
        self.assertEqual(events[-1]["locator"], "vision")
        self.assertEqual(events[-1]["status"], "found")

    # --- Safeguard 2 & 3: COM RPC_E_CHANGED_MODE safety ---

    def test_com_thread_scope_treats_rpc_e_changed_mode_as_non_fatal(self) -> None:
        fake_ole32 = MagicMock()
        # Return RPC_E_CHANGED_MODE (signed 32-bit representation of 0x80010106)
        fake_ole32.CoInitializeEx.return_value = -2147417850
        with uia_locator._ComThreadScope(ole32=fake_ole32) as scope:
            self.assertEqual(scope.hresult & 0xFFFFFFFF, 0x80010106)
        # Must NOT call CoUninitialize when RPC_E_CHANGED_MODE was returned
        fake_ole32.CoUninitialize.assert_not_called()

        # S_OK (0) MUST call CoUninitialize on exit
        fake_ole32.reset_mock()
        fake_ole32.CoInitializeEx.return_value = 0
        with uia_locator._ComThreadScope(ole32=fake_ole32):
            pass
        fake_ole32.CoUninitialize.assert_called_once()

    # --- Safeguard 4: GEMINI_CURSOR_MODEL quota isolation & deduplicated fallback ---

    def test_locate_screen_target_uses_cursor_model_and_deduplicates_429_retries(self) -> None:
        called_urls: list[str] = []

        def fake_post(url: str, *, headers=None, json=None, timeout=None):
            called_urls.append(url)
            resp = MagicMock()
            http_err = requests.HTTPError("429")
            err_resp = MagicMock()
            err_resp.status_code = 429
            http_err.response = err_resp
            resp.raise_for_status.side_effect = http_err
            return resp

        with patch.dict("os.environ", {"GEMINI_CURSOR_MODEL": "gemini-3.5-flash-lite"}), patch(
            "jarvis.pc.vision_tools.requests.post", side_effect=fake_post
        ):
            res = vision_tools.locate_screen_target(
                "canvas button",
                screen_capturer=lambda: (b"\xff\xd8fakejpg", "image/jpeg", 1920, 1080),
                api_key="fake-key",
            )

        self.assertEqual(res["status"], "error")
        self.assertEqual(res["locator"], "vision")
        # Deduplicated: gemini-3.5-flash-lite is called ONCE, never retried twice!
        self.assertEqual(len(called_urls), 1)
        self.assertIn("gemini-3.5-flash-lite", called_urls[0])

    def test_tool_count_stays_21_and_daily_excludes_screen_cursor(self) -> None:
        mem = JarvisMemory(self.tmp_dir / "mem.db")
        try:
            t_all = create_client_tools(mem, trace_logger=self.trace, dry_run=True, mode="all", text_mode=True)
            t_daily = create_client_tools(mem, trace_logger=self.trace, dry_run=True, mode="daily", text_mode=True)
            try:
                from evals import DAILY_ONLY_TOOLS, PC_ONLY_TOOLS, SHARED_TOOLS

                self.assertEqual(set(t_all.tools.keys()), DAILY_ONLY_TOOLS | PC_ONLY_TOOLS | SHARED_TOOLS)
                self.assertNotIn("screen_cursor", t_daily.tools)
                self.assertIn("screen_cursor", t_all.tools)
            finally:
                t_all.stop()
                t_daily.stop()
        finally:
            mem.close()

    def test_uia_skips_containers_bypasses_visual_queries_and_prefers_foreground(self) -> None:
        from jarvis.pc.cursor_control import screen_cursor
        from jarvis.pc.uia_locator import score_and_match_elements

        # 1. Visual/ordinal query ("first video result ...") bypasses UIA so Vision handles YouTube DOM
        elements = [
            UIAElementSnapshot("(38) paaro by aditya rikhari - YouTube", "TabItem", (10, 10, 260, 42), source_root="foreground"),
            UIAElementSnapshot("(38) paaro by aditya rikhari - YouTube", "Document", (0, 80, 1920, 1080), source_root="foreground"),
            UIAElementSnapshot("(38) paaro by aditya rikhari - YouTube - Google Chrome", "Window", (0, 0, 1920, 1080), source_root="foreground"),
        ]
        res_visual = score_and_match_elements("first video result Paaro Aditya Rikhari", elements)
        self.assertEqual(res_visual["status"], "not_found")

        # 2. Foreground Chrome button dominates over desktop shortcut with the same name
        profile_elems = [
            UIAElementSnapshot("Abhijith - Chrome", "ListItem", (30, 100, 110, 180), source_root="desktop"),
            UIAElementSnapshot("Open Abhijith profile", "Button", (400, 300, 560, 380), source_root="foreground"),
        ]
        res_fg = score_and_match_elements(
            "Abhijith",
            profile_elems,
            desktop_visibility_checker=lambda _x, _y: True,
        )
        self.assertEqual(res_fg["status"], "found")
        self.assertEqual(res_fg["matches"][0]["source"], "foreground")
        self.assertEqual(res_fg["matches"][0]["label"], "Open Abhijith profile")

        # 3. Duplicate 'Close' buttons are capped to 3 and given distinct display labels
        close_elems = [
            UIAElementSnapshot("Close", "Button", (200 + i * 220, 10, 224 + i * 220, 34), source_root="foreground")
            for i in range(5)
        ]
        res_close = score_and_match_elements("Close", close_elems)
        self.assertEqual(res_close["status"], "ambiguous")
        self.assertEqual(len(res_close["matches"]), 3)
        disp = [m["display_label"] for m in res_close["matches"]]
        self.assertEqual(len(set(disp)), 3)

        # 4. Direct coordinate-backed execution skips UIA/Vision completely
        moved: list[tuple[int, int]] = []
        clicked: list[str] = []
        out = screen_cursor(
            target="Close (Button, top-right)",
            action="click",
            x=1890,
            y=18,
            dry_run=False,
            uia_locator=lambda _t: (_ for _ in ()).throw(AssertionError("should not call UIA")),
            vision_locator=lambda _t: (_ for _ in ()).throw(AssertionError("should not call Vision")),
            mover=lambda mx, my: moved.append((mx, my)),
            clicker=lambda act: clicked.append(act),
            window_reader=lambda: {"title": "Chrome", "process": "chrome.exe", "app_hint": "chrome"},
            settle_secs=0.0,
        )
        self.assertEqual(moved, [(1890, 18)])
        self.assertEqual(clicked, ["click"])
        self.assertIn("Clicked 'Close (Button, top-right)'", out)

    def test_uia_spatial_hints_disambiguate_duplicate_close_buttons(self) -> None:
        from jarvis.pc.uia_locator import score_and_match_elements

        chrome_closes = [
            UIAElementSnapshot("Close", "Button", (210, 8, 226, 24), source_root="foreground"),    # top-left (tab 1)
            UIAElementSnapshot("Close", "Button", (680, 8, 696, 24), source_root="foreground"),    # top-center (tab 2)
            UIAElementSnapshot("Close", "Button", (1870, 0, 1920, 32), source_root="foreground"),  # top-right (window X)
        ]

        # Natural spatial phrasing resolves directly to top-right window Close button
        res_natural = score_and_match_elements(
            "the close button (X) at the top right corner of the Chrome window",
            chrome_closes,
        )
        self.assertEqual(res_natural["status"], "found")
        self.assertEqual(res_natural["matches"][0]["x"], 1895)
        self.assertEqual(res_natural["matches"][0]["y"], 16)

        # Passing back UIA's own formatted display_label resolves unambiguously
        res_label = score_and_match_elements("Close (Button, top-right)", chrome_closes)
        self.assertEqual(res_label["status"], "found")
        self.assertEqual(res_label["matches"][0]["x"], 1895)

        # Bare 'Close' with no spatial hint stays ambiguous
        res_bare = score_and_match_elements("Close", chrome_closes)
        self.assertEqual(res_bare["status"], "ambiguous")


if __name__ == "__main__":
    unittest.main()
