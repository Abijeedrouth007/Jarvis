import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Ensure project root is importable when running unittest discovery
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools


class TestJarvisMemory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.json"
        self.memory = JarvisMemory(self.mem_path, default_user_name="Abhijith")

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_notes_persist_and_search(self) -> None:
        saved = self.memory.save_note("Favorite IDE is Antigravity")
        self.assertEqual(saved["id"], 1)
        self.memory.save_note("Buy coffee beans tomorrow")

        with JarvisMemory(self.mem_path) as reloaded:
            self.assertEqual(len(reloaded.get_notes()), 2)
            matches = reloaded.get_notes(query="antigravity")
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]["content"], "Favorite IDE is Antigravity")

    def test_tasks_add_list_and_complete(self) -> None:
        t1 = self.memory.add_task("Sales Meeting with Taipy", "10:00")
        t2 = self.memory.add_task("Gym with Sophie", "17:00")
        self.assertEqual(t1["id"], 1)
        self.assertEqual(t2["id"], 2)

        pending = self.memory.get_tasks()
        self.assertEqual(len(pending), 2)

        done = self.memory.complete_task("taipy")
        self.assertIsNotNone(done)
        assert done is not None
        self.assertTrue(done["done"])

        with JarvisMemory(self.mem_path) as reloaded:
            self.assertEqual(len(reloaded.get_tasks(include_done=False)), 1)
            self.assertEqual(len(reloaded.get_tasks(include_done=True)), 2)

    def test_preferences_and_context_summary(self) -> None:
        self.memory.set_preference("city", "Bengaluru")
        self.memory.add_task("Review Jarvis plan", "18:00")
        self.memory.save_note("Prefers concise spoken replies")

        with JarvisMemory(self.mem_path) as reloaded:
            self.assertEqual(reloaded.get_preference("city"), "Bengaluru")
            summary = reloaded.build_context_summary()
            self.assertIn("Bengaluru", summary)
            self.assertIn("Review Jarvis plan (18:00)", summary)
            self.assertIn("Prefers concise spoken replies", summary)

    def test_profile_summary_injected_in_every_mode_and_not_duplicated(self) -> None:
        from voice_assistant import build_conversation_config

        self.memory.set_preference("city", "Hyderabad")
        self.memory.set_preference("profile.languages", "English, Marathi, Hindi")
        self.memory.set_preference("profile.dislikes", "Never say 'What's next?'")

        profile = self.memory.build_profile_summary()
        self.assertIn("USER PROFILE", profile)
        self.assertIn("[languages] English, Marathi, Hindi", profile)

        # profile.* must not be duplicated in the generic preferences line
        ctx = self.memory.build_context_summary()
        self.assertIn("Hyderabad", ctx)
        self.assertNotIn("profile.languages", ctx)

        for mode in ("all", "daily", "pc"):
            cfg = build_conversation_config(self.memory, mode=mode)
            prompt = cfg.conversation_config_override["agent"]["prompt"]["prompt"]
            self.assertIn("[languages] English, Marathi, Hindi", prompt, msg=mode)
            self.assertEqual(prompt.count("USER PROFILE"), 1, msg=mode)


class TestClientTools(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.json"
        self.memory = JarvisMemory(self.mem_path)
        self.client_tools = create_client_tools(self.memory)

    def tearDown(self) -> None:
        self.client_tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    @patch("jarvis.core.tools.list_google_tasks", side_effect=RuntimeError("offline in unit test"))
    @patch("jarvis.core.tools.complete_google_task", side_effect=RuntimeError("offline in unit test"))
    @patch("jarvis.core.tools.add_google_task", side_effect=RuntimeError("offline in unit test"))
    def test_all_expected_tools_registered_and_callable(self, *_mocks) -> None:
        expected = [
            "manage_notes",
            "manage_tasks",
            "manage_calendar",
            "set_preference",
            "get_current_time",
        ]
        for name in expected:
            self.assertTrue(self.client_tools.is_registered(name), f"Missing tool: {name}")

        async def run_all() -> None:
            res_save = await self.client_tools.handle("save_note", {"content": "Remember API key"})
            self.assertIn("Saved note #1", res_save)

            res_get = await self.client_tools.handle("get_notes", {"query": "API"})
            self.assertIn("Remember API key", res_get)

            res_add = await self.client_tools.handle(
                "add_task", {"title": "Ship Jarvis v1", "due_time": "19:00"}
            )
            self.assertIn("Ship Jarvis v1", res_add)

            res_sched = await self.client_tools.handle("get_schedule", {})
            self.assertIn("Ship Jarvis v1 at 19:00", res_sched)

            res_done = await self.client_tools.handle("complete_task", {"title": "Ship Jarvis"})
            self.assertIn("Marked task 'Ship Jarvis v1' as completed", res_done)

            res_pref = await self.client_tools.handle(
                "set_preference", {"key": "favorite_browser", "value": "Chrome"}
            )
            self.assertIn("favorite_browser = Chrome", res_pref)

            res_time = await self.client_tools.handle("get_current_time", {})
            self.assertTrue(res_time.startswith("It is "))

        asyncio.run(run_all())


if __name__ == "__main__":
    unittest.main()
