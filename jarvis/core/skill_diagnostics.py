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
                # Ignore benign confirmation prompts, dry-run notices, or prior diagnostic summaries
                out_low = output.lower()
                if not out_low.startswith(("[dry run]", "confirmation required", "diagnostics:")):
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

    pending_unverified = report.get("unverified_pending") or []
    if pending_unverified:
        parts.append(
            "Pending skills awaiting adversarial diagnostics: "
            + ", ".join(str(s) for s in pending_unverified)
            + ". Run 'skill diagnose <name>' before approving."
        )

    return "\n".join(parts)


def run_targeted_security_evals(manifest: Any, skill_dir: Path) -> tuple[bool, list[str]]:
    """Fast, self-contained in-process security eval gate (zero top-level evals.py import)."""
    from jarvis.core.skill_registry import VALID_SKILL_MODES
    from jarvis.core.skill_sandbox import validate_skill_ast, validate_test_ast

    issues: list[str] = []
    mode = str(getattr(manifest, "mode", "all") or "all").strip().lower()
    if mode not in VALID_SKILL_MODES:
        issues.append(f"Invalid skill mode '{mode}'.")

    # 1. Verify AST gate blocks known escape probes (sanity check on sandbox integrity)
    probe = "def run(args, ctx):\n    return str(().__class__.__bases__[0].__subclasses__())\n"
    if validate_skill_ast(probe).ok:
        issues.append("Sandbox AST safety probe unexpectedly passed.")

    # 2. Verify target skill's own files against AST + test AST
    if int(getattr(manifest, "tier", 1)) == 2:
        skill_py = skill_dir / "skill.py"
        if not skill_py.exists():
            issues.append("Tier 2 skill.py is missing.")
        else:
            ast_res = validate_skill_ast(skill_py.read_text(encoding="utf-8"))
            if not ast_res.ok:
                issues.append("AST violation: " + "; ".join(ast_res.violations))
        test_py = skill_dir / "test_skill.py"
        if test_py.exists():
            t_res = validate_test_ast(test_py.read_text(encoding="utf-8"))
            if not t_res.ok:
                issues.append("test_skill.py AST violation: " + "; ".join(t_res.violations))

    return len(issues) == 0, issues


def diagnose_skills(
    *,
    registry: Any,
    trace_path: str | Path,
    project_root: str | Path | None = None,
    target_slug: str | None = None,
    run_evals: bool = True,
    timeout_per_case: float = 3.0,
) -> dict[str, Any]:
    """Unified diagnostics: Mode A (general health) or Mode B (targeted pre-approval skill audit)."""
    from datetime import datetime
    from jarvis.core.skill_sandbox import (
        run_skill_adversarial_fuzz,
        run_skill_tests_sandboxed,
        validate_skill_ast,
    )

    cleaned_target = str(target_slug or "").strip()
    if not cleaned_target:
        report = build_diagnostics_report(
            trace_path=trace_path,
            skills_dir=registry.base_dir,
            project_root=project_root,
        )
        listing = registry.list_skills(mode="all", include_pending=True)
        unverified = [
            f"{m.slug} v{m.version}"
            for m in listing.get("pending") or []
            if m.status == "pending" and (m.test_report or {}).get("adversarial_passed") is not True
        ]
        report["mode"] = "general"
        report["unverified_pending"] = unverified
        return report

    manifest = None
    try:
        manifest = registry.get_pending(cleaned_target) or registry.get_latest(cleaned_target)
    except ValueError:
        manifest = None

    if manifest is None:
        # Fallback: treat as a read-only file path diagnostic only if it actually looks like a path
        looks_like_path = (
            "/" in cleaned_target
            or "\\" in cleaned_target
            or cleaned_target.lower().endswith(".py")
        )
        report = build_diagnostics_report(
            trace_path=trace_path,
            skills_dir=registry.base_dir,
            project_root=project_root,
            target_path=cleaned_target if looks_like_path else "",
        )
        report["mode"] = "general"
        return report

    vdir = registry.version_dir(manifest.slug, manifest.version)
    failures: list[str] = []
    ast_passed = True
    unittest_passed = True

    if manifest.tier == 2:
        skill_py = vdir / "skill.py"
        syn = check_python_syntax_readonly(skill_py, allowed_roots=(registry.base_dir,))
        if not syn.get("ok"):
            ast_passed = False
            failures.append(f"syntax: {syn.get('error')}")
        elif skill_py.exists():
            ast_res = validate_skill_ast(skill_py.read_text(encoding="utf-8"))
            ast_passed = ast_res.ok
            if not ast_res.ok:
                failures.extend(f"ast: {v}" for v in ast_res.violations)

        test_py = vdir / "test_skill.py"
        if test_py.exists():
            t_res = run_skill_tests_sandboxed(vdir, timeout_secs=10.0)
            unittest_passed = t_res.ok
            if not t_res.ok:
                failures.append(f"unittest: {(t_res.stderr or t_res.stdout)[:240]}")

    fuzz_res = run_skill_adversarial_fuzz(
        manifest,
        vdir,
        timeout_per_case=timeout_per_case,
    )
    if not fuzz_res.ok:
        failures.extend(fuzz_res.failures)

    evals_passed = True
    if run_evals:
        evals_passed, eval_issues = run_targeted_security_evals(manifest, vdir)
        if not evals_passed:
            failures.extend(f"eval: {iss}" for iss in eval_issues)

    overall_adversarial_ok = bool(ast_passed and unittest_passed and fuzz_res.ok and evals_passed)
    checked_at = datetime.now().isoformat(timespec="seconds")

    persisted_report = {
        "ast_ok": ast_passed,
        "ast_passed": ast_passed,
        "tests_ok": unittest_passed,
        "unittest_passed": unittest_passed,
        "adversarial_passed": overall_adversarial_ok,
        "evals_passed": evals_passed,
        "cases_run": fuzz_res.cases_run,
        "cases_passed": fuzz_res.cases_passed,
        "failures": failures[:10],
        "timed_out": fuzz_res.timed_out,
        "checked_at": checked_at,
    }
    registry.record_diagnostics_report(manifest.slug, manifest.version, persisted_report)

    return {
        "mode": "targeted",
        "slug": manifest.slug,
        "version": manifest.version,
        "tier": manifest.tier,
        **persisted_report,
    }


def format_targeted_skill_audit(audit: dict[str, Any]) -> str:
    """Format a targeted pre-approval skill audit result for spoken/CLI output."""
    slug = audit.get("slug", "skill")
    version = audit.get("version", 1)
    verdict = "PASS" if audit.get("adversarial_passed") else "FAIL"
    lines = [
        f"Skill Audit '{slug}' v{version}: {verdict}",
        f"- AST: {'PASS' if audit.get('ast_passed') else 'FAIL'} | "
        f"Unit Tests: {'PASS' if audit.get('unittest_passed') else 'FAIL'} | "
        f"Adversarial Fuzz: {audit.get('cases_passed', 0)}/{audit.get('cases_run', 0)} | "
        f"Security Evals: {'PASS' if audit.get('evals_passed') else 'FAIL'}",
    ]
    failures = audit.get("failures") or []
    if failures:
        lines.append("Failures:")
        for item in failures[:5]:
            lines.append(f"- {item}")
    else:
        lines.append(f"Ready for approval: run 'skill approve {slug}' or manage_skills(action='approve', name='{slug}', confirm=True).")
    return "\n".join(lines)
