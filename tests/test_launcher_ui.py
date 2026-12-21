from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
import urllib.error
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.channels.telegram_bridge import (
    PendingConfirmationStore,
    TelegramJarvisBridge,
    _call_local_launcher,
    extract_disambiguation_options,
    match_disambiguation_reply,
    run_polling_with_retry,
)
from jarvis.core.fast_path import route_fast_path
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.pc.pc_control import pc_control
from jarvis.pc.uia_locator import UIAElementSnapshot, score_and_match_elements
from voice_assistant import parse_text_command
from jarvis.ui.launcher import (
    JarvisProcessManager,
    acquire_pid_lock,
    create_launcher_server,
    is_launcher_running,
    is_valid_local_host,
    is_valid_local_origin,
    release_pid_lock,
)


class _FakeProcess:
    _next_pid = 40000

    def __init__(self, cmd: list[str], kwargs: dict) -> None:
        _FakeProcess._next_pid += 1
        self.pid = _FakeProcess._next_pid
        self.cmd = list(cmd)
        self.kwargs = dict(kwargs)
        self.env = dict(kwargs.get("env", {}))
        self._rc: int | None = None
        self.terminated = False
        self.killed = False
        stdout_handle = kwargs.get("stdout")
        if stdout_handle is not None and hasattr(stdout_handle, "write"):
            stdout_handle.write("fake child output line\n")
            stdout_handle.flush()

    def poll(self) -> int | None:
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        self._rc = 0

    def kill(self) -> None:
        self.killed = True
        self._rc = -9

    def wait(self, timeout: float | None = None) -> int:
        if self._rc is None:
            self._rc = 0
        return self._rc


