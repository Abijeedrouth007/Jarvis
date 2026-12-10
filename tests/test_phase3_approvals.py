import asyncio
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.channels.telegram_bridge import TelegramJarvisBridge
from jarvis.core.memory import JarvisMemory
from jarvis.core.planner import System2Planner
from jarvis.core.task_orchestrator import TaskOrchestrator
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.integrations.llm_router import LLMResponse
from jarvis.ui.launcher import JarvisProcessManager, create_launcher_server


class _StubRouter:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def complete(self, **kwargs: Any) -> LLMResponse:
        return LLMResponse(text=json.dumps(self.payload), provider="zai", model="glm-5.2")


class _FakeMessage:
    def __init__(self, text: str = "") -> None:
        self.text = text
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


class TestPhase3OmnichannelApprovals(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.mem_path = self.root / "data" / "memory.db"
        self.trace_path = self.root / "logs" / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_telegram_plan_approval_blocks_duplicate_control_ui_approval(self) -> None:
        mirror_events: list[tuple[str, int]] = []
        router = _StubRouter(
            {
                "answer_summary": "Analyzed task and prepared a note.",
                "approval_summary": "1. Save durable note 'Omnichannel works'.",
                "steps": [
                    {
                        "tool": "save_note",
                        "args": {"content": "Omnichannel works", "durability": "durable"},
                    }
                ],
            }
        )
        orch = TaskOrchestrator(
            memory=self.memory,
            planner=System2Planner(router=router),  # type: ignore[arg-type]
            trace_logger=self.trace,
            dry_run=True,
            decisions_evaluator=lambda **_: (None, None),
            interaction_stager=lambda **_: "",
            google_task_mirror=lambda evt, plan: mirror_events.append((evt, int(plan["id"]))),
        )
        client_tools = create_client_tools(
            self.memory,
            trace_logger=self.trace,
            dry_run=True,
            mode="daily",
            text_mode=True,
            orchestrator=orch,
        )
        bridge = TelegramJarvisBridge(
            allowed_user_ids=frozenset({42}),
            memory=self.memory,
            client_tools=client_tools,
            trace_logger=self.trace,
            mode="daily",
            dry_run=True,
            orchestrator=orch,
        )

        manager = JarvisProcessManager(
            project_root=self.root,
            logs_dir=self.root / "logs",
            memory_path=self.mem_path,
            mode="daily",
            dry_run=True,
            launcher_token="test-launcher-token-123",
        )
        server = create_launcher_server(manager, host="127.0.0.1", port=0)
        port = int(server.server_address[1])
        base_url = f"http://127.0.0.1:{port}"
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        try:
            # 1. Submit /plan via Telegram
            msg = _FakeMessage("/plan Save an omnichannel test note")
            update = SimpleNamespace(effective_user=SimpleNamespace(id=42), message=msg)
            asyncio.run(bridge.handle_plan(update, None))

            self.assertGreaterEqual(len(msg.replies), 2)
            summary_text, markup = msg.replies[-1]
            self.assertIn("ready for approval", summary_text)
            self.assertIsNotNone(markup)

            # Mirror received 'staged'
            self.assertEqual(mirror_events, [("staged", 1)])

            # 2. Control UI sees the exact same pending plan from memory.db
            status_code, data = _http_json(f"{base_url}/api/plans", token="test-launcher-token-123")
            self.assertEqual(status_code, 200)
            self.assertEqual(len(data["plans"]), 1)
            plan_from_ui = data["plans"][0]
            self.assertEqual(plan_from_ui["status"], "pending_approval")
            approval_token = plan_from_ui["approval_token"]

            # 3. Unauthenticated Control UI request is rejected (403)
            unauth_code, _ = _http_json(f"{base_url}/api/plans")
            self.assertEqual(unauth_code, 403)

            # 4. Tap Approve Plan in Telegram
            cb_msg = _FakeMessage()
            cb_query = _FakeCallbackQuery(f"plan:approve:1:{approval_token}", cb_msg)
            cb_update = SimpleNamespace(effective_user=SimpleNamespace(id=42), callback_query=cb_query)
            asyncio.run(bridge.handle_callback(cb_update, None))

            self.assertTrue(cb_query.answered)
            self.assertTrue(cb_query.markup_cleared)
            self.assertTrue(any("Approved and executed task plan #1" in r[0] for r in cb_msg.replies))
            self.assertEqual(len(self.memory.get_notes(query="Omnichannel works")), 1)
            self.assertEqual(mirror_events, [("staged", 1), ("completed", 1)])

            # 5. Attempting to approve the SAME plan again on Desktop Control UI MUST fail cleanly
            dup_code, dup_body = _http_json(
                f"{base_url}/api/plans/approve",
                method="POST",
                token="test-launcher-token-123",
                body={"plan_id": "1", "approval_token": approval_token},
            )
            self.assertEqual(dup_code, 400)
            self.assertFalse(dup_body["ok"])
            self.assertIn("cannot be approved", dup_body["message"])
            # Note was NOT duplicated
            self.assertEqual(len(self.memory.get_notes(query="Omnichannel works")), 1)
        finally:
            server.shutdown()
            server.server_close()
            client_tools.stop()

    def test_control_ui_approve_and_reject_endpoints(self) -> None:
        # Stage two pending plans in memory.db
        p1 = self.memory.create_task_plan("Save UI note", mode="daily")
        self.memory.update_task_plan(
            p1["id"],
            status="pending_approval",
            approval_summary="1. Save note from UI",
            steps=[{"tool": "save_note", "args": {"content": "Approved via Control UI"}}],
        )
        p2 = self.memory.create_task_plan("Reject me from UI", mode="daily")
        self.memory.update_task_plan(
            p2["id"],
            status="pending_approval",
            approval_summary="1. Save cancelled note",
            steps=[{"tool": "save_note", "args": {"content": "Should never exist"}}],
        )

        manager = JarvisProcessManager(
            project_root=self.root,
            logs_dir=self.root / "logs",
            memory_path=self.mem_path,
            mode="daily",
            dry_run=True,
            launcher_token="ui-token-xyz",
        )
        server = create_launcher_server(manager, host="127.0.0.1", port=0)
        port = int(server.server_address[1])
        base_url = f"http://127.0.0.1:{port}"
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        try:
            code1, res1 = _http_json(
                f"{base_url}/api/plans/approve",
                method="POST",
                token="ui-token-xyz",
                body={"plan_id": str(p1["id"]), "approval_token": p1["approval_token"]},
            )
            self.assertEqual(code1, 200, res1)
            self.assertTrue(res1["ok"])
            self.assertEqual(len(self.memory.get_notes(query="Approved via Control UI")), 1)

            code2, res2 = _http_json(
                f"{base_url}/api/plans/reject",
                method="POST",
                token="ui-token-xyz",
                body={"plan_id": str(p2["id"]), "reason": "Not needed"},
            )
            self.assertEqual(code2, 200, res2)
            self.assertTrue(res2["ok"])
            self.assertEqual(self.memory.get_task_plan(p2["id"])["status"], "rejected")
            self.assertEqual(len(self.memory.get_notes(query="Should never exist")), 0)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
