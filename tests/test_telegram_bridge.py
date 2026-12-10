from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.fast_path import route_fast_path
from jarvis.core.memory import JarvisMemory
from jarvis.pc.pc_control import _is_sensitive_filename, list_folder_files
from jarvis.channels.telegram_bridge import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    MAX_VOICE_DURATION_SECS,
    MAX_VOICE_FILE_BYTES,
    PendingConfirmationStore,
    TelegramJarvisBridge,
    WindowsWakeLock,
    chunk_telegram_text,
    parse_allowed_user_ids,
    resolve_telegram_gemini_model,
)
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger


class TestListFolderFiles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.mem_path = self.tmp_path / "memory.db"
        self.memory = JarvisMemory(self.mem_path)

        self.work_dir = self.tmp_path / "workspace"
        self.work_dir.mkdir()
        (self.work_dir / "src").mkdir()
        (self.work_dir / ".git").mkdir()
        (self.work_dir / "__pycache__").mkdir()
        (self.work_dir / "voice_assistant.py").write_text("# ok", encoding="utf-8")
        (self.work_dir / "README.md").write_text("# readme", encoding="utf-8")
        (self.work_dir / ".env.example").write_text("AGENT_ID=x", encoding="utf-8")
        # Sensitive files (mixed case for Windows case-insensitivity check)
        for secret in (
            ".ENV",
            ".env.local",
            "Token.JSON",
            "CREDENTIALS.json",
            "memory.db",
            "memory.db-wal",
            "memory.db-shm",
            "private.KEY",
            "cert.pem",
        ):
            (self.work_dir / secret).write_text("secret", encoding="utf-8")

        self.memory.set_preference("folder.work", str(self.work_dir))

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_sensitive_filtering_noise_skip_and_sorting(self) -> None:
        self.assertTrue(_is_sensitive_filename(".ENV"))
        self.assertTrue(_is_sensitive_filename("memory.DB-wal"))
        self.assertFalse(_is_sensitive_filename(".env.example"))

        out = list_folder_files("work", memory=self.memory)
        self.assertIn("Files in 'work'", out)
        # Folders sorted before files
        self.assertLess(out.index("- src/"), out.index("- .env.example"))
        self.assertIn("- voice_assistant.py", out)
        self.assertIn("- README.md", out)
        # Sensitive files and noise dirs hidden
        for hidden in (
            ".ENV",
            ".env.local",
            "Token.JSON",
            "CREDENTIALS.json",
            "memory.db",
            "private.KEY",
            "cert.pem",
            ".git/",
            "__pycache__/",
        ):
            self.assertNotIn(hidden, out)

    def test_rejects_traversal_and_unallowlisted_folders(self) -> None:
        for bad in ("..", "../Windows", r"C:\Windows\System32", "unknown_folder"):
            out = list_folder_files(bad, memory=self.memory)
            self.assertIn("not on the allowlist", out.lower())

    def test_max_items_truncation(self) -> None:
        for idx in range(10):
            (self.work_dir / f"file_{idx:02d}.txt").write_text("x", encoding="utf-8")
        out = list_folder_files("work", memory=self.memory, max_items=3)
        self.assertIn("... and ", out)

    def test_fast_path_and_zero_new_tools_in_tools_py(self) -> None:
        self.assertEqual(
            route_fast_path("list files in jarvis"),
            ("open_folder", {"folder_name": "jarvis", "list_only": True}),
        )
        self.assertEqual(
            route_fast_path("Jarvis, show files in downloads folder"),
            ("open_folder", {"folder_name": "downloads", "list_only": True}),
        )
        ct = create_client_tools(self.memory, dry_run=True, mode="all", text_mode=True)
        try:
            # open_folder supports list_only without adding any separate list_folder_files tool
            self.assertNotIn("list_folder_files", ct.tools)
            self.assertIn("open_target", ct.tools)
            res = asyncio.run(ct.handle("open_folder", {"folder_name": "work", "list_only": True}))
            self.assertIn("voice_assistant.py", res)
            self.assertNotIn("Token.JSON", res)
        finally:
            ct.stop()