class TestJarvisLauncherManagerAndHttp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.logs_dir = Path(self.tmp_dir.name) / "logs"
        self.spawned: list[_FakeProcess] = []

        def fake_popen(cmd, **kwargs):
            proc = _FakeProcess(cmd=cmd, kwargs=kwargs)
            self.spawned.append(proc)
            return proc

        self.manager = JarvisProcessManager(
            project_root=PROJECT_ROOT,
            logs_dir=self.logs_dir,
            python_executable=Path("C:/fake/.venv/Scripts/python.exe"),
            backend="live",
            mode="all",
            dry_run=True,
            launcher_url="http://127.0.0.1:8765",
            launcher_token="test-secret-token",
            popen_factory=fake_popen,
        )

    def tearDown(self) -> None:
        self.manager.stop_all()
        self.tmp_dir.cleanup()

    def test_voice_single_instance_file_logs_and_telegram_independence(self) -> None:
        res1 = self.manager.handle_action("start_voice_live")
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["status"]["voice"]["running"])
        self.assertEqual(res1["status"]["voice"]["profile"], "voice_live")
        first_proc = self.spawned[0]
        self.assertFalse(first_proc.kwargs.get("shell", True))
        self.assertIn("--backend", first_proc.cmd)
        self.assertIn("live", first_proc.cmd)
        self.assertIn("--dry-run", first_proc.cmd)
        self.assertEqual(first_proc.env["JARVIS_LAUNCHER_TOKEN"], "test-secret-token")

        # Child stdout redirected directly to a file under logs/ (no unread PIPE)
        self.assertTrue((self.logs_dir / "launcher_voice.log").exists())
        logs = self.manager.recent_logs()
        self.assertTrue(any("fake child output line" in item["message"] for item in logs))

        # Starting Telegram should not disturb Voice
        res_tg = self.manager.handle_action("start_telegram")
        self.assertTrue(res_tg["ok"])
        self.assertTrue(res_tg["status"]["telegram"]["running"])
        self.assertTrue(res_tg["status"]["voice"]["running"])
        self.assertFalse(first_proc.terminated)

        # Switching Voice to wake_live must cleanly terminate previous voice process
        res2 = self.manager.handle_action("start_wake_live")
        self.assertTrue(res2["ok"])
        self.assertTrue(first_proc.terminated)
        self.assertEqual(res2["status"]["voice"]["profile"], "wake_live")
        self.assertIn("--wake", self.spawned[2].cmd)

        # Stop all stops both slots
        res_stop = self.manager.handle_action("stop_all")
        self.assertTrue(res_stop["ok"])
        self.assertFalse(res_stop["status"]["voice"]["running"])
        self.assertFalse(res_stop["status"]["telegram"]["running"])

    def test_config_updates_including_backend_apply_to_next_launch(self) -> None:
        self.assertFalse(self.manager.handle_action("set_config", mode="invalid_mode")["ok"])
        self.assertFalse(self.manager.handle_action("set_config", backend="invalid")["ok"])

        ok = self.manager.handle_action("set_config", backend="elevenlabs", mode="pc", dry_run=False)
        self.assertTrue(ok["ok"])
        self.assertEqual(
            ok["status"]["config"],
            {"backend": "elevenlabs", "mode": "pc", "dry_run": False},
        )

        self.manager.handle_action("start_wake")
        cmd = self.spawned[-1].cmd
        self.assertIn("--wake", cmd)
        self.assertIn("--mode", cmd)
        self.assertIn("pc", cmd)
        self.assertIn("--live", cmd)
        self.assertIn("elevenlabs", cmd)

    def test_set_config_auto_reloads_running_voice_on_mode_switch(self) -> None:
        # Start voice in daily mode
        self.manager.handle_action("set_config", mode="daily")
        started = self.manager.handle_action("start_voice_live")
        self.assertTrue(started["ok"])
        self.assertIn("--mode", self.spawned[-1].cmd)
        self.assertEqual(self.spawned[-1].cmd[self.spawned[-1].cmd.index("--mode") + 1], "daily")
        first_proc = self.spawned[-1]

        # Switching to all-tools mode while voice is running must auto-reload voice with --mode all
        switched = self.manager.handle_action("set_config", mode="all")
        self.assertTrue(switched["ok"])
        self.assertIn("voice", switched.get("reloaded", []))
        self.assertIsNotNone(first_proc.poll())
        self.assertEqual(self.spawned[-1].cmd[self.spawned[-1].cmd.index("--mode") + 1], "all")

    def test_sync_mobile_bridge_drains_and_executes_queued_pc_commands(self) -> None:
        from unittest.mock import patch

        queued = [
            {"id": "pc_2", "command": "mute on my pc", "status": "queued_online"},
            {"id": "pc_1", "command": "set volume to 40 on my laptop", "status": "queued_online"},
        ]
        with (
            patch("jarvis.core.busy_mode.send_pc_heartbeat", return_value=(True, queued)) as mock_hb,
            patch("jarvis.core.busy_mode.pull_remote_call_state", return_value=(True, {"call_control_mode": "off"})),
        ):
            res = self.manager.sync_mobile_bridge()
        self.assertTrue(res["ok"])
        mock_hb.assert_called_once_with(drain_queue=True)
        executed = res["executed"]
        self.assertEqual(len(executed), 2)
        # FIFO order: pc_1 executed before pc_2
        self.assertEqual(executed[0]["id"], "pc_1")
        self.assertEqual(executed[0]["tool"], "pc_control")
        self.assertIn("40%", executed[0]["output"])
        self.assertEqual(executed[1]["id"], "pc_2")
        self.assertEqual(executed[1]["tool"], "pc_control")
        self.assertIn("mute", executed[1]["output"].lower())

    def test_host_origin_and_strict_localhost_guardrails(self) -> None:
        with self.assertRaises(ValueError):
            create_launcher_server(self.manager, host="0.0.0.0", port=0)

        self.assertTrue(is_valid_local_host("127.0.0.1:8765", 8765))
        self.assertTrue(is_valid_local_host("localhost:8765", 8765))
        self.assertFalse(is_valid_local_host("evil.com:8765", 8765))
        self.assertFalse(is_valid_local_host("", 8765))

        self.assertTrue(is_valid_local_origin(None, 8765))
        self.assertTrue(is_valid_local_origin("http://127.0.0.1:8765", 8765))
        self.assertFalse(is_valid_local_origin("https://evil.example", 8765))

    def test_pid_lock_acquire_and_release(self) -> None:
        pid_file = Path(self.tmp_dir.name) / "launcher.pid"
        self.assertTrue(acquire_pid_lock(pid_file))
        self.assertTrue(pid_file.exists())
        release_pid_lock(pid_file)
        self.assertFalse(pid_file.exists())

    def test_http_server_auth_csrf_and_end_to_end_launcher_client(self) -> None:
        server = create_launcher_server(self.manager, host="127.0.0.1", port=0)
        port = server.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        token_headers = {"X-Jarvis-Token": "test-secret-token"}
        try:
            self.assertTrue(is_launcher_running(base_url))

            # GET / injects session token into control page HTML
            with opener.open(f"{base_url}/", timeout=2.0) as resp:
                html = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("test-secret-token", html)
                self.assertIn("J.A.R.V.I.S.", html)
                self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))

            # GET /api/status and /api/logs WITHOUT token -> 403 Forbidden
            for protected in ("/api/status", "/api/logs"):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(f"{base_url}{protected}", timeout=2.0)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

            # GET /api/status WITH token -> 200 OK
            req_st = urllib.request.Request(f"{base_url}/api/status", headers=token_headers)
            with opener.open(req_st, timeout=2.0) as resp:
                st = json.loads(resp.read().decode("utf-8"))
                self.assertIn("voice", st)
                self.assertIn("telegram", st)
                self.assertIn("env_ready", st)

            # Cross-origin Origin header rejected even with token
            csrf_req = urllib.request.Request(
                f"{base_url}/api/action",
                data=json.dumps({"action": "start_voice_live"}).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Jarvis-Token": "test-secret-token",
                    "Origin": "https://attacker.example",
                },
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(csrf_req, timeout=2.0)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            # POST /api/action without token -> 403 Forbidden
            bad_req = urllib.request.Request(
                f"{base_url}/api/action",
                data=json.dumps({"action": "start_voice_live"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(bad_req, timeout=2.0)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            # _call_local_launcher with valid token succeeds
            msg = _call_local_launcher(
                "start_voice_live",
                launcher_url=base_url,
                launcher_token="test-secret-token",
            )
            self.assertIn("Started Voice (Gemini Live)", msg)
            self.assertTrue(self.manager.status()["voice"]["running"])

            msg_stop = _call_local_launcher(
                "stop_voice",
                launcher_url=base_url,
                launcher_token="test-secret-token",
            )
            self.assertIn("Stopped Jarvis voice", msg_stop)
            self.assertFalse(self.manager.status()["voice"]["running"])
        finally:
            server.shutdown()
            server.server_close()


class TestTelegramStartControlButtonsAndRetry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.memory = JarvisMemory(self.tmp_path / "memory.db")
        self.trace = TraceLogger(self.tmp_path / "trace.jsonl")
        self.tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=True, mode="all", text_mode=True
        )
        self.allowed_uid = 555666777
        self.attacker_uid = 111000999
        self.launcher_calls: list[str] = []
        self.bridge = TelegramJarvisBridge(
            allowed_user_ids=frozenset({self.allowed_uid}),
            memory=self.memory,
            client_tools=self.tools,
            trace_logger=self.trace,
            mode="all",
            dry_run=True,
            confirmations=PendingConfirmationStore(),
            launcher_action=lambda act: self.launcher_calls.append(act) or f"OK:{act}",
        )

    def tearDown(self) -> None:
        self.tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_start_sends_inline_activation_buttons_and_callbacks_work(self) -> None:
        msg = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg)
        asyncio.run(self.bridge.handle_start(update, None))

        msg.reply_text.assert_awaited_once()
        markup = msg.reply_text.await_args.kwargs["reply_markup"]
        self.assertIsNotNone(markup)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("ctl:start_voice_live", callbacks)
        self.assertIn("ctl:start_voice_elevenlabs", callbacks)
        self.assertIn("ctl:start_wake_live", callbacks)
        self.assertIn("ctl:stop_voice", callbacks)
        self.assertIn("ctl:pc_status", callbacks)
        self.assertIn("ctl:schedule", callbacks)

        # Authorized tap on ctl:start_voice_live
        cb_msg = SimpleNamespace(reply_text=AsyncMock())
        query = SimpleNamespace(
            data="ctl:start_voice_live",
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
        self.assertEqual(self.launcher_calls, ["start_voice_live"])
        self.assertEqual(cb_msg.reply_text.await_args.args[0], "OK:start_voice_live")

        # Unauthorized tap on ctl:start_voice_live is silently blocked
        bad_query = SimpleNamespace(
            data="ctl:start_voice_live",
            answer=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            message=SimpleNamespace(reply_text=AsyncMock()),
        )
        asyncio.run(
            self.bridge.handle_callback(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.attacker_uid), callback_query=bad_query),
                None,
            )
        )
        bad_query.answer.assert_not_awaited()
        self.assertEqual(self.launcher_calls, ["start_voice_live"])

    def test_polling_startup_network_retry_and_fatal_error_passthrough(self) -> None:
        sleeps: list[float] = []
        attempts = [0]

        class _FakeApp:
            def run_polling(self, drop_pending_updates=True):
                attempts[0] += 1
                if attempts[0] < 3:
                    raise OSError("getaddrinfo failed")
                return None

        run_polling_with_retry(
            lambda: _FakeApp(),
            initial_backoff_secs=2.0,
            max_backoff_secs=10.0,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(attempts[0], 3)
        self.assertEqual(sleeps, [2.0, 4.0])

        class _BadTokenApp:
            def run_polling(self, drop_pending_updates=True):
                raise ValueError("InvalidToken")

        with self.assertRaises(ValueError):
            run_polling_with_retry(lambda: _BadTokenApp(), sleep_fn=sleeps.append)

    def test_hover_over_new_tab_uia_aliases_and_ctrl_t(self) -> None:
        # 1. Hover over strips leading 'over ' cleanly
        self.assertEqual(
            parse_text_command("Hover over search"),
            ("screen_cursor", {"target": "search", "action": "move"}),
        )
        self.assertEqual(
            parse_text_command("Hover over + symbol"),
            ("screen_cursor", {"target": "+ symbol", "action": "move"}),
        )
        # 2. Open new tab routes to pc_control new_tab / chrome_new_tab instead of open_app
        self.assertEqual(route_fast_path("Open new tab"), ("pc_control", {"action": "new_tab"}))
        self.assertEqual(
            route_fast_path("Open new tab in chrome"),
            ("pc_control", {"action": "chrome_new_tab"}),
        )
        sent_vks: list[int] = []
        out = pc_control("new_tab", dry_run=False, hotkey_sender=sent_vks.append)
        self.assertIn("Opened a new tab", out)
        self.assertEqual(sent_vks, [0x54])

        # 3. UIA resolves '+ symbol' and '+' to Chrome's 'New Tab' button offline
        elems = [
            UIAElementSnapshot(name="New Tab", control_type="Button", rect=(300, 10, 332, 42)),
            UIAElementSnapshot(name="Close", control_type="Button", rect=(1880, 10, 1915, 42)),
        ]
        res_plus = score_and_match_elements("+ symbol", elems)
        self.assertEqual(res_plus["status"], "found")
        self.assertEqual(res_plus["matches"][0]["label"], "New Tab")
        res_exact_plus = score_and_match_elements("+", elems)
        self.assertEqual(res_exact_plus["status"], "found")
        self.assertEqual(res_exact_plus["matches"][0]["label"], "New Tab")

    def test_telegram_disambiguation_buttons_text_followup_and_stop_command(self) -> None:
        self.assertEqual(
            extract_disambiguation_options(
                "I found multiple matches for 'search': 'Tab search', 'Address and search bar'. Which one should I use?"
            ),
            ["Tab search", "Address and search bar"],
        )
        self.assertEqual(
            match_disambiguation_reply("Search bar", ["Tab search", "Address and search bar"]),
            "Address and search bar",
        )

        # Simulate ambiguous screen_cursor -> user replies 'Search bar' -> resolves cursor instead of web_search!
        calls: list[tuple[str, dict]] = []

        class _FakeTools:
            def is_registered(self, name: str) -> bool:
                return name == "screen_cursor"

            async def handle(self, name: str, params: dict) -> str:
                calls.append((name, dict(params)))
                if params.get("target") == "search":
                    return (
                        "I found multiple matches for 'search': "
                        "'Tab search', 'Address and search bar'. Which one should I use?"
                    )
                return f"Moved cursor to '{params.get('target')}'."

        disamb_bridge = TelegramJarvisBridge(
            allowed_user_ids=frozenset({self.allowed_uid}),
            memory=self.memory,
            client_tools=_FakeTools(),
            trace_logger=self.trace,
            mode="all",
            dry_run=True,
            launcher_action=lambda act: self.launcher_calls.append(act) or f"OK:{act}",
        )

        # Step 1: Hover over search -> returns inline buttons for both options
        msg1 = SimpleNamespace(text="Hover over search", reply_text=AsyncMock())
        asyncio.run(
            disamb_bridge.handle_text(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg1),
                None,
            )
        )
        markup = msg1.reply_text.await_args.kwargs["reply_markup"]
        self.assertIsNotNone(markup)
        btn_labels = [row[0].text for row in markup.inline_keyboard]
        self.assertEqual(btn_labels, ["Tab search", "Address and search bar"])

        # Step 2: Plain text follow-up 'Search bar' resolves to 'Address and search bar' (NOT web_search!)
        msg2 = SimpleNamespace(text="Search bar", reply_text=AsyncMock())
        asyncio.run(
            disamb_bridge.handle_text(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg2),
                None,
            )
        )
        self.assertEqual(calls[-1], ("screen_cursor", {"target": "Address and search bar", "action": "move", "confirm": False}))
        self.assertIn("Moved cursor to 'Address and search bar'", msg2.reply_text.await_args.args[0])

        # Step 3: /stop and /end commands
        msg_stop = SimpleNamespace(text="/stop", reply_text=AsyncMock())
        asyncio.run(
            disamb_bridge.handle_stop(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg_stop),
                None,
            )
        )
        self.assertEqual(self.launcher_calls[-1], "stop_voice")

        msg_end_tg = SimpleNamespace(text="/end this stop telegram bridge", reply_text=AsyncMock())
        asyncio.run(
            disamb_bridge.handle_stop(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.allowed_uid), message=msg_end_tg),
                None,
            )
        )
        self.assertEqual(self.launcher_calls[-1], "stop_telegram")

        # Unauthorized /stop silently blocked
        msg_unauth = SimpleNamespace(text="/stop all", reply_text=AsyncMock())
        asyncio.run(
            disamb_bridge.handle_stop(
                SimpleNamespace(effective_user=SimpleNamespace(id=self.attacker_uid), message=msg_unauth),
                None,
            )
        )
        msg_unauth.reply_text.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
