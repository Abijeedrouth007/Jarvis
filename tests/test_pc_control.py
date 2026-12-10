import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.pc import pc_control as pc
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from voice_assistant import parse_text_command


class TestPCControl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.mem_path = self.tmp_path / "memory.json"
        self.trace_path = self.tmp_path / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)

        # Create a safe fake .exe and custom folder inside tmp_dir for offline tests
        self.fake_exe = self.tmp_path / "demo_app.exe"
        self.fake_exe.write_bytes(b"MZ")
        self.fake_folder = self.tmp_path / "my_project"
        self.fake_folder.mkdir()

        self.dry_tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=True
        )
        self.live_tools = create_client_tools(
            self.memory, trace_logger=self.trace, dry_run=False
        )

    def tearDown(self) -> None:
        self.dry_tools.stop()
        self.live_tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_open_app_dry_run_and_trace_logging(self) -> None:
        self.memory.set_preference("app.demo", str(self.fake_exe))
        with patch("jarvis.pc.pc_control._default_launch_process") as mock_launch:
            out = asyncio.run(self.dry_tools.handle("open_app", {"app_name": "demo"}))

        self.assertIn("[DRY RUN] Would open app 'demo'", out)
        mock_launch.assert_not_called()

        lines = self.trace_path.read_text(encoding="utf-8").strip().splitlines()
        entry = json.loads(lines[-1])
        self.assertEqual(entry["tool"], "open_target")
        self.assertTrue(entry["dry_run"])
        self.assertIn("[DRY RUN]", entry["output"])

    def test_open_app_live_uses_shell_false_and_rejects_unallowlisted_or_metachars(self) -> None:
        self.memory.set_preference("app.demo", str(self.fake_exe))
        self.memory.set_preference("app.evil", "notepad.exe & calc.exe")

        with patch("jarvis.pc.pc_control.subprocess.Popen") as mock_popen:
            ok = asyncio.run(self.live_tools.handle("open_app", {"app_name": "demo"}))
            self.assertEqual(ok, "Opened app 'demo'.")
            mock_popen.assert_called_once_with([str(self.fake_exe.resolve())], shell=False)

        blocked = asyncio.run(self.live_tools.handle("open_app", {"app_name": "powershell"}))
        self.assertIn("not on the allowlist", blocked)

        rejected = asyncio.run(self.live_tools.handle("open_app", {"app_name": "evil"}))
        self.assertIn("not found or failed safety validation", rejected)

    def test_open_folder_custom_pref_and_dry_run(self) -> None:
        self.memory.set_preference("folder.work", str(self.fake_folder))

        with patch("jarvis.pc.pc_control._default_launch_process") as mock_launch:
            dry_out = asyncio.run(self.dry_tools.handle("open_folder", {"folder_name": "work"}))
            self.assertIn("[DRY RUN] Would open folder 'work'", dry_out)
            mock_launch.assert_not_called()

            live_out = asyncio.run(self.live_tools.handle("open_folder", {"folder_name": "work"}))
            self.assertEqual(live_out, "Opened folder 'work'.")
            mock_launch.assert_called_once_with(["explorer.exe", str(self.fake_folder.resolve())])

        blocked = asyncio.run(self.live_tools.handle("open_folder", {"folder_name": "system32"}))
        self.assertIn("not on the allowlist", blocked)

    def test_open_website_https_only_and_allowlist(self) -> None:
        self.memory.set_preference("site.docs", "https://docs.python.org/3/")
        self.memory.set_preference("site.badfile", "file:///C:/Windows/System32/cmd.exe")
        self.memory.set_preference("site.badjs", "javascript:alert(1)")

        with patch("jarvis.pc.pc_control._default_open_browser") as mock_open:
            dry_out = asyncio.run(self.dry_tools.handle("open_website", {"site_name": "docs"}))
            self.assertIn("[DRY RUN] Would open website 'docs'", dry_out)
            mock_open.assert_not_called()

            live_out = asyncio.run(self.live_tools.handle("open_website", {"site_name": "docs"}))
            self.assertEqual(live_out, "Opened website 'docs'.")
            mock_open.assert_called_once_with("https://docs.python.org/3/")

        bad_file = asyncio.run(self.live_tools.handle("open_website", {"site_name": "badfile"}))
        self.assertIn("Only https:// URLs are allowed", bad_file)

        bad_js = asyncio.run(self.live_tools.handle("open_website", {"site_name": "badjs"}))
        self.assertIn("Only https:// URLs are allowed", bad_js)

        unknown = asyncio.run(self.live_tools.handle("open_website", {"site_name": "randomsite"}))
        self.assertIn("not on the allowlist", unknown)

    def test_pc_control_status_runs_read_only_even_in_dry_run(self) -> None:
        fake_stats = {
            "cpu_pct": 12.5,
            "ram_used_gb": 8.0,
            "ram_total_gb": 16.0,
            "ram_pct": 50,
            "drive": "C:",
            "disk_free_gb": 120.5,
            "disk_total_gb": 512.0,
            "battery_pct": 85,
            "plugged_in": True,
            "uptime_hours": 3,
            "uptime_mins": 20,
        }
        with patch("jarvis.pc.pc_control._default_get_system_status", return_value=fake_stats):
            out = asyncio.run(self.dry_tools.handle("pc_control", {"action": "status"}))

        self.assertIn("CPU 12.5%", out)
        self.assertIn("RAM 8.0/16.0 GB (50%)", out)
        self.assertIn("Drive C: 120.5 GB free", out)
        self.assertIn("Battery 85% (plugged in)", out)
        self.assertIn("Uptime 3h 20m", out)

    def test_pc_control_volume_clamping_and_high_volume_confirm_gate(self) -> None:
        with patch("jarvis.pc.pc_control._default_set_volume") as mock_vol:
            # Below 0 clamps to 0
            out_low = asyncio.run(
                self.live_tools.handle("pc_control", {"action": "set_volume", "level": -25})
            )
            self.assertEqual(out_low, "Set system volume to 0%.")
            mock_vol.assert_called_once_with(0)
            mock_vol.reset_mock()

            # Above 80 requires confirm=True (150 clamps to 100)
            gate = asyncio.run(
                self.live_tools.handle("pc_control", {"action": "set_volume", "level": 150})
            )
            self.assertIn("confirm=true", gate)
            mock_vol.assert_not_called()

            # With confirm=True, executes clamped 100
            out_high = asyncio.run(
                self.live_tools.handle(
                    "pc_control", {"action": "set_volume", "level": 150, "confirm": True}
                )
            )
            self.assertEqual(out_high, "Set system volume to 100%.")
            mock_vol.assert_called_once_with(100)

    def test_pc_control_mute_and_media_respect_dry_run(self) -> None:
        with patch("jarvis.pc.pc_control._default_set_mute") as mock_mute, patch(
            "jarvis.pc.pc_control._default_send_media_key"
        ) as mock_media:
            dry_mute = asyncio.run(self.dry_tools.handle("pc_control", {"action": "mute"}))
            dry_media = asyncio.run(
                self.dry_tools.handle("pc_control", {"action": "media_play_pause"})
            )
            self.assertIn("[DRY RUN]", dry_mute)
            self.assertIn("[DRY RUN]", dry_media)
            mock_mute.assert_not_called()
            mock_media.assert_not_called()

            live_mute = asyncio.run(self.live_tools.handle("pc_control", {"action": "mute"}))
            live_media = asyncio.run(self.live_tools.handle("pc_control", {"action": "media_next"}))
            self.assertEqual(live_mute, "Muted system audio.")
            self.assertIn("skip to next track", live_media)
            mock_mute.assert_called_once_with(True)
            mock_media.assert_called_once_with(0xB0)

    def test_pc_control_lock_screen_hard_confirmation_gate(self) -> None:
        with patch("jarvis.pc.pc_control._default_lock_screen") as mock_lock:
            # Blocked without confirm even when DRY_RUN=false
            gate = asyncio.run(
                self.live_tools.handle("pc_control", {"action": "lock_screen", "confirm": False})
            )
            self.assertIn("confirm=true", gate)
            mock_lock.assert_not_called()

            # Dry-run with confirm=True previews instead of locking
            dry_lock = asyncio.run(
                self.dry_tools.handle("pc_control", {"action": "lock_screen", "confirm": True})
            )
            self.assertIn("[DRY RUN] Would lock the Windows PC.", dry_lock)
            mock_lock.assert_not_called()

            # Live with confirm=True locks
            live_lock = asyncio.run(
                self.live_tools.handle("pc_control", {"action": "lock_screen", "confirm": True})
            )
            self.assertEqual(live_lock, "Locked your Windows PC.")
            mock_lock.assert_called_once()

    def test_pc_control_coding_mode_macro_dry_run(self) -> None:
        self.memory.set_preference("app.demo", str(self.fake_exe))
        self.memory.set_preference("folder.work", str(self.fake_folder))
        self.memory.set_preference("coding_app", "demo")
        self.memory.set_preference("coding_folder", "work")
        self.memory.set_preference("coding_site", "github")

        with patch("jarvis.pc.pc_control._default_launch_process") as mock_launch, patch(
            "jarvis.pc.pc_control._default_open_browser"
        ) as mock_browser:
            out = asyncio.run(self.dry_tools.handle("pc_control", {"action": "coding_mode"}))
            self.assertIn("[DRY RUN] Coding mode preview:", out)
            self.assertIn("open app 'demo'", out)
            self.assertIn("open folder 'work'", out)
            self.assertIn("open website 'github'", out)
            mock_launch.assert_not_called()
            mock_browser.assert_not_called()

    def test_parse_text_command_pc_shortcuts(self) -> None:
        self.assertEqual(parse_text_command("app notepad"), ("open_app", {"app_name": "notepad"}))
        self.assertEqual(parse_text_command("folder jarvis"), ("open_folder", {"folder_name": "jarvis"}))
        self.assertEqual(parse_text_command("site github"), ("open_website", {"site_name": "github"}))
        self.assertEqual(parse_text_command("pc status"), ("pc_control", {"action": "status"}))
        self.assertEqual(
            parse_text_command("volume 45"),
            ("pc_control", {"action": "set_volume", "level": 45, "confirm": False}),
        )
        self.assertEqual(
            parse_text_command("volume 90 confirm"),
            ("pc_control", {"action": "set_volume", "level": 90, "confirm": True}),
        )
        self.assertEqual(parse_text_command("mute"), ("pc_control", {"action": "mute"}))
        self.assertEqual(parse_text_command("media pause"), ("pc_control", {"action": "media_play_pause"}))
        self.assertEqual(parse_text_command("coding"), ("pc_control", {"action": "coding_mode"}))
        self.assertEqual(
            parse_text_command("lock"),
            ("pc_control", {"action": "lock_screen", "confirm": False}),
        )
        self.assertEqual(
            parse_text_command("lock confirm"),
            ("pc_control", {"action": "lock_screen", "confirm": True}),
        )
        self.assertEqual(parse_text_command("minimize"), ("pc_control", {"action": "minimize_all"}))
        self.assertEqual(parse_text_command("desktop"), ("pc_control", {"action": "minimize_all"}))

    def test_minimize_all_dry_run_and_live(self) -> None:
        with patch("jarvis.pc.pc_control._default_minimize_all") as mock_min:
            dry_out = asyncio.run(self.dry_tools.handle("pc_control", {"action": "minimize_all"}))
            self.assertIn("[DRY RUN]", dry_out)
            self.assertIn("minimize all windows", dry_out.lower())
            mock_min.assert_not_called()

            live_out = asyncio.run(self.live_tools.handle("pc_control", {"action": "show_desktop"}))
            self.assertEqual(live_out, "Minimized all windows.")
            mock_min.assert_called_once()

    def test_minimize_window_dry_run_and_live(self) -> None:
        with patch("jarvis.pc.pc_control._default_minimize_window") as mock_win_min:
            dry_out = asyncio.run(self.dry_tools.handle("pc_control", {"action": "minimize_window"}))
            self.assertIn("[DRY RUN]", dry_out)
            self.assertIn("minimize the active window", dry_out.lower())
            mock_win_min.assert_not_called()

            live_out = asyncio.run(self.live_tools.handle("pc_control", {"action": "minimize_window"}))
            self.assertEqual(live_out, "Minimized the active window.")
            mock_win_min.assert_called_once()


if __name__ == "__main__":
    unittest.main()
