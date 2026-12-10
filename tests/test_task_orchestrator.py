import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.core.planner import System2Planner
from jarvis.core.task_orchestrator import (
    TaskOrchestrator,
    evaluate_plan_policy,
    make_sync_client_tool_executor,
)
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.integrations.llm_router import LLMResponse


class _StubRouter:
    def __init__(self, payload: dict[str, Any], *, delay_secs: float = 0.0) -> None:
        self.payload = payload
        self.delay_secs = delay_secs
        self.calls: list[dict[str, Any]] = []

    def complete(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        if self.delay_secs > 0:
            time.sleep(self.delay_secs)
        return LLMResponse(
            text=json.dumps(self.payload),
            provider="zai",
            model="glm-5.2",
        )


class TestTaskOrchestrator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.db"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_async_submit_returns_immediately_and_stages_approval(self) -> None:
        router = _StubRouter(
            {
                "answer_summary": "Found the missing dependency and drafted a note.",
                "approval_summary": "1. Save a durable note with the fix steps.",
                "steps": [
                    {
                        "tool": "save_note",
                        "args": {"content": "Fix: install zai-sdk", "durability": "durable"},
                        "reason": "Persist fix instructions",
                    }
                ],
            },
            delay_secs=0.15,
        )
        planner = System2Planner(router=router)  # type: ignore[arg-type]
        ready_events: list[dict[str, Any]] = []
        orch = TaskOrchestrator(
            memory=self.memory,
            planner=planner,
            trace_logger=self.trace,
            dry_run=True,
            on_plan_ready=ready_events.append,
            decisions_evaluator=lambda **_: (None, None),
            interaction_stager=lambda **_: "inter_fake_123",
        )

        started = time.perf_counter()
        plan = orch.submit_goal("Fix dependency issue and save note", mode="daily", async_run=True)
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        self.assertLess(elapsed_ms, 200.0)
        self.assertEqual(plan["status"], "drafting")

        finished = orch.wait_for_plan(plan["id"], timeout=3.0)
        self.assertIsNotNone(finished)
        assert finished is not None
        self.assertEqual(finished["status"], "pending_approval")
        self.assertTrue(finished["requires_approval"])
        self.assertEqual(finished["interaction_id"], "inter_fake_123")
        self.assertEqual(len(ready_events), 1)

        # Approve via tools.py ClientTools and confirm atomic single execution
        client_tools = create_client_tools(
            self.memory,
            trace_logger=self.trace,
            dry_run=True,
            mode="daily",
            orchestrator=orch,
        )
        try:
            executor = make_sync_client_tool_executor(client_tools)
            ok, msg, executed = orch.approve_and_execute(
                plan["id"],
                tool_executor=executor,
                approval_token=finished["approval_token"],
            )
            self.assertTrue(ok, msg)
            self.assertIsNotNone(executed)
            assert executed is not None
            self.assertEqual(executed["status"], "completed")
            notes = self.memory.get_notes(query="zai-sdk")
            self.assertEqual(len(notes), 1)

            # Second approval attempt MUST be rejected (prevents double-execution across surfaces)
            ok2, msg2, _ = orch.approve_and_execute(plan["id"], tool_executor=executor)
            self.assertFalse(ok2)
            self.assertIn("cannot be approved", msg2)
        finally:
            client_tools.stop()

    def test_pure_readonly_research_auto_delivers_without_approval(self) -> None:
        router = _StubRouter(
            {
                "answer_summary": "GLM-5.2 has a 1M token context window.",
                "approval_summary": "Read-only answer.",
                "steps": [],
            }
        )
        orch = TaskOrchestrator(
            memory=self.memory,
            planner=System2Planner(router=router),  # type: ignore[arg-type]
            trace_logger=self.trace,
            dry_run=True,
            decisions_evaluator=lambda **_: (None, None),
            interaction_stager=lambda **_: "",
        )
        plan = orch.submit_goal("Summarize GLM-5.2 context limits", mode="daily", async_run=False)
        self.assertEqual(plan["status"], "completed")
        self.assertFalse(plan["requires_approval"])
        self.assertIn("1M token", plan["answer_summary"])

    def test_daily_mode_blocks_pc_steps_in_plan(self) -> None:
        router = _StubRouter(
            {
                "answer_summary": "I will open Notepad for you.",
                "approval_summary": "1. Open Notepad.",
                "steps": [{"tool": "open_app", "args": {"app_name": "notepad"}}],
            }
        )
        orch = TaskOrchestrator(
            memory=self.memory,
            planner=System2Planner(router=router),  # type: ignore[arg-type]
            trace_logger=self.trace,
            dry_run=True,
            decisions_evaluator=lambda **_: (False, 0.99),
            interaction_stager=lambda **_: "",
        )
        plan = orch.submit_goal("Open notepad", mode="daily", async_run=False)
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("disallowed in 'daily' mode", plan["error"])

    def test_tainted_plan_and_decisions_api_escalation_rules(self) -> None:
        # Tainted plan with read-only step still requires approval even if Decisions API says safe
        d1 = evaluate_plan_policy(
            [{"tool": "get_notes", "args": {"query": "passwords"}}],
            mode="daily",
            tainted=True,
            decisions_evaluator=lambda **_: (False, 0.99),
        )
        self.assertTrue(d1.allowed)
        self.assertTrue(d1.requires_approval)

        # Decisions API can escalate an otherwise read-only untainted plan to require approval
        d2 = evaluate_plan_policy(
            [],
            mode="daily",
            tainted=False,
            decisions_evaluator=lambda **_: (True, 0.92),
        )
        self.assertTrue(d2.allowed)
        self.assertTrue(d2.requires_approval)
        self.assertAlmostEqual(d2.decisions_api_score or 0.0, 0.92)

    def test_expired_plan_cannot_be_approved_and_reject_works(self) -> None:
        plan = self.memory.create_task_plan("Test expiry", mode="daily", ttl_secs=60.0)
        self.memory.update_task_plan(
            plan["id"],
            status="pending_approval",
            steps=[{"tool": "save_note", "args": {"content": "hi"}}],
        )
        # Force expires_at into the past directly in SQLite
        with self.memory._write_tx() as conn:
            conn.execute(
                "UPDATE task_plans SET expires_at = '2020-01-01T00:00:00' WHERE id = ?;",
                (plan["id"],),
            )
        claimed, msg = self.memory.claim_task_plan_for_execution(plan["id"])
        self.assertIsNone(claimed)
        self.assertIn("expired", msg)

        # Reject flow on a fresh plan
        plan2 = self.memory.create_task_plan("Cancel me", mode="daily")
        self.memory.update_task_plan(plan2["id"], status="pending_approval")
        orch = TaskOrchestrator(memory=self.memory, trace_logger=self.trace, dry_run=True)
        ok, reject_msg, rejected = orch.reject_plan(plan2["id"], reason="Changed mind")
        self.assertTrue(ok)
        self.assertIn("Rejected task plan", reject_msg)
        self.assertIsNotNone(rejected)
        assert rejected is not None
        self.assertEqual(rejected["status"], "rejected")

    def test_client_tools_delegate_and_manage_plan(self) -> None:
        router = _StubRouter(
            {
                "answer_summary": "Ready to save note.",
                "approval_summary": "1. Save note 'Phase 2 works'.",
                "steps": [{"tool": "save_note", "args": {"content": "Phase 2 works"}}],
            }
        )
        orch = TaskOrchestrator(
            memory=self.memory,
            planner=System2Planner(router=router),  # type: ignore[arg-type]
            trace_logger=self.trace,
            dry_run=True,
            decisions_evaluator=lambda **_: (None, None),
            interaction_stager=lambda **_: "",
        )
        client_tools = create_client_tools(
            self.memory,
            trace_logger=self.trace,
            dry_run=True,
            mode="all",
            orchestrator=orch,
        )
        try:
            submit_out = asyncio.run(
                client_tools.handle("delegate_task", {"goal": "Save a Phase 2 confirmation note"})
            )
            self.assertIn("Started System-2 planning for task plan #1", submit_out)
            orch.wait_for_plan(1, timeout=3.0)

            status_out = asyncio.run(
                client_tools.handle("manage_task_plan", {"action": "status", "plan_id": "1"})
            )
            self.assertIn("ready for approval", status_out)
            self.assertIn("Phase 2 works", status_out)

            approve_out = asyncio.run(
                client_tools.handle("manage_task_plan", {"action": "approve", "plan_id": "1"})
            )
            self.assertIn("Approved and executed task plan #1", approve_out)
            self.assertEqual(len(self.memory.get_notes(query="Phase 2 works")), 1)
        finally:
            client_tools.stop()


if __name__ == "__main__":
    unittest.main()
