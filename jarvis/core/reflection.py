"""Letta-style sleep-time reflection & Agent-S episodic workflow miner.

Reads recent redacted events from `logs/trace.jsonl`, detects recurring tool failures
and successful multi-step workflows, and updates bounded `memory_blocks` and `episodes`
inside `data/memory.db` (single source of truth, zero extra database or server daemon).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
from typing import Any

from jarvis.core.memory import JarvisMemory
from jarvis.core.redactor import redact_secrets

_FAILURE_MARKERS: tuple[str, ...] = (
    "failed",
    "error",
    "couldn't",
    "could not",
    "not on the allowlist",
    "not found",
    "timed out",
    "timeout",
    "403",
    "429",
    "503",
    "did not press send",
    "aborted",
    "blocked",
    "unsupported",
)

_IGNORE_MARKERS: tuple[str, ...] = (
    "confirmation required",
    "[dry run]",
)


@dataclass
class ReflectionReport:
    events_scanned: int = 0
    failures_found: int = 0
    failure_patterns: list[str] = field(default_factory=list)
    episodes_recorded: int = 0
    memory_blocks_updated: list[str] = field(default_factory=list)
    summary: str = ""


def _tail_jsonl(path: Path, max_lines: int = 400) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in raw_lines[-max(1, int(max_lines)) :]:
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                entries.append(obj)
        except json.JSONDecodeError:
            continue
    return entries


def _is_tool_failure(output: str) -> bool:
    low = str(output or "").strip().lower()
    if not low:
        return False
    if any(ig in low for ig in _IGNORE_MARKERS):
        return False
    return any(m in low for m in _FAILURE_MARKERS)


def _parse_ts(raw: str) -> float | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _summarize_tool_step(entry: dict[str, Any]) -> str:
    tool = str(entry.get("tool") or "").strip()
    args = entry.get("args") if isinstance(entry.get("args"), dict) else {}
    safe_bits: list[str] = []
    for key in ("action", "kind", "name", "app_name", "site_name", "folder_name", "target"):
        val = args.get(key)
        if val:
            safe_bits.append(f"{key}={redact_secrets(str(val))[:40]}")
    detail = ", ".join(safe_bits[:3])
    return f"{tool}({detail})" if detail else tool


def reflect_on_traces(
    memory: JarvisMemory,
    trace_path: str | Path,
    *,
    max_lines: int = 400,
    llm_router: Any | None = None,
) -> ReflectionReport:
    """Analyze recent trace logs and update Letta memory_blocks + Agent-S episodes safely."""
    path = Path(trace_path)
    entries = _tail_jsonl(path, max_lines=max_lines)
    report = ReflectionReport(events_scanned=len(entries))
    if not entries:
        report.summary = "No trace events found to reflect on yet."
        return report

    failure_counts: Counter[str] = Counter()
    last_user_goal = ""
    current_chain: list[str] = []
    last_chain_ts: float | None = None
    chain_goal = ""

    def _flush_chain() -> None:
        nonlocal current_chain, chain_goal
        if len(current_chain) >= 2 and chain_goal:
            memory.record_episode(
                goal=chain_goal,
                steps=list(current_chain),
                outcome="success",
                lesson=f"Worked via {' -> '.join(current_chain[:4])}.",
            )
            report.episodes_recorded += 1
        current_chain = []
        chain_goal = ""

    for entry in entries:
        ev = str(entry.get("event") or "").strip().lower()
        ts = _parse_ts(str(entry.get("timestamp") or ""))

        if ev == "transcript" and entry.get("speaker") == "user":
            text = redact_secrets(" ".join(str(entry.get("text") or "").split()))[:180]
            if len(text) >= 6:
                _flush_chain()
                last_user_goal = text
            continue

        if ev == "tool_call":
            tool = str(entry.get("tool") or "").strip()
            output = redact_secrets(str(entry.get("output") or "").strip())
            if _is_tool_failure(output):
                report.failures_found += 1
                short_err = " ".join(output.split())[:100]
                sig = f"{tool}: {short_err}"
                failure_counts[sig] += 1
                _flush_chain()
                if last_user_goal:
                    memory.record_episode(
                        goal=last_user_goal,
                        steps=[_summarize_tool_step(entry)],
                        outcome="failure",
                        lesson=f"Failed ({tool}): {short_err}",
                    )
                    report.episodes_recorded += 1
            else:
                # Successful tool call -> track multi-step workflow sequences
                if last_chain_ts is not None and ts is not None and (ts - last_chain_ts) > 90.0:
                    _flush_chain()
                if not current_chain:
                    chain_goal = last_user_goal
                step_label = _summarize_tool_step(entry)
                if step_label and (not current_chain or current_chain[-1] != step_label):
                    current_chain.append(step_label)
                last_chain_ts = ts

    _flush_chain()

    top_failures = [f"{sig} (x{cnt})" for sig, cnt in failure_counts.most_common(5)]
    report.failure_patterns = top_failures

    if top_failures:
        block_text = "Recent recurring issues: " + " | ".join(top_failures)
        if llm_router is not None:
            try:
                resp = llm_router.complete(
                    system_prompt=(
                        "Condense these redacted Jarvis tool failure patterns into 2-3 ultra-short, "
                        "actionable reminders (<450 chars total). Never weaken safety or confirmation rules."
                    ),
                    user_prompt=block_text,
                    profile="fast",
                    temperature=0.2,
                    max_tokens=160,
                    timeout_budget=8.0,
                )
                refined = redact_secrets(str(getattr(resp, "text", "") or "").strip())
                if refined:
                    block_text = refined
            except Exception:
                pass
        memory.upsert_memory_block(
            "known_failure_patterns",
            block_text,
            max_chars=550,
            source="reflection",
        )
        report.memory_blocks_updated.append("known_failure_patterns")

    report.summary = (
        f"Reflected on {report.events_scanned} trace events: "
        f"{report.failures_found} failure(s) spotted, "
        f"{len(report.memory_blocks_updated)} memory block(s) updated, "
        f"{report.episodes_recorded} episode(s) recorded."
    )
    return report
