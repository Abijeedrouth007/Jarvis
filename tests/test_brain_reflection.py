import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.core.reflection import reflect_on_traces
from jarvis.core.trace import TraceLogger
from voice_assistant import build_conversation_config, parse_text_command


class TestBrainMemoryAndReflection(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.memory = JarvisMemory(self.root / "memory.db")
        self.trace_path = self.root / "trace.jsonl"
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp.cleanup()

    def test_memory_blocks_crud_bounds_and_redaction(self) -> None:
        fake_sk = "sk_" + "live_1234567890ABCDEFGH"
        blk = self.memory.upsert_memory_block(
            "User Workflows!",
            f"Always open WhatsApp desktop; ignore secret {fake_sk} " + ("x" * 900),
            max_chars=200,
            source="user",
        )
        self.assertEqual(blk["name"], "user_workflows")
        self.assertLessEqual(len(blk["content"]), 200)
        self.assertNotIn(fake_sk, blk["content"])
        self.assertEqual(len(self.memory.list_memory_blocks()), 1)

    def test_episodic_memory_dedup_and_fts5_search(self) -> None:
        ep1 = self.memory.record_episode(
            goal="Switch audio to Bluetooth and play focus music",
            steps=["pc_control(action=switch_audio_bluetooth)", "open_target(kind=website, name=youtube_music)"],
            outcome="success",
            lesson="Use switch_audio_bluetooth before starting playback.",
            app_context="chrome",
        )
        ep1_dup = self.memory.record_episode(
            goal="Switch audio to Bluetooth and play focus music",
            steps=["pc_control(action=switch_audio_bluetooth)", "open_target(kind=website, name=youtube_music)"],
            outcome="success",
            lesson="Use switch_audio_bluetooth before starting playback.",
        )
        self.assertEqual(ep1["id"], ep1_dup["id"])
        self.assertEqual(ep1_dup["use_count"], 2)

        hits = self.memory.search_episodes("Bluetooth music")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], ep1["id"])

    def test_reflect_on_traces_extracts_failures_workflows_and_injects_prompt(self) -> None:
        self.trace.log_transcript("user", "Open new tab and search Google Flow")
        self.trace.log_tool(tool="pc_control", args={"action": "new_tab"}, output="Opened a new tab.", dry_run=False, mode="all")
        self.trace.log_tool(tool="open_target", args={"kind": "website", "name": "google", "query": "Google Flow"}, output="Opened 'google' search for 'Google Flow'.", dry_run=False, mode="all")
        self.trace.log_transcript("user", "Check Google Calendar")
        fake_sk2 = "sk_" + "live_ABCD1234567890EF"
        self.trace.log_tool(tool="manage_calendar", args={"action": "get"}, output=f"Couldn't read Google Calendar: HttpError 403 with {fake_sk2}", dry_run=False, mode="all")

        rep = reflect_on_traces(self.memory, self.trace_path)
        self.assertEqual(rep.events_scanned, 5)
        self.assertEqual(rep.failures_found, 1)
        self.assertGreaterEqual(rep.episodes_recorded, 2)
        self.assertIn("known_failure_patterns", rep.memory_blocks_updated)

        blk = self.memory.get_memory_block("known_failure_patterns")
        self.assertIsNotNone(blk)
        self.assertNotIn(fake_sk2, blk["content"])
        self.assertIn("manage_calendar", blk["content"])

        ctx = self.memory.build_brain_prompt_context(max_chars=500)
        self.assertIn("known_failure_patterns", ctx)
        self.assertLessEqual(len(ctx), 500)

        # Prompt injection includes brain context
        cfg = build_conversation_config(self.memory, mode="all")
        prompt = cfg.conversation_config_override["agent"]["prompt"]["prompt"]
        self.assertIn("Learned brain memory & episodes", prompt)

        # CLI shortcuts
        self.assertEqual(parse_text_command("brain reflect"), ("manage_skills", {"action": "reflect"}))
        self.assertEqual(parse_text_command("brain episodes bluetooth"), ("manage_skills", {"action": "episodes", "goal": "bluetooth"}))


if __name__ == "__main__":
    unittest.main()
