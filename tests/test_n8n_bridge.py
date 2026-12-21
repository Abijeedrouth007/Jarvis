from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from jarvis.channels.gemini_live import BLOCKING_TOOLS, TOOL_SCHEMA_SPECS
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.integrations.n8n_bridge import trigger_n8n_automation
from voice_assistant import parse_text_command


class TestN8nBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "memory.db"
        self.trace_path = Path(self._tmp.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.db_path)
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        if hasattr(self.memory, "close"):
            self.memory.close()
        self._tmp.cleanup()

    def test_whatsapp_requires_confirmation_gate(self) -> None:
        client_tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=False, mode="daily"
        )
        res = asyncio.run(
            client_tools.handle(
                "trigger_n8n_automation",
                {
                    "action": "send_whatsapp",
                    "to": "+919876543210",
                    "message": "Running 10 minutes late",
                    "confirm": False,
                },
            )
        )
        self.assertIn("Confirmation required", res)
        self.assertIn("+919876543210", res)

    def test_whatsapp_dry_run_skips_http(self) -> None:
        client_tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=True, mode="all"
        )
        with patch("jarvis.integrations.n8n_bridge.requests.post") as mock_post:
            res = asyncio.run(
                client_tools.handle(
                    "trigger_n8n_automation",
                    {
                        "action": "send_whatsapp",
                        "to": "+919876543210",
                        "message": "Hello from Jarvis",
                        "confirm": True,
                    },
                )
            )
        self.assertTrue(res.startswith("[DRY RUN]"))
        mock_post.assert_not_called()

    def test_whatsapp_confirmed_posts_webhook_with_secret(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "ok", "action": "send_whatsapp"}

        with patch.dict(
            "os.environ",
            {
                "N8N_WEBHOOK_URL": "https://example.app.n8n.cloud/webhook/jarvis-automation-hub",
                "N8N_WEBHOOK_SECRET": "top-secret-123",
                "N8N_WHATSAPP_PHONE_NUMBER_ID": "1234567890",
            },
            clear=False,
        ), patch("jarvis.integrations.n8n_bridge.requests.post", return_value=mock_resp) as mock_post:
            res = trigger_n8n_automation(
                action="send_whatsapp",
                to="+919876543210",
                message="Meeting starts in 5 mins",
                confirm=True,
                dry_run=False,
            )

        self.assertIn("WhatsApp message sent", res)
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["headers"]["X-Jarvis-Secret"], "top-secret-123")
        self.assertEqual(kwargs["json"]["action"], "send_whatsapp")
        self.assertEqual(kwargs["json"]["phone_number_id"], "1234567890")
        self.assertEqual(kwargs["json"]["to"], "+919876543210")

    def test_draft_gmail_runs_without_confirm_and_handles_401(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.json.return_value = {"message": "Unauthorized"}

        with patch.dict(
            "os.environ",
            {"N8N_WEBHOOK_URL": "https://example.app.n8n.cloud/webhook/jarvis-automation-hub"},
            clear=False,
        ), patch("jarvis.integrations.n8n_bridge.requests.post", return_value=mock_resp):
            res = trigger_n8n_automation(
                action="draft_gmail",
                to="alex@example.com",
                subject="Quick update",
                message="Here is the summary.",
                confirm=False,
                dry_run=False,
            )
        self.assertIn("401 Unauthorized", res)

    def test_custom_future_action_with_json_payload(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "ok", "message": "notion page created"}

        with patch.dict(
            "os.environ",
            {"N8N_WEBHOOK_URL": "https://example.app.n8n.cloud/webhook/jarvis-automation-hub"},
            clear=False,
        ), patch("jarvis.integrations.n8n_bridge.requests.post", return_value=mock_resp) as mock_post:
            res = trigger_n8n_automation(
                action="create_notion_note",
                payload=json.dumps({"title": "Sprint Ideas", "tag": "jarvis"}),
                confirm=True,
                dry_run=False,
            )
        self.assertIn("notion page created", res)
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["json"]["action"], "create_notion_note")
        self.assertEqual(kwargs["json"]["title"], "Sprint Ideas")

    def test_gemini_live_and_text_cli_shortcuts(self) -> None:
        from jarvis.channels.gemini_live import NON_BLOCKING_TOOLS

        self.assertIn("trigger_n8n_automation", NON_BLOCKING_TOOLS)
        self.assertIn("trigger_n8n_automation", TOOL_SCHEMA_SPECS)

        tool, params = parse_text_command("whatsapp +919876543210 On my way confirm")
        self.assertEqual(tool, "trigger_n8n_automation")
        self.assertEqual(params["action"], "send_whatsapp")
        self.assertEqual(params["to"], "+919876543210")
        self.assertEqual(params["message"], "On my way")
        self.assertTrue(params["confirm"])

        tool2, params2 = parse_text_command('n8n draft_gmail {"to":"a@b.com","subject":"Hi","message":"Test"}')
        self.assertEqual(tool2, "trigger_n8n_automation")
        self.assertEqual(params2["action"], "draft_gmail")
        self.assertEqual(params2["subject"], "Hi")

    def test_n8n_workflow_json_is_valid(self) -> None:
        wf_path = Path(__file__).resolve().parent.parent / "n8n" / "jarvis_automation_hub.json"
        self.assertTrue(wf_path.exists())
        data = json.loads(wf_path.read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "Jarvis Automation Hub")
        node_names = {n["name"] for n in data["nodes"]}
        self.assertIn("Receive Jarvis request", node_names)
        self.assertIn("Route by action", node_names)
        self.assertIn("Send WhatsApp message", node_names)
        self.assertIn("Create Gmail draft", node_names)
        self.assertIn("Send Gmail message", node_names)
        self.assertIn("Respond 200 OK", node_names)
        self.assertIn("Respond 400 Unknown Action", node_names)
        self.assertIn("Respond 5xx Error", node_names)
        self.assertIn("Search Gmail messages", node_names)
        self.assertIn("Search Notion pages", node_names)
        self.assertIn("Save Notion page", node_names)
        self.assertIn("Search Google Drive", node_names)

    def test_gmail_notion_and_drive_n8n_hub_actions(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "ok",
            "result": [{"subject": "Project Kickoff"}, {"subject": "Invoice #42"}],
        }

        with patch.dict(
            "os.environ",
            {"N8N_WEBHOOK_URL": "https://example.app.n8n.cloud/webhook/jarvis-automation-hub"},
            clear=False,
        ), patch("jarvis.integrations.n8n_bridge.requests.post", return_value=mock_resp) as mock_post:
            r_gmail = trigger_n8n_automation(action="summarize_unread", dry_run=False)
            self.assertIn("Project Kickoff", r_gmail)
            self.assertEqual(mock_post.call_args.kwargs["json"]["action"], "search_gmail")
            self.assertEqual(mock_post.call_args.kwargs["json"]["query"], "is:unread")

            r_notion = trigger_n8n_automation(
                action="save_notion_page",
                subject="Jarvis Roadmap",
                message="Consolidate tools to 15.",
                dry_run=False,
            )
            self.assertIn("Saved Notion page 'Jarvis Roadmap'", r_notion)

            r_drive = trigger_n8n_automation(action="search_drive", query="Resume", dry_run=False)
            self.assertIn("Found 2 result(s)", r_drive)

    def test_whatsapp_rejects_unmapped_self_and_resolves_saved_contact(self) -> None:
        client_tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=False, mode="daily"
        )
        # 1. Without whatsapp.self saved, 'self' is rejected cleanly before confirmation/HTTP
        with patch.dict("os.environ", {"N8N_WHATSAPP_DEFAULT_TO": ""}, clear=False), patch(
            "jarvis.integrations.n8n_bridge.requests.post"
        ) as mock_post:
            res_missing = asyncio.run(
                client_tools.handle(
                    "trigger_n8n_automation",
                    {
                        "action": "send_whatsapp",
                        "to": "self",
                        "message": "Running 5 minutes late",
                        "confirm": True,
                    },
                )
            )
        self.assertIn("whatsapp.self", res_missing)
        mock_post.assert_not_called()

        # 2. Once whatsapp.self is saved, 'self' resolves to the real E.164 number in confirmation
        self.memory.set_preference("whatsapp.self", "+91 98765-43210")
        res_confirm = asyncio.run(
            client_tools.handle(
                "trigger_n8n_automation",
                {
                    "action": "send_whatsapp",
                    "to": "self",
                    "message": "Running 5 minutes late",
                    "confirm": False,
                },
            )
        )
        self.assertIn("Confirmation required", res_confirm)
        self.assertIn("+919876543210", res_confirm)

    def test_html_502_error_response_is_cleaned(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 502
        mock_resp.json.side_effect = ValueError("not json")
        mock_resp.text = "<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head></html>"

        with patch.dict(
            "os.environ",
            {"N8N_WEBHOOK_URL": "https://example.app.n8n.cloud/webhook/jarvis-automation-hub"},
            clear=False,
        ), patch("jarvis.integrations.n8n_bridge.requests.post", return_value=mock_resp):
            res = trigger_n8n_automation(
                action="send_whatsapp",
                to="+919876543210",
                message="Hello",
                confirm=True,
                dry_run=False,
            )
        self.assertIn("HTTP 502", res)
        self.assertNotIn("<!DOCTYPE html>", res)

    def test_whatsapp_bare_10_digit_number_gets_default_country_code(self) -> None:
        res = trigger_n8n_automation(
            action="send_whatsapp",
            to="9346073823",
            message="Hi, this is Jarvis",
            confirm=False,
        )
        self.assertIn("Confirmation required", res)
        self.assertIn("+919346073823", res)

    def test_whatsapp_leading_zero_11_digit_number_gets_default_country_code(self) -> None:
        res = trigger_n8n_automation(
            action="send_whatsapp",
            to="09346073823",
            message="Hi, this is Jarvis",
            confirm=False,
        )
        self.assertIn("Confirmation required", res)
        self.assertIn("+919346073823", res)

    def test_whatsapp_malformed_plus91_typo_is_rejected_before_n8n(self) -> None:
        res = trigger_n8n_automation(
            action="send_whatsapp",
            to="+9193460773823",
            message="Hi, this is Jarvis",
            confirm=True,
            dry_run=False,
        )
        self.assertIn("not a valid WhatsApp phone number", res)

    def test_direct_whatsapp_meta_and_twilio_bypass_n8n_cloud(self) -> None:
        import os
        from unittest.mock import MagicMock, patch

        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {"messages": [{"id": "wamid.123"}]}

        with (
            patch.dict(
                os.environ,
                {
                    "WHATSAPP_ACCESS_TOKEN": "EAAG_fake_token",
                    "N8N_WHATSAPP_PHONE_NUMBER_ID": "1234567890",
                    "N8N_WEBHOOK_URL": "",
                },
                clear=False,
            ),
            patch("jarvis.integrations.direct_automations.requests.post", return_value=fake_resp) as m_post,
        ):
            out = trigger_n8n_automation(
                action="send_whatsapp",
                to="6281188133",
                message="Hi I am Jarvis",
                confirm=True,
                dry_run=False,
            )
        self.assertIn("directly via Meta Cloud API", out)
        self.assertIn("+916281188133", out)
        self.assertIn("graph.facebook.com/v21.0/1234567890/messages", m_post.call_args[0][0])

        with (
            patch.dict(
                os.environ,
                {
                    "WHATSAPP_ACCESS_TOKEN": "",
                    "META_WHATSAPP_ACCESS_TOKEN": "",
                    "TWILIO_ACCOUNT_SID": "AC123",
                    "TWILIO_AUTH_TOKEN": "tok123",
                    "TWILIO_WHATSAPP_FROM": "+14155238886",
                    "N8N_WEBHOOK_URL": "",
                },
                clear=False,
            ),
            patch("jarvis.integrations.direct_automations.requests.post", return_value=fake_resp) as m_tw,
        ):
            out_tw = trigger_n8n_automation(
                action="send_whatsapp",
                to="6281188133",
                message="Hi via Twilio",
                confirm=True,
                dry_run=False,
            )
        self.assertIn("directly via Twilio", out_tw)
        self.assertIn("api.twilio.com/2010-04-01/Accounts/AC123/Messages.json", m_tw.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
