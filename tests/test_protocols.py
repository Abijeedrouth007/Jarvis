from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.fast_path import route_fast_path
from jarvis.core.memory import JarvisMemory
from jarvis.pc.pc_control import _default_read_git_status, pc_control
from jarvis.core.tools import create_client_tools
from voice_assistant import build_conversation_config, parse_text_command


class TestNamedProtocols(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.mem_path = self.tmp_path / "memory.db"
        self.memory = JarvisMemory(self.mem_path)

        self.fake_exe = self.tmp_path / "code.exe"
        self.fake_exe.write_bytes(b"MZ")
        self.fake_repo = self.tmp_path / "repo"
        self.fake_repo.mkdir()

        self.memory.set_preference("app.ide", str(self.fake_exe))
        self.memory.set_preference("folder.repo", str(self.fake_repo))
        self.memory.set_preference("coding_app", "ide")
        self.memory.set_preference("coding_folder", "repo")

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_deep_work_dry_run_previews_without_side_effects(self) -> None:
        launched: list[list[str]] = []
        volumes: list[int] = []
        res = pc_control(
            "deep_work",
            level=60,
            memory=self.memory,
            dry_run=True,
            launcher=lambda argv: launched.append(argv),
            volume_setter=lambda v: volumes.append(v),
        )
        self.assertIn("[DRY RUN] Deep Work Protocol preview (60m", res)
        self.assertEqual(launched, [])
        self.assertEqual(volumes, [])
        self.assertEqual(self.memory.get_preference("coding_focus_until", ""), "")

    def test_deep_work_live_launches_clamps_duration_sets_volume_and_saves_focus_until(self) -> None:
        launched: list[list[str]] = []
        volumes: list[int] = []
        res = pc_control(
            "deep_work",
            level=999,  # clamps to 180
            memory=self.memory,
            dry_run=False,
            launcher=lambda argv: launched.append(argv),
            volume_setter=lambda v: volumes.append(v),
        )
        self.assertIn("Deep Work Protocol active (180m", res)
        self.assertEqual(len(launched), 2)
        self.assertEqual(volumes, [20])
        self.assertNotEqual(self.memory.get_preference("coding_focus_until", ""), "")

    def test_wrap_up_dry_run_previews_without_logging_or_locking(self) -> None:
        self.memory.add_task("Ship Stage 3")
        locker = MagicMock()
        res = pc_control(
            "wrap_up",
            memory=self.memory,
            dry_run=True,
            screen_locker=locker,
            git_status_reader=lambda _p: "Git (main): 2 uncommitted change(s)",
        )
        self.assertIn("[DRY RUN] Wrap-Up Protocol preview", res)
        self.assertIn("2 uncommitted change(s)", res)
        self.assertIn("1 open task(s)", res)
        self.assertIn("lock the screen", res)
        locker.assert_not_called()
        self.assertEqual(self.memory.get_notes(), [])

    def test_wrap_up_live_logs_durable_note_clears_focus_and_never_auto_locks(self) -> None:
        self.memory.set_preference("coding_focus_until", "2026-12-09T23:00:00")
        self.memory.add_task("Review PR")
        locker = MagicMock()

        res = pc_control(
            "wrap_up",
            memory=self.memory,
            dry_run=False,
            screen_locker=locker,
            git_status_reader=lambda _p: "Git (main): working tree clean",
        )
        self.assertIn("Wrap-Up complete", res)
        self.assertIn("working tree clean", res)
        self.assertIn("lock the screen", res)
        locker.assert_not_called()
        self.assertEqual(self.memory.get_preference("coding_focus_until", ""), "")

        # Verify durable wrap-up note is searchable in SQLite FTS5
        hits = self.memory.get_notes(query="wrap-up")
        self.assertEqual(len(hits), 1)
        self.assertIn("working tree clean", hits[0]["content"])

    def test_read_git_status_uses_shell_false_and_handles_clean_dirty_and_missing_git(self) -> None:
        with patch("jarvis.pc.pc_control.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="## main...origin/main\n", stderr=""
            )
            self.assertEqual(_default_read_git_status(self.fake_repo), "Git (main): working tree clean")
            self.assertFalse(mock_run.call_args.kwargs["shell"])

            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="## dev\n M a.py\n?? b.py\n", stderr=""
            )
            self.assertEqual(_default_read_git_status(self.fake_repo), "Git (dev): 2 uncommitted change(s)")

            mock_run.side_effect = FileNotFoundError("git")
            self.assertIn("git not installed", _default_read_git_status(self.fake_repo))

    def test_fast_path_text_shortcuts_and_pattern_a_isolation(self) -> None:
        self.assertEqual(route_fast_path("start deep work"), ("pc_control", {"action": "deep_work"}))
        self.assertEqual(
            route_fast_path("Jarvis, deep work for 30 minutes"),
            ("pc_control", {"action": "deep_work", "level": 30}),
        )
        self.assertEqual(route_fast_path("wrap up protocol"), ("pc_control", {"action": "wrap_up"}))
        self.assertEqual(parse_text_command("deepwork 50"), ("pc_control", {"action": "deep_work", "level": 50}))
        self.assertEqual(parse_text_command("wrapup"), ("pc_control", {"action": "wrap_up"}))

        # Pattern A isolation: daily mode cannot see deep_work / wrap_up or pc_control
        daily_prompt = build_conversation_config(self.memory, mode="daily").conversation_config_override[
            "agent"
        ]["prompt"]["prompt"]
        pc_prompt = build_conversation_config(self.memory, mode="pc").conversation_config_override[
            "agent"
        ]["prompt"]["prompt"]
        self.assertNotIn("deep_work", daily_prompt)
        self.assertNotIn("wrap_up", daily_prompt)
        self.assertIn("deep_work", pc_prompt)
        self.assertIn("wrap_up", pc_prompt)

        daily_tools = create_client_tools(self.memory, dry_run=True, mode="daily", text_mode=True)
        try:
            self.assertFalse(daily_tools.is_registered("pc_control"))
        finally:
            daily_tools.stop()


if __name__ == "__main__":
    unittest.main()
