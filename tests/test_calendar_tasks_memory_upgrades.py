import asyncio
from datetime import datetime, timedelta
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.integrations.google_calendar import delete_calendar_event, reschedule_calendar_event
from jarvis.integrations.google_tasks import (
    add_google_task,
    complete_google_task,
    delete_google_task,
    list_google_tasks,
)
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from voice_assistant import parse_text_command


class TestCalendarTasksMemoryUpgrades(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.json"
        self.memory = JarvisMemory(self.mem_path)
        self.client_tools = create_client_tools(self.memory)

    def tearDown(self) -> None:
        self.client_tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_delete_calendar_event_confirmation_gate(self) -> None:
        fake_cal = MagicMock()
        fake_cal.events.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "evt_1",
                    "summary": "Football match",
                    "start": {"dateTime": "2026-12-09T17:00:00+05:30"},
                    "end": {"dateTime": "2026-12-09T18:00:00+05:30"},
                }
            ]
        }

        # Step 1: confirm=False must NOT delete
        msg_prompt = delete_calendar_event("football", confirm=False, service=fake_cal)
        self.assertIn("confirm=true", msg_prompt)
        fake_cal.events.return_value.delete.assert_not_called()

        # Step 2: confirm=True deletes the event
        msg_deleted = delete_calendar_event("football", confirm=True, service=fake_cal)
        self.assertIn("Deleted 'Football match'", msg_deleted)
        fake_cal.events.return_value.delete.assert_called_once_with(
            calendarId="primary", eventId="evt_1"
        )

    def test_reschedule_calendar_event_preserves_duration(self) -> None:
        fake_cal = MagicMock()
        fake_cal.events.return_value.list.return_value.execute.return_value = {
            "items": [
                {
                    "id": "evt_2",
                    "summary": "Team Sync",
                    "start": {"dateTime": "2026-12-09T15:00:00+05:30"},
                    "end": {"dateTime": "2026-12-09T16:00:00+05:30"},
                }
            ]
        }

        msg = reschedule_calendar_event("Team Sync", "2026-12-09 18:00", service=fake_cal)
        self.assertIn("Rescheduled 'Team Sync'", msg)
        patch_kwargs = fake_cal.events.return_value.patch.call_args.kwargs
        self.assertEqual(patch_kwargs["eventId"], "evt_2")
        self.assertIn("18:00:00", patch_kwargs["body"]["start"]["dateTime"])
        self.assertIn("19:00:00", patch_kwargs["body"]["end"]["dateTime"])

    def test_memory_delete_note_delete_task_and_ephemeral_expiry(self) -> None:
        n1 = self.memory.save_note("Permanent note", durability="durable")
        self.memory.save_note("Old temp note", durability="ephemeral")

        removed_count = self.memory.purge_expired_notes(
            ttl_hours=24, now=datetime.now() + timedelta(hours=30)
        )
        self.assertEqual(removed_count, 1)
        remaining = self.memory.get_notes()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["id"], n1["id"])

        deleted = self.memory.delete_note("permanent")
        self.assertIsNotNone(deleted)
        self.assertEqual(self.memory.get_notes(), [])

        self.memory.add_task("Buy milk")
        deleted_task = self.memory.delete_task("milk")
        self.assertIsNotNone(deleted_task)
        self.assertEqual(self.memory.get_tasks(), [])

    def test_google_tasks_crud(self) -> None:
        fake_tasks = MagicMock()
        fake_tasks.tasks.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "gt_1", "title": "Buy milk", "status": "needsAction"}]
        }

        added = add_google_task("Buy milk", due_time="tomorrow 9:00 AM", service=fake_tasks)
        self.assertIn("Google Tasks", added)
        fake_tasks.tasks.return_value.insert.assert_called_once()

        items = list_google_tasks(service=fake_tasks)
        self.assertEqual(len(items), 1)

        completed = complete_google_task("milk", service=fake_tasks)
        self.assertIn("Marked 'Buy milk' as completed", completed)
        fake_tasks.tasks.return_value.patch.assert_called_once()

        # Delete confirmation gate
        gate = delete_google_task("milk", confirm=False, service=fake_tasks)
        self.assertIn("confirm=true", gate)
        fake_tasks.tasks.return_value.delete.assert_not_called()

        gone = delete_google_task("milk", confirm=True, service=fake_tasks)
        self.assertIn("Deleted Google Task 'Buy milk'", gone)
        fake_tasks.tasks.return_value.delete.assert_called_once()

    @patch("jarvis.core.tools.cal_reschedule_event", return_value="Rescheduled 'Standup' on your Google Calendar.")
    @patch("jarvis.core.tools.cal_delete_event", return_value="Deleted 'Standup' from your Google Calendar.")
    def test_new_client_tools_registered_and_text_commands(
        self, mock_del: MagicMock, mock_resched: MagicMock
    ) -> None:
        self.memory.save_note("Delete me later")
        for name in ("reschedule_calendar_event", "delete_calendar_event", "delete_note"):
            self.assertTrue(self.client_tools.is_registered(name))

        async def run_new_tools() -> None:
            r1 = await self.client_tools.handle(
                "reschedule_calendar_event", {"title": "Standup", "new_start_time": "6 PM"}
            )
            self.assertIn("Rescheduled", r1)

            r2 = await self.client_tools.handle(
                "delete_calendar_event", {"title": "Standup", "confirm": True}
            )
            self.assertIn("Deleted", r2)
            mock_del.assert_called_once_with(title="Standup", confirm=True)

            r3 = await self.client_tools.handle("delete_note", {"query": "Delete me"})
            self.assertIn("Deleted note #1", r3)

        asyncio.run(run_new_tools())

        self.assertEqual(
            parse_text_command("reschedule Football | 6 PM"),
            ("reschedule_calendar_event", {"title": "Football", "new_start_time": "6 PM"}),
        )
        self.assertEqual(
            parse_text_command("delcal Football"),
            ("delete_calendar_event", {"title": "Football", "confirm": False}),
        )
        self.assertEqual(
            parse_text_command("delcal Football confirm"),
            ("delete_calendar_event", {"title": "Football", "confirm": True}),
        )
        self.assertEqual(
            parse_text_command("delnote milk"),
            ("delete_note", {"query": "milk"}),
        )


if __name__ == "__main__":
    unittest.main()
