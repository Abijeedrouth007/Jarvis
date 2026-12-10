import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.core import tools as tools_mod
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
import voice_assistant as va_mod
from voice_assistant import build_conversation_config


class TestStarkPromptAndCues(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.json"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def _get_prompt(self, mode: str) -> str:
        cfg = build_conversation_config(self.memory, mode=mode)
        return cfg.conversation_config_override["agent"]["prompt"]["prompt"]

    def test_stark_brevity_and_security_invariants_across_all_modes(self) -> None:
        self.memory.save_note("Private diary entry")
        self.memory.add_task("Buy groceries")
        self.memory.set_preference("site.docs", "https://docs.python.org")

        daily_prompt = self._get_prompt("daily")
        pc_prompt = self._get_prompt("pc")
        all_prompt = self._get_prompt("all")

        # Shared Stark-lab brevity and sparing "Sir." guidance across all 3 modes
        for label, prompt in (("daily", daily_prompt), ("pc", pc_prompt), ("all", all_prompt)):
            with self.subTest(mode=label):
                self.assertIn("Stark-lab brevity", prompt)
                self.assertIn("Certainly!", prompt)
                self.assertIn("I would be happy to help", prompt)
                self.assertIn("2-6 words", prompt)
                self.assertIn("Sir.", prompt)
                self.assertIn("sparingly", prompt)
                self.assertIn("CRITICAL RULE", prompt)
                self.assertIn("confirm=false", prompt)
                self.assertIn("confirm=true", prompt)

        # Daily mode Pattern A isolation & rules
        self.assertIn("Daily Assistant", daily_prompt)
        self.assertNotIn("open_target", daily_prompt)
        self.assertNotIn("read_clipboard", daily_prompt)
        self.assertNotIn("ask_screen", daily_prompt)
        self.assertIn("manage_calendar", daily_prompt)
        self.assertIn("Never save live weather or live web search results into permanent memory", daily_prompt)
        self.assertIn("Private diary entry", daily_prompt)

        # PC mode Pattern A isolation, active-window guidance, & rules
        self.assertIn("PC Controller", pc_prompt)
        self.assertIn("open_target", pc_prompt)
        self.assertIn("read_clipboard", pc_prompt)
        self.assertIn("ask_screen", pc_prompt)
        self.assertIn("active window context", pc_prompt)
        self.assertIn("Why is this failing?", pc_prompt)
        self.assertIn("Check this", pc_prompt)
        self.assertIn("site.docs", pc_prompt)
        self.assertIn("lock_screen", pc_prompt)
        self.assertNotIn("Private diary entry", pc_prompt)
        self.assertNotIn("Buy groceries", pc_prompt)

        # All mode retains both domains + active-window guidance + permanent memory rule
        self.assertIn("active window context", all_prompt)
        self.assertIn("manage_calendar", all_prompt)
        self.assertIn("lock_screen", all_prompt)
        self.assertIn("Never save live weather or live web search results into permanent memory", all_prompt)

    def test_client_tool_count_is_21(self) -> None:
        all_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="all")
        try:
            from evals import DAILY_ONLY_TOOLS, PC_ONLY_TOOLS, SHARED_TOOLS

            self.assertEqual(set(all_tools.tools.keys()), DAILY_ONLY_TOOLS | PC_ONLY_TOOLS | SHARED_TOOLS)
        finally:
            all_tools.stop()

    def test_action_chime_plays_on_live_pc_actions_only(self) -> None:
        live_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=False, mode="all")
        try:
            with (
                patch.object(tools_mod, "play_action_chime", return_value=True) as m_chime,
                patch.object(tools_mod, "pc_open_app", return_value="Opened app 'notepad'."),
                patch.object(tools_mod, "run_pc_control", side_effect=[
                    "Muted system audio.",
                    "Set system volume to 30%.",
                ]),
            ):
                r1 = asyncio.run(live_tools.handle("open_app", {"app_name": "notepad"}))
                self.assertEqual(r1, "Opened app 'notepad'.")
                self.assertEqual(m_chime.call_count, 1)
                m_chime.assert_called_with(dry_run=False, text_mode=False)

                r2 = asyncio.run(live_tools.handle("pc_control", {"action": "mute"}))
                self.assertEqual(r2, "Muted system audio.")
                self.assertEqual(m_chime.call_count, 2)

                r3 = asyncio.run(live_tools.handle("pc_control", {"action": "set_volume", "level": 30}))
                self.assertEqual(r3, "Set system volume to 30%.")
                self.assertEqual(m_chime.call_count, 3)
        finally:
            live_tools.stop()

    def test_action_chime_suppressed_for_dry_run_daily_status_and_blocked(self) -> None:
        # 1. Dry-run PC actions must NOT play chime
        dry_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="all")
        try:
            with (
                patch.object(tools_mod, "play_action_chime", return_value=True) as m_chime,
                patch.object(tools_mod, "pc_open_app", return_value="[DRY RUN] Would open app 'notepad'."),
            ):
                asyncio.run(dry_tools.handle("open_app", {"app_name": "notepad"}))
                m_chime.assert_not_called()
        finally:
            dry_tools.stop()

        # 2. Live daily/shared tools, read-only pc_control status, confirmation gates, and errors must NOT play chime
        live_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=False, mode="all")
        try:
            with patch.object(tools_mod, "play_action_chime", return_value=True) as m_chime:
                # Daily tool
                asyncio.run(live_tools.handle("save_note", {"content": "Test note"}))
                # Shared tool
                asyncio.run(live_tools.handle("get_current_time", {}))
                # Read-only PC status
                with patch.object(tools_mod, "run_pc_control", return_value="System status: CPU 12%."):
                    asyncio.run(live_tools.handle("pc_control", {"action": "status"}))
                # Confirmation-gated lock_screen (confirm=False) using real pc_control return text
                lock_res = asyncio.run(live_tools.handle("pc_control", {"action": "lock_screen", "confirm": False}))
                self.assertIn("confirm=true", lock_res)
                # Confirmation-gated high volume (confirm=False)
                vol_res = asyncio.run(
                    live_tools.handle("pc_control", {"action": "set_volume", "level": 95, "confirm": False})
                )
                self.assertIn("confirm=true", vol_res)
                # Tool exception
                with patch.object(tools_mod, "pc_open_app", side_effect=RuntimeError("boom")):
                    err_res = asyncio.run(live_tools.handle("open_app", {"app_name": "notepad"}))
                    self.assertIn("Sorry, I ran into an error", err_res)

                m_chime.assert_not_called()
        finally:
            live_tools.stop()

    def test_listening_chime_in_voice_mode_and_skipped_in_text_mode(self) -> None:
        # --text mode must NEVER call play_listening_chime
        with (
            patch.object(va_mod, "play_listening_chime", return_value=True) as m_listen,
            patch.object(va_mod, "run_text_dev_mode") as m_text_loop,
            patch.object(va_mod, "MEMORY_PATH", self.mem_path),
            patch.object(va_mod, "TRACE_PATH", self.trace_path),
        ):
            va_mod.main(["--text", "--live", "--mode", "pc"])
            m_text_loop.assert_called_once()
            m_listen.assert_not_called()

        # Live voice mode calls play_listening_chime BEFORE conversation.start_session()
        call_order: list[str] = []
        mock_conv = MagicMock()
        mock_conv.start_session.side_effect = lambda: call_order.append("start_session")

        def _fake_listen(*, dry_run: bool = False, text_mode: bool = False) -> bool:
            call_order.append(f"listen(dry_run={dry_run},text_mode={text_mode})")
            return True

        with (
            patch.object(va_mod, "load_dotenv"),
            patch.object(va_mod, "resolve_agent_id", return_value="agent_test"),
            patch.object(va_mod, "ElevenLabs", return_value=MagicMock()),
            patch.object(va_mod, "get_audio_interface", return_value=MagicMock()),
            patch.object(va_mod, "Conversation", return_value=mock_conv),
            patch.object(va_mod, "play_listening_chime", side_effect=_fake_listen),
            patch.object(va_mod.time, "sleep") as m_sleep,
            patch.object(va_mod, "MEMORY_PATH", self.mem_path),
            patch.object(va_mod, "TRACE_PATH", self.trace_path),
        ):
            va_mod.main(["--live", "--mode", "pc"])
            self.assertEqual(call_order, ["listen(dry_run=False,text_mode=False)", "start_session"])
            m_sleep.assert_called_once()


if __name__ == "__main__":
    unittest.main()
