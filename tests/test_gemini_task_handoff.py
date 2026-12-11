import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.channels.gemini_live import BLOCKING_TOOLS, TOOL_SCHEMA_SPECS
from jarvis.core.memory import JarvisMemory
from jarvis.core import tools as tools_mod
from jarvis.core.tools import _should_play_action_chime, create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.pc.cursor_control import CursorAbortedError
from jarvis.pc.gemini_handoff import (
    GEMINI_APP_URL,
    handoff_gemini_task,
    reset_idempotency_cache,
    resolve_auto_submit,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.now += float(secs)


class TestGeminiTaskHandoff(unittest.TestCase):
    def setUp(self) -> None:
        reset_idempotency_cache()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.db"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        reset_idempotency_cache()
        self.memory.close()
        self.tmp_dir.cleanup()

    def _gemini_win(self) -> dict[str, str]:
        return {"process": "chrome.exe", "title": "Google Gemini - Google Chrome", "app_hint": "chrome"}

    def test_confirm_false_preview_zero_side_effects(self) -> None:
        opener = MagicMock()
        win_reader = MagicMock()
        uia_finder = MagicMock()
        vision_verifier = MagicMock()
        clicker = MagicMock()
        paster = MagicMock()

        out = handoff_gemini_task(
            "Summarize my unread newsletters every morning at 8 AM",
            confirm=False,
            dry_run=False,
            memory=self.memory,
            trace_logger=self.trace,
            opener=opener,
            window_reader=win_reader,
            uia_finder=uia_finder,
            vision_verifier=vision_verifier,
            clicker=clicker,
            paster=paster,
        )

        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("Preview Gemini Task", lines[0])
        self.assertIn("confirm=true", lines[1])
        self.assertIn("scheduled=yes", lines[1])
        opener.assert_not_called()
        win_reader.assert_not_called()
        uia_finder.assert_not_called()
        vision_verifier.assert_not_called()
        clicker.assert_not_called()
        paster.assert_not_called()
        self.assertEqual(self.memory.list_gemini_handoffs(), [])

    def test_confirm_true_dry_run_logs_trace_with_zero_side_effects(self) -> None:
        opener = MagicMock()
        paster = MagicMock()
        secret = "sk_" + "live_" + "SUPERSECRET1234567890ABCDEF"

        out = handoff_gemini_task(
            f"Audit API usage with key {secret}",
            confirm=True,
            dry_run=True,
            memory=self.memory,
            trace_logger=self.trace,
            opener=opener,
            paster=paster,
        )

        self.assertIn("[DRY RUN]", out)
        self.assertNotIn(secret, out)
        self.assertIn("[REDACTED:API_KEY]", out)
        opener.assert_not_called()
        paster.assert_not_called()
        self.assertEqual(self.memory.list_gemini_handoffs(), [])

        trace_lines = [json.loads(line) for line in self.trace_path.read_text(encoding="utf-8").splitlines()]
        dry_entries = [e for e in trace_lines if e.get("event") == "gemini_handoff_dry_run"]
        self.assertEqual(len(dry_entries), 1)
        self.assertNotIn(secret, json.dumps(dry_entries[0]))
        self.assertIn("[REDACTED:API_KEY]", dry_entries[0]["prompt_redacted"])

    def test_secret_redaction_before_preview_log_db_and_paste(self) -> None:
        google_key = "AIzaSyD1234567890abcdefghijkLMNOPQRSTUVWX"
        pasted_payloads: list[str] = []

        def fake_paste(text: str, auto_submit: bool, _chk) -> bool:
            pasted_payloads.append(text)
            return False

        # Preview redaction
        preview = handoff_gemini_task(f"Check quota for {google_key}", confirm=False)
        self.assertNotIn(google_key, preview)
        self.assertIn("[REDACTED:GOOGLE_KEY]", preview)

        # Live stage redaction
        clock = _FakeClock()
        out = handoff_gemini_task(
            f"Check quota for {google_key}",
            confirm=True,
            dry_run=False,
            memory=self.memory,
            trace_logger=self.trace,
            opener=lambda url, prof: None,
            window_reader=self._gemini_win,
            uia_finder=lambda _t: {
                "available": True,
                "sign_in_detected": False,
                "task_toggle": {"name": "Task", "x": 200, "y": 300, "is_active": True},
                "prompt_box": {"name": "Ask Gemini", "x": 500, "y": 700},
            },
            clicker=lambda x, y: None,
            paster=fake_paste,
            clock=clock,
            sleeper=clock.sleep,
        )

        self.assertIn("Staged Gemini Task", out)
        self.assertNotIn(google_key, out)
        self.assertEqual(len(pasted_payloads), 1)
        self.assertNotIn(google_key, pasted_payloads[0])
        self.assertIn("[REDACTED:GOOGLE_KEY]", pasted_payloads[0])

        rows = self.memory.list_gemini_handoffs()
        self.assertEqual(len(rows), 1)
        self.assertNotIn(google_key, rows[0]["prompt_redacted"])
        self.assertNotIn(google_key, rows[0]["title"])

    def test_fail_closed_when_foreground_not_gemini(self) -> None:
        clock = _FakeClock()
        paster = MagicMock()
        out = handoff_gemini_task(
            "Prepare weekly AI news digest",
            confirm=True,
            dry_run=False,
            memory=self.memory,
            opener=lambda url, prof: self.assertEqual(url, GEMINI_APP_URL),
            window_reader=lambda: {"process": "notepad.exe", "title": "Untitled - Notepad", "app_hint": "notepad"},
            paster=paster,
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertTrue(out.startswith("Aborted Gemini handoff:"))
        paster.assert_not_called()
        rows = self.memory.list_gemini_handoffs()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "aborted")

    def test_fail_closed_when_sign_in_screen_detected(self) -> None:
        clock = _FakeClock()
        paster = MagicMock()
        out = handoff_gemini_task(
            "Check my Drive files",
            confirm=True,
            dry_run=False,
            memory=self.memory,
            opener=lambda url, prof: None,
            window_reader=lambda: {"process": "chrome.exe", "title": "Sign in - Google Accounts", "app_hint": "chrome"},
            paster=paster,
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertIn("Aborted", out)
        self.assertIn("Sign-in", out)
        paster.assert_not_called()

    def test_fail_closed_when_focus_shifts_mid_handoff(self) -> None:
        clock = _FakeClock()
        paster = MagicMock()
        # First call (wait loop): Gemini. Second call (before paste): Notepad!
        wins = iter(
            [
                self._gemini_win(),
                {"process": "notepad.exe", "title": "Notepad", "app_hint": "notepad"},
            ]
        )
        out = handoff_gemini_task(
            "Summarize quarterly docs",
            confirm=True,
            dry_run=False,
            memory=self.memory,
            opener=lambda url, prof: None,
            window_reader=lambda: next(wins),
            uia_finder=lambda _t: {
                "available": True,
                "sign_in_detected": False,
                "task_toggle": {"name": "Task", "x": 150, "y": 250, "is_active": True},
                "prompt_box": {"name": "Ask Gemini", "x": 500, "y": 700},
            },
            clicker=lambda x, y: None,
            paster=paster,
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertIn("Aborted Gemini handoff: Focus shifted before paste", out)
        paster.assert_not_called()

    def test_fail_closed_when_both_uia_and_vision_fail_task_mode(self) -> None:
        clock = _FakeClock()
        paster = MagicMock()
        out = handoff_gemini_task(
            "Track flight prices daily",
            confirm=True,
            dry_run=False,
            memory=self.memory,
            opener=lambda url, prof: None,
            window_reader=self._gemini_win,
            uia_finder=lambda _t: {"available": False, "task_toggle": None, "prompt_box": None, "sign_in_detected": False},
            vision_verifier=lambda _t: {"available": True, "is_sign_in_screen": False, "task_mode_active": False, "task_toggle": None, "prompt_box": None},
            paster=paster,
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertIn("Aborted Gemini handoff: Could not confirm Gemini Task Mode", out)
        paster.assert_not_called()

    def test_physical_mouse_override_aborts_cleanly(self) -> None:
        clock = _FakeClock()
        paster = MagicMock()

        def aborting_click(_x: int, _y: int) -> None:
            raise CursorAbortedError("Mouse moved manually during cursor glide.")

        out = handoff_gemini_task(
            "Create recurring reminder brief",
            confirm=True,
            dry_run=False,
            memory=self.memory,
            opener=lambda url, prof: None,
            window_reader=self._gemini_win,
            uia_finder=lambda _t: {
                "available": True,
                "sign_in_detected": False,
                "task_toggle": {"name": "Task", "x": 200, "y": 300, "is_active": False},
                "prompt_box": {"name": "Ask Gemini", "x": 500, "y": 700},
            },
            clicker=aborting_click,
            paster=paster,
            clock=clock,
            sleeper=clock.sleep,
        )
        self.assertIn("Physical mouse override", out)
        paster.assert_not_called()

    def test_uia_to_vision_fallback_succeeds_when_uia_unavailable(self) -> None:
        clock = _FakeClock()
        clicks: list[tuple[int, int]] = []
        pasted: list[tuple[str, bool]] = []
        vision_calls = {"n": 0}

        def fake_vision(_timeout: float) -> dict:
            vision_calls["n"] += 1
            if vision_calls["n"] == 1:
                return {
                    "available": True,
                    "is_sign_in_screen": False,
                    "task_mode_active": False,
                    "task_toggle": {"x": 210, "y": 620},
                    "prompt_box": {"x": 540, "y": 720},
                }
            return {
                "available": True,
                "is_sign_in_screen": False,
                "task_mode_active": True,
                "task_toggle": {"x": 210, "y": 620},
                "prompt_box": {"x": 540, "y": 720},
            }

        def fake_paste(text: str, auto_submit: bool, _chk) -> bool:
            pasted.append((text, auto_submit))
            return auto_submit

        out = handoff_gemini_task(
            "Monitor AI papers weekly",
            confirm=True,
            dry_run=False,
            memory=self.memory,
            opener=lambda url, prof: None,
            window_reader=self._gemini_win,
            uia_finder=lambda _t: {"available": False, "task_toggle": None, "prompt_box": None, "sign_in_detected": False},
            vision_verifier=fake_vision,
            clicker=lambda x, y: clicks.append((x, y)),
            paster=fake_paste,
            clock=clock,
            sleeper=clock.sleep,
        )

        self.assertIn("Staged Gemini Task", out)
        self.assertIn("via VISION", out)
        self.assertEqual(vision_calls["n"], 2)
        self.assertEqual(clicks, [(210, 620), (540, 720)])
        self.assertEqual(len(pasted), 1)
        self.assertFalse(pasted[0][1])

    def test_tainted_hard_forces_auto_submit_false_even_when_env_true(self) -> None:
        with patch.dict(os.environ, {"JARVIS_GEMINI_AUTO_SUBMIT": "true"}):
            self.assertTrue(resolve_auto_submit(requested=True, tainted=False))
            self.assertFalse(resolve_auto_submit(requested=True, tainted=True))
            self.assertFalse(resolve_auto_submit(requested=None, tainted=True))

            clock = _FakeClock()
            seen_auto_submit: list[bool] = []

            def fake_paste(text: str, auto_submit: bool, _chk) -> bool:
                seen_auto_submit.append(auto_submit)
                return auto_submit

            out = handoff_gemini_task(
                "Process untrusted clipboard snippet",
                confirm=True,
                tainted=True,
                auto_submit=True,
                dry_run=False,
                memory=self.memory,
                opener=lambda url, prof: None,
                window_reader=self._gemini_win,
                uia_finder=lambda _t: {
                    "available": True,
                    "sign_in_detected": False,
                    "task_toggle": {"name": "Task", "x": 100, "y": 200, "is_active": True},
                    "prompt_box": {"name": "Ask Gemini", "x": 400, "y": 600},
                },
                clicker=lambda x, y: None,
                paster=fake_paste,
                clock=clock,
                sleeper=clock.sleep,
            )

            self.assertIn("Staged Gemini Task", out)
            self.assertEqual(seen_auto_submit, [False])
            rows = self.memory.list_gemini_handoffs()
            self.assertEqual(rows[0]["status"], "staged")

    def test_idempotency_30s_guard_and_14s_timeout_and_sqlite_persistence(self) -> None:
        # Create a System-2 task plan to verify nullable plan_id FK linkage
        plan = self.memory.create_task_plan("Daily research workflow", mode="pc")
        clock = _FakeClock(start=2000.0)
        store: dict[str, float] = {}
        paste_count = {"n": 0}

        def fake_paste(_text: str, _sub: bool, _chk) -> bool:
            paste_count["n"] += 1
            return False

        common_kwargs = dict(
            goal="Compile daily tech briefing at 9 AM",
            report_target="daily_report",
            plan_id=plan["id"],
            confirm=True,
            dry_run=False,
            memory=self.memory,
            opener=lambda url, prof: None,
            window_reader=self._gemini_win,
            uia_finder=lambda _t: {
                "available": True,
                "sign_in_detected": False,
                "task_toggle": {"name": "Task", "x": 100, "y": 200, "is_active": True},
                "prompt_box": {"name": "Ask Gemini", "x": 400, "y": 600},
            },
            clicker=lambda x, y: None,
            paster=fake_paste,
            clock=clock,
            sleeper=clock.sleep,
            idempotency_store=store,
        )

        r1 = handoff_gemini_task(**common_kwargs)
        self.assertIn("Staged Gemini Task #1", r1)
        self.assertEqual(paste_count["n"], 1)

        # Rapid duplicate within 30s -> blocked!
        clock.now += 5.0
        r2 = handoff_gemini_task(**common_kwargs)
        self.assertIn("Blocked duplicate Gemini handoff", r2)
        self.assertEqual(paste_count["n"], 1)

        # After 30s -> allowed again
        clock.now += 26.0
        r3 = handoff_gemini_task(**common_kwargs)
        self.assertIn("Staged Gemini Task #2", r3)
        self.assertEqual(paste_count["n"], 2)

        # Verify SQLite persistence & timezone-aware ISO created_at
        rows = self.memory.list_gemini_handoffs()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["plan_id"], plan["id"])
        self.assertTrue(rows[0]["is_scheduled"])
        self.assertEqual(rows[0]["report_target"], "daily_report")
        self.assertEqual(rows[0]["status"], "staged")
        parsed_dt = datetime.fromisoformat(rows[0]["created_at"])
        self.assertIsNotNone(parsed_dt.tzinfo, "created_at must be timezone-aware ISO")

        # Verify list action
        listed = handoff_gemini_task(action="list", memory=self.memory)
        self.assertIn("Gemini handoffs:", listed)
        self.assertIn("#2 [staged] [scheduled]", listed)

        # Verify 14s timeout abort
        slow_clock = _FakeClock(start=5000.0)

        def slow_uia(_budget: float) -> dict:
            slow_clock.now += 15.0
            return {"available": False, "task_toggle": None, "prompt_box": None, "sign_in_detected": False}

        timeout_res = handoff_gemini_task(
            "Timeout test task",
            confirm=True,
            dry_run=False,
            memory=self.memory,
            opener=lambda url, prof: None,
            window_reader=self._gemini_win,
            uia_finder=slow_uia,
            paster=MagicMock(),
            clock=slow_clock,
            sleeper=slow_clock.sleep,
            idempotency_store={},
        )
        self.assertIn("Timed out (14s limit)", timeout_res)

    def test_pattern_a_isolation_live_blocking_and_chime_rules(self) -> None:
        self.assertIn("handoff_gemini_task", BLOCKING_TOOLS)
        self.assertIn("handoff_gemini_task", TOOL_SCHEMA_SPECS)

        daily_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="daily")
        pc_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="pc")
        try:
            self.assertNotIn("handoff_gemini_task", daily_tools.tools)
            self.assertIn("handoff_gemini_task", pc_tools.tools)

            with self.assertRaises(Exception):
                asyncio.run(daily_tools.handle("handoff_gemini_task", {"goal": "Run digest", "confirm": True}))

            res = asyncio.run(pc_tools.handle("handoff_gemini_task", {"goal": "Run digest", "confirm": False}))
            self.assertIn("Preview Gemini Task", res)
        finally:
            daily_tools.stop()
            pc_tools.stop()

        # Action chime rules: skip on preview, list, dry_run; play on live stage
        self.assertFalse(
            _should_play_action_chime(
                name="handoff_gemini_task",
                domain="pc",
                params={"goal": "x", "confirm": False},
                result="Preview Gemini Task (stage-only): x\nCall again with confirm=true.",
                dry_run=False,
            )
        )
        self.assertFalse(
            _should_play_action_chime(
                name="handoff_gemini_task",
                domain="pc",
                params={"action": "list"},
                result="Gemini handoffs: #1 [staged]: x",
                dry_run=False,
            )
        )
        self.assertTrue(
            _should_play_action_chime(
                name="handoff_gemini_task",
                domain="pc",
                params={"goal": "x", "confirm": True},
                result="Staged Gemini Task #1 (x) in Task Mode via UIA.",
                dry_run=False,
            )
        )


if __name__ == "__main__":
    unittest.main()
