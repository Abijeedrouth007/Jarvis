"""Approval-gated Git-worktree self-coding & algorithm lab (Aider + OpenHands architecture).

Creates an isolated Git worktree (`jarvis-auto/<slug>`), drafts targeted code & test changes
via Jarvis's `LLMRouter` (or local Ollama), verifies them inside `LocalIsolatedDriver`
(`py_compile` + `unittest` + `evals.py`), and ONLY merges into the target branch after
explicit human confirmation (`confirm=True`). Never touches `main` or security gates unapproved.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable

from jarvis.core.memory import JarvisMemory
from jarvis.core.redactor import redact_secrets
from jarvis.core.sandbox_pc import LocalIsolatedDriver

# Security-critical files that self-coding may NEVER modify or overwrite
FORBIDDEN_EVOLVE_PATHS: frozenset[str] = frozenset(
    {
        ".env",
        ".env.local",
        "token.json",
        "credentials.json",
        "evals.py",
        "jarvis/core/code_evolver.py",
        "jarvis/core/sandbox_pc.py",
        "jarvis/core/skill_sandbox.py",
        "jarvis/core/redactor.py",
        "jarvis/core/task_orchestrator.py",
    }
)

_FORBIDDEN_PREFIXES: tuple[str, ...] = (".git/", ".venv/", "data/", "logs/", ".worktrees/")
_SLUG_RE = re.compile(r"[^a-z0-9]+")

PatchGenerator = Callable[[str, Path, str], dict[str, Any]]


@dataclass
class VerificationResult:
    passed: bool
    summary: str
    compiled_ok: bool
    tests_ok: bool
    evals_ok: bool


def make_proposal_slug(goal: str) -> str:
    tokens = _SLUG_RE.sub("_", str(goal or "").strip().lower()).strip("_")
    slug = tokens[:36].strip("_") or "update"
    return slug


def validate_evolver_relpath(relpath: str, worktree_root: Path) -> tuple[bool, str, Path | None]:
    """Validate that a proposed edit path is inside the worktree and not a protected security/secret file."""
    raw = str(relpath or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ":" in raw or ".." in raw.split("/"):
        return False, f"Blocked invalid or traversal path '{relpath}'.", None
    norm = raw
    while norm.startswith("./"):
        norm = norm[2:]
    low = norm.lower()
    if low in FORBIDDEN_EVOLVE_PATHS or low.startswith(".env.") or any(low.startswith(p) for p in _FORBIDDEN_PREFIXES):
        return False, f"Blocked edit to protected security/secret path '{norm}'.", None

    root_resolved = worktree_root.resolve()
    target = (root_resolved / norm).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError:
        return False, f"Path '{norm}' escapes the isolated worktree.", None
    if target.is_symlink():
        return False, f"Symlink target '{norm}' is not allowed.", None
    return True, "ok", target


def _run_git(repo_root: Path, args: list[str], *, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _current_branch(repo_root: Path) -> str:
    proc = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    if proc.returncode != 0:
        raise RuntimeError(f"Could not determine current git branch: {proc.stderr.strip()}")
    return proc.stdout.strip() or "main"


def _create_worktree(repo_root: Path, slug: str) -> tuple[str, Path]:
    worktrees_dir = repo_root / ".worktrees"
    worktrees_dir.mkdir(parents=True, exist_ok=True)
    base_branch = f"jarvis-local/{slug}"
    branch_name = base_branch
    wt_path = worktrees_dir / f"jarvis-local-{slug}"
    suffix = 2
    while wt_path.exists() or _run_git(repo_root, ["rev-parse", "--verify", branch_name]).returncode == 0:
        branch_name = f"{base_branch}-{suffix}"
        wt_path = worktrees_dir / f"jarvis-local-{slug}-{suffix}"
        suffix += 1

    proc = _run_git(repo_root, ["worktree", "add", "-b", branch_name, str(wt_path), "HEAD"])
    if proc.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return branch_name, wt_path


def _cleanup_worktree(repo_root: Path, worktree_path: Path, branch_name: str, *, delete_branch: bool = True) -> None:
    if worktree_path.exists():
        _run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)])
        if worktree_path.exists():
            shutil.rmtree(worktree_path, ignore_errors=True)
    _run_git(repo_root, ["worktree", "prune"])
    if delete_branch and (branch_name.startswith("jarvis-local/") or branch_name.startswith("jarvis-auto/")):
        _run_git(repo_root, ["branch", "-D", branch_name])


def verify_worktree(
    worktree_root: Path,
    changed_files: list[str],
    *,
    sandbox: LocalIsolatedDriver | None = None,
    test_command: list[str] | None = None,
    run_evals: bool = True,
) -> VerificationResult:
    """Run py_compile + unittest + evals.py inside the isolated worktree via LocalIsolatedDriver."""
    driver = sandbox or LocalIsolatedDriver()
    py_files = [f for f in changed_files if f.endswith(".py") and (worktree_root / f).is_file()]
    logs: list[str] = []

    compiled_ok = True
    if py_files:
        comp = driver.run_python(["-m", "py_compile", *py_files], cwd=worktree_root, timeout_secs=20.0)
        compiled_ok = comp.ok
        logs.append(f"py_compile: {'PASS' if comp.ok else 'FAIL'} {comp.stderr.strip()}".strip())
        if not comp.ok:
            return VerificationResult(False, "\n".join(logs), False, False, False)

    # Run unittest suite
    tests_args = list(test_command) if test_command else ["-m", "unittest", "discover", "-s", "tests"]
    if (worktree_root / "tests").is_dir() or test_command:
        t_res = driver.run_python(tests_args, cwd=worktree_root, timeout_secs=60.0)
        tests_ok = t_res.ok
        tail = (t_res.stderr or t_res.stdout).strip().splitlines()[-3:]
        logs.append(f"unittest: {'PASS' if tests_ok else 'FAIL'} ({' | '.join(tail)})")
        if not tests_ok:
            return VerificationResult(False, "\n".join(logs), compiled_ok, False, False)
    else:
        tests_ok = True
        logs.append("unittest: SKIPPED (no tests/ directory)")

    # Run evals.py security gate if present
    evals_ok = True
    if run_evals and (worktree_root / "evals.py").is_file():
        e_res = driver.run_python(["evals.py"], cwd=worktree_root, timeout_secs=45.0)
        evals_ok = e_res.ok
        e_tail = (e_res.stdout or e_res.stderr).strip().splitlines()[-2:]
        logs.append(f"evals.py: {'PASS' if evals_ok else 'FAIL'} ({' | '.join(e_tail)})")
    else:
        logs.append("evals.py: N/A")

    passed = compiled_ok and tests_ok and evals_ok
    return VerificationResult(passed, "\n".join(logs), compiled_ok, tests_ok, evals_ok)


def _default_llm_patch_generator(goal: str, worktree_root: Path, feedback: str) -> dict[str, Any]:
    from jarvis.integrations.llm_router import LLMRouter

    router = LLMRouter()
    fb_block = f"\nPrevious verification failure to fix:\n{feedback}\n" if feedback else ""
    resp = router.complete(
        system_prompt=(
            "You are Jarvis's isolated code evolver running in a Git worktree. "
            "Never touch .env, token.json, credentials.json, evals.py, or security sandbox files. "
            "Return STRICT JSON only: "
            "{\"summary\": \"short description\", \"edits\": [{\"path\": \"relative/file.py\", \"content\": \"full file content\"}]}."
        ),
        user_prompt=f"Goal: {redact_secrets(goal)}{fb_block}",
        profile="deep",
        temperature=0.1,
        max_tokens=2000,
        timeout_budget=25.0,
    )
    raw = str(getattr(resp, "text", "") or "").strip()
    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not match:
        raise ValueError("LLM did not return a JSON edit specification.")
    parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict) or not isinstance(parsed.get("edits"), list):
        raise ValueError("Invalid patch specification structure.")
    return parsed


def propose_code_evolution(
    goal: str,
    *,
    repo_root: Path,
    memory: JarvisMemory,
    patch_generator: PatchGenerator | None = None,
    sandbox: LocalIsolatedDriver | None = None,
    test_command: list[str] | None = None,
    run_evals: bool = True,
    max_retries: int = 1,
) -> dict[str, Any]:
    """Draft, apply, and verify a code proposal inside an isolated Git worktree (never modifies main)."""
    cleaned_goal = str(goal or "").strip()
    if not cleaned_goal:
        raise ValueError("Code evolution goal cannot be empty.")

    slug = make_proposal_slug(cleaned_goal)
    branch_name, wt_path = _create_worktree(repo_root, slug)
    proposal = memory.create_code_proposal(
        slug=slug,
        branch_name=branch_name,
        worktree_path=str(wt_path),
        goal=cleaned_goal,
        status="drafting",
    )
    generator = patch_generator or _default_llm_patch_generator
    feedback = ""
    last_files: list[str] = []
    last_verif: VerificationResult | None = None

    try:
        for attempt in range(max(0, int(max_retries)) + 1):
            spec = generator(cleaned_goal, wt_path, feedback)
            edits = spec.get("edits") or []
            if not edits:
                raise ValueError("Patch generator produced zero file edits.")

            applied_files: list[str] = []
            for item in edits:
                rel = str(item.get("path") or "").strip()
                content = str(item.get("content") or "")
                ok, reason, dest = validate_evolver_relpath(rel, wt_path)
                if not ok or dest is None:
                    raise PermissionError(reason)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
                applied_files.append(rel.replace("\\", "/"))

            last_files = sorted(set(applied_files))
            verif = verify_worktree(
                wt_path,
                last_files,
                sandbox=sandbox,
                test_command=test_command,
                run_evals=run_evals,
            )
            last_verif = verif
            if verif.passed:
                diff_stat = _run_git(wt_path, ["status", "--short"]).stdout.strip()
                summary = str(spec.get("summary") or cleaned_goal).strip()
                updated = memory.update_code_proposal(
                    proposal["id"],
                    status="pending_approval",
                    diff_summary=f"{summary}\n{diff_stat}".strip(),
                    files=last_files,
                    test_output=verif.summary,
                    evals_passed=True,
                    error="",
                )
                assert updated is not None
                return updated
            feedback = verif.summary
            if attempt >= max_retries:
                break

        updated = memory.update_code_proposal(
            proposal["id"],
            status="failed_checks",
            files=last_files,
            test_output=last_verif.summary if last_verif else "",
            evals_passed=False,
            error="Verification checks failed inside isolated worktree.",
        )
        assert updated is not None
        return updated
    except Exception as exc:
        _cleanup_worktree(repo_root, wt_path, branch_name, delete_branch=True)
        updated = memory.update_code_proposal(
            proposal["id"],
            status="blocked" if isinstance(exc, PermissionError) else "error",
            files=last_files,
            evals_passed=False,
            error=str(exc),
        )
        assert updated is not None
        return updated


def approve_and_merge_proposal(
    proposal_id: int | str,
    *,
    repo_root: Path,
    memory: JarvisMemory,
    confirm: bool = False,
    approval_token: str | None = None,
) -> tuple[bool, str]:
    """Explicitly approve and merge a verified Git-worktree code proposal into the current branch."""
    prop = memory.get_code_proposal(proposal_id)
    if prop is None:
        return False, f"Code proposal #{proposal_id} was not found."

    if not confirm:
        return (
            False,
            f"CONFIRMATION REQUIRED before merging code proposal #{prop['id']} "
            f"(branch '{prop['branch_name']}', files={prop['files']}, evals_passed={prop['evals_passed']}).\n"
            f"Summary: {prop['diff_summary'][:300]}\n"
            f"Checks: {prop['test_output'][:300]}\n"
            "Call again with confirm=True after explicit user confirmation.",
        )

    ok, msg, claimed = memory.claim_code_proposal_approval(prop["id"], approval_token=approval_token)
    if not ok or claimed is None:
        return False, msg

    wt_path = Path(claimed["worktree_path"])
    branch_name = claimed["branch_name"]
    try:
        if not wt_path.is_dir():
            raise RuntimeError(f"Worktree '{wt_path}' no longer exists.")

        # Commit changes inside the isolated worktree
        add_p = _run_git(wt_path, ["add", "-A"])
        if add_p.returncode != 0:
            raise RuntimeError(f"git add failed: {add_p.stderr.strip()}")
        commit_p = _run_git(
            wt_path,
            [
                "-c",
                "user.name=Jarvis Evolver",
                "-c",
                "user.email=jarvis@local",
                "commit",
                "-m",
                f"jarvis-evolve(#{claimed['id']}): {claimed['slug']}",
            ],
        )
        if commit_p.returncode != 0:
            raise RuntimeError(f"git commit failed: {commit_p.stderr.strip() or commit_p.stdout.strip()}")

        # Merge into main/current branch
        target_branch = _current_branch(repo_root)
        merge_p = _run_git(repo_root, ["merge", "--no-ff", branch_name, "-m", f"Merge {branch_name} (#{claimed['id']})"])
        if merge_p.returncode != 0:
            _run_git(repo_root, ["merge", "--abort"])
            raise RuntimeError(f"git merge into {target_branch} failed: {merge_p.stderr.strip() or merge_p.stdout.strip()}")

        _cleanup_worktree(repo_root, wt_path, branch_name, delete_branch=True)
        memory.update_code_proposal(claimed["id"], status="merged", error="")
        return True, f"Merged code proposal #{claimed['id']} ({branch_name}) into '{target_branch}' and cleaned up worktree."
    except Exception as exc:
        memory.update_code_proposal(claimed["id"], status="merge_failed", error=str(exc))
        return False, f"Merge failed for proposal #{claimed['id']}: {exc}"


def reject_proposal(
    proposal_id: int | str,
    *,
    repo_root: Path,
    memory: JarvisMemory,
    reason: str = "",
) -> tuple[bool, str]:
    """Reject a code proposal and cleanly remove its Git worktree & draft branch."""
    prop = memory.get_code_proposal(proposal_id)
    if prop is None:
        return False, f"Code proposal #{proposal_id} was not found."
    _cleanup_worktree(repo_root, Path(prop["worktree_path"]), prop["branch_name"], delete_branch=True)
    memory.update_code_proposal(prop["id"], status="rejected", error=reason or "Rejected by user.")
    return True, f"Rejected code proposal #{prop['id']} and deleted worktree '{prop['branch_name']}'."
