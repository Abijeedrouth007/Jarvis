from __future__ import annotations

import json
import os
from pathlib import Path
import py_compile
import tempfile
from typing import Any

from jarvis.core.redactor import redact_secrets, redact_structure

_ERROR_INDICATORS = (
    "sorry, i ran into an error",
    "error",
    "failed",
    "timeout",
    "timed out",
    "429",
    "rate limit",
    "traceback",
    "blocked",
    "exception",
    "disconnect",
)

_SENSITIVE_FILENAMES = frozenset(
    {
        ".env",
        "credentials.json",
        "token.json",
        "memory.db",
        "memory.db-wal",
        "memory.db-shm",
        "memory.json",
    }
)


def _safe_resolve_under(base_dir: Path, target_path: Path) -> Path | None:
    """Resolve target_path safely (handling Windows normalization & symlinks) strictly inside base_dir.

    Returns resolved Path if strictly inside base_dir and not a sensitive file; otherwise None.
    """
    try:
        resolved_base = Path(os.path.realpath(str(base_dir)))
        # Reject symlinked leaf or symlink escape before resolving
        resolved_target = Path(os.path.realpath(str(target_path)))
        if not resolved_target.is_relative_to(resolved_base):
            return None
        if resolved_target.name.lower() in _SENSITIVE_FILENAMES:
            return None
        if any(part.lower() in {".git", ".venv", "__pycache__"} for part in resolved_target.parts):
            return None
        return resolved_target
    except (OSError, ValueError):
        return None


def inspect_recent_trace_errors(
    trace_path: str | Path,
    *,
    limit: int = 10,
    max_bytes: int = 131072,
) -> list[dict[str, Any]]:
    """Tail-parse trace.jsonl without holding locks, skipping malformed lines and scrubbing secrets."""
    path = Path(trace_path)
    if not path.exists() or not path.is_file():
        return []
    cap = max(1, min(50, int(limit)))
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard partial line
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []

    findings: list[dict[str, Any]] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            entry = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue

        event = str(entry.get("event") or "").strip().lower()
        tool = str(entry.get("tool") or "").strip()
        output = str(entry.get("output") or "").strip()
        message = str(entry.get("message") or entry.get("error") or entry.get("close_reason") or "").strip()
        combined = f"{event} {output} {message}".lower()

        is_error = event in {"error", "tool_error"} or (
            event == "disconnect" and str(entry.get("reason") or "").lower() == "error"
        )
        if not is_error and event == "tool_call":
            if any(ind in combined for ind in _ERROR_INDICATORS):
                # Ignore benign confirmation prompts or dry-run notices
                if not output.lower().startswith(("[dry run]", "confirmation required")):
                    is_error = True
        if not is_error:
            continue

        safe_entry = redact_structure(
            {
                "timestamp": str(entry.get("timestamp") or ""),
                "event": event,
                "tool": tool,
                "summary": redact_secrets((output or message)[:280]),
            }
        )
        findings.append(safe_entry)

    return findings[-cap:]


def check_python_syntax_readonly(
    target: str | Path,
    *,
    allowed_roots: tuple[Path, ...],
) -> dict[str, Any]:
    """Run read-only py_compile (into a temp file) on a Python file inside allowed_roots."""
    candidate = Path(target)
    resolved: Path | None = None
    for root in allowed_roots:
        resolved = _safe_resolve_under(root, candidate)
        if resolved is not None:
            break

    if resolved is None:
        return {
            "ok": False,
            "path": str(target),
            "error": "Path is outside allowlisted read-only directories or references a protected file.",
        }
    if not resolved.exists() or not resolved.is_file():
        return {"ok": False, "path": str(resolved), "error": "File does not exist."}
    if resolved.suffix.lower() != ".py":
        return {"ok": False, "path": str(resolved), "error": "Only .py files can be syntax-checked."}

    tmp_cfile = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pyc", delete=False) as tf:
            tmp_cfile = tf.name
        py_compile.compile(str(resolved), cfile=tmp_cfile, doraise=True)
        return {"ok": True, "path": str(resolved), "error": ""}
    except py_compile.PyCompileError as exc:
        return {"ok": False, "path": str(resolved), "error": redact_secrets(str(exc))}
    except OSError as exc:
        return {"ok": False, "path": str(resolved), "error": redact_secrets(str(exc))}
    finally:
        if tmp_cfile:
            try:
                os.unlink(tmp_cfile)
            except OSError:
                pass


def build_diagnostics_report(
    *,
    trace_path: str | Path,
    skills_dir: str | Path,
    project_root: str | Path | None = None,
    target_path: str = "",
    limit: int = 8,
) -> dict[str, Any]:
    """Build a read-only diagnostic summary of recent trace errors and skill health."""
    errors = inspect_recent_trace_errors(trace_path, limit=limit)
    skills_root = Path(skills_dir)
    roots: list[Path] = [skills_root]
    if project_root is not None:
        roots.append(Path(project_root) / "jarvis")

    syntax_checks: list[dict[str, Any]] = []
    if target_path.strip():
        candidate = Path(target_path.strip())
        if not candidate.is_absolute() and project_root is not None:
            candidate = Path(project_root) / candidate
        syntax_checks.append(check_python_syntax_readonly(candidate, allowed_roots=tuple(roots)))
    elif skills_root.exists():
        # Check active/latest skill.py files under data/skills/
        for skill_py in sorted(skills_root.glob("*/v*/skill.py"))[-10:]:
            syntax_checks.append(check_python_syntax_readonly(skill_py, allowed_roots=(skills_root,)))

    return {
        "recent_errors": errors,
        "syntax_checks": syntax_checks,
        "error_count": len(errors),
        "syntax_failures": sum(1 for item in syntax_checks if not item.get("ok")),
    }


def format_diagnostics_report(report: dict[str, Any]) -> str:
    """Format diagnostic findings into a concise spoken/CLI-friendly summary."""
    errors = report.get("recent_errors") or []
    checks = report.get("syntax_checks") or []
    parts: list[str] = []

    if not errors:
        parts.append("Diagnostics: no recent errors found in trace logs.")
    else:
        parts.append(f"Diagnostics: found {len(errors)} recent error(s):")
        for item in errors[-5:]:
            who = item.get("tool") or item.get("event") or "system"
            ts = item.get("timestamp") or ""
            summary = item.get("summary") or ""
            parts.append(f"- [{ts}] {who}: {summary}")

    failed_checks = [c for c in checks if not c.get("ok")]
    if failed_checks:
        parts.append(f"Syntax issues ({len(failed_checks)}):")
        for c in failed_checks[:5]:
            parts.append(f"- {c.get('path')}: {c.get('error')}")
    elif checks:
        parts.append(f"Syntax check passed for {len(checks)} Python file(s).")

    return "\n".join(parts)
