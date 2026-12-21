"""Real Cloud Coder Worker running inside the isolated `coder` Docker container.

Runs `Aider-AI/aider` headless on a fresh `jarvis-cloud/<slug>` branch of the allowlisted
GitHub repository, verifies every edit with `unittest` + `evals.py`, pushes the branch,
opens a real GitHub Pull Request, and only merges via GitHub REST API when authorized
by `gateway.py` with a verified single-use human approval token.

Zero local storage on the user's PC — all clones, Aider installs, and tests run in the cloud.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

WORKSPACE_DIR = Path(os.getenv("JARVIS_CODER_WORKSPACE") or "/workspace")
ALLOWED_REPO = str(os.getenv("JARVIS_ALLOWED_GITHUB_REPO") or "").strip()
GITHUB_PAT = str(os.getenv("GITHUB_TOKEN") or "").strip()
BRANCH_PREFIX = "jarvis-cloud/"
FORBIDDEN_FILES = frozenset(
    {
        ".env",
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


@dataclass
class CoderJob:
    job_id: str
    repo: str
    branch: str
    goal: str
    status: str = "queued"  # queued | running | pr_opened | failed
    pr_number: int | None = None
    pr_url: str = ""
    diff_stat: str = ""
    checks_summary: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "repo": self.repo,
            "branch": self.branch,
            "goal": self.goal,
            "status": self.status,
            "pr_number": self.pr_number,
            "pr_url": self.pr_url,
            "diff_stat": self.diff_stat,
            "checks_summary": self.checks_summary,
            "error": self.error,
        }


_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, CoderJob] = {}


def _redact_pat(text: str) -> str:
    out = str(text or "")
    if GITHUB_PAT and len(GITHUB_PAT) >= 6:
        out = out.replace(GITHUB_PAT, "[REDACTED_GITHUB_PAT]")
    return out


def _extract_porcelain_z_paths(raw_z: str) -> list[str]:
    """Parse `git status --porcelain -z -uall` safely (handles spaces, quotes, renames, and nested untracked files)."""
    tokens = [t for t in raw_z.split("\0") if t]
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        status_xy = entry[:2]
        rel = entry[3:].replace("\\", "/")
        if rel:
            paths.append(rel)
        # In porcelain -z, R/C entries are followed by a second NUL-terminated path
        if status_xy and status_xy[0] in {"R", "C"} and (idx + 1) < len(tokens):
            idx += 1
            paths.append(tokens[idx].replace("\\", "/"))
        idx += 1
    return paths


def _run(cmd: list[str], *, cwd: Path, timeout: float = 180.0, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _github_api(method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    if not GITHUB_PAT:
        return 401, {"message": "GITHUB_TOKEN (fine-grained PAT) is not set in the cloud coder container."}
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {GITHUB_PAT}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Jarvis-Cloud-Coder/1.0",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {"message": str(exc)}
        except json.JSONDecodeError:
            parsed = {"message": raw[:300] or str(exc)}
        return exc.code, parsed
    except Exception as exc:
        return 500, {"message": str(exc)}


def _detect_aider_model_args() -> list[str]:
    if os.getenv("AIDER_MODEL"):
        return ["--model", os.getenv("AIDER_MODEL", "").strip()]
    if os.getenv("GEMINI_API_KEY"):
        return ["--model", "gemini/gemini-2.5-flash"]
    if os.getenv("OPENAI_API_KEY"):
        return ["--model", "gpt-4o-mini"]
    if os.getenv("ANTHROPIC_API_KEY"):
        return ["--model", "claude-3-5-sonnet-latest"]
    return []


def _execute_coder_job(job: CoderJob) -> None:
    def _set(**kwargs: Any) -> None:
        with _JOBS_LOCK:
            for k, v in kwargs.items():
                setattr(job, k, v)
            job.updated_at = time.time()

    _set(status="running")
    if not ALLOWED_REPO or job.repo.lower() != ALLOWED_REPO.lower():
        _set(status="failed", error="Repository mismatch with JARVIS_ALLOWED_GITHUB_REPO.")
        return

    repo_dir = WORKSPACE_DIR / f"job_{job.job_id}"
    try:
        WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        clone_url = (
            f"https://x-access-token:{GITHUB_PAT}@github.com/{job.repo}.git"
            if GITHUB_PAT
            else f"https://github.com/{job.repo}.git"
        )
        p_clone = _run(["git", "clone", "--depth", "1", clone_url, str(repo_dir)], cwd=WORKSPACE_DIR, timeout=90.0)
        if p_clone.returncode != 0:
            _set(status="failed", error=f"git clone failed: {_redact_pat(p_clone.stderr.strip())[:240]}")
            return

        _run(["git", "checkout", "-b", job.branch], cwd=repo_dir)
        _run(["git", "config", "user.name", "Jarvis Cloud Coder"], cwd=repo_dir)
        _run(["git", "config", "user.email", "jarvis-cloud@users.noreply.github.com"], cwd=repo_dir)

        aider_bin = shutil.which("aider")
        if not aider_bin:
            _set(status="failed", error="aider CLI is still installing or missing in coder container.")
            return

        model_args = _detect_aider_model_args()
        if not model_args:
            _set(status="failed", error="Set GEMINI_API_KEY, OPENAI_API_KEY, or AIDER_MODEL in Codespace env for Aider.")
            return

        aider_cmd = [
            aider_bin,
            *model_args,
            "--yes",
            "--no-auto-commits",
            "--no-pretty",
            "--message",
            f"Implement this Jarvis upgrade cleanly with offline unit tests. Never edit .env, token.json, or evals.py.\nGoal: {job.goal}",
        ]
        p_aider = _run(aider_cmd, cwd=repo_dir, timeout=240.0)
        if p_aider.returncode != 0:
            _set(status="failed", error=f"Aider exited {p_aider.returncode}: {(p_aider.stderr or p_aider.stdout)[-300:]}")
            return

        # Check modified files (-z -uall enumerates nested untracked files & renames) and block symlinks/protected paths
        p_stat = _run(["git", "status", "--porcelain", "-z", "-uall"], cwd=repo_dir)
        changed = _extract_porcelain_z_paths(p_stat.stdout)
        if not changed:
            _set(status="failed", error="Aider produced no file changes.")
            return
        for path in changed:
            low = path.lower().lstrip("./")
            base_name = Path(low).name
            full_p = repo_dir / path
            if (
                low in FORBIDDEN_FILES
                or base_name in {".env", "token.json", "credentials.json", "evals.py"}
                or base_name.startswith(".env.")
                or full_p.is_symlink()
            ):
                _set(status="failed", error=f"Blocked forbidden or symlink modification to '{path}'.")
                return

        # Run offline verification inside cloud container
        p_test = _run(["python3", "-m", "unittest", "discover", "-s", "tests"], cwd=repo_dir, timeout=120.0)
        p_eval = _run(["python3", "evals.py"], cwd=repo_dir, timeout=60.0) if (repo_dir / "evals.py").is_file() else None
        test_ok = p_test.returncode == 0
        eval_ok = (p_eval.returncode == 0) if p_eval is not None else True
        summary = (
            f"unittest={'PASS' if test_ok else 'FAIL'}; "
            f"evals={'PASS' if eval_ok else 'FAIL'}; "
            f"files={', '.join(changed[:8])}"
        )
        if not (test_ok and eval_ok):
            _set(status="failed", checks_summary=summary, error="Cloud verification failed; PR not opened.")
            return

        _run(["git", "add", "-A"], cwd=repo_dir)
        _run(["git", "commit", "-m", f"jarvis-cloud: {job.goal[:72]}"], cwd=repo_dir)
        if not GITHUB_PAT:
            _set(status="failed", checks_summary=summary, error="Checks passed, but JARVIS_CLOUD_GITHUB_PAT is unset so PR could not be pushed.")
            return

        p_push = _run(["git", "push", "-u", "origin", job.branch], cwd=repo_dir, timeout=60.0)
        if p_push.returncode != 0:
            _set(status="failed", checks_summary=summary, error=f"git push failed: {_redact_pat(p_push.stderr.strip())[:240]}")
            return

        code, pr_data = _github_api(
            "POST",
            f"/repos/{job.repo}/pulls",
            {
                "title": f"[Jarvis Cloud] {job.goal[:72]}",
                "head": job.branch,
                "base": "main",
                "body": f"Automated cloud proposal drafted by Aider.\n\n**Verification:** {summary}\n\n*Requires explicit human approval before merge.*",
            },
        )
        if code not in {200, 201}:
            _set(status="failed", checks_summary=summary, error=f"GitHub PR creation failed ({code}): {pr_data.get('message', '')}")
            return

        _set(
            status="pr_opened",
            pr_number=int(pr_data.get("number") or 0) or None,
            pr_url=str(pr_data.get("html_url") or ""),
            diff_stat=", ".join(changed[:10]),
            checks_summary=summary,
            error="",
        )
    except Exception as exc:
        _set(status="failed", error=_redact_pat(str(exc))[:300])
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


def merge_github_pr(repo: str, pr_number: int) -> tuple[int, dict[str, Any]]:
    if not ALLOWED_REPO or repo.lower() != ALLOWED_REPO.lower():
        return 403, {"ok": False, "error": "Repository not allowlisted."}
    code, data = _github_api(
        "PUT",
        f"/repos/{repo}/pulls/{pr_number}/merge",
        {"merge_method": "squash"},
    )
    if code in {200, 201}:
        return 200, {"ok": True, "status": "merged", "repo": repo, "pr_id": pr_number, "sha": data.get("sha", "")}
    return code, {"ok": False, "error": data.get("message") or f"GitHub merge returned HTTP {code}"}


class _WorkerHandler(BaseHTTPRequestHandler):
    def _send(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send(200, {"ok": True, "aider_installed": bool(shutil.which("aider")), "pat_configured": bool(GITHUB_PAT)})
            return
        if self.path.startswith("/jobs/"):
            jid = self.path.split("/jobs/", 1)[1].strip("/")
            with _JOBS_LOCK:
                job = _JOBS.get(jid)
            if job is None:
                self._send(404, {"ok": False, "error": f"Job '{jid}' not found."})
                return
            self._send(200, {"ok": True, **job.to_dict()})
            return
        self._send(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(400, {"ok": False, "error": "Invalid JSON"})
            return

        if self.path == "/propose":
            goal = str(body.get("goal") or "").strip()
            repo = str(body.get("repo") or ALLOWED_REPO).strip()
            slug = re.sub(r"[^a-z0-9]+", "_", goal.lower()).strip("_")[:32] or "task"
            jid = uuid.uuid4().hex[:10]
            job = CoderJob(job_id=jid, repo=repo, branch=f"{BRANCH_PREFIX}{slug}-{jid[:4]}", goal=goal)
            with _JOBS_LOCK:
                _JOBS[jid] = job
            threading.Thread(target=_execute_coder_job, args=(job,), daemon=True).start()
            self._send(202, {"ok": True, **job.to_dict()})
            return

        if self.path == "/merge":
            repo = str(body.get("repo") or ALLOWED_REPO).strip()
            pr_id = int(body.get("pr_id") or 0)
            code, res = merge_github_pr(repo, pr_id)
            self._send(code, res)
            return

        self._send(404, {"ok": False, "error": "Not found"})

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def main() -> None:
    port = int(os.getenv("JARVIS_CODER_PORT") or "8081")
    server = ThreadingHTTPServer(("0.0.0.0", port), _WorkerHandler)
    print(f"Jarvis Cloud Coder Worker listening on 0.0.0.0:{port} (repo={ALLOWED_REPO})")
    server.serve_forever()


if __name__ == "__main__":
    main()
