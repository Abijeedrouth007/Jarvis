from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import threading
from typing import Any, Callable

from jarvis.core.memory import JarvisMemory
from jarvis.core.notifications import NotificationCenter
from jarvis.core.planner import (
    ALL_MUTATING_TOOLS,
    PC_PREF_PREFIXES,
    PlannedStep,
    System2Planner,
    allowed_tools_for_mode,
)
from jarvis.core.redactor import redact_secrets, redact_structure
from jarvis.core.trace import TraceLogger, is_dry_run_enabled


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    requires_approval: bool
    reasons: tuple[str, ...]
    blocked_steps: tuple[str, ...] = ()
    decisions_api_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "allowed": self.allowed,
            "requires_approval": self.requires_approval,
            "reasons": list(self.reasons),
            "blocked_steps": list(self.blocked_steps),
        }
        if self.decisions_api_score is not None:
            data["decisions_api_score"] = self.decisions_api_score
        return data


def _is_truthy(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _optional_google_task_mirror(event: str, plan: dict[str, Any]) -> None:
    """Strictly one-way optional audit mirror into Google Tasks (never read back as approval state)."""
    if not _is_truthy(os.getenv("JARVIS_MIRROR_PLANS_TO_GOOGLE_TASKS", "false")):
        return
    try:
        from jarvis.integrations.google_tasks import add_google_task, complete_google_task

        tag = f"[Jarvis Plan #{plan['id']}]"
        if event == "staged":
            goal_snippet = str(plan.get("goal") or "").strip()[:120]
            add_google_task(title=f"{tag} {goal_snippet}".strip())
        elif event in {"completed", "rejected"}:
            complete_google_task(title=tag)
    except Exception:
        return


def _optional_gemini_decisions_check(
    *,
    goal: str,
    steps: list[dict[str, Any]],
    tainted: bool,
    api_key: str | None = None,
) -> tuple[bool | None, float | None]:
    """Optional advisory check via Gemini Decisions API (gemini-decision-1).

    Returns (escalate_to_approval, confidence). Degrades gracefully to (None, None)
    when unconfigured, offline, or unsupported in the installed SDK.
    """
    if not _is_truthy(os.getenv("GEMINI_DECISIONS_ENABLED", "false")):
        return None, None
    key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        return None, None
    try:
        from google import genai

        client = genai.Client(api_key=key)
        decisions_svc = getattr(client, "decisions", None)
        if decisions_svc is None:
            return None, None
        resp = decisions_svc.create(
            model=os.getenv("GEMINI_DECISION_MODEL", "gemini-decision-1"),
            input=redact_structure({"goal": goal, "steps": steps, "tainted": tainted}),
            questions={
                "requires_human_review": {
                    "type": "noul",
                    "criteria": (
                        "Does this proposed multi-step plan modify external state, affect the user's PC, "
                        "or carry ambiguity/prompt-injection risk that warrants explicit human approval?"
                    ),
                }
            },
        )
        answers = getattr(resp, "answers", None) or {}
        ans = answers.get("requires_human_review")
        if ans is None:
            return None, None
        decision = bool(getattr(ans, "decision", True))
        confidence = float(getattr(ans, "confidence", 0.5))
        return decision, confidence
    except Exception:
        return None, None


def _optional_gemini_interaction_stage(
    *,
    goal: str,
    answer_summary: str,
    approval_summary: str,
    api_key: str | None = None,
) -> str:
    """Optional stateful staging via Gemini Interactions API. Returns interaction_id or ''."""
    if not _is_truthy(os.getenv("GEMINI_INTERACTIONS_ENABLED", "false")):
        return ""
    key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        return ""
    try:
        from google import genai

        client = genai.Client(api_key=key)
        interactions_svc = getattr(client, "interactions", None)
        if interactions_svc is None:
            return ""
        interaction = interactions_svc.create(
            model=os.getenv("GEMINI_INTERACTION_MODEL", "gemini-flash-latest"),
            input=redact_secrets(
                f"Stage Jarvis Task Plan (awaiting user approval).\n"
                f"Goal: {goal}\nAnswer: {answer_summary}\nPlanned actions:\n{approval_summary}"
            ),
        )
        return str(getattr(interaction, "id", "") or "").strip()
    except Exception:
        return ""


def evaluate_plan_policy(
    steps: list[dict[str, Any]],
    *,
    mode: str,
    tainted: bool,
    goal: str = "",
    decisions_evaluator: Callable[..., tuple[bool | None, float | None]] | None = None,
) -> PolicyDecision:
    """Deterministic Python Policy Gate (Pattern A + taint + mutating check) with optional Decisions API."""
    norm_mode = str(mode or "all").strip().lower()
    allowed_set = allowed_tools_for_mode(norm_mode)
    blocked: list[str] = []
    reasons: list[str] = []
    has_mutating = False

    for step in steps:
        tool_name = str(step.get("tool") or "").strip()
        args = step.get("args") if isinstance(step.get("args"), dict) else {}
        if tool_name not in allowed_set:
            blocked.append(f"{tool_name} (disallowed in '{norm_mode}' mode)")
            continue
        if norm_mode == "daily" and tool_name == "set_preference":
            pref_key = str(args.get("key") or "").strip().lower()
            if pref_key.startswith(PC_PREF_PREFIXES):
                blocked.append(f"set_preference({pref_key}) (PC namespace blocked in daily mode)")
                continue
        if tool_name in ALL_MUTATING_TOOLS:
            has_mutating = True

    if blocked:
        reasons.append("One or more planned steps violate Pattern A mode isolation.")
        return PolicyDecision(
            allowed=False,
            requires_approval=True,
            reasons=tuple(reasons),
            blocked_steps=tuple(blocked),
        )

    # User-confirmed rule:
    # - Any write/PC/external step OR tainted plan with steps ALWAYS requires explicit approval.
    # - Pure read-only research answers (no mutating steps, untainted) auto-deliver cleanly.
    requires_approval = False
    if has_mutating:
        requires_approval = True
        reasons.append("Plan contains state-changing or PC action steps.")
    if tainted and steps:
        requires_approval = True
        reasons.append("Plan used untrusted external/clipboard context and includes tool steps.")
    if not requires_approval:
        reasons.append("Pure read-only analysis; no mutating or PC steps.")

    # Optional Gemini Decisions API advisory check: can ONLY escalate, never downgrade Python policy.
    evaluator = decisions_evaluator or _optional_gemini_decisions_check
    advisory_decision, confidence = evaluator(goal=goal, steps=steps, tainted=tainted)
    if advisory_decision is True and not requires_approval:
        requires_approval = True
        reasons.append("Escalated to human approval by Gemini Decisions API.")

    return PolicyDecision(
        allowed=True,
        requires_approval=requires_approval,
        reasons=tuple(reasons),
        blocked_steps=(),
        decisions_api_score=confidence,
    )


class TaskOrchestrator:
    """System-2 async task orchestrator with single authoritative SQLite state (task_plans)."""

    def __init__(
        self,
        *,
        memory: JarvisMemory,
        planner: System2Planner | None = None,
        trace_logger: TraceLogger | None = None,
        dry_run: bool | None = None,
        default_ttl_secs: float = 900.0,
        on_plan_ready: Callable[[dict[str, Any]], None] | None = None,
        notifications: NotificationCenter | None = None,
        decisions_evaluator: Callable[..., tuple[bool | None, float | None]] | None = None,
        interaction_stager: Callable[..., str] | None = None,
        google_task_mirror: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.memory = memory
        self.planner = planner or System2Planner()
        self.trace_logger = trace_logger
        self._dry_run = dry_run
        self.default_ttl_secs = max(60.0, float(default_ttl_secs))
        self.on_plan_ready = on_plan_ready
        self.notifications = notifications
        self._decisions_evaluator = decisions_evaluator
        self._interaction_stager = interaction_stager or _optional_gemini_interaction_stage
        self._google_task_mirror = google_task_mirror or _optional_google_task_mirror
        self._lock = threading.Lock()
        self._threads: dict[int, threading.Thread] = {}

    @property
    def effective_dry_run(self) -> bool:
        return is_dry_run_enabled() if self._dry_run is None else bool(self._dry_run)

    def _log(self, event: str, **fields: Any) -> None:
        if self.trace_logger is not None:
            self.trace_logger.log(event, **fields)

    def submit_goal(
        self,
        goal: str,
        *,
        mode: str = "all",
        extra_context: str = "",
        tainted: bool = False,
        async_run: bool = True,
        timeout_budget: float = 45.0,
    ) -> dict[str, Any]:
        """Create a task_plans row and run System-2 planning asynchronously (returns <200ms)."""
        is_tainted = bool(tainted or str(extra_context or "").strip())
        plan = self.memory.create_task_plan(
            goal=redact_secrets(goal),
            mode=mode,
            tainted=is_tainted,
            ttl_secs=self.default_ttl_secs,
        )
        plan_id = int(plan["id"])
        self._log("task_plan_submitted", plan_id=plan_id, mode=mode, tainted=is_tainted, goal=plan["goal"])

        def _worker() -> None:
            try:
                self._run_planning_stage(
                    plan_id=plan_id,
                    goal=plan["goal"],
                    mode=plan["mode"],
                    extra_context=extra_context,
                    tainted=is_tainted,
                    timeout_budget=timeout_budget,
                )
            finally:
                with self._lock:
                    self._threads.pop(plan_id, None)

        if async_run:
            thread = threading.Thread(
                target=_worker,
                name=f"jarvis-plan-{plan_id}",
                daemon=True,
            )
            with self._lock:
                self._threads[plan_id] = thread
            thread.start()
            return plan

        _worker()
        refreshed = self.memory.get_task_plan(plan_id)
        return refreshed or plan

    def wait_for_plan(self, plan_id: int, timeout: float = 10.0) -> dict[str, Any] | None:
        """Wait for a background planning thread to finish (primarily for tests & CLI)."""
        with self._lock:
            thread = self._threads.get(int(plan_id))
        if thread is not None:
            thread.join(timeout=max(0.1, float(timeout)))
        return self.memory.get_task_plan(plan_id)

    def _run_planning_stage(
        self,
        *,
        plan_id: int,
        goal: str,
        mode: str,
        extra_context: str,
        tainted: bool,
        timeout_budget: float,
    ) -> None:
        try:
            blueprint = self.planner.draft_plan(
                goal=goal,
                mode=mode,
                memory=self.memory,
                extra_context=extra_context,
                timeout_budget=timeout_budget,
            )
            steps_dicts = [s.to_dict() for s in blueprint.steps]
            policy = evaluate_plan_policy(
                steps_dicts,
                mode=mode,
                tainted=tainted,
                goal=goal,
                decisions_evaluator=self._decisions_evaluator,
            )

            if blueprint.rejected_tools and not steps_dicts:
                err_msg = (
                    "Planner proposed unsupported tool(s): "
                    + ", ".join(blueprint.rejected_tools)
                )
                updated = self.memory.update_task_plan(
                    plan_id,
                    status="blocked",
                    requires_approval=True,
                    provider=blueprint.provider,
                    model=blueprint.model,
                    answer_summary=blueprint.answer_summary,
                    approval_summary=blueprint.approval_summary,
                    steps=[],
                    policy=policy.to_dict(),
                    error=err_msg,
                    expected_status="drafting",
                )
                self._log("task_plan_blocked", plan_id=plan_id, mode=mode, error=err_msg)
                if updated and self.on_plan_ready:
                    self.on_plan_ready(updated)
                return

            if not policy.allowed:
                updated = self.memory.update_task_plan(
                    plan_id,
                    status="blocked",
                    requires_approval=True,
                    provider=blueprint.provider,
                    model=blueprint.model,
                    answer_summary=blueprint.answer_summary,
                    approval_summary=blueprint.approval_summary,
                    steps=steps_dicts,
                    policy=policy.to_dict(),
                    error="; ".join(policy.blocked_steps),
                    expected_status="drafting",
                )
                self._log(
                    "task_plan_blocked",
                    plan_id=plan_id,
                    mode=mode,
                    blocked_steps=list(policy.blocked_steps),
                )
                if updated and self.on_plan_ready:
                    self.on_plan_ready(updated)
                return

            interaction_id = self._interaction_stager(
                goal=goal,
                answer_summary=blueprint.answer_summary,
                approval_summary=blueprint.approval_summary,
            )

            # Auto-deliver pure read-only research answers (0 mutating steps, untainted).
            if not policy.requires_approval and not steps_dicts:
                updated = self.memory.update_task_plan(
                    plan_id,
                    status="completed",
                    requires_approval=False,
                    provider=blueprint.provider,
                    model=blueprint.model,
                    interaction_id=interaction_id,
                    answer_summary=blueprint.answer_summary,
                    approval_summary=blueprint.approval_summary,
                    steps=[],
                    policy=policy.to_dict(),
                    result={"auto_delivered": True, "steps_executed": 0},
                    expected_status="drafting",
                )
                if updated is None:
                    return
                self._log("task_plan_auto_completed", plan_id=plan_id, provider=blueprint.provider)
            else:
                updated = self.memory.update_task_plan(
                    plan_id,
                    status="pending_approval",
                    requires_approval=True,
                    provider=blueprint.provider,
                    model=blueprint.model,
                    interaction_id=interaction_id,
                    answer_summary=blueprint.answer_summary,
                    approval_summary=blueprint.approval_summary,
                    steps=steps_dicts,
                    policy=policy.to_dict(),
                    ttl_secs=self.default_ttl_secs,
                    expected_status="drafting",
                )
                if updated is None:
                    return
                self._log(
                    "task_plan_ready_for_approval",
                    plan_id=plan_id,
                    provider=blueprint.provider,
                    step_count=len(steps_dicts),
                    tainted=tainted,
                )
                if updated:
                    try:
                        self._google_task_mirror("staged", updated)
                    except Exception:
                        pass

            if updated and self.notifications is not None:
                goal_short = str(updated.get("goal") or "")[:60]
                if updated.get("status") == "completed":
                    ans = str(updated.get("answer_summary") or "").strip()[:140]
                    msg = f"Task plan #{plan_id} ('{goal_short}') finished: {ans}" if ans else f"Task plan #{plan_id} ('{goal_short}') finished."
                    self.notifications.push(source="task_plan", status="completed", message=msg)
                elif updated.get("status") == "pending_approval":
                    self.notifications.push(
                        source="task_plan",
                        status="pending_approval",
                        message=f"Task plan #{plan_id} ('{goal_short}') is ready for approval.",
                    )

            if updated and self.on_plan_ready:
                try:
                    self.on_plan_ready(updated)
                except Exception:
                    pass
        except Exception as exc:
            err = redact_secrets(str(exc))
            updated_err = self.memory.update_task_plan(
                plan_id, status="failed", error=err, expected_status="drafting"
            )
            if updated_err is None:
                return
            self._log("task_plan_failed", plan_id=plan_id, error=err)
            if self.notifications is not None:
                self.notifications.push(
                    source="task_plan",
                    status="failed",
                    message=f"Task plan #{plan_id} failed: {err[:120]}",
                )

    def approve_and_execute(
        self,
        identifier: int | str,
        *,
        tool_executor: Callable[[str, dict[str, Any]], str],
        approval_token: str | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Atomically claim a pending_approval plan and execute its steps through allowlisted tools."""
        plan, reason = self.memory.claim_task_plan_for_execution(
            identifier,
            approval_token=approval_token,
        )
        if plan is None:
            return False, reason, None

        plan_id = int(plan["id"])
        mode = str(plan["mode"])
        steps = list(plan.get("steps") or [])

        # Re-verify Pattern A policy before executing a single step.
        policy = evaluate_plan_policy(
            steps,
            mode=mode,
            tainted=bool(plan.get("tainted")),
            goal=str(plan.get("goal") or ""),
            decisions_evaluator=lambda **_: (None, None),
        )
        if not policy.allowed:
            msg = f"Execution blocked by security policy: {'; '.join(policy.blocked_steps)}"
            updated = self.memory.update_task_plan(plan_id, status="blocked", error=msg)
            self._log("task_plan_exec_blocked", plan_id=plan_id, error=msg)
            return False, msg, updated

        step_outputs: list[dict[str, Any]] = []
        failed_error = ""
        for idx, step in enumerate(steps, start=1):
            tool_name = str(step.get("tool") or "").strip()
            raw_args = step.get("args") if isinstance(step.get("args"), dict) else {}
            call_args = dict(raw_args)
            # Explicit human approval unlocks confirm-gated tools while DRY_RUN stays enforced inside tools.py.
            if tool_name in {
                "delete_calendar_event",
                "open_website",
                "pc_control",
                "screen_cursor",
                "handoff_gemini_task",
            }:
                call_args["confirm"] = True
            if tool_name == "handoff_gemini_task":
                call_args.setdefault("plan_id", plan_id)
                if plan.get("tainted"):
                    call_args["tainted"] = True

            try:
                output = str(tool_executor(tool_name, call_args))
                if output.startswith("Sorry, I ran into an error while running "):
                    raise RuntimeError(output)
                step_outputs.append(
                    {"step": idx, "tool": tool_name, "ok": True, "output": redact_secrets(output)}
                )
                self._log(
                    "task_plan_step",
                    plan_id=plan_id,
                    step=idx,
                    tool=tool_name,
                    dry_run=self.effective_dry_run,
                    output=output,
                )
            except Exception as exc:
                failed_error = redact_secrets(f"Step {idx} ({tool_name}) failed: {exc}")
                step_outputs.append(
                    {"step": idx, "tool": tool_name, "ok": False, "output": failed_error}
                )
                self._log("task_plan_step_error", plan_id=plan_id, step=idx, tool=tool_name, error=failed_error)
                break

        if failed_error:
            updated = self.memory.update_task_plan(
                plan_id,
                status="failed",
                result={"steps": step_outputs},
                error=failed_error,
            )
            return False, f"Task plan #{plan_id} stopped early: {failed_error}", updated

        updated = self.memory.update_task_plan(
            plan_id,
            status="completed",
            result={"steps": step_outputs, "dry_run": self.effective_dry_run},
        )
        self._log("task_plan_completed", plan_id=plan_id, steps_executed=len(step_outputs))
        if updated:
            try:
                self._google_task_mirror("completed", updated)
            except Exception:
                pass
        summary_lines = [f"- {item['tool']}: {item['output']}" for item in step_outputs]
        prefix = f"Approved and executed task plan #{plan_id}"
        if self.effective_dry_run:
            prefix += " (DRY RUN)"
        if summary_lines:
            return True, f"{prefix}:\n" + "\n".join(summary_lines), updated
        return True, f"{prefix} (no executable steps).", updated

    def reject_plan(self, identifier: int | str, *, reason: str = "") -> tuple[bool, str, dict[str, Any] | None]:
        plan, msg = self.memory.reject_task_plan(identifier, reason=reason)
        if plan is None:
            return False, msg, None
        self._log("task_plan_rejected", plan_id=plan["id"], reason=reason or "Rejected by user")
        try:
            self._google_task_mirror("rejected", plan)
        except Exception:
            pass
        return True, f"Rejected task plan #{plan['id']}: {plan['goal']}", plan

    def format_plan_summary(self, plan: dict[str, Any]) -> str:
        """Build a concise spoken/chat-friendly status and approval summary for a task plan."""
        pid = plan["id"]
        status = plan["status"]
        goal = plan["goal"]
        if status == "drafting":
            return f"Task plan #{pid} is still analyzing '{goal}'. Check back in a moment."
        if status == "pending_approval":
            parts = [f"Task plan #{pid} is ready for approval ({len(plan.get('steps') or [])} step(s))."]
            if plan.get("answer_summary"):
                parts.append(f"Finding: {plan['answer_summary']}")
            if plan.get("approval_summary"):
                parts.append(f"Planned actions:\n{plan['approval_summary']}")
            parts.append(f"Say 'approve task {pid}' to run it or 'reject task {pid}' to cancel.")
            return "\n".join(parts)
        if status == "completed":
            if plan.get("answer_summary"):
                return f"Task plan #{pid} completed: {plan['answer_summary']}"
            return f"Task plan #{pid} completed."
        if status in {"blocked", "failed"}:
            return f"Task plan #{pid} ({status}): {plan.get('error') or 'See trace log for details.'}"
        return f"Task plan #{pid} status is '{status}' ({goal})."


def make_sync_client_tool_executor(client_tools: Any) -> Callable[[str, dict[str, Any]], str]:
    """Wrap ClientTools.handle(name, params) as a synchronous callable for TaskOrchestrator."""

    def _run(tool_name: str, args: dict[str, Any]) -> str:
        coro = client_tools.handle(tool_name, args)
        if not asyncio.iscoroutine(coro):
            return str(coro)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return str(asyncio.run(coro))
        # When called from inside an active event loop, run in a dedicated worker thread.
        result_box: list[Any] = []
        err_box: list[BaseException] = []

        def _runner() -> None:
            try:
                result_box.append(asyncio.run(coro))
            except BaseException as exc:  # pragma: no cover - safety propagation
                err_box.append(exc)

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        t.join(timeout=30.0)
        if t.is_alive():
            raise TimeoutError(f"Tool '{tool_name}' timed out after 30s.")
        if err_box:
            raise err_box[0]
        return str(result_box[0]) if result_box else ""

    return _run
