from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS preferences (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    durability TEXT NOT NULL DEFAULT 'durable',
    created_at TEXT NOT NULL,
    embedding BLOB NULL,
    embedding_model TEXT NULL,
    embedded_at TEXT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    due_time TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    completed_at TEXT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    content,
    content='notes',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
    INSERT INTO notes_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
END;

CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
    INSERT INTO notes_fts(rowid, content) VALUES (new.id, new.content);
END;
"""

_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)


class JarvisMemory:
    """Thread-safe local SQLite + FTS5 store for Jarvis notes, tasks, and preferences."""

    def __init__(self, path: str | Path, default_user_name: str = "Abhijith") -> None:
        raw_path = Path(path)
        if raw_path.suffix.lower() == ".json":
            self.legacy_json_path: Path | None = raw_path
            self.path = raw_path.with_suffix(".db")
        else:
            self.path = raw_path
            self.legacy_json_path = raw_path.with_suffix(".json")

        self.default_user_name = default_user_name
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._initialize()

    def _connect_unlocked(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        self._conn = conn
        return conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute a write transaction safely under threading.Lock + BEGIN IMMEDIATE."""
        with self._lock:
            conn = self._connect_unlocked()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def _initialize(self) -> None:
        with self._write_tx() as conn:
            # Execute schema statements individually because executescript() issues an implicit COMMIT.
            for stmt in _split_sql_statements(_SCHEMA_SQL):
                conn.execute(stmt)

            self._migrate_from_legacy_json_unlocked(conn)

            conn.execute(
                "INSERT OR IGNORE INTO preferences(key, value, updated_at) VALUES (?, ?, ?);",
                ("user_name", self.default_user_name, self._now_iso()),
            )

    def _migrate_from_legacy_json_unlocked(self, conn: sqlite3.Connection) -> None:
        """One-time non-destructive migration from legacy memory.json into SQLite."""
        already_migrated = conn.execute(
            "SELECT 1 FROM meta WHERE key = 'json_migrated';"
        ).fetchone()
        if already_migrated is not None:
            return

        if self.legacy_json_path is None or not self.legacy_json_path.is_file():
            return

        # Only migrate into an empty store so we never overwrite live SQLite data.
        has_notes = conn.execute("SELECT 1 FROM notes LIMIT 1;").fetchone() is not None
        has_tasks = conn.execute("SELECT 1 FROM tasks LIMIT 1;").fetchone() is not None
        has_prefs = conn.execute("SELECT 1 FROM preferences LIMIT 1;").fetchone() is not None
        if has_notes or has_tasks or has_prefs:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('json_migrated', ?);",
                (self._now_iso(),),
            )
            return

        try:
            with self.legacy_json_path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return

        if not isinstance(raw, dict):
            return

        now_iso = self._now_iso()

        prefs = raw.get("preferences")
        if isinstance(prefs, dict):
            for k, v in prefs.items():
                key_str = str(k).strip()
                if key_str:
                    conn.execute(
                        "INSERT OR REPLACE INTO preferences(key, value, updated_at) VALUES (?, ?, ?);",
                        (key_str, str(v).strip(), now_iso),
                    )

        notes = raw.get("notes")
        imported_notes = 0
        if isinstance(notes, list):
            for item in notes:
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content", "")).strip()
                if not content:
                    continue
                durability = str(item.get("durability", "durable")).strip().lower()
                if durability not in {"durable", "ephemeral"}:
                    durability = "durable"
                created_at = str(item.get("created_at", "")).strip() or now_iso
                note_id = item.get("id")
                if isinstance(note_id, int) and note_id > 0:
                    conn.execute(
                        "INSERT OR IGNORE INTO notes(id, content, durability, created_at) "
                        "VALUES (?, ?, ?, ?);",
                        (note_id, content, durability, created_at),
                    )
                else:
                    conn.execute(
                        "INSERT INTO notes(content, durability, created_at) VALUES (?, ?, ?);",
                        (content, durability, created_at),
                    )
                imported_notes += 1

        if imported_notes > 0:
            conn.execute("INSERT INTO notes_fts(notes_fts) VALUES ('rebuild');")

        tasks = raw.get("tasks")
        if isinstance(tasks, list):
            for item in tasks:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title", "")).strip()
                if not title:
                    continue
                due_time = str(item.get("due_time", "")).strip()
                done = 1 if item.get("done") else 0
                created_at = str(item.get("created_at", "")).strip() or now_iso
                completed_at = item.get("completed_at")
                completed_str = str(completed_at).strip() if completed_at else None
                task_id = item.get("id")
                if isinstance(task_id, int) and task_id > 0:
                    conn.execute(
                        "INSERT OR IGNORE INTO tasks(id, title, due_time, done, created_at, completed_at) "
                        "VALUES (?, ?, ?, ?, ?, ?);",
                        (task_id, title, due_time, done, created_at, completed_str),
                    )
                else:
                    conn.execute(
                        "INSERT INTO tasks(title, due_time, done, created_at, completed_at) "
                        "VALUES (?, ?, ?, ?, ?);",
                        (title, due_time, done, created_at, completed_str),
                    )

        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('json_migrated', ?);",
            (now_iso,),
        )

    def close(self) -> None:
        """Close the SQLite connection cleanly (required on Windows before temp cleanup)."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def __enter__(self) -> "JarvisMemory":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def backup(self, dest_path: str | Path) -> Path:
        """Create a consistent standalone SQLite backup safely while in WAL mode."""
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect_unlocked()
            dest_conn = sqlite3.connect(str(target))
            try:
                conn.backup(dest_conn)
            finally:
                dest_conn.close()
        return target

    @staticmethod
    def _now_iso() -> str:
        return datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def _row_to_note(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "content": str(row["content"]),
            "durability": str(row["durability"]),
            "created_at": str(row["created_at"]),
        }

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
        task: dict[str, Any] = {
            "id": int(row["id"]),
            "title": str(row["title"]),
            "due_time": str(row["due_time"]),
            "done": bool(row["done"]),
            "created_at": str(row["created_at"]),
        }
        if row["completed_at"] is not None:
            task["completed_at"] = str(row["completed_at"])
        return task

    @staticmethod
    def _tokenize_fts_query(query: str) -> list[str]:
        """Extract safe word tokens from arbitrary natural-language input for FTS5."""
        return _TOKEN_RE.findall(query)

    # --- Notes ---

    def purge_expired_notes(self, ttl_hours: int = 24, now: datetime | None = None) -> int:
        """Remove ephemeral notes older than `ttl_hours`. Returns count removed."""
        cutoff = (now or datetime.now()) - timedelta(hours=ttl_hours)
        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT id, created_at FROM notes WHERE durability = 'ephemeral';"
            ).fetchall()
            expired_ids: list[int] = []
            for row in rows:
                try:
                    created_dt = datetime.fromisoformat(str(row["created_at"]))
                except ValueError:
                    continue
                if created_dt < cutoff:
                    expired_ids.append(int(row["id"]))

            for note_id in expired_ids:
                conn.execute("DELETE FROM notes WHERE id = ?;", (note_id,))
            return len(expired_ids)

    def save_note(self, content: str, durability: str = "durable") -> dict[str, Any]:
        cleaned = content.strip()
        if not cleaned:
            raise ValueError("Note content cannot be empty.")
        tag = durability.strip().lower()
        if tag not in {"durable", "ephemeral"}:
            tag = "durable"
        created_at = self._now_iso()
        with self._write_tx() as conn:
            cursor = conn.execute(
                "INSERT INTO notes(content, durability, created_at) VALUES (?, ?, ?);",
                (cleaned, tag, created_at),
            )
            note_id = int(cursor.lastrowid)
        return {
            "id": note_id,
            "content": cleaned,
            "durability": tag,
            "created_at": created_at,
        }

    def get_notes(self, query: str = "") -> list[dict[str, Any]]:
        self.purge_expired_notes()
        cleaned = query.strip()
        with self._lock:
            conn = self._connect_unlocked()
            if not cleaned:
                rows = conn.execute(
                    "SELECT id, content, durability, created_at FROM notes ORDER BY id ASC;"
                ).fetchall()
                return [self._row_to_note(r) for r in rows]

            tokens = self._tokenize_fts_query(cleaned)
            rows: list[sqlite3.Row] = []

            if tokens:
                quoted = [f'"{tok}"' for tok in tokens]
                and_expr = " ".join(quoted)
                rows = conn.execute(
                    """
                    SELECT n.id, n.content, n.durability, n.created_at
                    FROM notes AS n
                    JOIN notes_fts ON n.id = notes_fts.rowid
                    WHERE notes_fts MATCH ?
                    ORDER BY bm25(notes_fts) ASC, n.id DESC;
                    """,
                    (and_expr,),
                ).fetchall()

            if not rows:
                like_pattern = f"%{cleaned.lower()}%"
                rows = conn.execute(
                    """
                    SELECT id, content, durability, created_at
                    FROM notes
                    WHERE LOWER(content) LIKE ?
                    ORDER BY id DESC;
                    """,
                    (like_pattern,),
                ).fetchall()

            return [self._row_to_note(r) for r in rows]

    def delete_note(self, query: str) -> dict[str, Any] | None:
        """Delete a note by numeric ID or case-insensitive content substring."""
        raw = str(query).strip()
        if not raw:
            return None
        needle = raw.lower()
        with self._write_tx() as conn:
            row: sqlite3.Row | None = None
            if raw.isdigit():
                row = conn.execute(
                    "SELECT id, content, durability, created_at FROM notes WHERE id = ?;",
                    (int(raw),),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id, content, durability, created_at FROM notes "
                    "WHERE LOWER(content) LIKE ? ORDER BY id ASC LIMIT 1;",
                    (f"%{needle}%",),
                ).fetchone()
            if row is None:
                return None
            removed = self._row_to_note(row)
            conn.execute("DELETE FROM notes WHERE id = ?;", (removed["id"],))
            return removed

    # --- Tasks / Schedule ---

    def add_task(self, title: str, due_time: str = "") -> dict[str, Any]:
        cleaned_title = title.strip()
        if not cleaned_title:
            raise ValueError("Task title cannot be empty.")
        cleaned_due = due_time.strip()
        created_at = self._now_iso()
        with self._write_tx() as conn:
            cursor = conn.execute(
                "INSERT INTO tasks(title, due_time, done, created_at) VALUES (?, ?, 0, ?);",
                (cleaned_title, cleaned_due, created_at),
            )
            task_id = int(cursor.lastrowid)
        return {
            "id": task_id,
            "title": cleaned_title,
            "due_time": cleaned_due,
            "done": False,
            "created_at": created_at,
        }

    def complete_task(self, title: str) -> dict[str, Any] | None:
        needle = title.strip().lower()
        if not needle:
            return None
        completed_at = self._now_iso()
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT id, title, due_time, done, created_at, completed_at "
                "FROM tasks WHERE done = 0 AND LOWER(title) LIKE ? ORDER BY id ASC LIMIT 1;",
                (f"%{needle}%",),
            ).fetchone()
            if row is None:
                return None
            task_id = int(row["id"])
            conn.execute(
                "UPDATE tasks SET done = 1, completed_at = ? WHERE id = ?;",
                (completed_at, task_id),
            )
            updated = conn.execute(
                "SELECT id, title, due_time, done, created_at, completed_at FROM tasks WHERE id = ?;",
                (task_id,),
            ).fetchone()
            return self._row_to_task(updated) if updated is not None else None

    def get_tasks(self, include_done: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect_unlocked()
            if include_done:
                rows = conn.execute(
                    "SELECT id, title, due_time, done, created_at, completed_at "
                    "FROM tasks ORDER BY id ASC;"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, title, due_time, done, created_at, completed_at "
                    "FROM tasks WHERE done = 0 ORDER BY id ASC;"
                ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def delete_task(self, query: str) -> dict[str, Any] | None:
        """Delete a local task by numeric ID or case-insensitive title substring."""
        raw = str(query).strip()
        if not raw:
            return None
        needle = raw.lower()
        with self._write_tx() as conn:
            row: sqlite3.Row | None = None
            if raw.isdigit():
                row = conn.execute(
                    "SELECT id, title, due_time, done, created_at, completed_at "
                    "FROM tasks WHERE id = ?;",
                    (int(raw),),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id, title, due_time, done, created_at, completed_at "
                    "FROM tasks WHERE LOWER(title) LIKE ? ORDER BY id ASC LIMIT 1;",
                    (f"%{needle}%",),
                ).fetchone()
            if row is None:
                return None
            removed = self._row_to_task(row)
            conn.execute("DELETE FROM tasks WHERE id = ?;", (removed["id"],))
            return removed

    # --- Preferences ---

    def set_preference(self, key: str, value: str) -> dict[str, str]:
        cleaned_key = key.strip()
        cleaned_value = value.strip()
        if not cleaned_key:
            raise ValueError("Preference key cannot be empty.")
        with self._write_tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO preferences(key, value, updated_at) VALUES (?, ?, ?);",
                (cleaned_key, cleaned_value, self._now_iso()),
            )
        return {cleaned_key: cleaned_value}

    def get_preference(self, key: str, default: str = "") -> str:
        with self._lock:
            conn = self._connect_unlocked()
            row = conn.execute(
                "SELECT value FROM preferences WHERE key = ?;",
                (key,),
            ).fetchone()
            if row is None:
                return default
            return str(row["value"])

    def get_all_preferences(self) -> dict[str, str]:
        with self._lock:
            conn = self._connect_unlocked()
            rows = conn.execute(
                "SELECT key, value FROM preferences ORDER BY rowid ASC;"
            ).fetchall()
            return {str(r["key"]): str(r["value"]) for r in rows}

    # --- Prompt context ---

    def build_context_summary(self, max_notes: int = 10) -> str:
        with self._lock:
            conn = self._connect_unlocked()
            pref_rows = conn.execute(
                "SELECT key, value FROM preferences ORDER BY rowid ASC;"
            ).fetchall()
            task_rows = conn.execute(
                "SELECT id, title, due_time, done, created_at, completed_at "
                "FROM tasks WHERE done = 0 ORDER BY id ASC;"
            ).fetchall()
            note_rows = conn.execute(
                "SELECT id, content, durability, created_at "
                "FROM notes ORDER BY id DESC LIMIT ?;",
                (max(0, int(max_notes)),),
            ).fetchall()

        prefs = {str(r["key"]): str(r["value"]) for r in pref_rows}
        open_tasks = [self._row_to_task(r) for r in task_rows]
        recent_notes = [self._row_to_note(r) for r in reversed(note_rows)]

        lines: list[str] = []

        if prefs:
            pref_str = "; ".join(f"{k}: {v}" for k, v in prefs.items())
            lines.append(f"User preferences: {pref_str}.")

        if open_tasks:
            formatted_tasks = [
                f"{t['title']} ({t['due_time']})" if t.get("due_time") else t["title"]
                for t in open_tasks
            ]
            lines.append(f"Current schedule / pending tasks: {'; '.join(formatted_tasks)}.")
        else:
            lines.append("Current schedule / pending tasks: none saved yet.")

        if recent_notes:
            formatted_notes = "; ".join(n["content"] for n in recent_notes)
            lines.append(f"Saved notes: {formatted_notes}.")
        else:
            lines.append("Saved notes: none saved yet.")

        return " ".join(lines)

    def build_pc_context_summary(self) -> str:
        """Compact prompt context for --mode pc containing only PC shortcut preferences."""
        pc_prefixes = ("app.", "folder.", "site.", "coding_")
        prefs = self.get_all_preferences()

        pc_prefs = {
            k: v for k, v in prefs.items() if k.strip().lower().startswith(pc_prefixes)
        }
        if not pc_prefs:
            return "Custom PC shortcuts: none configured yet (using built-in allowlists)."
        formatted = "; ".join(f"{k}: {v}" for k, v in sorted(pc_prefs.items()))
        return f"Custom PC shortcuts: {formatted}."


def _split_sql_statements(sql: str) -> list[str]:
    """Split a multi-statement SQL script safely, preserving BEGIN ... END trigger blocks."""
    statements: list[str] = []
    buf: list[str] = []
    in_trigger = False
    for raw_line in sql.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("--"):
            continue
        buf.append(raw_line)
        upper = line.upper()
        if upper.startswith("CREATE TRIGGER"):
            in_trigger = True
        if in_trigger:
            if upper == "END;":
                statements.append("\n".join(buf).strip())
                buf.clear()
                in_trigger = False
        elif line.endswith(";"):
            statements.append("\n".join(buf).strip())
            buf.clear()
    if buf:
        leftover = "\n".join(buf).strip()
        if leftover:
            statements.append(leftover)
    return statements
