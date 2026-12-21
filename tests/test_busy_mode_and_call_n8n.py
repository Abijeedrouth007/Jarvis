from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.channels.telegram_bridge import TelegramJarvisBridge
from jarvis.core.busy_mode import (
    format_busy_status,
    get_busy_mode,
    pull_remote_call_state,
    resolve_call_busy_webhook_url,
    set_busy_mode,
    set_call_mode,
)
from jarvis.core.fast_path import route_fast_path
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from voice_assistant import parse_text_command


class TestBusyModeAndCallN8n(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "memory.db"
        self.trace_path = Path(self._tmp.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.db_path)
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self.memory.close()
        self._tmp.cleanup()

    def test_busy_mode_persistence_and_n8n_sync(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "ok", "busy": True}

        with patch.dict(
            "os.environ",
            {
                "N8N_WEBHOOK_URL": "https://abhirock009.app.n8n.cloud/webhook/jarvis-automation-hub",
                "N8N_WEBHOOK_SECRET": "test-secret-xyz",
            },
            clear=False,
        ), patch("jarvis.core.busy_mode.requests.post", return_value=mock_resp) as mock_post:
            self.assertEqual(
                resolve_call_busy_webhook_url(),
                "https://abhirock009.app.n8n.cloud/webhook/jarvis-call-busy",
            )
            state, msg = set_busy_mode(
                self.memory,
                busy=True,
                reason="in a client meeting",
                sync_n8n=True,
                dry_run=False,
            )

        self.assertTrue(state["busy"])
        self.assertEqual(state["ring_seconds"], 0)
        self.assertTrue(state["answer_immediately"])
        self.assertIn("in a client meeting", state["greeting"])
        self.assertIn("Busy Mode is ON", msg)
        self.assertIn("synced to n8n", msg)
        mock_post.assert_called_once()
        url_arg = mock_post.call_args[0][0]
        self.assertEqual(url_arg, "https://abhirock009.app.n8n.cloud/webhook/jarvis-call-busy")
        self.assertEqual(mock_post.call_args[1]["headers"]["X-Jarvis-Secret"], "test-secret-xyz")
        self.assertTrue(mock_post.call_args[1]["json"]["busy"])

        # Persists across JarvisMemory instances
        with JarvisMemory(self.db_path) as reopened:
            reloaded = get_busy_mode(reopened)
            self.assertTrue(reloaded["busy"])
            self.assertEqual(reloaded["reason"], "in a client meeting")
            self.assertEqual(reloaded["ring_seconds"], 0)

        # Turn OFF in dry_run skips HTTP and restores 15s ring
        with patch("jarvis.core.busy_mode.requests.post") as mock_post_off:
            state_off, msg_off = set_busy_mode(
                self.memory,
                busy=False,
                sync_n8n=True,
                dry_run=True,
            )
        mock_post_off.assert_not_called()
        self.assertFalse(state_off["busy"])
        self.assertEqual(state_off["ring_seconds"], 15)
        self.assertEqual(state_off["reason"], "")
        self.assertIn("Busy Mode is OFF", msg_off)
        self.assertIn("DRY RUN", msg_off)

    def test_busy_mode_via_client_tool_preserves_tool_surface(self) -> None:
        client_tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=True, mode="daily"
        )
        try:
            on_out = asyncio.run(
                client_tools.handle(
                    "trigger_n8n_automation",
                    {"action": "set_busy_mode", "payload": {"busy": True, "reason": "deep work"}},
                )
            )
            self.assertIn("Busy Mode is ON", on_out)
            self.assertIn("deep work", on_out)

            status_out = asyncio.run(
                client_tools.handle("trigger_n8n_automation", {"action": "get_busy_mode"})
            )
            self.assertIn("Busy Mode is ON", status_out)

            off_out = asyncio.run(
                client_tools.handle("trigger_n8n_automation", {"action": "busy_off"})
            )
            self.assertIn("Busy Mode is OFF", off_out)

            vm_out = asyncio.run(
                client_tools.handle(
                    "trigger_n8n_automation",
                    {"action": "set_call_mode", "payload": {"mode": "voicemail"}},
                )
            )
            self.assertIn("Voicemail switchback", vm_out)
            self.assertEqual(get_busy_mode(self.memory)["call_mode"], "voicemail")

            el_out = asyncio.run(
                client_tools.handle(
                    "trigger_n8n_automation",
                    {"action": "set_call_mode", "payload": {"mode": "elevenlabs"}},
                )
            )
            self.assertIn("ElevenLabs AI Receptionist", el_out)
            self.assertEqual(get_busy_mode(self.memory)["call_mode"], "elevenlabs")
        finally:
            client_tools.stop()

    def test_fast_path_and_text_cli_busy_commands(self) -> None:
        self.assertEqual(
            route_fast_path("Jarvis turn on busy mode"),
            ("trigger_n8n_automation", {"action": "set_busy_mode", "payload": {"busy": True}}),
        )
        self.assertEqual(
            route_fast_path("I'm busy in a meeting"),
            (
                "trigger_n8n_automation",
                {"action": "set_busy_mode", "payload": {"busy": True, "reason": "a meeting"}},
            ),
        )
        self.assertEqual(
            route_fast_path("busy mode off"),
            ("trigger_n8n_automation", {"action": "set_busy_mode", "payload": {"busy": False}}),
        )
        self.assertEqual(
            route_fast_path("busy status"),
            ("trigger_n8n_automation", {"action": "get_busy_mode"}),
        )
        self.assertEqual(
            route_fast_path("switch call mode to voicemail"),
            ("trigger_n8n_automation", {"action": "set_call_mode", "payload": {"mode": "voicemail"}}),
        )
        self.assertEqual(
            route_fast_path("switch call mode to elevenlabs"),
            ("trigger_n8n_automation", {"action": "set_call_mode", "payload": {"mode": "elevenlabs"}}),
        )
        self.assertEqual(
            route_fast_path("call mode status"),
            ("trigger_n8n_automation", {"action": "get_call_mode"}),
        )

        self.assertEqual(
            parse_text_command("callmode voicemail"),
            ("trigger_n8n_automation", {"action": "set_call_mode", "payload": {"mode": "voicemail"}}),
        )
        self.assertEqual(
            parse_text_command("callmode status"),
            ("trigger_n8n_automation", {"action": "get_call_mode"}),
        )

        self.assertEqual(
            parse_text_command("busy on client call"),
            (
                "trigger_n8n_automation",
                {"action": "set_busy_mode", "payload": {"busy": True, "reason": "client call"}},
            ),
        )
        self.assertEqual(
            parse_text_command("busy off"),
            ("trigger_n8n_automation", {"action": "set_busy_mode", "payload": {"busy": False}}),
        )
        self.assertEqual(
            parse_text_command("busy status"),
            ("trigger_n8n_automation", {"action": "get_busy_mode"}),
        )

    def test_telegram_busy_command_and_auth_gate(self) -> None:
        client_tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=True, mode="all", text_mode=True
        )
        try:
            bridge = TelegramJarvisBridge(
                allowed_user_ids=frozenset({42}),
                memory=self.memory,
                client_tools=client_tools,
                trace_logger=self.trace,
                mode="all",
                dry_run=True,
            )

            # Unauthorized user silently rejected
            bad_msg = SimpleNamespace(text="/busy on", reply_text=AsyncMock())
            bad_update = SimpleNamespace(effective_user=SimpleNamespace(id=999), message=bad_msg)
            asyncio.run(bridge.handle_busy(bad_update, None))
            bad_msg.reply_text.assert_not_called()
            self.assertFalse(get_busy_mode(self.memory)["busy"])

            # Authorized user turns busy ON with reason
            ok_msg = SimpleNamespace(text="/busy on client demo", reply_text=AsyncMock())
            ok_update = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=ok_msg)
            asyncio.run(bridge.handle_busy(ok_update, None))
            self.assertTrue(get_busy_mode(self.memory)["busy"])
            self.assertEqual(get_busy_mode(self.memory)["reason"], "client demo")
            sent_text = ok_msg.reply_text.call_args[0][0]
            self.assertIn("Busy Mode is ON", sent_text)

            # Authorized user turns busy OFF
            off_msg = SimpleNamespace(text="/busy off", reply_text=AsyncMock())
            off_update = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=off_msg)
            asyncio.run(bridge.handle_busy(off_update, None))
            self.assertFalse(get_busy_mode(self.memory)["busy"])

            # Authorized user switches call mode to voicemail (0 ElevenLabs tokens)
            vm_msg = SimpleNamespace(text="/callmode voicemail", reply_text=AsyncMock())
            vm_update = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=vm_msg)
            asyncio.run(bridge.handle_callmode(vm_update, None))
            self.assertEqual(get_busy_mode(self.memory)["call_mode"], "voicemail")
            self.assertIn("0 ElevenLabs tokens", vm_msg.reply_text.call_args[0][0])
        finally:
            client_tools.stop()

    def test_pull_remote_call_state_and_call_control_mode(self) -> None:
        state_dec, _ = set_busy_mode(
            self.memory,
            busy=False,
            call_control_mode="decline_only",
            sync_n8n=False,
        )
        self.assertFalse(state_dec["busy"])
        self.assertEqual(state_dec["call_control_mode"], "decline_only")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "ok",
            "busy": True,
            "call_control_mode": "busy_all",
            "reason": "in a meeting",
            "ring_seconds": 0,
            "call_mode": "voicemail",
            "updated_at": "2026-12-19T13:20:00",
            "unread_voicemail_count": 1,
            "unread_voicemails": [
                {
                    "id": "vm_1",
                    "call_sid": "CA_TEST_VM_1",
                    "caller_name": "Rohan",
                    "caller_number": "+919800001111",
                    "priority": "P2",
                    "summary": "Please call back about invoice.",
                    "timestamp": "2026-12-19T13:19:00Z",
                }
            ],
        }
        with patch.dict(
            "os.environ",
            {
                "N8N_CALL_BUSY_WEBHOOK_URL": "https://jarvis-call-worker.abijithrauth5.workers.dev/webhook/jarvis-call-busy",
                "N8N_WEBHOOK_SECRET": "sec-123",
            },
            clear=False,
        ), patch("jarvis.core.busy_mode.requests.post", return_value=mock_resp):
            ok, pulled = pull_remote_call_state(self.memory)

        self.assertTrue(ok)
        self.assertTrue(pulled["busy"])
        self.assertEqual(pulled["call_control_mode"], "busy_all")
        self.assertEqual(pulled["call_mode"], "voicemail")
        self.assertEqual(pulled["reason"], "in a meeting")
        self.assertEqual(pulled["unread_voicemail_count"], 1)
        self.assertEqual(len(pulled["unread_voicemails"]), 1)
        self.assertEqual(pulled["unread_voicemails"][0]["call_sid"], "CA_TEST_VM_1")
        # Ensure voicemail sync does NOT pollute memory.db notes
        self.assertEqual(self.memory.get_notes(), [])

    def test_n8n_workflow_json_integrity_and_no_hardcoded_secrets(self) -> None:
        n8n_dir = PROJECT_ROOT / "n8n"
        for filename in ("jarvis_automation_hub.json", "jarvis_call_receptionist.json"):
            wf_path = n8n_dir / filename
            self.assertTrue(wf_path.exists(), f"Missing {wf_path}")
            raw_text = wf_path.read_text(encoding="utf-8")
            # Ensure no real secrets leaked into workflow JSON
            for forbidden in ("sk_", "AIza", "ghp_", "xoxb-"):
                if forbidden == "sk_" or forbidden == "AIza" or forbidden == "ghp_":
                    # Allowed inside regex literal only, not as a real key value
                    self.assertNotRegex(raw_text, rf"{forbidden}[A-Za-z0-9]{{12,}}")
            wf = json.loads(raw_text)
            node_names = {n["name"] for n in wf["nodes"]}
            connections = wf["connections"]
            for src_name, port_map in connections.items():
                self.assertIn(src_name, node_names, f"{filename}: unknown source node {src_name!r}")
                for branches in port_map.get("main", []):
                    for edge in branches:
                        self.assertIn(
                            edge["node"],
                            node_names,
                            f"{filename}: unknown target node {edge['node']!r} from {src_name!r}",
                        )

        # Verify Call Receptionist has all 5 isolated webhooks (incl. Twilio Voicemail Switchback) and Telegram error wiring
        call_wf = json.loads((n8n_dir / "jarvis_call_receptionist.json").read_text(encoding="utf-8"))
        paths = {
            n["parameters"].get("path")
            for n in call_wf["nodes"]
            if n.get("type") == "n8n-nodes-base.webhook"
        }
        self.assertEqual(
            paths,
            {
                "jarvis-call-busy",
                "jarvis-call-precheck",
                "jarvis-call-summary",
                "jarvis-twilio-voice",
                "jarvis-call-voicemail",
            },
        )
        for tg_name in ("Send Telegram call summary", "Send Telegram voicemail alert"):
            tg_node = next(n for n in call_wf["nodes"] if n["name"] == tg_name)
            self.assertTrue(tg_node.get("retryOnFail"))
            self.assertEqual(tg_node.get("onError"), "continueErrorOutput")
            self.assertEqual(len(call_wf["connections"][tg_name]["main"]), 2)


if __name__ == "__main__":
    unittest.main()
