import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.content_safety import contains_profanity, sanitize_external_message
from jarvis.core.mail_monitor import (
    add_mail_watcher,
    list_mail_watchers,
    poll_watched_emails,
    remove_mail_watcher,
)
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from jarvis.integrations.n8n_bridge import trigger_n8n_automation


class TestMailMonitorAndSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "memory.db"
        self.memory = JarvisMemory(self.db_path, default_user_name="Abhijith")

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp.cleanup()

    def test_profanity_filter_blocks_vulgar_words_and_reports_angry_tone(self) -> None:
        # Normal email passes untouched
        self.assertFalse(contains_profanity("Hey Abhijith, let's meet at 5 PM for the project."))
        self.assertEqual(
            sanitize_external_message("Let's meet at 5 PM."),
            "Let's meet at 5 PM.",
        )

        # English, Hindi, Marathi vulgar replies are never repeated
        for vulgar in (
            "What the fuck are you doing, idiot asshole!",
            "Abe chutiya bhenchod kya bheja hai",
            "तू लवड्या काहीही पाठवतोस",
        ):
            self.assertTrue(contains_profanity(vulgar))
            safe = sanitize_external_message(vulgar, sender="tejas.rauth29@gmail.com")
            self.assertIn("it seems he is angry", safe.lower())
            for bad in ("fuck", "asshole", "chutiya", "bhenchod", "लवड्या"):
                self.assertNotIn(bad, safe.lower())

    def test_n8n_search_gmail_sanitizes_vulgar_snippets(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "result": [
                {
                    "id": "m1",
                    "from": "tejas.rauth29@gmail.com",
                    "subject": "Re: Update",
                    "snippet": "Fuck off and stop sending this bullshit",
                }
            ]
        }
        with patch.dict("os.environ", {"N8N_WEBHOOK_URL": "https://n8n.example/webhook"}), patch(
            "jarvis.integrations.n8n_bridge.requests.post", return_value=mock_resp
        ):
            out = trigger_n8n_automation(
                action="search_gmail",
                query="from:tejas.rauth29@gmail.com",
                dry_run=False,
            )
        self.assertIn("it seems he is angry", out.lower())
        self.assertNotIn("fuck", out.lower())
        self.assertNotIn("bullshit", out.lower())

    def test_mail_monitor_persists_across_restarts_dedupes_and_sanitizes(self) -> None:
        ok, msg = add_mail_watcher(self.memory, "tejas.rauth29@gmail.com")
        self.assertTrue(ok)
        self.assertIn("tejas.rauth29@gmail.com", msg)

        # Simulate restart by reopening SQLite DB
        with JarvisMemory(self.db_path) as reloaded:
            self.assertEqual(list_mail_watchers(reloaded), ["tejas.rauth29@gmail.com"])

            notified: list[str] = []

            def fake_fetch(sender: str) -> list[dict]:
                return [
                    {
                        "id": "msg_101",
                        "subject": "Re: Update",
                        "snippet": "What the fuck is this message?!",
                    },
                    {
                        "id": "msg_102",
                        "subject": "Meeting tomorrow",
                        "snippet": "Can we catch up at 4 PM?",
                    },
                ]

            alerts = poll_watched_emails(
                reloaded,
                fetcher=fake_fetch,
                notifier=lambda text: notified.append(text) or True,
            )
            self.assertEqual(len(alerts), 2)
            self.assertIn("it seems he is angry", alerts[0].lower())
            self.assertNotIn("fuck", alerts[0].lower())
            self.assertIn("Meeting tomorrow", alerts[1])
            self.assertEqual(len(notified), 2)

            # Second poll with same IDs produces zero duplicate alerts
            alerts2 = poll_watched_emails(
                reloaded,
                fetcher=fake_fetch,
                notifier=lambda text: notified.append(text) or True,
            )
            self.assertEqual(alerts2, [])

            ok_rm, _ = remove_mail_watcher(reloaded, "tejas.rauth29@gmail.com")
            self.assertTrue(ok_rm)
            self.assertEqual(list_mail_watchers(reloaded), [])

    def test_tools_monitor_gmail_actions(self) -> None:
        tools = create_client_tools(self.memory, dry_run=True, mode="all", text_mode=True)
        try:
            r1 = asyncio.run(
                tools.handle(
                    "trigger_n8n_automation",
                    {"action": "monitor_gmail", "to": "tejas.rauth29@gmail.com"},
                )
            )
            self.assertIn("tejas.rauth29@gmail.com", r1)
            r2 = asyncio.run(
                tools.handle("trigger_n8n_automation", {"action": "list_mail_monitors"})
            )
            self.assertIn("tejas.rauth29@gmail.com", r2)
        finally:
            tools.stop()


if __name__ == "__main__":
    unittest.main()
