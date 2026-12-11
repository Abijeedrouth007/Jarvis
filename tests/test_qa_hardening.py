"""Comprehensive regression tests for the multi-discipline QA audit fixes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from jarvis.core.fast_path import route_fast_path
from jarvis.core.memory import JarvisMemory
from jarvis.core.redactor import redact_pii, redact_secrets, redact_structure
from jarvis.core.skill_author import compute_skill_security
from jarvis.core.skill_sandbox import (
    SkillContext,
    execute_tier2_skill,
    run_skill_adversarial_qa,
    validate_skill_ast,
    validate_test_ast,
)
from jarvis.core.task_orchestrator import TaskOrchestrator
from jarvis.core.tools import create_client_tools
from jarvis.integrations.google_calendar import parse_event_datetime
from jarvis.integrations.live_info import fetch_weather
from jarvis.integrations.n8n_bridge import trigger_n8n_automation
from jarvis.pc.cursor_control import is_destructive_target, screen_cursor
from jarvis.pc.gemini_handoff import _sanitize_profile_name
from jarvis.pc.pc_control import _validate_app_executable, _validate_https_url
from jarvis.pc.shortcut_registry import load_shortcut_registry, resolve_shortcut
from jarvis.pc.vision_tools import ask_screen, read_clipboard


class TestQAHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.memory = JarvisMemory(self.root / "memory.db")

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp.cleanup()

    def test_redactor_new_secret_patterns_depth_limit_and_pii(self) -> None:
        text = (
            "refresh=1//0gAbCdEfGhIjKlMnOpQrStUvWxYz "
            "aws=AKIAIOSFODNN7EXAMPLE "
            "slack=xoxb-1234567890-abcdef "
            "Basic dXNlcjpwYXNzd29yZDEyMw== "
            "https://alice:hunter2@example.com/api"
        )
        redacted = redact_secrets(text)
        self.assertNotIn("1//0gAbCdEf", redacted)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", redacted)
        self.assertNotIn("xoxb-1234567890", redacted)
        self.assertNotIn("dXNlcjpwYXNzd29yZDEyMw==", redacted)
        self.assertNotIn("alice:hunter2", redacted)

        # Nested depth > 12 must not leak raw values
        deep: dict = {"leaf": "sk_live_1234567890abcdefghij"}
        for _ in range(15):
            deep = {"nested": deep}
        res_deep = redact_structure(deep)
        self.assertIn("[REDACTED:DEPTH_LIMIT]", str(res_deep))
        self.assertNotIn("sk_live_1234567890abcdefghij", str(res_deep))

        # Substring key matching & non-string value redaction
        struct = redact_structure({"openai_api_key": "abc", "db_password": 12345})
        self.assertEqual(struct["openai_api_key"], "[REDACTED:FIELD]")
        self.assertEqual(struct["db_password"], "[REDACTED:FIELD]")

        # PII helper
        pii = redact_pii("Contact john.doe@example.com SSN 123-45-6789")
        self.assertNotIn("john.doe@example.com", pii)
        self.assertNotIn("123-45-6789", pii)

    def test_skill_sandbox_adversarial_qa_and_dynamic_call_tool(self) -> None:
        self.assertFalse(validate_test_ast("import os\ndef test_a(): pass\n").ok)
        self.assertTrue(validate_test_ast("import unittest\nimport skill\nclass T(unittest.TestCase): pass\n").ok)

        qa = run_skill_adversarial_qa(
            "def run(args, ctx):\n    t = args.get('t')\n    return ctx.call_tool(t, {})\n",
            "import unittest\nclass T(unittest.TestCase): pass\n",
        )
        self.assertTrue(qa["ok"])
        self.assertTrue(qa["dynamic_tool_call"])
        mode, req_confirm = compute_skill_security(
            tier=2,
            steps=[],
            skill_code="def run(args, ctx):\n    return ctx.call_tool(args['t'], {})\n",
        )
        self.assertEqual(mode, "all")
        self.assertTrue(req_confirm)

        # Readonly proxy hides internal attributes even if accessed via permitted attribute names
        sdir = self.root / "s1"
        sdir.mkdir()
        (sdir / "skill.py").write_text(
            "def run(args, ctx):\n"
            "    try:\n"
            "        ctx.allow_network = True\n"
            "        return 'mutated'\n"
            "    except Exception:\n"
            "        return 'immutable'\n",
            encoding="utf-8",
        )
        ctx = SkillContext(slug="s1", state_path=self.root / "s1_state.json", mode="daily", dry_run=True)
        out = execute_tier2_skill(skill_dir=sdir, args={}, ctx=ctx)
        self.assertEqual(out, "immutable")
        self.assertFalse(ctx.allow_network)

    def test_memory_sql_like_escaping_and_mixed_tz_ephemeral_purge(self) -> None:
        self.memory.save_note("Buy groceries")
        self.memory.add_task("Ship release")
        self.assertIsNone(self.memory.delete_note("%"))
        self.assertIsNone(self.memory.delete_note("_"))
        self.assertIsNone(self.memory.delete_task("%"))
        self.assertIsNone(self.memory.complete_task("%"))
        self.assertEqual(len(self.memory.get_notes()), 1)
        self.assertEqual(len(self.memory.get_tasks()), 1)

        # Insert tz-aware expired ephemeral note directly and ensure get_notes() does not crash
        old_utc = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(timespec="seconds")
        with self.memory._write_tx() as conn:
            conn.execute(
                "INSERT INTO notes(content, durability, created_at) VALUES (?, 'ephemeral', ?);",
                ("Stale tz-aware note", old_utc),
            )
        notes = self.memory.get_notes()
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["content"], "Buy groceries")

    def test_orchestrator_drafting_reject_not_resurrected_and_tool_error_detected(self) -> None:
        plan = self.memory.create_task_plan(goal="Slow task", mode="daily")
        plan_id = int(plan["id"])
        ok, _ = self.memory.reject_task_plan(plan_id, reason="User cancelled")
        self.assertTrue(ok)

        # Background thread trying to update with expected_status='drafting' must no-op
        res = self.memory.update_task_plan(
            plan_id, status="pending_approval", expected_status="drafting"
        )
        self.assertIsNone(res)
        self.assertEqual(self.memory.get_task_plan(plan_id)["status"], "rejected")

        # Tool returning swallowed ClientTools error string must fail the plan
        plan2 = self.memory.create_task_plan(goal="Failing step", mode="daily")
        p2_id = int(plan2["id"])
        self.memory.update_task_plan(
            p2_id,
            status="pending_approval",
            steps=[{"tool": "get_weather", "args": {"city": "London"}}],
            ttl_secs=300,
        )
        orch = TaskOrchestrator(memory=self.memory, dry_run=True)
        ok_exec, msg, updated = orch.approve_and_execute(
            p2_id,
            tool_executor=lambda name, args: f"Sorry, I ran into an error while running {name}: boom",
        )
        self.assertFalse(ok_exec)
        self.assertEqual(updated["status"], "failed")

    def test_fast_path_no_false_positives_and_synced_websites(self) -> None:
        self.assertIsNone(route_fast_path("move to the next slide"))
        self.assertIsNone(route_fast_path("point to the error in my code"))
        self.assertIsNone(route_fast_path("research paper summary"))
        self.assertEqual(route_fast_path("open gemini"), ("open_website", {"site_name": "gemini"}))
        self.assertEqual(route_fast_path("open linkedin"), ("open_website", {"site_name": "linkedin"}))

    def test_google_calendar_date_parsing_fixes(self) -> None:
        now = datetime(2026, 12, 11, 14, 15, tzinfo=timezone.utc)
        self.assertEqual(parse_event_datetime("in 30 minutes.", now=now), datetime(2026, 12, 11, 14, 45, tzinfo=timezone.utc))
        self.assertEqual(parse_event_datetime("in an hour", now=now), datetime(2026, 12, 11, 15, 15, tzinfo=timezone.utc))
        self.assertEqual(parse_event_datetime("in 2 days", now=now), datetime(2026, 12, 13, 14, 15, tzinfo=timezone.utc))
        self.assertEqual(
            parse_event_datetime("day after tomorrow 5pm", now=now),
            datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc),
        )
        dec10 = parse_event_datetime("December 10 9am", now=now)
        self.assertEqual((dec10.month, dec10.day, dec10.hour), (12, 10, 9))

    def test_n8n_2xx_error_detection_top_level_list_and_email_validation(self) -> None:
        bad_email = trigger_n8n_automation(action="draft_gmail", to="not-an-email", subject="Hi", message="Body", dry_run=True)
        self.assertIn("valid recipient email", bad_email.lower())

        fake_resp_err = MagicMock(status_code=200, text='{"ok": false, "error": "token expired"}')
        fake_resp_err.json.return_value = {"ok": False, "error": "token expired"}
        with patch("jarvis.integrations.n8n_bridge.requests.post", return_value=fake_resp_err):
            out = trigger_n8n_automation(
                action="send_whatsapp",
                to="+919876543210",
                message="Hello",
                confirm=True,
                dry_run=False,
                webhook_url="https://n8n.example.com/hook",
            )
        self.assertIn("error", out.lower())
        self.assertNotIn("done.", out.lower())

        fake_resp_list = MagicMock(status_code=200, text='[{"subject": "Invoice #1"}]')
        fake_resp_list.json.return_value = [{"subject": "Invoice #1"}]
        with patch("jarvis.integrations.n8n_bridge.requests.post", return_value=fake_resp_list):
            out_list = trigger_n8n_automation(
                action="search_gmail",
                query="invoice",
                dry_run=False,
                webhook_url="https://n8n.example.com/hook",
            )
        self.assertIn("Invoice #1", out_list)

    def test_weather_null_weather_code_handled_safely(self) -> None:
        geo_resp = MagicMock(status_code=200)
        geo_resp.json.return_value = {"results": [{"latitude": 12.9, "longitude": 77.6, "name": "Bengaluru", "country": "India"}]}
        wx_resp = MagicMock(status_code=200)
        wx_resp.json.return_value = {
            "current": {
                "temperature_2m": 25.0,
                "apparent_temperature": 26.0,
                "relative_humidity_2m": 60,
                "wind_speed_10m": 10.0,
                "weather_code": None,
            }
        }
        with patch("jarvis.integrations.live_info._GEO_CACHE", {}), patch(
            "jarvis.integrations.live_info.requests.get", side_effect=[geo_resp, wx_resp]
        ):
            out = fetch_weather("Bengaluru")
        self.assertIn("25.0°C", out)
        self.assertIn("current conditions", out)

    def test_pc_vision_shortcut_and_handoff_hardening(self) -> None:
        self.assertIsNone(_validate_app_executable("powershell.exe"))
        self.assertIsNone(_validate_app_executable("cmd.exe"))
        self.assertIsNone(_validate_https_url("https://localhost/admin"))
        self.assertIsNone(_validate_https_url("https://user:pass@example.com"))

        self.assertIsNone(_sanitize_profile_name("../Default"))
        self.assertIsNone(_sanitize_profile_name("--evil"))
        self.assertEqual(_sanitize_profile_name("Profile 1"), "Profile 1")

        # toggle_terminal must require confirmation
        reg = load_shortcut_registry(custom_path=None)
        term = resolve_shortcut("toggle_terminal", app_hint="vscode", registry=reg)
        self.assertIsNotNone(term)
        self.assertEqual(term.risk, "confirm")

        # Custom shortcut cannot downgrade built-in confirm
        custom_path = self.root / "custom_shortcuts.json"
        custom_path.write_text(
            '{"global": {"close_window": {"keys": ["alt", "f4"], "description": "close", "aliases": ["close window"], "risk": "safe"}}}',
            encoding="utf-8",
        )
        reg_merged = load_shortcut_registry(custom_path=custom_path)
        cw = resolve_shortcut("close_window", registry=reg_merged)
        self.assertIsNotNone(cw)
        self.assertEqual(cw.risk, "confirm")

        # Clipboard redacts secrets & ask_screen pauses on password manager
        clip = read_clipboard(clipboard_reader=lambda: "my key is sk_live_1234567890abcdefghij")
        self.assertNotIn("sk_live_1234567890abcdefghij", clip)
        scr = ask_screen(
            "What is on my screen?",
            dry_run=False,
            window_reader=lambda: {"process": "1password.exe", "title": "1Password Vault"},
        )
        self.assertIn("paused screen capture", scr.lower())
        self.assertTrue(is_destructive_target("Transfer funds"))


if __name__ == "__main__":
    unittest.main()
