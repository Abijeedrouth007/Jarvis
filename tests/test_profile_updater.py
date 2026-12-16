import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.core.profile_updater import (
    CANONICAL_PROFILE_KEYS,
    MAX_CHARS_PER_KEY,
    MAX_TOTAL_PROFILE_CHARS,
    META_LAST_TRACE_TS_KEY,
    META_LAST_UPDATED_KEY,
    extract_weekly_digest,
    is_profile_update_due,
    sanitize_profile_dict,
    update_user_profile_if_due,
)


class TestWeeklyProfileUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.memory = JarvisMemory(self.root / "memory.db", default_user_name="Abhijith")
        self.trace_path = self.root / "trace.jsonl"

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp.cleanup()

    def _write_trace(self, events: list[dict]) -> None:
        with self.trace_path.open("w", encoding="utf-8") as fh:
            for ev in events:
                fh.write(json.dumps(ev) + "\n")

    def test_noise_filtering_and_secret_redaction_in_digest(self) -> None:
        self._write_trace(
            [
                {"timestamp": "2026-12-12T10:00:00", "event": "transcript", "speaker": "user", "text": "yes"},
                {"timestamp": "2026-12-12T10:00:05", "event": "transcript", "speaker": "user", "text": "pc status"},
                {"timestamp": "2026-12-12T10:00:10", "event": "transcript", "speaker": "user", "text": "note should_be_blocked"},
                {
                    "timestamp": "2026-12-12T10:01:00",
                    "event": "transcript",
                    "speaker": "user",
                    "text": "My API key is AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz12345 and I build RAG apps in Python",
                },
                {
                    "timestamp": "2026-12-12T10:02:00",
                    "event": "transcript",
                    "speaker": "telegram_user",
                    "text": "Play Paaro by Aditya Rikhari on YouTube Music",
                },
            ]
        )
        digest = extract_weekly_digest(self.trace_path)
        self.assertEqual(digest["new_turns_count"], 2)
        joined = "\n".join(digest["sample_turns"])
        self.assertNotIn("AIzaSy", joined)
        self.assertIn("[redacted]", joined)
        self.assertIn("Play Paaro", joined)
        self.assertNotIn("should_be_blocked", joined)

    def test_sanitize_enforces_canonical_keys_and_strict_budgets(self) -> None:
        bloated = {k: ("Sentence about user preference. " * 25) for k in CANONICAL_PROFILE_KEYS}
        bloated["profile.random_junk"] = "Should be dropped"
        bloated["unknown_key"] = "Also dropped"

        clean = sanitize_profile_dict(bloated)
        self.assertEqual(set(clean.keys()), set(CANONICAL_PROFILE_KEYS))
        self.assertNotIn("profile.random_junk", clean)
        self.assertTrue(all(len(v) <= MAX_CHARS_PER_KEY for v in clean.values()))
        self.assertLessEqual(sum(len(v) for v in clean.values()), MAX_TOTAL_PROFILE_CHARS)

    def test_weekly_cadence_watermark_pruning_and_meta_hidden_from_prompt(self) -> None:
        t0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        self.memory.set_preference("profile.identity", "Abhijith in Hyderabad.")
        self.memory.set_preference("profile.stray_messy_key", "old clutter")

        events = [
            {
                "timestamp": f"2026-12-12T11:{i:02d}:00",
                "event": "transcript",
                "speaker": "user",
                "text": f"Working on Jarvis TV version feature number {i}",
            }
            for i in range(12)
        ]
        self._write_trace(events)

        def fake_synth(existing: dict[str, str], digest: dict) -> dict[str, str]:
            return {
                "identity": existing.get("profile.identity", ""),
                "work_and_projects": "Building Jarvis TV version and RAG apps.",
                "garbage_key": "should be ignored",
            }

        res1 = update_user_profile_if_due(
            self.memory,
            self.trace_path,
            synthesizer=fake_synth,
            backup_dir=self.root / "backups",
            now=t0,
        )
        self.assertEqual(res1["status"], "updated")
        self.assertEqual(res1["pruned"], 1)
        self.assertEqual(self.memory.get_preference("profile.stray_messy_key"), "")
        self.assertEqual(self.memory.get_preference(META_LAST_TRACE_TS_KEY), "2026-12-12T11:11:00")

        # Internal _meta_* keys must NEVER leak into build_profile_summary()
        summary = self.memory.build_profile_summary()
        self.assertIn("Building Jarvis TV version", summary)
        self.assertNotIn("_meta_", summary)

        # 3 days later -> skipped (not due)
        self.assertFalse(is_profile_update_due(self.memory, now=t0 + timedelta(days=3)))
        res2 = update_user_profile_if_due(
            self.memory,
            self.trace_path,
            synthesizer=fake_synth,
            now=t0 + timedelta(days=3),
        )
        self.assertEqual(res2["status"], "skipped_not_due")

        # 8 days later with NO new trace lines -> skipped_low_activity
        self.assertTrue(is_profile_update_due(self.memory, now=t0 + timedelta(days=8)))
        res3 = update_user_profile_if_due(
            self.memory,
            self.trace_path,
            synthesizer=fake_synth,
            now=t0 + timedelta(days=8),
        )
        self.assertEqual(res3["status"], "skipped_low_activity")


if __name__ == "__main__":
    unittest.main()
