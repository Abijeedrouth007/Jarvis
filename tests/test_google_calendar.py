import asyncio
from datetime import datetime, timezone, timedelta
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.integrations.google_calendar import create_calendar_event, list_calendar_events, parse_event_datetime
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from voice_assistant import parse_text_command


class TestGoogleCalendar(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.json"
        self.memory = JarvisMemory(self.mem_path)
        self.client_tools = create_client_tools(self.memory)

    def tearDown(self) -> None:
        self.client_tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_parse_event_datetime_variants(self) -> None:
        ist = timezone(timedelta(hours=5, minutes=30))
        now = datetime(2026, 12, 9, 11, 30, tzinfo=ist)

        dt_rel = parse_event_datetime("in 30 minutes", now=now)
        self.assertEqual(dt_rel, datetime(2026, 12, 9, 12, 0, tzinfo=ist))

        dt_today = parse_event_datetime("today 5:00 PM", now=now)
        self.assertEqual(dt_today, datetime(2026, 12, 9, 17, 0, tzinfo=ist))

        dt_tomorrow = parse_event_datetime("tomorrow at 9:30 AM", now=now)
        self.assertEqual(dt_tomorrow, datetime(2026, 12, 10, 9, 30, tzinfo=ist))

    def test_create_calendar_event_sets_popup_reminder(self) -> None:
        fake_service = MagicMock()
        fake_service.events.return_value.insert.return_value.execute.return_value = {
            "htmlLink": "https://calendar.google.com/event?eid=123"
        }

        msg = create_calendar_event(
            title="Football match",
            start_time="2026-12-09 17:00",
            duration_minutes=60,
            reminder_minutes=15,
            service=fake_service,
        )
        self.assertIn("Football match", msg)
        self.assertIn("15 minutes before", msg)

        insert_kwargs = fake_service.events.return_value.insert.call_args.kwargs
        body = insert_kwargs["body"]
        self.assertEqual(body["summary"], "Football match")
        self.assertEqual(
            body["reminders"],
            {"useDefault": False, "overrides": [{"method": "popup", "minutes": 15}]},
        )

    def test_list_calendar_events(self) -> None:
        fake_service = MagicMock()
        fake_service.events.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "summary": "Football match",
                    "start": {"dateTime": "2026-12-09T17:00:00+05:30"},
                }
            ]
        }
        msg = list_calendar_events(service=fake_service)
        self.assertIn("Football match", msg)

    @patch("jarvis.core.tools.create_calendar_event", return_value="Scheduled 'Standup' on your Google Calendar.")
    @patch("jarvis.core.tools.list_calendar_events", return_value="Upcoming Google Calendar events: Standup")
    def test_calendar_client_tools_registered(
        self, mock_list: MagicMock, mock_create: MagicMock
    ) -> None:
        self.assertTrue(self.client_tools.is_registered("add_calendar_event"))
        self.assertTrue(self.client_tools.is_registered("get_calendar_events"))

        async def run_tools() -> None:
            r1 = await self.client_tools.handle(
                "add_calendar_event",
                {"title": "Standup", "start_time": "tomorrow 10:00 AM", "reminder_minutes": 10},
            )
            self.assertIn("Standup", r1)
            r2 = await self.client_tools.handle("get_calendar_events", {"days_ahead": 3})
            self.assertIn("Standup", r2)

        asyncio.run(run_tools())

    def test_text_mode_calendar_commands(self) -> None:
        self.assertEqual(parse_text_command("cal 3"), ("get_calendar_events", {"days_ahead": 3}))
        self.assertEqual(
            parse_text_command("remind Football | today 5:00 PM"),
            ("add_calendar_event", {"title": "Football", "start_time": "today 5:00 PM", "reminder_minutes": 10}),
        )


if __name__ == "__main__":
    unittest.main()
