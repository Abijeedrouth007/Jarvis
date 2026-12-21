import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.pc.whatsapp_desktop import (
    MAX_WHATSAPP_MESSAGE_CHARS,
    build_whatsapp_draft_uri,
    hash_whatsapp_target,
    normalize_whatsapp_digits,
    stage_whatsapp_draft_pc,
)
from voice_assistant import build_conversation_config, parse_text_command


class TestWhatsAppDesktopDraft(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.memory = JarvisMemory(self.root / "memory.db")
        self.trace_path = self.root / "trace.jsonl"
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_normalize_digits_and_uri_encoding(self) -> None:
        digits, err = normalize_whatsapp_digits("+91 62811 88133")
        self.assertIsNone(err)
        self.assertEqual(digits, "916281188133")

        digits_bare, err_bare = normalize_whatsapp_digits("6281188133")
        self.assertIsNone(err_bare)
        self.assertEqual(digits_bare, "916281188133")

        digits_zero, err_zero = normalize_whatsapp_digits("06281188133")
        self.assertIsNone(err_zero)
        self.assertEqual(digits_zero, "916281188133")

        # Reject invalid / STT typo / shell metachars
        for bad in ("", "12345", "+9162811881339", "6281188133; whoami", "abc"):
            d_bad, e_bad = normalize_whatsapp_digits(bad)
            self.assertIsNone(d_bad)
            self.assertIsNotNone(e_bad)

        # Saved contact alias resolution
        self.memory.set_preference("contact.aniket", "+91 62811 88133")
        uri, resolved_digits, thash = build_whatsapp_draft_uri(
            "aniket",
            "Hi! Are we meeting at 5 & 6?",
            memory=self.memory,
        )
        self.assertEqual(resolved_digits, "916281188133")
        self.assertEqual(thash, hash_whatsapp_target("916281188133"))
        self.assertEqual(
            uri,
            "whatsapp://send?phone=916281188133&text=Hi%21%20Are%20we%20meeting%20at%205%20%26%206%3F",
        )

        # Empty or oversized message rejected
        with self.assertRaises(ValueError):
            build_whatsapp_draft_uri("6281188133", "   ")
        with self.assertRaises(ValueError):
            build_whatsapp_draft_uri("6281188133", "x" * (MAX_WHATSAPP_MESSAGE_CHARS + 1))

    def test_dry_run_default_returns_uri_and_never_opens(self) -> None:
        opener = MagicMock()
        secret_msg = "Confidential draft body 998877"
        out = stage_whatsapp_draft_pc(
            "+91 62811 88133",
            secret_msg,
            dry_run=True,
            trace_logger=self.trace,
            opener=opener,
        )
        opener.assert_not_called()
        self.assertIn("[DRY RUN]", out)
        self.assertIn("whatsapp://send?phone=916281188133&text=", out)
        self.assertIn(f"target_hash={hash_whatsapp_target('916281188133')}", out)

        raw_log = self.trace_path.read_text(encoding="utf-8")
        self.assertIn(hash_whatsapp_target("916281188133"), raw_log)
        self.assertNotIn(secret_msg, raw_log)
        self.assertNotIn("6281188133", raw_log)

    def test_live_draft_opens_composer_only_and_redacts_trace(self) -> None:
        opened_uris: list[str] = []
        secret_msg = "Hi Aniket private message"
        out = stage_whatsapp_draft_pc(
            "6281188133",
            secret_msg,
            dry_run=False,
            trace_logger=self.trace,
            opener=opened_uris.append,
        )
        self.assertEqual(len(opened_uris), 1)
        self.assertTrue(opened_uris[0].startswith("whatsapp://send?phone=916281188133&text="))
        self.assertIn("Review and press Send", out)

        raw_log = self.trace_path.read_text(encoding="utf-8")
        self.assertIn("whatsapp_draft_staged", raw_log)
        self.assertNotIn(secret_msg, raw_log)
        self.assertNotIn("6281188133", raw_log)

    def test_pattern_a_isolation_tool_trace_scrubbing_and_text_shortcut(self) -> None:
        daily_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="daily", text_mode=True)
        pc_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="pc", text_mode=True)
        try:
            self.assertNotIn("stage_whatsapp_draft_pc", daily_tools.tools)
            self.assertIn("stage_whatsapp_draft_pc", pc_tools.tools)

            secret_msg = "TopSecretDraftPayload42"
            res = asyncio.run(
                pc_tools.handle(
                    "stage_whatsapp_draft_pc",
                    {"to": "+91 62811 88133", "message": secret_msg},
                )
            )
            self.assertIn("[DRY RUN]", res)
            self.assertIn("whatsapp://send?phone=916281188133&text=", res)

            # Verify trace.jsonl scrubbed both raw message and raw phone digits
            raw_log = self.trace_path.read_text(encoding="utf-8")
            self.assertNotIn(secret_msg, raw_log)
            self.assertNotIn("6281188133", raw_log)
            entries = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
            tool_entries = [e for e in entries if e.get("event") == "tool_call" and e.get("tool") == "stage_whatsapp_draft_pc"]
            self.assertEqual(len(tool_entries), 1)
            self.assertEqual(tool_entries[0]["args"]["message_len"], len(secret_msg))
            self.assertTrue(tool_entries[0]["args"]["target_hash"])
        finally:
            daily_tools.stop()
            pc_tools.stop()

        # Verify daily prompt does not mention stage_whatsapp_draft_pc while pc prompt does
        daily_prompt = build_conversation_config(self.memory, mode="daily").conversation_config_override["agent"]["prompt"]["prompt"]
        pc_prompt = build_conversation_config(self.memory, mode="pc").conversation_config_override["agent"]["prompt"]["prompt"]
        self.assertNotIn("stage_whatsapp_draft_pc", daily_prompt)
        self.assertIn("stage_whatsapp_draft_pc", pc_prompt)

        # Verify --text CLI shortcuts
        self.assertEqual(
            parse_text_command("wa-draft 6281188133 Hi I am Jarvis"),
            ("stage_whatsapp_draft_pc", {"to": "6281188133", "message": "Hi I am Jarvis"}),
        )
        self.assertEqual(
            parse_text_command("wa-send 6281188133 Hi I am Jarvis"),
            (
                "stage_whatsapp_draft_pc",
                {"to": "6281188133", "message": "Hi I am Jarvis", "send": True, "confirm": False, "use_cursor": False},
            ),
        )
        self.assertEqual(
            parse_text_command("wa-send --confirm --cursor 6281188133 Hi I am Jarvis"),
            (
                "stage_whatsapp_draft_pc",
                {"to": "6281188133", "message": "Hi I am Jarvis", "send": True, "confirm": True, "use_cursor": True},
            ),
        )

    def test_send_requires_explicit_confirmation_gate(self) -> None:
        opener = MagicMock()
        enter_sender = MagicMock()
        cursor_sender = MagicMock()
        secret_msg = "DoNotSendWithoutConfirm99"

        # Blocked in both live and dry-run when send=True, confirm=False
        for dry_flag in (False, True):
            out = stage_whatsapp_draft_pc(
                "+91 62811 88133",
                secret_msg,
                send=True,
                confirm=False,
                dry_run=dry_flag,
                trace_logger=self.trace,
                opener=opener,
                enter_sender=enter_sender,
                cursor_sender=cursor_sender,
            )
            self.assertIn("CONFIRMATION REQUIRED", out)
            opener.assert_not_called()
            enter_sender.assert_not_called()
            cursor_sender.assert_not_called()

        # Confirmed dry-run previews without OS calls
        out_dry = stage_whatsapp_draft_pc(
            "+91 62811 88133",
            secret_msg,
            send=True,
            confirm=True,
            use_cursor=True,
            dry_run=True,
            trace_logger=self.trace,
            opener=opener,
            enter_sender=enter_sender,
            cursor_sender=cursor_sender,
        )
        self.assertIn("[DRY RUN]", out_dry)
        self.assertIn("method=cursor", out_dry)
        opener.assert_not_called()
        enter_sender.assert_not_called()
        cursor_sender.assert_not_called()

        raw_log = self.trace_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_msg, raw_log)
        self.assertNotIn("6281188133", raw_log)

    def test_confirmed_send_aborts_if_whatsapp_not_focused(self) -> None:
        opened: list[str] = []
        enter_sender = MagicMock()
        cursor_sender = MagicMock()

        out = stage_whatsapp_draft_pc(
            "6281188133",
            "Hello there",
            send=True,
            confirm=True,
            dry_run=False,
            trace_logger=self.trace,
            opener=opened.append,
            window_reader=lambda: {"title": "Windows PowerShell", "process": "powershell.exe", "app_hint": "terminal"},
            enter_sender=enter_sender,
            cursor_sender=cursor_sender,
            sleeper=lambda _: None,
            focus_timeout_secs=0.0,
            settle_secs=0.0,
        )
        self.assertEqual(len(opened), 1)
        enter_sender.assert_not_called()
        cursor_sender.assert_not_called()
        self.assertIn("did NOT press Send", out)
        self.assertIn("whatsapp_send_blocked", self.trace_path.read_text(encoding="utf-8"))

    def test_confirmed_send_via_enter_and_via_cursor_with_fallback(self) -> None:
        wa_window = {"title": "WhatsApp", "process": "WhatsApp.exe", "app_hint": "whatsapp"}

        # 1. Enter send path
        opened: list[str] = []
        enter_calls: list[str] = []
        out_enter = stage_whatsapp_draft_pc(
            "6281188133",
            "Private hello via enter",
            send=True,
            confirm=True,
            use_cursor=False,
            dry_run=False,
            trace_logger=self.trace,
            opener=opened.append,
            window_reader=lambda: wa_window,
            enter_sender=lambda: enter_calls.append("enter"),
            sleeper=lambda _: None,
            focus_timeout_secs=0.0,
            settle_secs=0.0,
        )
        self.assertEqual(len(opened), 1)
        self.assertEqual(enter_calls, ["enter"])
        self.assertIn("Done. Sent WhatsApp message", out_enter)
        self.assertIn("method=enter", out_enter)

        # 2. Cursor send path (clicks Send button)
        cursor_calls: list[str] = []
        enter_calls.clear()
        out_cursor = stage_whatsapp_draft_pc(
            "6281188133",
            "Private hello via cursor",
            send=True,
            confirm=True,
            use_cursor=True,
            dry_run=False,
            trace_logger=self.trace,
            opener=opened.append,
            window_reader=lambda: wa_window,
            cursor_sender=lambda: (cursor_calls.append("click") or "Clicked 'WhatsApp Send message button'."),
            enter_sender=lambda: enter_calls.append("enter"),
            sleeper=lambda _: None,
            focus_timeout_secs=0.0,
            settle_secs=0.0,
        )
        self.assertEqual(cursor_calls, ["click"])
        self.assertEqual(enter_calls, [])
        self.assertIn("method=cursor", out_cursor)

        # 3. Cursor fails -> safe Enter fallback while WhatsApp is still focused
        enter_calls.clear()
        out_fb = stage_whatsapp_draft_pc(
            "6281188133",
            "Private hello fallback",
            send=True,
            confirm=True,
            use_cursor=True,
            dry_run=False,
            trace_logger=self.trace,
            opener=opened.append,
            window_reader=lambda: wa_window,
            cursor_sender=lambda: "I couldn't locate 'WhatsApp Send message button' on screen.",
            enter_sender=lambda: enter_calls.append("enter"),
            sleeper=lambda _: None,
            focus_timeout_secs=0.0,
            settle_secs=0.0,
        )
        self.assertEqual(enter_calls, ["enter"])
        self.assertIn("method=enter_fallback", out_fb)

        raw_log = self.trace_path.read_text(encoding="utf-8")
        self.assertIn("whatsapp_message_sent", raw_log)
        self.assertNotIn("Private hello", raw_log)
        self.assertNotIn("6281188133", raw_log)


if __name__ == "__main__":
    unittest.main()
