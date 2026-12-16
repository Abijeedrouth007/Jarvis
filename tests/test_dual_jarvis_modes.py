import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.core import tools as tools_mod
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from voice_assistant import (
    build_arg_parser,
    build_conversation_config,
    parse_text_command,
    resolve_agent_id,
    run_wake_loop,
)
from jarvis.channels.wake_word import InactivityWatchdog


class TestDualJarvisModes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.json"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_tool_isolation_by_mode(self) -> None:
        daily_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="daily")
        pc_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="pc")
        all_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="all")
        try:
            daily_names = set(daily_tools.tools.keys())
            pc_names = set(pc_tools.tools.keys())
            all_names = set(all_tools.tools.keys())

            from evals import DAILY_ONLY_TOOLS, PC_ONLY_TOOLS, SHARED_TOOLS

            self.assertEqual(daily_names, DAILY_ONLY_TOOLS | SHARED_TOOLS)
            self.assertEqual(pc_names, PC_ONLY_TOOLS | SHARED_TOOLS)
            self.assertEqual(all_names, DAILY_ONLY_TOOLS | PC_ONLY_TOOLS | SHARED_TOOLS)

            # Daily mode has zero PC/vision/cursor tools
            for pc_only in (
                "open_target",
                "pc_control",
                "read_clipboard",
                "ask_screen",
                "screen_cursor",
                "handoff_gemini_task",
            ):
                self.assertNotIn(pc_only, daily_names)
                self.assertIn(pc_only, pc_names)
                self.assertIn(pc_only, all_names)

            # PC mode has zero Daily note/task/calendar/search tools
            for daily_only in ("manage_notes", "manage_tasks", "manage_calendar", "web_search", "get_weather"):
                self.assertNotIn(daily_only, pc_names)
                self.assertIn(daily_only, daily_names)

            # Shared tools appear in both
            for shared in ("get_current_time", "set_preference"):
                self.assertIn(shared, daily_names)
                self.assertIn(shared, pc_names)
        finally:
            daily_tools.stop()
            pc_tools.stop()
            all_tools.stop()

    def test_invalid_mode_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            create_client_tools(self.memory, mode="invalid")

    def test_set_preference_namespace_guard_in_daily_mode(self) -> None:
        daily_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="daily")
        pc_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="pc")
        try:
            # Daily mode allows normal preferences
            ok = asyncio.run(daily_tools.handle("set_preference", {"key": "city", "value": "Hyderabad"}))
            self.assertIn("Saved preference city = Hyderabad.", ok)

            # Daily mode blocks PC shortcut namespaces
            for blocked_key in ("app.ide", "folder.work", "site.docs", "coding_app"):
                res = asyncio.run(
                    daily_tools.handle("set_preference", {"key": blocked_key, "value": "evil"})
                )
                self.assertIn("blocked in daily mode", res)
                self.assertEqual(self.memory.get_preference(blocked_key, ""), "")

            # PC mode allows PC shortcut namespaces
            pc_ok = asyncio.run(
                pc_tools.handle("set_preference", {"key": "site.docs", "value": "https://docs.python.org"})
            )
            self.assertIn("Saved preference site.docs", pc_ok)
            self.assertEqual(self.memory.get_preference("site.docs"), "https://docs.python.org")

            # Verify mode is recorded in trace.jsonl
            lines = self.trace_path.read_text(encoding="utf-8").strip().splitlines()
            last_entry = json.loads(lines[-1])
            self.assertEqual(last_entry["mode"], "pc")
        finally:
            daily_tools.stop()
            pc_tools.stop()

    def test_memory_mtime_auto_reload_across_instances(self) -> None:
        with JarvisMemory(self.mem_path) as daily_mem, JarvisMemory(self.mem_path) as pc_mem:
            daily_mem.set_preference("city", "Hyderabad")
            time.sleep(0.02)
            pc_mem.set_preference("site.docs", "https://docs.python.org")

            self.assertEqual(daily_mem.get_preference("site.docs"), "https://docs.python.org")
            self.assertEqual(pc_mem.get_preference("city"), "Hyderabad")

    def test_mode_specific_prompts_and_agent_id_resolution(self) -> None:
        self.memory.save_note("Secret personal note")
        self.memory.set_preference("site.docs", "https://docs.python.org")

        daily_prompt = build_conversation_config(self.memory, mode="daily").conversation_config_override[
            "agent"
        ]["prompt"]["prompt"]
        pc_prompt = build_conversation_config(self.memory, mode="pc").conversation_config_override[
            "agent"
        ]["prompt"]["prompt"]

        self.assertIn("Daily Assistant", daily_prompt)
        self.assertNotIn("open_target", daily_prompt)
        self.assertNotIn("read_clipboard", daily_prompt)
        self.assertNotIn("ask_screen", daily_prompt)
        self.assertNotIn("screen_cursor", daily_prompt)
        self.assertNotIn("handoff_gemini_task", daily_prompt)
        self.assertIn("Secret personal note", daily_prompt)

        self.assertIn("PC Controller", pc_prompt)
        self.assertIn("open_target", pc_prompt)
        self.assertIn("read_clipboard", pc_prompt)
        self.assertIn("ask_screen", pc_prompt)
        self.assertIn("screen_cursor", pc_prompt)
        self.assertIn("handoff_gemini_task", pc_prompt)
        self.assertIn("never ask 'What's next?'", pc_prompt)
        self.assertIn("site.docs", pc_prompt)
        self.assertNotIn("Secret personal note", pc_prompt)

        with patch.dict(
            os.environ,
            {
                "AGENT_ID": "agent_default",
                "ELEVENLABS_PC_AGENT_ID": "agent_pc_only",
            },
            clear=True,
        ):
            self.assertEqual(resolve_agent_id("pc"), "agent_pc_only")
            self.assertEqual(resolve_agent_id("daily"), "agent_default")
            self.assertEqual(resolve_agent_id("all"), "agent_default")

        with patch.dict(os.environ, {"ELEVENLABS_AGENT_ID": "agent_fallback"}, clear=True):
            self.assertEqual(resolve_agent_id("pc"), "agent_fallback")

    def test_parse_text_command_vision_shortcuts_and_fast_path_fallback(self) -> None:
        self.assertEqual(parse_text_command("clip"), ("read_clipboard", {}))
        self.assertEqual(
            parse_text_command("debugclip why did this fail"),
            ("read_clipboard", {"debug": True, "question": "why did this fail"}),
        )
        self.assertEqual(
            parse_text_command("screen"),
            ("ask_screen", {"question": "What is on my screen?"}),
        )
        self.assertEqual(
            parse_text_command("screen what error is shown"),
            ("ask_screen", {"question": "what error is shown"}),
        )
        # Natural-English fallback via fast_path
        self.assertEqual(
            parse_text_command("Jarvis, what time is it?"),
            ("get_current_time", {}),
        )
        self.assertEqual(
            parse_text_command("Hey Jarvis, debug my clipboard"),
            ("read_clipboard", {"debug": True}),
        )
        self.assertEqual(
            parse_text_command("what's on my screen?"),
            ("ask_screen", {"question": "What is on my screen?"}),
        )
        self.assertIsNone(parse_text_command("can you explain quantum mechanics in detail?"))

    def test_vision_tools_registered_and_invokable_offline(self) -> None:
        pc_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="pc")
        try:
            with (
                patch.object(tools_mod, "vision_read_clipboard", return_value="Clipboard text: hello") as m_read,
                patch.object(tools_mod, "vision_debug_clipboard", return_value="Mocked debug fix") as m_debug,
                patch.object(tools_mod, "vision_ask_screen", return_value="[DRY RUN] Would capture screen") as m_screen,
            ):
                r1 = asyncio.run(pc_tools.handle("read_clipboard", {}))
                self.assertEqual(r1, "Clipboard text: hello")
                m_read.assert_called_once_with()

                r2 = asyncio.run(pc_tools.handle("read_clipboard", {"debug": True, "question": "fix this"}))
                self.assertEqual(r2, "Mocked debug fix")
                m_debug.assert_called_once_with(question="fix this")

                r3 = asyncio.run(pc_tools.handle("read_clipboard", {"question": "what is this?"}))
                self.assertEqual(r3, "Mocked debug fix")

                r4 = asyncio.run(pc_tools.handle("ask_screen", {}))
                self.assertIn("[DRY RUN]", r4)
                m_screen.assert_called_once_with(question="What is on my screen?", dry_run=True)
        finally:
            pc_tools.stop()

    def test_parse_text_command_cursor_shortcuts(self) -> None:
        self.assertEqual(
            parse_text_command("cursor Chrome icon"),
            ("screen_cursor", {"target": "Chrome icon", "action": "click"}),
        )
        self.assertEqual(
            parse_text_command("cursor Delete button confirm"),
            ("screen_cursor", {"target": "Delete button", "action": "click", "confirm": True}),
        )
        self.assertEqual(
            parse_text_command("dblclick Desktop folder"),
            ("screen_cursor", {"target": "Desktop folder", "action": "double_click"}),
        )
        self.assertEqual(
            parse_text_command("rclick Recycle Bin"),
            ("screen_cursor", {"target": "Recycle Bin", "action": "right_click"}),
        )
        self.assertEqual(
            parse_text_command("hover Settings gear"),
            ("screen_cursor", {"target": "Settings gear", "action": "move"}),
        )
        self.assertEqual(
            parse_text_command("scroll up"),
            ("screen_cursor", {"action": "scroll_up"}),
        )
        self.assertEqual(
            parse_text_command("scroll down"),
            ("screen_cursor", {"action": "scroll_down"}),
        )
        self.assertEqual(
            parse_text_command("scroll down terminal window"),
            ("screen_cursor", {"action": "scroll_down", "target": "terminal window"}),
        )
        with self.assertRaises(ValueError):
            parse_text_command("scroll sideways")
        # Gemini Task Mode CLI shortcuts
        self.assertEqual(
            parse_text_command("gtask Summarize my unread emails every morning"),
            ("handoff_gemini_task", {"goal": "Summarize my unread emails every morning", "confirm": False}),
        )
        self.assertEqual(
            parse_text_command("gtask confirm Summarize my unread emails every morning"),
            ("handoff_gemini_task", {"goal": "Summarize my unread emails every morning", "confirm": True}),
        )
        self.assertEqual(
            parse_text_command("gtasks"),
            ("handoff_gemini_task", {"action": "list"}),
        )
        self.assertEqual(
            parse_text_command("gtask link 3 gdoc:Morning Brief"),
            (
                "handoff_gemini_task",
                {"action": "link_report", "handoff_id": 3, "report_target": "gdoc:Morning Brief"},
            ),
        )
        self.assertEqual(
            parse_text_command("brief"),
            ("manage_tasks", {"action": "briefing", "include_gemini_report": True}),
        )
        self.assertEqual(
            parse_text_command("schedule today"),
            ("manage_tasks", {"action": "briefing", "include_gemini_report": True}),
        )
        with self.assertRaises(ValueError):
            parse_text_command("gtask")
        with self.assertRaises(ValueError):
            parse_text_command("gtask confirm")
        with self.assertRaises(ValueError):
            parse_text_command("gtask link abc gdoc:Brief")

    def test_cli_wake_flags(self) -> None:
        parser = build_arg_parser()
        defaults = parser.parse_args([])
        self.assertFalse(defaults.wake)
        self.assertEqual(defaults.wake_backend, "auto")
        self.assertEqual(defaults.wake_timeout, 45)

        for backend_choice in ("auto", "vad_gemini", "porcupine", "hotkey"):
            parsed = parser.parse_args(
                ["--wake", "--wake-backend", backend_choice, "--wake-timeout", "60", "--mode", "pc"]
            )
            self.assertTrue(parsed.wake)
            self.assertEqual(parsed.wake_backend, backend_choice)
            self.assertEqual(parsed.wake_timeout, 60)
            self.assertEqual(parsed.mode, "pc")

    def test_create_client_tools_watchdog_hooks_pause_and_resume_even_on_error(self) -> None:
        wd = InactivityWatchdog(timeout=45.0)
        events: list[tuple[str, str, bool]] = []

        def on_start(tool_name: str) -> None:
            wd.pause()
            events.append(("start", tool_name, wd.is_paused))

        def on_end(tool_name: str) -> None:
            wd.resume()
            events.append(("end", tool_name, wd.is_paused))

        pc_tools = create_client_tools(
            self.memory,
            trace_logger=self.trace,
            dry_run=True,
            mode="pc",
            text_mode=True,
            on_tool_start=on_start,
            on_tool_end=on_end,
        )
        try:
            with patch.object(tools_mod, "run_screen_cursor", return_value="[DRY RUN] Would click 'Chrome'") as m_cur:
                res = asyncio.run(pc_tools.handle("screen_cursor", {"target": "Chrome", "action": "click"}))
                self.assertIn("[DRY RUN]", res)
                m_cur.assert_called_once_with(
                    target="Chrome",
                    action="click",
                    confirm=False,
                    text="",
                    refine=False,
                    press_enter=False,
                    dry_run=True,
                    trace_logger=self.trace,
                )

            self.assertFalse(wd.is_paused)
            self.assertEqual(events, [("start", "screen_cursor", True), ("end", "screen_cursor", False)])

            # Verify on_tool_end still fires and resumes watchdog when a tool raises an exception
            events.clear()
            with patch.object(tools_mod, "run_screen_cursor", side_effect=RuntimeError("boom")):
                err_res = asyncio.run(pc_tools.handle("screen_cursor", {"target": "Chrome"}))
                self.assertIn("boom", err_res)
            self.assertFalse(wd.is_paused)
            self.assertEqual(events, [("start", "screen_cursor", True), ("end", "screen_cursor", False)])
        finally:
            pc_tools.stop()

    def test_run_wake_loop_standby_active_standby_cycle(self) -> None:
        order: list[str] = []

        def fake_wait(**_kwargs) -> str:
            order.append("wait")
            return "hotkey"

        def fake_listen_chime(**_kwargs) -> bool:
            order.append("listen_chime")
            return False

        def fake_standby_chime(**_kwargs) -> bool:
            order.append("standby_chime")
            return False

        def fake_session(*, client_tools, watchdog, stop_event, sleep_callback) -> int:
            order.append("session_start")
            self.assertTrue(watchdog.is_running)
            self.assertIn("screen_cursor", client_tools.tools)
            sleep_callback("go to sleep")
            self.assertTrue(stop_event.is_set())
            order.append("session_end")
            return 0

        rc = run_wake_loop(
            memory=self.memory,
            trace_logger=self.trace,
            mode="pc",
            backend="elevenlabs",
            dry_run=True,
            wake_backend="hotkey",
            wake_timeout=45,
            wait_for_wake_fn=fake_wait,
            session_runner=fake_session,
            chime_listening=fake_listen_chime,
            chime_standby=fake_standby_chime,
            max_cycles=1,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(order, ["wait", "listen_chime", "session_start", "session_end", "standby_chime"])


if __name__ == "__main__":
    unittest.main()
