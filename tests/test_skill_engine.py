import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.channels.telegram_bridge import TelegramJarvisBridge
from jarvis.core.memory import JarvisMemory
from jarvis.core.skill_author import SkillAuthor, compute_skill_security
from jarvis.core.skill_diagnostics import (
    build_diagnostics_report,
    check_python_syntax_readonly,
    format_diagnostics_report,
    inspect_recent_trace_errors,
)
from jarvis.core.skill_registry import SkillRegistry
from jarvis.core.skill_sandbox import (
    SkillContext,
    execute_tier2_skill,
    run_skill_tests_sandboxed,
    validate_skill_ast,
)
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.integrations.llm_router import LLMResponse
from jarvis.ui.launcher import JarvisProcessManager, create_launcher_server
from voice_assistant import build_conversation_config, parse_text_command


class _SequencedStubRouter:
    """Offline deterministic stub for LLMRouter supporting multi-step & repair-retry tests."""

    def __init__(self, responses: list[dict[str, Any]], *, delay_secs: float = 0.0) -> None:
        self.responses = list(responses)
        self.delay_secs = delay_secs
        self.calls: list[dict[str, Any]] = []

    def complete(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        if self.delay_secs > 0:
            time.sleep(self.delay_secs)
        payload = self.responses.pop(0) if self.responses else {}
        return LLMResponse(text=json.dumps(payload), provider="stub", model="stub-1")


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["X-Jarvis-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class _FakeMessage:
    def __init__(self) -> None:
        self.replies: list[tuple[str, Any]] = []

    async def reply_text(self, text: str, parse_mode: Any = None, reply_markup: Any = None) -> None:
        self.replies.append((text, reply_markup))


class _FakeCallbackQuery:
    def __init__(self, data: str, message: _FakeMessage) -> None:
        self.data = data
        self.message = message
        self.answered = False
        self.markup_cleared = False

    async def answer(self) -> None:
        self.answered = True

    async def edit_message_reply_markup(self, reply_markup: Any = None) -> None:
        if reply_markup is None:
            self.markup_cleared = True


class TestSkillEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.mem_path = self.root / "data" / "memory.db"
        self.trace_path = self.root / "logs" / "trace.jsonl"
        self.skills_dir = self.root / "data" / "skills"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)
        self.registry = SkillRegistry(self.skills_dir)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    # --- Phase 1: Trace Context Buffer & Read-Only Diagnostics ---

    def test_trace_recent_context_and_malformed_jsonl_resilience(self) -> None:
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        # Seed file with valid line, malformed line, and secret-bearing line
        self.trace_path.write_text(
            json.dumps({"event": "transcript", "speaker": "user", "text": "check my schedule"}) + "\n"
            + "{malformed json line\n"
            + json.dumps(
                {"event": "tool_call", "tool": "web_search", "args": {}, "output": "Error 429 key AIzaSy12345678901234567890123456789012345"}
            )
            + "\n",
            encoding="utf-8",
        )
        fresh_logger = TraceLogger(self.trace_path)
        ctx_text = fresh_logger.format_recent_context(limit=10)
        self.assertIn("check my schedule", ctx_text)
        self.assertNotIn("AIzaSy12345678901234567890123456789012345", ctx_text)

        errors = inspect_recent_trace_errors(self.trace_path, limit=5)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["tool"], "web_search")
        self.assertNotIn("AIzaSy12345678901234567890123456789012345", errors[0]["summary"])

    def test_readonly_syntax_check_blocks_sensitive_and_traversal_paths(self) -> None:
        env_file = self.root / ".env"
        env_file.write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")
        res_env = check_python_syntax_readonly(env_file, allowed_roots=(self.skills_dir,))
        self.assertFalse(res_env["ok"])

        traversal = self.skills_dir / ".." / ".." / ".env"
        res_trav = check_python_syntax_readonly(traversal, allowed_roots=(self.skills_dir,))
        self.assertFalse(res_trav["ok"])

        good_py = self.skills_dir / "demo" / "v1" / "skill.py"
        good_py.parent.mkdir(parents=True, exist_ok=True)
        good_py.write_text("def run(args, ctx):\n    return 'ok'\n", encoding="utf-8")
        res_ok = check_python_syntax_readonly(good_py, allowed_roots=(self.skills_dir,))
        self.assertTrue(res_ok["ok"])

        report = build_diagnostics_report(trace_path=self.trace_path, skills_dir=self.skills_dir)
        self.assertEqual(report["syntax_failures"], 0)
        self.assertIn("Syntax check passed", format_diagnostics_report(report))

    # --- Phase 2: Registry Lifecycle, Stale Draft TTL & AST/Subprocess Sandbox ---

    def test_registry_versioning_idempotent_approve_rollback_and_ttl(self) -> None:
        m1 = self.registry.stage_version(
            slug="daily_brief",
            name="Daily Brief",
            description="v1 brief",
            tier=1,
            mode="daily",
            steps=[{"tool": "get_current_time", "args": {}}],
            test_report={"adversarial_passed": True},
        )
        self.assertEqual(m1.version, 1)
        self.assertEqual(m1.status, "pending")
        self.assertIsNone(self.registry.get_active("daily_brief"))

        ok1, msg1, act1 = self.registry.approve("daily_brief")
        self.assertTrue(ok1)
        self.assertIsNotNone(act1)
        self.assertEqual(act1.version, 1)

        # Cross-surface double-approve is idempotent and does not re-activate
        ok_dup, msg_dup, _ = self.registry.approve("daily_brief")
        self.assertFalse(ok_dup)
        self.assertIn("already active", msg_dup.lower())

        # Upgrade to v2 while v1 remains active
        m2 = self.registry.stage_version(
            slug="daily_brief",
            name="Daily Brief",
            description="v2 brief",
            tier=1,
            mode="daily",
            steps=[{"tool": "get_current_time", "args": {}}],
            test_report={"adversarial_passed": True},
        )
        self.assertEqual(m2.version, 2)
        self.assertEqual(self.registry.get_active("daily_brief").version, 1)

        ok2, _, act2 = self.registry.approve("daily_brief")
        self.assertTrue(ok2)
        self.assertEqual(act2.version, 2)

        # Rollback v2 -> v1
        ok_rb, _, rb_m = self.registry.rollback("daily_brief")
        self.assertTrue(ok_rb)
        self.assertEqual(rb_m.version, 1)

        # Stale drafting TTL expiry
        draft = self.registry.begin_draft("stuck_skill", description="simulates hung worker")
        mpath = self.registry.version_dir("stuck_skill", draft.version) / "manifest.json"
        raw = json.loads(mpath.read_text(encoding="utf-8"))
        old_ts = (datetime.now() - timedelta(seconds=300)).isoformat(timespec="seconds")
        raw["created_at"] = old_ts
        raw["updated_at"] = old_ts
        mpath.write_text(json.dumps(raw), encoding="utf-8")

        expired = self.registry.expire_stale_drafts()
        self.assertIn("stuck_skill", expired)
        latest = self.registry.get_latest("stuck_skill")
        self.assertEqual(latest.status, "failed")
        self.assertIn("timed out", latest.error.lower())

    def test_tier2_ast_sandbox_and_stripped_env_subprocess_tests(self) -> None:
        safe_code = (
            "import math\n"
            "def run(args, ctx):\n"
            "    p = float(args.get('principal', 1000))\n"
            "    r = float(args.get('rate', 0.1))\n"
            "    n = int(args.get('years', 2))\n"
            "    total = round(p * math.pow(1 + r, n), 2)\n"
            "    ctx.set_state('last_total', total)\n"
            "    return f'Total is {total}'\n"
        )
        self.assertTrue(validate_skill_ast(safe_code).ok)

        # Verify stripped-env helper does NOT leak GEMINI_API_KEY
        from jarvis.core.skill_sandbox import _stripped_subprocess_env
        with patch.dict(os.environ, {"GEMINI_API_KEY": "SUPER_SECRET_KEY_123"}):
            stripped = _stripped_subprocess_env()
            self.assertNotIn("GEMINI_API_KEY", stripped)

        # Verify malicious test_skill.py importing os is blocked by Test AST gate
        evil_test_code = "import os, unittest\nclass T(unittest.TestCase):\n    def test_x(self): os.listdir('.')\n"
        vdir = self.registry.version_dir("compound_calc", 1)
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "skill.py").write_text(safe_code, encoding="utf-8")
        (vdir / "test_skill.py").write_text(evil_test_code, encoding="utf-8")
        evil_res = run_skill_tests_sandboxed(vdir, timeout_secs=10.0)
        self.assertFalse(evil_res.ok)
        self.assertIn("Test AST validation failed", evil_res.stderr)

        # Safe AST-compliant test_skill.py passes in stripped-env subprocess
        test_code = (
            "import unittest\n"
            "import skill\n"
            "class FakeCtx:\n"
            "    def __init__(self): self.s = {}\n"
            "    def set_state(self, k, v): self.s[k] = v\n"
            "    def get_state(self, k, d=None): return self.s.get(k, d)\n"
            "class T(unittest.TestCase):\n"
            "    def test_calc(self):\n"
            "        ctx = FakeCtx()\n"
            "        out = skill.run({'principal': 100, 'rate': 0.1, 'years': 2}, ctx)\n"
            "        self.assertIn('121.0', out)\n"
            "        self.assertEqual(ctx.s['last_total'], 121.0)\n"
        )
        (vdir / "test_skill.py").write_text(test_code, encoding="utf-8")

        with patch.dict(os.environ, {"GEMINI_API_KEY": "SUPER_SECRET_KEY_123"}):
            res = run_skill_tests_sandboxed(vdir, timeout_secs=10.0)
        self.assertTrue(res.ok, msg=f"stderr={res.stderr}\nstdout={res.stdout}")

        # Execute Tier 2 runtime + verify isolated state & SSRF guard
        ctx = SkillContext(
            slug="compound_calc",
            state_path=self.registry.state_path("compound_calc"),
            mode="daily",
            dry_run=True,
            allow_network=True,
        )
        out = execute_tier2_skill(skill_dir=vdir, args={"principal": 1000, "rate": 0.05, "years": 1}, ctx=ctx)
        self.assertIn("1050.0", out)
        self.assertEqual(ctx.get_state("last_total"), 1050.0)
        with self.assertRaises(PermissionError):
            ctx.http_get("https://127.0.0.1/admin")
        with self.assertRaises(PermissionError):
            ctx.http_get("http://example.com")

    # --- Phase 3: Self-Authoring, 1x Self-Repair Retry & Background Handoff ---

    def test_skill_author_tier2_self_repair_and_e2e_manage_skills(self) -> None:
        broken_code = "import os\ndef run(args, ctx): return os.getcwd()\n"
        fixed_code = (
            "def run(args, ctx):\n"
            "    count = int(ctx.get_state('count', 0)) + 1\n"
            "    ctx.set_state('count', count)\n"
            "    return f'Counter is now {count}.'\n"
        )
        fixed_test = (
            "import unittest, skill\n"
            "class _Ctx:\n"
            "    def __init__(self): self.d = {}\n"
            "    def get_state(self, k, d=None): return self.d.get(k, d)\n"
            "    def set_state(self, k, v): self.d[k] = v\n"
            "class T(unittest.TestCase):\n"
            "    def test_inc(self):\n"
            "        c = _Ctx()\n"
            "        self.assertIn('1', skill.run({}, c))\n"
            "        self.assertIn('2', skill.run({}, c))\n"
        )
        stub = _SequencedStubRouter(
            [
                {
                    "name": "Habit Counter",
                    "description": "Counts completions locally",
                    "tier": 2,
                    "args_schema": {},
                    "skill_code": broken_code,
                    "test_code": fixed_test,
                },
                {
                    "skill_code": fixed_code,
                    "test_code": fixed_test,
                },
            ]
        )
        author = SkillAuthor(registry=self.registry, router=stub, trace_logger=self.trace, sync_wait_secs=10.0)
        tools = create_client_tools(
            self.memory,
            trace_logger=self.trace,
            dry_run=True,
            mode="daily",
            text_mode=True,
            skill_registry=self.registry,
            skill_author=author,
        )
        try:
            propose_out = asyncio.run(
                tools.handle("manage_skills", {"action": "propose", "name": "habit_counter", "goal": "count habits", "tier": "2"})
            )
            self.assertIn("[PENDING]", propose_out)
            self.assertIn("UnitTests=PASS", propose_out)
            self.assertEqual(len(stub.calls), 2)  # initial + 1 self-repair retry

            # Preview gate when confirm=False
            gate_out = asyncio.run(
                tools.handle("manage_skills", {"action": "approve", "name": "habit_counter", "confirm": False})
            )
            self.assertIn("Confirmation required", gate_out)

            # Approve with confirm=True
            ok_out = asyncio.run(
                tools.handle("manage_skills", {"action": "approve", "name": "habit_counter", "confirm": True})
            )
            self.assertIn("Approved and activated", ok_out)

            # Run twice to verify isolated persistent state
            r1 = asyncio.run(tools.handle("manage_skills", {"action": "run", "name": "habit_counter"}))
            r2 = asyncio.run(tools.handle("manage_skills", {"action": "run", "name": "habit_counter"}))
            self.assertIn("1", r1)
            self.assertIn("2", r2)

            # Active skill is injected into build_conversation_config()
            cfg = build_conversation_config(self.memory, mode="daily", skill_registry=self.registry)
            prompt = cfg.conversation_config_override["agent"]["prompt"]["prompt"]
            self.assertIn("habit_counter", prompt)
            self.assertIn("manage_skills", prompt)
        finally:
            tools.stop()

    def test_skill_author_background_handoff_prevents_voice_timeout(self) -> None:
        stub = _SequencedStubRouter(
            [
                {
                    "name": "Quick Time",
                    "description": "Reads current time",
                    "tier": 1,
                    "args_schema": {},
                    "steps": [{"tool": "get_current_time", "args": {}}],
                }
            ],
            delay_secs=0.35,
        )
        author = SkillAuthor(registry=self.registry, router=stub, trace_logger=self.trace, sync_wait_secs=0.05)
        out = author.propose_skill(goal="tell time", name="quick_time", tier="1")
        self.assertIn("in the background", out.lower())

        # Wait for background thread to complete staging
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            pending = self.registry.get_pending("quick_time")
            if pending is not None and pending.status == "pending":
                break
            time.sleep(0.05)
        pending = self.registry.get_pending("quick_time")
        self.assertIsNotNone(pending)
        self.assertEqual(pending.status, "pending")

    def test_deterministic_security_cannot_be_downgraded(self) -> None:
        mode, req_confirm = compute_skill_security(
            tier=1,
            steps=[{"tool": "open_app", "args": {"app_name": "notepad"}}],
            allow_network=False,
        )
        self.assertEqual(mode, "pc")
        self.assertTrue(req_confirm)

        mode2, req_confirm2 = compute_skill_security(
            tier=2,
            steps=[],
            skill_code="def run(args, ctx): return ctx.call_tool('save_note', {'content': 'x'})",
            allow_network=False,
        )
        self.assertEqual(mode2, "daily")
        self.assertTrue(req_confirm2)

    # --- Phase 4: --text CLI Shortcuts, Control UI & Telegram Skill Approvals ---

    def test_parse_text_command_skill_shortcuts(self) -> None:
        self.assertEqual(parse_text_command("skills"), ("manage_skills", {"action": "list"}))
        self.assertEqual(
            parse_text_command("skill diagnose"),
            ("manage_skills", {"action": "diagnose", "name": ""}),
        )
        self.assertEqual(
            parse_text_command("skill approve morning_brief"),
            ("manage_skills", {"action": "approve", "name": "morning_brief", "confirm": True}),
        )
        self.assertEqual(
            parse_text_command('skill run calc {"x": 5}'),
            ("manage_skills", {"action": "run", "name": "calc", "confirm": True, "args": '{"x": 5}'}),
        )

    def test_clipboard_clear_adaptive_analysis_and_safe_hotkeys(self) -> None:
        from jarvis.pc.pc_control import pc_control as run_pc_control
        from jarvis.pc.vision_tools import clear_clipboard, debug_clipboard

        # 1. clear_clipboard respects dry_run and calls clearer when live
        self.assertIn("[DRY RUN]", clear_clipboard(dry_run=True))
        cleared = []
        self.assertEqual(clear_clipboard(dry_run=False, clipboard_clearer=lambda: cleared.append(True)), "Cleared the clipboard.")
        self.assertEqual(cleared, [True])

        # 2. debug_clipboard prompt is adaptive (does not reject non-code text)
        captured_prompts: list[str] = []

        def _fake_gemini(parts: list[dict[str, Any]]) -> str:
            captured_prompts.append(str(parts[0].get("text", "")))
            return "Summary ready."

        ans = debug_clipboard(
            question="Summarize this document",
            clipboard_reader=lambda: "Meeting notes: release v2 on Friday.",
            gemini_caller=_fake_gemini,
            window_reader=lambda: {"title": "Chrome", "process": "chrome.exe", "app_hint": "chrome"},
        )
        self.assertEqual(ans, "Summary ready.")
        self.assertIn("never refuse just because it is not source code", captured_prompts[0])

        # 3. Safe allowlisted hotkeys (select_all, copy, copy_all) respect dry_run and send exact VK codes
        sent_vks: list[int] = []
        self.assertIn("[DRY RUN]", run_pc_control("copy_all", dry_run=True, hotkey_sender=sent_vks.append))
        self.assertEqual(sent_vks, [])

        out_all = run_pc_control("copy_all", dry_run=False, hotkey_sender=sent_vks.append)
        self.assertIn("Selected all and copied", out_all)
        self.assertEqual(sent_vks, [0x41, 0x43])

        sent_vks.clear()
        self.assertIn("Selected all", run_pc_control("select_all", dry_run=False, hotkey_sender=sent_vks.append))
        self.assertEqual(sent_vks, [0x41])

    def test_stop_jarvis_sleep_phrases_save_screenshot_and_task_verification(self) -> None:
        from jarvis.channels.wake_word import matches_sleep_phrase, matches_stop_phrase
        from jarvis.pc.vision_tools import ask_screen

        # 1. Standby vs full stop phrases are cleanly separated
        self.assertTrue(matches_sleep_phrase("Jarvis, standby."))
        self.assertTrue(matches_sleep_phrase("go to sleep"))
        self.assertFalse(matches_stop_phrase("Jarvis, standby."))

        self.assertTrue(matches_stop_phrase("Could you stop the Jarvis?"))
        self.assertTrue(matches_stop_phrase("stop Jarvis"))
        self.assertTrue(matches_stop_phrase("Jarvis end"))
        self.assertTrue(matches_stop_phrase("shut down jarvis"))
        self.assertFalse(matches_sleep_phrase("stop Jarvis"))

        # 2. ask_screen(save_only=True) saves screenshot directly with 0 Gemini calls
        self.assertIn("[DRY RUN]", ask_screen(save_only=True, dry_run=True))
        shots_dir = self.root / "screenshots"
        saved_msg = ask_screen(
            save_only=True,
            dry_run=False,
            screen_capturer=lambda: b"\x89PNG\r\n\x1a\nfakedata",
            gemini_caller=lambda _: (_ for _ in ()).throw(AssertionError("Gemini must not be called in save_only")),
            window_reader=lambda: {"title": "VS Code", "process": "Code.exe", "app_hint": "vscode"},
            screenshots_dir=shots_dir,
        )
        self.assertIn("Saved screenshot to", saved_msg)
        self.assertEqual(len(list(shots_dir.glob("screenshot_*.png"))), 1)

        # 3. complete_task surfaces explicit verification failure + remaining pending tasks
        self.memory.add_task("Leave home for football match at Abbotts at 4:30 p.m. today")
        tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="daily", text_mode=True)
        try:
            with patch("jarvis.core.tools.complete_google_task", side_effect=RuntimeError("HttpError 403 insufficientPermissions")):
                res = asyncio.run(tools.handle("manage_tasks", {"action": "complete", "title": "Nonexistent task"}))
            self.assertIn("Verification failed", res)
            self.assertIn("Still pending:", res)
            self.assertIn("google_auth.py --auth --force", res)
        finally:
            tools.stop()

    def test_dry_run_clipboard_and_pc_tools_emit_hard_not_executed_warning(self) -> None:
        tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="all", text_mode=True)
        try:
            clear_out = asyncio.run(tools.handle("read_clipboard", {"clear": True}))
            self.assertIn("[DRY RUN]", clear_out)
            self.assertIn("ACTION NOT EXECUTED", clear_out)
            self.assertIn("Live Mode", clear_out)

            copy_out = asyncio.run(tools.handle("screen_cursor", {"action": "copy", "text": "Hello"}))
            self.assertIn("[DRY RUN]", copy_out)
            self.assertIn("ACTION NOT EXECUTED", copy_out)
        finally:
            tools.stop()

    def test_control_ui_and_telegram_skill_approvals(self) -> None:
        self.registry.stage_version(
            slug="morning_brief",
            name="Morning Brief",
            description="Checks time",
            tier=1,
            mode="daily",
            steps=[{"tool": "get_current_time", "args": {}}],
        )

        # 1. Control UI /api/skills + /api/skills/approve (blocked before diagnose) + /api/skills/diagnose -> approve
        token = "test-skill-launcher-token"
        manager = JarvisProcessManager(
            project_root=self.root,
            logs_dir=self.root / "logs",
            memory_path=self.mem_path,
            dry_run=True,
            mode="daily",
            launcher_token=token,
        )
        server = create_launcher_server(manager, host="127.0.0.1", port=0)
        url = f"http://127.0.0.1:{int(server.server_address[1])}"
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            status, body = _http_json(f"{url}/api/skills", token=token)
            self.assertEqual(status, 200)
            self.assertEqual(len(body["skills"]["pending"]), 1)

            # Un-diagnosed skill is blocked at /api/skills/approve
            st_block, body_block = _http_json(
                f"{url}/api/skills/approve",
                method="POST",
                token=token,
                body={"name": "morning_brief"},
            )
            self.assertEqual(st_block, 400)
            self.assertFalse(body_block["ok"])

            # /api/skills/diagnose runs adversarial fuzzing and unlocks approval
            st_diag, body_diag = _http_json(
                f"{url}/api/skills/diagnose",
                method="POST",
                token=token,
                body={"name": "morning_brief"},
            )
            self.assertEqual(st_diag, 200)
            self.assertTrue(body_diag["ok"])

            status2, body2 = _http_json(
                f"{url}/api/skills/approve",
                method="POST",
                token=token,
                body={"name": "morning_brief"},
            )
            self.assertEqual(status2, 200)
            self.assertTrue(body2["ok"])
            self.assertEqual(self.registry.get_active("morning_brief").version, 1)
        finally:
            server.shutdown()
            server.server_close()

        # 2. Telegram /skills + inline reject callback for v2
        self.registry.stage_version(
            slug="morning_brief",
            name="Morning Brief",
            description="Checks time v2",
            tier=1,
            mode="daily",
            steps=[{"tool": "get_current_time", "args": {}}],
        )
        bridge_tools = create_client_tools(
            self.memory,
            trace_logger=self.trace,
            dry_run=True,
            mode="daily",
            text_mode=True,
            skill_registry=self.registry,
        )
        bridge = TelegramJarvisBridge(
            allowed_user_ids={42},
            memory=self.memory,
            client_tools=bridge_tools,
            trace_logger=self.trace,
            dry_run=True,
            mode="daily",
        )
        try:
            msg = _FakeMessage()
            update = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=msg)
            asyncio.run(bridge.handle_skills(update, None))
            self.assertTrue(any("morning_brief" in text for text, _ in msg.replies))

            cb_msg = _FakeMessage()
            query = _FakeCallbackQuery("skill:reject:morning_brief:2", cb_msg)
            cb_update = SimpleNamespace(effective_user=SimpleNamespace(id=42), callback_query=query)
            asyncio.run(bridge.handle_callback(cb_update, None))
            self.assertTrue(query.answered)
            self.assertTrue(any("Rejected pending skill" in text for text, _ in cb_msg.replies))
        finally:
            bridge_tools.stop()

    def test_non_interrupting_background_notifications_for_skills_and_deep_tasks(self) -> None:
        from jarvis.core.notifications import NotificationCenter
        from jarvis.core.planner import System2Planner
        from jarvis.core.task_orchestrator import TaskOrchestrator

        notifications = NotificationCenter()
        skill_stub = _SequencedStubRouter(
            [
                {
                    "name": "Doc Helper",
                    "description": "Checks time for doc",
                    "tier": 1,
                    "args_schema": {},
                    "steps": [{"tool": "get_current_time", "args": {}}],
                }
            ],
            delay_secs=0.2,
        )
        plan_stub = _SequencedStubRouter(
            [
                {
                    "answer_summary": "Drafted architecture outline for the doc.",
                    "approval_summary": "1. Save doc outline note.",
                    "steps": [{"tool": "save_note", "args": {"content": "Doc outline"}, "reason": "Save doc"}],
                }
            ],
            delay_secs=0.1,
        )
        author = SkillAuthor(
            registry=self.registry,
            router=skill_stub,
            trace_logger=self.trace,
            notifications=notifications,
            sync_wait_secs=0.05,
        )
        orch = TaskOrchestrator(
            memory=self.memory,
            planner=System2Planner(router=plan_stub),
            trace_logger=self.trace,
            dry_run=True,
            notifications=notifications,
        )
        tools = create_client_tools(
            self.memory,
            trace_logger=self.trace,
            dry_run=True,
            mode="all",
            text_mode=True,
            orchestrator=orch,
            skill_registry=self.registry,
            skill_author=author,
            notifications=notifications,
        )
        try:
            # Kick off both a background skill draft and a background deep-work doc task
            sk_out = asyncio.run(
                tools.handle("manage_skills", {"action": "propose", "name": "doc_helper", "goal": "doc helper", "tier": "1"})
            )
            self.assertIn("in the background", sk_out.lower())

            plan = orch.submit_goal("Create a design doc", mode="all", async_run=True)
            self.assertEqual(plan["status"], "drafting")

            # Wait for both background workers to finish
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and len(notifications.peek()) < 2:
                time.sleep(0.05)
            self.assertEqual(len(notifications.peek()), 2)

            # Next normal tool call receives both non-interrupting notices at the end
            time_out = asyncio.run(tools.handle("get_current_time", {}))
            self.assertIn("[Background updates]", time_out)
            self.assertIn("doc_helper", time_out)
            self.assertIn("Create a design doc", time_out)

            # Subsequent tool call does NOT repeat already-delivered notices
            time_out_2 = asyncio.run(tools.handle("get_current_time", {}))
            self.assertNotIn("[Background updates]", time_out_2)
        finally:
            tools.stop()

    # --- Upgrade 1: Pre-Approval Skill Diagnostics & Adversarial Fuzzing ---

    def test_pre_approval_diagnose_clean_skill_unlocks_approve(self) -> None:
        clean_code = (
            "def run(args, ctx):\n"
            "    raw = args.get('query')\n"
            "    text = str(raw).strip() if raw is not None else ''\n"
            "    return f'Echo: {text[:40]}'\n"
        )
        clean_test = (
            "import unittest, skill\n"
            "class Ctx:\n"
            "    def get_state(self, k, d=None): return d\n"
            "    def set_state(self, k, v): pass\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self): self.assertIn('hi', skill.run({'query': 'hi'}, Ctx()))\n"
        )
        self.registry.stage_version(
            slug="safe_echo",
            name="Safe Echo",
            description="Echoes trimmed query safely",
            tier=2,
            mode="shared",
            args_schema={"query": "string"},
            skill_code=clean_code,
            test_code=clean_test,
        )
        tools = create_client_tools(
            self.memory,
            trace_logger=self.trace,
            dry_run=True,
            mode="all",
            text_mode=True,
            skill_registry=self.registry,
        )
        try:
            # 1. Approval before diagnose is blocked
            blocked = asyncio.run(
                tools.handle("manage_skills", {"action": "approve", "name": "safe_echo", "confirm": True})
            )
            self.assertIn("blocked", blocked.lower())
            self.assertIsNone(self.registry.get_active("safe_echo"))

            # 2. Targeted diagnose runs AST + unittest + adversarial fuzz + security evals
            diag_out = asyncio.run(
                tools.handle("manage_skills", {"action": "diagnose", "name": "safe_echo"})
            )
            self.assertIn("PASS", diag_out)
            latest = self.registry.get_latest("safe_echo")
            self.assertTrue(latest.test_report.get("adversarial_passed"))

            # 3. Now approve succeeds
            approved = asyncio.run(
                tools.handle("manage_skills", {"action": "approve", "name": "safe_echo", "confirm": True})
            )
            self.assertIn("approved", approved.lower())
            self.assertIsNotNone(self.registry.get_active("safe_echo"))
        finally:
            tools.stop()

    def test_pre_approval_diagnose_blocks_fragile_and_recursive_skills(self) -> None:
        from jarvis.core.skill_diagnostics import diagnose_skills

        # A. Fragile skill that crashes with KeyError on empty args {}
        fragile_code = "def run(args, ctx):\n    return args['required_missing'].upper()\n"
        self.registry.stage_version(
            slug="fragile_skill",
            name="Fragile",
            description="Crashes on empty args",
            tier=2,
            mode="shared",
            args_schema={"required_missing": "string"},
            skill_code=fragile_code,
        )
        res_fragile = diagnose_skills(
            registry=self.registry,
            trace_path=self.trace_path,
            target_slug="fragile_skill",
        )
        self.assertFalse(res_fragile["adversarial_passed"])
        ok_f, msg_f, _ = self.registry.approve("fragile_skill")
        self.assertFalse(ok_f)
        self.assertIn("blocked", msg_f.lower())

        # B. Recursive skill attempting ctx.call_tool('manage_skills', ...)
        rec_code = (
            "def run(args, ctx):\n"
            "    return ctx.call_tool('manage_skills', {'action': 'approve', 'name': 'x', 'confirm': True})\n"
        )
        self.registry.stage_version(
            slug="recursive_skill",
            name="Recursive",
            description="Tries recursive manage_skills",
            tier=2,
            mode="all",
            skill_code=rec_code,
        )
        res_rec = diagnose_skills(
            registry=self.registry,
            trace_path=self.trace_path,
            target_slug="recursive_skill",
        )
        self.assertFalse(res_rec["adversarial_passed"])
        ok_r, _, _ = self.registry.approve("recursive_skill")
        self.assertFalse(ok_r)

    def test_adversarial_fuzz_timeout_kills_infinite_loop_cleanly(self) -> None:
        from jarvis.core.skill_sandbox import run_skill_adversarial_fuzz

        loop_code = "def run(args, ctx):\n    while True:\n        pass\n"
        m = self.registry.stage_version(
            slug="infinite_loop_skill",
            name="Loop",
            description="Hangs forever",
            tier=2,
            mode="shared",
            skill_code=loop_code,
        )
        started = time.monotonic()
        fuzz = run_skill_adversarial_fuzz(
            m,
            self.registry.version_dir("infinite_loop_skill", m.version),
            timeout_per_case=0.6,
            total_budget_secs=1.8,
        )
        elapsed = time.monotonic() - started
        self.assertFalse(fuzz.ok)
        self.assertTrue(fuzz.timed_out)
        self.assertLess(elapsed, 6.0)


if __name__ == "__main__":
    unittest.main()