class TestTelegramBridgeSecurityAndFlows(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.mem_path = self.tmp_path / "memory.db"
        self.trace_path = self.tmp_path / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)
        self.tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=True, mode="all", text_mode=True
        )
        self.allowed_uid = 999888777
        self.attacker_uid = 111222333
        self.now = [1000.0]
        self.store = PendingConfirmationStore(ttl_secs=120.0, clock=lambda: self.now[0])
        self.bridge = TelegramJarvisBridge(
            allowed_user_ids=frozenset({self.allowed_uid}),
            memory=self.memory,
            client_tools=self.tools,
            trace_logger=self.trace,
            mode="all",
            dry_run=True,
            confirmations=self.store,
            voice_transcriber=lambda _b: "what time is it",
            llm_router=lambda text: (f"Echo: {text}", None),
        )

    def tearDown(self) -> None:
        self.tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_fail_closed_allowlist_parsing(self) -> None:
        for bad in (None, "", "   ", "abc", "-5"):
            with self.assertRaises(ValueError):
                parse_allowed_user_ids(bad)
        self.assertEqual(parse_allowed_user_ids("123, 456"), frozenset({123, 456}))

    def test_unauthorized_user_silently_blocked_on_text_voice_and_callback(self) -> None:
        msg = SimpleNamespace(text="pc status", reply_text=AsyncMock(), voice=MagicMock())
        update_text = SimpleNamespace(effective_user=SimpleNamespace(id=self.attacker_uid), message=msg)
        asyncio.run(self.bridge.handle_text(update_text, None))
        msg.reply_text.assert_not_awaited()

        asyncio.run(self.bridge.handle_voice(update_text, None))
        msg.reply_text.assert_not_awaited()

        query = SimpleNamespace(
            data="cb:approve:fake",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            message=SimpleNamespace(reply_text=AsyncMock()),
        )
        update_cb = SimpleNamespace(effective_user=SimpleNamespace(id=self.attacker_uid), callback_query=query)
        asyncio.run(self.bridge.handle_callback(update_cb, None))
        query.answer.assert_not_awaited()

        events = [json.loads(line) for line in self.trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        unauth = [e for e in events if e.get("event") == "telegram_unauthorized"]
        self.assertEqual(len(unauth), 3)

    def test_inline_approve_reject_and_replay_expiry_gates(self) -> None:
        msg = SimpleNamespace(text="lock my PC", reply_text=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg)
        asyncio.run(self.bridge.handle_text(update, None))

        msg.reply_text.assert_awaited_once()
        kwargs = msg.reply_text.await_args.kwargs
        self.assertIsNone(kwargs["parse_mode"])
        markup = kwargs["reply_markup"]
        self.assertIsNotNone(markup)
        approve_data = markup.inline_keyboard[0][0].callback_data
        reject_data = markup.inline_keyboard[0][1].callback_data
        self.assertTrue(approve_data.startswith("cb:approve:"))
        self.assertTrue(reject_data.startswith("cb:reject:"))

        # Tap [Approve] as authorized user
        cb_msg = SimpleNamespace(reply_text=AsyncMock())
        query = SimpleNamespace(
            data=approve_data,
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            message=cb_msg,
        )
        asyncio.run(
            self.bridge.handle_callback(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), callback_query=query),
                None,
            )
        )
        query.answer.assert_awaited_once()
        query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
        cb_msg.reply_text.assert_awaited_once()
        self.assertIn("DRY RUN", cb_msg.reply_text.await_args.args[0])

        # Replaying same token must be rejected
        cb_msg2 = SimpleNamespace(reply_text=AsyncMock())
        query2 = SimpleNamespace(
            data=approve_data,
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            message=cb_msg2,
        )
        asyncio.run(
            self.bridge.handle_callback(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), callback_query=query2),
                None,
            )
        )
        self.assertIn("expired or was already used", cb_msg2.reply_text.await_args.args[0])

        # Test [Reject] cancels cleanly
        pending = self.store.create(tool_name="pc_control", params={"action": "lock_screen"}, user_id=self.allowed_uid)
        cb_msg3 = SimpleNamespace(reply_text=AsyncMock())
        query3 = SimpleNamespace(
            data=f"cb:reject:{pending.token}",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            message=cb_msg3,
        )
        asyncio.run(
            self.bridge.handle_callback(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), callback_query=query3),
                None,
            )
        )
        self.assertEqual(cb_msg3.reply_text.await_args.args[0], "Cancelled.")

        # Test TTL expiry (>120s)
        pending_exp = self.store.create(tool_name="pc_control", params={"action": "lock_screen"}, user_id=self.allowed_uid)
        self.now[0] += 121.0
        self.assertIsNone(self.store.pop_valid(pending_exp.token, self.allowed_uid))

    def test_voice_note_size_duration_guards_and_transcription(self) -> None:
        # Oversized duration rejected BEFORE get_file()
        long_voice = SimpleNamespace(duration=MAX_VOICE_DURATION_SECS + 5, file_size=1024, get_file=AsyncMock())
        msg_long = SimpleNamespace(voice=long_voice, reply_text=AsyncMock())
        asyncio.run(
            self.bridge.handle_voice(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg_long),
                None,
            )
        )
        long_voice.get_file.assert_not_awaited()
        self.assertIn("too long", msg_long.reply_text.await_args.args[0].lower())

        # Oversized file_size rejected BEFORE get_file()
        big_voice = SimpleNamespace(duration=10, file_size=MAX_VOICE_FILE_BYTES + 1, get_file=AsyncMock())
        msg_big = SimpleNamespace(voice=big_voice, reply_text=AsyncMock())
        asyncio.run(
            self.bridge.handle_voice(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg_big),
                None,
            )
        )
        big_voice.get_file.assert_not_awaited()
        self.assertIn("5 mb", msg_big.reply_text.await_args.args[0].lower())

        # Valid voice note downloads, transcribes, and routes
        fake_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"OggS1234")))
        ok_voice = SimpleNamespace(duration=5, file_size=128, get_file=AsyncMock(return_value=fake_file))
        msg_ok = SimpleNamespace(voice=ok_voice, reply_text=AsyncMock())
        asyncio.run(
            self.bridge.handle_voice(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg_ok),
                None,
            )
        )
        reply = msg_ok.reply_text.await_args.args[0]
        self.assertIn("Heard: what time is it", reply)
        self.assertIn("It is ", reply)

    def test_windows_wake_lock_chunking_and_model_resolution(self) -> None:
        calls: list[int] = []
        with WindowsWakeLock(enabled=True, state_setter=lambda flags: calls.append(flags) or 1):
            pass
        self.assertEqual(calls, [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS])

        chunks = chunk_telegram_text("word " * 1200, max_chars=500)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 500 for c in chunks))

        with patch.dict(os.environ, {"GEMINI_TELEGRAM_MODEL": "gemini-3.5-flash-lite"}, clear=False):
            self.assertEqual(resolve_telegram_gemini_model(), "gemini-3.5-flash-lite")

    def test_local_screenshot_request_sends_photo_without_gemini(self) -> None:
        from jarvis.channels.telegram_bridge import is_screenshot_request

        self.assertTrue(is_screenshot_request("Send me the screenshot of what's on my screen"))
        self.assertTrue(is_screenshot_request("send screenshot"))
        self.assertFalse(is_screenshot_request("what's on my screen"))

        photos_sent: list[tuple[bytes, str]] = []

        class PhotoMessage:
            def __init__(self, text: str) -> None:
                self.text = text
                self.replies: list[str] = []

            async def reply_text(self, text: str, parse_mode=None, reply_markup=None) -> None:
                self.replies.append(text)

            async def reply_photo(self, photo, caption: str = "") -> None:
                photos_sent.append((photo.read(), caption))

        bridge = TelegramJarvisBridge(
            allowed_user_ids=frozenset({12345}),
            memory=self.memory,
            client_tools=self.tools,
            trace_logger=self.trace,
            dry_run=False,
            gemini_api_key="",
            screenshot_capturer=lambda: (b"\xff\xd8FAKEPNG", "image/jpeg", 1920, 1080),
            window_reader=lambda: {"title": "YouTube - Chrome", "process": "chrome.exe", "app_hint": "chrome"},
        )
        msg = PhotoMessage("Send me the screenshot of what's on my screen")
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=12345), message=msg)
        asyncio.run(bridge.handle_text(upd, None))

        self.assertEqual(len(photos_sent), 1)
        self.assertEqual(photos_sent[0][0], b"\xff\xd8FAKEPNG")
        self.assertIn("1920x1080", photos_sent[0][1])
        self.assertIn("YouTube - Chrome", photos_sent[0][1])

    def test_coordinate_backed_disambiguation_breaks_duplicate_close_loop(self) -> None:
        from jarvis.pc.cursor_control import _set_last_disambiguation_matches

        recorded_calls: list[dict[str, object]] = []

        class FakeTools:
            def is_registered(self, name: str) -> bool:
                return name == "screen_cursor"

            async def handle(self, name: str, params: dict[str, object]) -> str:
                recorded_calls.append(dict(params))
                if "x" in params and "y" in params:
                    return f"Clicked '{params['target']}'. What's next?"
                _set_last_disambiguation_matches(
                    [
                        {"label": "Close", "display_label": "Close (Button, top-left)", "x": 210, "y": 20},
                        {"label": "Close", "display_label": "Close (Button, top-right)", "x": 1890, "y": 20},
                    ]
                )
                return (
                    "I found multiple matches for 'Close': "
                    "'Close (Button, top-left)', 'Close (Button, top-right)'. Which one should I use?"
                )

        bridge = TelegramJarvisBridge(
            allowed_user_ids=frozenset({12345}),
            memory=self.memory,
            client_tools=FakeTools(),
            trace_logger=self.trace,
            dry_run=False,
            gemini_api_key="",
        )
        reply, markup = asyncio.run(
            bridge._execute_tool_for_user(
                user_id=12345,
                tool_name="screen_cursor",
                params={"target": "Close", "action": "click", "confirm": False},
            )
        )
        self.assertIn("multiple matches", reply)
        self.assertIsNotNone(markup)

        # Replying '2' must forward exact (x=1890, y=20) instead of re-searching by label
        reply2, markup2 = asyncio.run(bridge._route_and_respond(user_id=12345, text="2"))
        self.assertIn("Clicked 'Close (Button, top-right)'", reply2)
        self.assertIsNone(markup2)
        self.assertEqual(recorded_calls[-1]["x"], 1890)
        self.assertEqual(recorded_calls[-1]["y"], 20)

    def test_close_tab_and_leave_fast_path_and_pronoun_autoplay_guard(self) -> None:
        from jarvis.core.fast_path import route_fast_path
        from jarvis.pc.pc_control import open_website

        self.assertEqual(
            route_fast_path("Close the current tab and leave"),
            ("pc_control", {"action": "close_tab"}),
        )
        guard_msg = open_website("youtube_music", query="it", autoplay=True, dry_run=False)
        self.assertIn("specify the exact song or video name", guard_msg.lower())


if __name__ == "__main__":
    unittest.main()
