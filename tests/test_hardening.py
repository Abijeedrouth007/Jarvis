import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from elevenlabs.core.api_error import ApiError
from jarvis.integrations.google_calendar import reschedule_calendar_event
from jarvis.integrations.live_info import _fallback_web_search
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import _safe_int, create_client_tools
from jarvis.core.trace import TraceLogger, is_dry_run_enabled
from voice_assistant import format_api_error, parse_text_command


class TestHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.json"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)
        self.client_tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=True
        )

    def tearDown(self) -> None:
        self.client_tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_dry_run_env_defaults_true(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DRY_RUN", None)
            self.assertTrue(is_dry_run_enabled())
        with patch.dict(os.environ, {"DRY_RUN": "false"}):
            self.assertFalse(is_dry_run_enabled())
        with patch.dict(os.environ, {"DRY_RUN": "true"}):
            self.assertTrue(is_dry_run_enabled())

    def test_trace_logger_records_tool_calls(self) -> None:
        self.trace.log_transcript("user", "What time is it?")
        asyncio.run(self.client_tools.handle("get_current_time", {}))

        lines = self.trace_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        second = json.loads(lines[1])
        self.assertEqual(first["event"], "transcript")
        self.assertEqual(first["speaker"], "user")
        self.assertEqual(second["event"], "tool_call")
        self.assertEqual(second["tool"], "get_current_time")
        self.assertTrue(second["dry_run"])
        self.assertIn("It is ", second["output"])

    def test_note_durability_tag(self) -> None:
        durable = self.memory.save_note("Uses VS Code")
        ephemeral = self.memory.save_note("Check flight gate", durability="ephemeral")
        self.assertEqual(durable["durability"], "durable")
        self.assertEqual(ephemeral["durability"], "ephemeral")

    def test_parse_text_command(self) -> None:
        self.assertEqual(parse_text_command("time"), ("get_current_time", {}))
        self.assertEqual(parse_text_command("weather Bengaluru"), ("get_weather", {"city": "Bengaluru"}))
        self.assertEqual(parse_text_command("search python 3.14"), ("web_search", {"query": "python 3.14"}))
        self.assertEqual(
            parse_text_command("pref city Hyderabad"),
            ("set_preference", {"key": "city", "value": "Hyderabad"}),
        )
        self.assertEqual(
            parse_text_command('call save_note {"content": "hello"}'),
            ("save_note", {"content": "hello"}),
        )

    @patch("ddgs.DDGS")
    def test_ddgs_free_search_returns_bullets_and_sources(self, mock_ddgs_cls: MagicMock) -> None:
        instance = mock_ddgs_cls.return_value.__enter__.return_value
        instance.text.return_value = [
            {"title": "Python", "body": "High-level programming language.", "href": "https://python.org"}
        ]
        answer, sources = _fallback_web_search("Python")
        self.assertIn("Python: High-level programming language.", answer)
        self.assertEqual(sources, [("Python", "https://python.org")])

    def test_safe_int_handles_blank_and_invalid_values(self) -> None:
        self.assertEqual(_safe_int("", 10), 10)
        self.assertEqual(_safe_int(None, 10), 10)
        self.assertIsNone(_safe_int("", None))
        self.assertEqual(_safe_int("15", 10), 15)
        self.assertEqual(_safe_int("15.0", 10), 15)
        self.assertEqual(_safe_int("not-a-number", 7), 7)
        self.assertEqual(_safe_int(True, 7), 7)
        self.assertEqual(_safe_int(0, 10), 0)

    def test_format_api_error_handles_string_and_dict_detail(self) -> None:
        err_dict = ApiError(status_code=401, body={"detail": {"message": "Invalid key"}})
        self.assertEqual(format_api_error(err_dict), "Invalid key")

        err_str = ApiError(status_code=401, body={"detail": "Unauthorized"})
        self.assertEqual(format_api_error(err_str), "Unauthorized")

        err_plain = ApiError(status_code=500, body="Server error")
        self.assertIn("500", format_api_error(err_plain))

    def test_reschedule_all_day_event_clears_date_field(self) -> None:
        fake_cal = MagicMock()
        fake_cal.events.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "evt_allday",
                    "summary": "Holiday",
                    "start": {"date": "2026-12-10"},
                    "end": {"date": "2026-12-11"},
                }
            ]
        }
        msg = reschedule_calendar_event("Holiday", "2026-12-10 14:00", service=fake_cal)
        self.assertIn("Rescheduled 'Holiday'", msg)
        body = fake_cal.events.return_value.patch.call_args.kwargs["body"]
        self.assertIsNone(body["start"]["date"])
        self.assertIsNone(body["end"]["date"])
        self.assertIn("14:00:00", body["start"]["dateTime"])


if __name__ == "__main__":
    unittest.main()
