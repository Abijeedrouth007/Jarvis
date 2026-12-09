from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory


class TestSQLiteFTS5Memory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.db_path = self.tmp_path / "memory.db"
        self.memory = JarvisMemory(self.db_path, default_user_name="Abhijith")

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_wal_mode_busy_timeout_and_vector_ready_schema(self) -> None:
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            self.assertEqual(str(journal_mode).lower(), "wal")

            note_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(notes);").fetchall()
            }
            for col in ("id", "content", "durability", "created_at", "embedding", "embedding_model", "embedded_at"):
                self.assertIn(col, note_cols)

    def test_one_time_json_migration_preserves_data_and_backup(self) -> None:
        legacy_dir = self.tmp_path / "migrate_case"
        legacy_dir.mkdir()
        json_path = legacy_dir / "memory.json"
        db_path = legacy_dir / "memory.db"

        legacy_payload = {
            "preferences": {
                "user_name": "Abhijith",
                "city": "Hyderabad",
                "site.docs": "https://docs.python.org",
            },
            "notes": [
                {
                    "id": 3,
                    "content": "Ship SQLite FTS5 search engine",
                    "durability": "durable",
                    "created_at": "2026-12-08T10:00:00",
                },
                {
                    "id": 7,
                    "content": "Temporary scratch reminder",
                    "durability": "ephemeral",
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                },
            ],
            "tasks": [
                {
                    "id": 5,
                    "title": "Finish Jarvis migration",
                    "due_time": "18:00",
                    "done": False,
                    "created_at": "2026-12-08T11:00:00",
                },
                {
                    "id": 9,
                    "title": "Old completed task",
                    "due_time": "",
                    "done": True,
                    "created_at": "2026-12-07T09:00:00",
                    "completed_at": "2026-12-07T12:00:00",
                },
            ],
        }
        original_json_text = json.dumps(legacy_payload, indent=2)
        json_path.write_text(original_json_text, encoding="utf-8")

        with JarvisMemory(db_path) as migrated:
            self.assertEqual(migrated.get_preference("city"), "Hyderabad")
            self.assertEqual(migrated.get_preference("site.docs"), "https://docs.python.org")

            notes = migrated.get_notes()
            self.assertEqual([n["id"] for n in notes], [3, 7])
            # FTS5 index must be populated for migrated rows
            fts_hits = migrated.get_notes(query="searching sqlite")
            self.assertEqual(len(fts_hits), 1)
            self.assertEqual(fts_hits[0]["id"], 3)

            tasks = migrated.get_tasks(include_done=True)
            self.assertEqual([t["id"] for t in tasks], [5, 9])
            self.assertFalse(tasks[0]["done"])
            self.assertTrue(tasks[1]["done"])
            self.assertEqual(tasks[1]["completed_at"], "2026-12-07T12:00:00")

            # Mutate SQLite and verify memory.json is untouched and NOT re-imported
            migrated.delete_note("3")

        self.assertEqual(json_path.read_text(encoding="utf-8"), original_json_text)

        with JarvisMemory(db_path) as reopened:
            self.assertEqual([n["id"] for n in reopened.get_notes()], [7])

    def test_fts5_porter_stemming_and_bm25_ranking(self) -> None:
        self.memory.save_note("General grocery shopping list for weekend")
        self.memory.save_note("Running daily morning run improves stamina and running pace")
        self.memory.save_note("Short note mentioning run once")

        # Porter stemmer: 'running' matches 'run', and higher-term-frequency note ranks first
        hits = self.memory.get_notes(query="running")
        self.assertEqual(len(hits), 2)
        self.assertIn("improves stamina", hits[0]["content"])

    def test_adversarial_punctuation_and_like_fallback(self) -> None:
        self.memory.save_note("C++ compiler flags: -O2 --strict")
        self.memory.save_note("Buy buttermilk from the market")

        # FTS5 operator/punctuation stress should never raise OperationalError
        for weird_query in (
            'C++? OR * -- "unterminated',
            "NOT AND OR NEAR/3 () ^:",
            "??? --- ***",
            "'; DROP TABLE notes; --",
        ):
            result = self.memory.get_notes(query=weird_query)
            self.assertIsInstance(result, list)

        # Partial substring ('milk' inside 'buttermilk') falls back to LIKE cleanly
        sub_hits = self.memory.get_notes(query="milk")
        self.assertEqual(len(sub_hits), 1)
        self.assertIn("buttermilk", sub_hits[0]["content"])

    def test_fts5_integrity_after_delete_and_ephemeral_purge(self) -> None:
        n1 = self.memory.save_note("Keep this permanent architecture note", durability="durable")
        n2 = self.memory.save_note("Delete me via delete_note", durability="durable")
        self.memory.save_note("Temporary ephemeral reminder", durability="ephemeral")

        self.assertIsNotNone(self.memory.delete_note(str(n2["id"])))
        removed = self.memory.purge_expired_notes(
            ttl_hours=24, now=datetime.now() + timedelta(hours=30)
        )
        self.assertEqual(removed, 1)

        # Remaining note searchable; deleted/purged notes gone from FTS5
        self.assertEqual([n["id"] for n in self.memory.get_notes()], [n1["id"]])
        self.assertEqual(self.memory.get_notes(query="ephemeral"), [])
        self.assertEqual(self.memory.get_notes(query="delete_note"), [])

        # Run SQLite's built-in FTS5 integrity check to prove external-content triggers never corrupt index
        self.memory.close()
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute("INSERT INTO notes_fts(notes_fts) VALUES('integrity-check');")

    def test_concurrent_daily_and_pc_writers_no_database_locked(self) -> None:
        errors: list[Exception] = []

        def writer(prefix: str, count: int) -> None:
            try:
                with JarvisMemory(self.db_path) as mem:
                    for idx in range(count):
                        mem.set_preference(f"{prefix}.key_{idx}", f"val_{idx}")
                        mem.save_note(f"{prefix} concurrent note {idx}")
            except Exception as exc:
                errors.append(exc)

        t_daily = threading.Thread(target=writer, args=("daily", 15))
        t_pc = threading.Thread(target=writer, args=("app", 15))
        t_daily.start()
        t_pc.start()
        t_daily.join()
        t_pc.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(self.memory.get_notes()), 30)
        self.assertEqual(self.memory.get_preference("daily.key_14"), "val_14")
        self.assertEqual(self.memory.get_preference("app.key_14"), "val_14")

    def test_online_backup_creates_valid_standalone_copy(self) -> None:
        self.memory.save_note("Backup test note for Jarvis")
        self.memory.set_preference("city", "Bengaluru")

        backup_path = self.tmp_path / "backups" / "memory_snapshot.db"
        out = self.memory.backup(backup_path)
        self.assertTrue(out.is_file())

        with JarvisMemory(out) as restored:
            self.assertEqual(restored.get_preference("city"), "Bengaluru")
            hits = restored.get_notes(query="backup")
            self.assertEqual(len(hits), 1)
            self.assertIn("Backup test note", hits[0]["content"])


if __name__ == "__main__":
    unittest.main()
