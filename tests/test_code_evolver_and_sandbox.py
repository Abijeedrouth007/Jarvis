import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.code_evolver import (
    approve_and_merge_proposal,
    propose_code_evolution,
    reject_proposal,
    validate_evolver_relpath,
)
from jarvis.core.memory import JarvisMemory
from jarvis.core.sandbox_pc import LocalIsolatedDriver, WindowsSandboxDriver
from voice_assistant import parse_text_command


def _init_temp_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(repo), check=True, capture_output=True)
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "import unittest\nimport app\n\nclass T(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(app.add(2, 3), 5)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo), check=True, capture_output=True)


class TestCodeEvolverAndSandboxPC(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "demo_repo"
        _init_temp_git_repo(self.repo)
        self.memory = JarvisMemory(self.root / "memory.db")

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp.cleanup()

    def test_sandbox_driver_strips_secrets_and_generates_locked_wsb(self) -> None:
        driver = LocalIsolatedDriver()
        with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaSecretTestValue123456"}):
            res = driver.run_python(
                ["-c", "import os; print('HAS_KEY=' + str('GEMINI_API_KEY' in os.environ))"],
                cwd=self.repo,
                timeout_secs=10.0,
            )
        self.assertTrue(res.ok, res.stderr)
        self.assertIn("HAS_KEY=False", res.stdout)

        wsb = WindowsSandboxDriver.generate_wsb_xml(self.repo, enable_networking=False, read_only=True)
        self.assertIn("<Networking>Disable</Networking>", wsb)
        self.assertIn("<ReadOnly>true</ReadOnly>", wsb)

    def test_worktree_propose_retry_confirm_gate_merge_and_reject(self) -> None:
        # 1. Self-repair retry: attempt 0 has a broken test, attempt 1 fixes it
        attempts = {"n": 0}

        def _gen(_goal: str, _wt: Path, _feedback: str) -> dict:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return {
                    "summary": "Add multiply (buggy first draft)",
                    "edits": [
                        {"path": "app.py", "content": "def add(a, b):\n    return a + b\ndef mul(a, b):\n    return a - b\n"},
                        {
                            "path": "tests/test_app.py",
                            "content": (
                                "import unittest\nimport app\n\nclass T(unittest.TestCase):\n"
                                "    def test_add(self):\n        self.assertEqual(app.add(2, 3), 5)\n"
                                "    def test_mul(self):\n        self.assertEqual(app.mul(3, 4), 12)\n"
                            ),
                        },
                    ],
                }
            return {
                "summary": "Add multiply function",
                "edits": [
                    {"path": "app.py", "content": "def add(a, b):\n    return a + b\ndef mul(a, b):\n    return a * b\n"},
                ],
            }

        prop = propose_code_evolution(
            "Add multiply helper",
            repo_root=self.repo,
            memory=self.memory,
            patch_generator=_gen,
            run_evals=False,
            max_retries=1,
        )
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(prop["status"], "pending_approval")
        self.assertTrue(prop["evals_passed"])
        # Main branch untouched before approval!
        self.assertNotIn("def mul", (self.repo / "app.py").read_text(encoding="utf-8"))

        # Confirm=False blocks merge
        ok_block, msg_block = approve_and_merge_proposal(
            prop["id"], repo_root=self.repo, memory=self.memory, confirm=False
        )
        self.assertFalse(ok_block)
        self.assertIn("CONFIRMATION REQUIRED", msg_block)

        # Confirm=True merges cleanly into main and removes worktree
        ok_merge, msg_merge = approve_and_merge_proposal(
            prop["id"], repo_root=self.repo, memory=self.memory, confirm=True
        )
        self.assertTrue(ok_merge, msg_merge)
        self.assertIn("def mul", (self.repo / "app.py").read_text(encoding="utf-8"))
        self.assertFalse(Path(prop["worktree_path"]).exists())

        # Double-approve blocked atomically
        ok_dup, _ = approve_and_merge_proposal(
            prop["id"], repo_root=self.repo, memory=self.memory, confirm=True
        )
        self.assertFalse(ok_dup)

        # 2. Reject deletes worktree & branch cleanly
        prop2 = propose_code_evolution(
            "Add subtract helper",
            repo_root=self.repo,
            memory=self.memory,
            patch_generator=lambda _g, _wt, _fb: {
                "summary": "Add sub",
                "edits": [{"path": "sub.py", "content": "def sub(a, b):\n    return a - b\n"}],
            },
            run_evals=False,
        )
        self.assertTrue(Path(prop2["worktree_path"]).exists())
        ok_rej, _ = reject_proposal(prop2["id"], repo_root=self.repo, memory=self.memory)
        self.assertTrue(ok_rej)
        self.assertFalse(Path(prop2["worktree_path"]).exists())
        self.assertFalse((self.repo / "sub.py").exists())

    def test_blocked_security_path_aborts_and_cli_shortcuts(self) -> None:
        ok, _, _ = validate_evolver_relpath("evals.py", self.repo)
        self.assertFalse(ok)
        self.assertEqual(parse_text_command("evolve list"), ("manage_skills", {"action": "evolve_list"}))
        self.assertEqual(parse_text_command("evolve approve 3"), ("manage_skills", {"action": "evolve_approve", "name": "3", "confirm": True}))
        self.assertEqual(parse_text_command("desktop state"), ("ask_screen", {"question": "desktop state", "desktop_state": True}))
        self.assertEqual(parse_text_command("sandbox status"), ("manage_skills", {"action": "sandbox_status"}))


if __name__ == "__main__":
    unittest.main()
