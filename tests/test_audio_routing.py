import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.channels.gemini_live import LiveAudioBridge
from jarvis.core.memory import JarvisMemory
from jarvis.pc.audio_routing import (
    classify_audio_device_kind,
    notify_audio_output_changed,
    register_audio_output_refresh_hook,
    select_audio_device,
)
from jarvis.pc.pc_control import open_website, pc_control
from voice_assistant import parse_text_command


class TestAudioRoutingAndGoogleSearchGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.memory = JarvisMemory(Path(self.tmp_dir.name) / "memory.db")
        self.sample_devices = [
            {"id": "{spk}", "name": "Speaker (Realtek(R) Audio)", "kind": "speakers", "is_default": True},
            {"id": "{bt_hf}", "name": "Headset (Airdopes Primo Hands-Free)", "kind": "bluetooth", "is_default": False},
            {"id": "{bt_a2dp}", "name": "Headphones (Airdopes Primo)", "kind": "bluetooth", "is_default": False},
        ]

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_classify_and_select_prefers_a2dp_and_realtek(self) -> None:
        self.assertEqual(classify_audio_device_kind("Headphones (Airdopes Primo)"), "bluetooth")
        self.assertEqual(classify_audio_device_kind("Speaker (Realtek(R) Audio)"), "speakers")

        bt = select_audio_device(self.sample_devices, "bluetooth")
        self.assertIsNotNone(bt)
        self.assertEqual(bt["id"], "{bt_a2dp}")  # Prefers stereo over Hands-Free

        spk = select_audio_device(self.sample_devices, "speakers")
        self.assertIsNotNone(spk)
        self.assertEqual(spk["id"], "{spk}")

    def test_pc_control_audio_switch_dry_run_and_live(self) -> None:
        switched: list[str] = []

        # List devices (read-only works in dry_run)
        listed = pc_control(
            "list_audio_devices",
            dry_run=True,
            audio_lister=lambda: self.sample_devices,
            audio_switcher=switched.append,
        )
        self.assertIn("Airdopes Primo", listed)
        self.assertIn("Realtek", listed)
        self.assertEqual(switched, [])

        # Dry-run preview does not switch
        dry_bt = pc_control(
            "switch_audio_bluetooth",
            dry_run=True,
            audio_lister=lambda: self.sample_devices,
            audio_switcher=switched.append,
        )
        self.assertIn("[DRY RUN]", dry_bt)
        self.assertIn("Airdopes Primo", dry_bt)
        self.assertEqual(switched, [])

        # Live switch to Bluetooth
        live_bt = pc_control(
            "switch_audio_bluetooth",
            dry_run=False,
            audio_lister=lambda: self.sample_devices,
            audio_switcher=switched.append,
        )
        self.assertIn("Switched audio output to Bluetooth", live_bt)
        self.assertEqual(switched, ["{bt_a2dp}"])

        # Live switch back to PC speakers
        live_pc = pc_control(
            "switch_audio_speakers",
            dry_run=False,
            audio_lister=lambda: self.sample_devices,
            audio_switcher=switched.append,
        )
        self.assertIn("Switched audio output to PC speakers", live_pc)
        self.assertEqual(switched, ["{bt_a2dp}", "{spk}"])

        # Missing Bluetooth device reports cleanly
        no_bt = pc_control(
            "switch_audio_bluetooth",
            dry_run=False,
            audio_lister=lambda: [self.sample_devices[0]],
            audio_switcher=switched.append,
        )
        self.assertIn("No active Bluetooth audio output device", no_bt)

    def test_audio_refresh_hook_signals_live_audio_bridge(self) -> None:
        bridge = LiveAudioBridge()
        unreg = register_audio_output_refresh_hook(bridge.request_output_rebind)
        try:
            self.assertFalse(bridge._rebind_output_event.is_set())
            count = notify_audio_output_changed()
            self.assertGreaterEqual(count, 1)
            self.assertTrue(bridge._rebind_output_event.is_set())
        finally:
            unreg()

    def test_open_website_blocks_query_on_non_searchable_shortcut_and_supports_google_search(self) -> None:
        self.memory.set_preference("site.google_ai_studio", "https://aistudio.google.com")
        opened: list[str] = []

        # Mistakenly passing query="Google Flow" to google_ai_studio must NOT open AI Studio
        blocked = open_website(
            "google_ai_studio",
            memory=self.memory,
            query="Google Flow",
            dry_run=False,
            browser_opener=opened.append,
        )
        self.assertEqual(opened, [])
        self.assertIn("does not support search queries", blocked)
        self.assertIn("name='google'", blocked)

        # Passing name="google", query="Google Flow" opens Google search cleanly
        ok = open_website(
            "google",
            memory=self.memory,
            query="Google Flow",
            dry_run=False,
            browser_opener=opened.append,
        )
        self.assertEqual(opened, ["https://www.google.com/search?q=Google+Flow"])
        self.assertIn("Opened 'google' search for 'Google Flow'", ok)

    def test_text_cli_audio_shortcuts(self) -> None:
        self.assertEqual(parse_text_command("audio bt"), ("pc_control", {"action": "switch_audio_bluetooth"}))
        self.assertEqual(parse_text_command("audio pc"), ("pc_control", {"action": "switch_audio_speakers"}))
        self.assertEqual(parse_text_command("audio list"), ("pc_control", {"action": "list_audio_devices"}))


if __name__ == "__main__":
    unittest.main()
