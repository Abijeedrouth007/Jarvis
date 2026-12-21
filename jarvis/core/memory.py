from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import secrets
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

CREATE TABLE IF NOT EXISTS task_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    approval_token TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL DEFAULT 'all',
    goal TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'drafting',
    tainted INTEGER NOT NULL DEFAULT 0,
    requires_approval INTEGER NOT NULL DEFAULT 1,
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    interaction_id TEXT NOT NULL DEFAULT '',
    answer_summary TEXT NOT NULL DEFAULT '',
    approval_summary TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    policy_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_plans_status ON task_plans(status, id DESC);

CREATE TABLE IF NOT EXISTS gemini_handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NULL REFERENCES task_plans(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    prompt_redacted TEXT NOT NULL,
    is_scheduled INTEGER NOT NULL DEFAULT 0,
    report_target TEXT NULL,
    status TEXT NOT NULL DEFAULT 'staged',
    created_at TEXT NOT NULL,
    last_read_at TEXT NULL,
    last_report_hash TEXT NULL
);

CREATE INDEX IF NOT EXISTS idx_gemini_handoffs_created ON gemini_handoffs(id DESC);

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

CREATE TABLE IF NOT EXISTS memory_blocks (
    name TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    max_chars INTEGER NOT NULL DEFAULT 600,
    source TEXT NOT NULL DEFAULT 'reflection',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal TEXT NOT NULL,
    app_context TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    outcome TEXT NOT NULL DEFAULT 'success',
    lesson TEXT NOT NULL DEFAULT '',
    use_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_episodes_outcome ON episodes(outcome, id DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    goal,
    app_context,
    lesson,
    content='episodes',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
    INSERT INTO episodes_fts(rowid, goal, app_context, lesson)
    VALUES (new.id, new.goal, new.app_context, new.lesson);
END;

CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
    INSERT INTO episodes_fts(episodes_fts, rowid, goal, app_context, lesson)
    VALUES ('delete', old.id, old.goal, old.app_context, old.lesson);
END;

CREATE TRIGGER IF NOT EXISTS episodes_au AFTER UPDATE ON episodes BEGIN
    INSERT INTO episodes_fts(episodes_fts, rowid, goal, app_context, lesson)
    VALUES ('delete', old.id, old.goal, old.app_context, old.lesson);
    INSERT INTO episodes_fts(rowid, goal, app_context, lesson)
    VALUES (new.id, new.goal, new.app_context, new.lesson);
END;

CREATE TABLE IF NOT EXISTS code_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    branch_name TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    goal TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'drafting',
    approval_token TEXT NOT NULL UNIQUE,
    diff_summary TEXT NOT NULL DEFAULT '',
    files_json TEXT NOT NULL DEFAULT '[]',
    test_output TEXT NOT NULL DEFAULT '',
    evals_passed INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_code_proposals_status ON code_proposals(status, id DESC);
"""

_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
PROFILE_PREFIX = "profile."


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

            self._migrate_gemini_handoffs_unlocked(conn)
            self._migrate_from_legacy_json_unlocked(conn)

            conn.execute(
                "INSERT OR IGNORE INTO preferences(key, value, updated_at) VALUES (?, ?, ?);",
                ("user_name", self.default_user_name, self._now_iso()),
            )

    def _migrate_gemini_handoffs_unlocked(self, conn: sqlite3.Connection) -> None:
        """Idempotently add Part-2 freshness columns to existing gemini_handoffs tables."""
        cols = {
            str(r["name"]).lower()
            for r in conn.execute("PRAGMA table_info(gemini_handoffs);").fetchall()
        }
        if "last_read_at" not in cols:
            conn.execute("ALTER TABLE gemini_handoffs ADD COLUMN last_read_at TEXT NULL;")
        if "last_report_hash" not in cols:
            conn.execute("ALTER TABLE gemini_handoffs ADD COLUMN last_report_hash TEXT NULL;")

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

    @staticmethod
    def _escape_like(needle: str) -> str:
        return needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _is_ascii_digits(raw: str) -> bool:
        return bool(raw) and raw.isascii() and raw.isdigit()

    # --- Notes ---

    def purge_expired_notes(self, ttl_hours: int = 24, now: datetime | None = None) -> int:
        """Remove ephemeral notes older than `ttl_hours`. Returns count removed."""
        ref_now = now or datetime.now()
        cutoff = ref_now - timedelta(hours=ttl_hours)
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
                # Normalize naive vs tz-aware comparisons safely
                cmp_created = created_dt.replace(tzinfo=None) if created_dt.tzinfo is not None and cutoff.tzinfo is None else created_dt
                cmp_cutoff = cutoff.replace(tzinfo=None) if cutoff.tzinfo is not None and cmp_created.tzinfo is None else cutoff
                if cmp_created < cmp_cutoff:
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
                like_pattern = f"%{self._escape_like(cleaned.lower())}%"
                rows = conn.execute(
                    """
                    SELECT id, content, durability, created_at
                    FROM notes
                    WHERE LOWER(content) LIKE ? ESCAPE '\\'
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
        needle = self._escape_like(raw.lower())
        with self._write_tx() as conn:
            row: sqlite3.Row | None = None
            if self._is_ascii_digits(raw):
                row = conn.execute(
                    "SELECT id, content, durability, created_at FROM notes WHERE id = ?;",
                    (int(raw),),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id, content, durability, created_at FROM notes "
                    "WHERE LOWER(content) LIKE ? ESCAPE '\\' ORDER BY id ASC LIMIT 1;",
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
        needle = self._escape_like(title.strip().lower())
        if not needle:
            return None
        completed_at = self._now_iso()
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT id, title, due_time, done, created_at, completed_at "
                "FROM tasks WHERE done = 0 AND LOWER(title) LIKE ? ESCAPE '\\' ORDER BY id ASC LIMIT 1;",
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
        needle = self._escape_like(raw.lower())
        with self._write_tx() as conn:
            row: sqlite3.Row | None = None
            if self._is_ascii_digits(raw):
                row = conn.execute(
                    "SELECT id, title, due_time, done, created_at, completed_at "
                    "FROM tasks WHERE id = ?;",
                    (int(raw),),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id, title, due_time, done, created_at, completed_at "
                    "FROM tasks WHERE LOWER(title) LIKE ? ESCAPE '\\' ORDER BY id ASC LIMIT 1;",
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
        self.purge_expired_notes()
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

        # profile.* keys are rendered separately by build_profile_summary() (injected in every mode)
        prefs = {
            str(r["key"]): str(r["value"])
            for r in pref_rows
            if not str(r["key"]).startswith(PROFILE_PREFIX)
        }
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

    def build_profile_summary(self) -> str:
        """Compact 'who the user is' block built from profile.* preferences (shared by all modes)."""
        prefs = self.get_all_preferences()
        items = [
            (k[len(PROFILE_PREFIX):].replace("_", " "), v.strip())
            for k, v in prefs.items()
            if k.startswith(PROFILE_PREFIX)
            and not k.startswith(f"{PROFILE_PREFIX}_meta_")
            and v.strip()
        ]
        if not items:
            return ""
        body = " ".join(f"[{label}] {value}" for label, value in items)
        return (
            "USER PROFILE (learned from past conversations - follow these preferences closely): "
            f"{body}"
        )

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

    # --- Authoritative System-2 Task Plans ---

    @staticmethod
    def _row_to_task_plan(row: sqlite3.Row) -> dict[str, Any]:
        def _loads(raw: Any, fallback: Any) -> Any:
            try:
                parsed = json.loads(str(raw or ""))
                return parsed if isinstance(parsed, type(fallback)) else fallback
            except (ValueError, TypeError):
                return fallback

        return {
            "id": int(row["id"]),
            "approval_token": str(row["approval_token"]),
            "mode": str(row["mode"]),
            "goal": str(row["goal"]),
            "status": str(row["status"]),
            "tainted": bool(row["tainted"]),
            "requires_approval": bool(row["requires_approval"]),
            "provider": str(row["provider"] or ""),
            "model": str(row["model"] or ""),
            "interaction_id": str(row["interaction_id"] or ""),
            "answer_summary": str(row["answer_summary"] or ""),
            "approval_summary": str(row["approval_summary"] or ""),
            "steps": _loads(row["steps_json"], []),
            "policy": _loads(row["policy_json"], {}),
            "result": _loads(row["result_json"], {}),
            "error": str(row["error"] or ""),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "expires_at": str(row["expires_at"]),
        }

    def _expire_stale_plans_unlocked(self, conn: sqlite3.Connection) -> int:
        now_iso = self._now_iso()
        cur = conn.execute(
            "UPDATE task_plans SET status = 'expired', updated_at = ? "
            "WHERE status = 'pending_approval' AND expires_at <= ?;",
            (now_iso, now_iso),
        )
        return int(cur.rowcount or 0)

    def create_task_plan(
        self,
        goal: str,
        *,
        mode: str = "all",
        tainted: bool = False,
        ttl_secs: float = 900.0,
    ) -> dict[str, Any]:
        cleaned_goal = " ".join(str(goal or "").split())
        if not cleaned_goal:
            raise ValueError("Task plan goal cannot be empty.")
        now = datetime.now()
        now_iso = now.isoformat(timespec="seconds")
        expires_iso = (now + timedelta(seconds=max(30.0, float(ttl_secs)))).isoformat(timespec="seconds")
        token = secrets.token_urlsafe(12)
        with self._write_tx() as conn:
            self._expire_stale_plans_unlocked(conn)
            cur = conn.execute(
                "INSERT INTO task_plans("
                "approval_token, mode, goal, status, tainted, requires_approval, "
                "created_at, updated_at, expires_at"
                ") VALUES (?, ?, ?, 'drafting', ?, 1, ?, ?, ?);",
                (token, mode.strip().lower() or "all", cleaned_goal, 1 if tainted else 0, now_iso, now_iso, expires_iso),
            )
            plan_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM task_plans WHERE id = ?;", (plan_id,)).fetchone()
            assert row is not None
            return self._row_to_task_plan(row)

    def update_task_plan(
        self,
        plan_id: int,
        *,
        status: str | None = None,
        tainted: bool | None = None,
        requires_approval: bool | None = None,
        provider: str | None = None,
        model: str | None = None,
        interaction_id: str | None = None,
        answer_summary: str | None = None,
        approval_summary: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        policy: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        ttl_secs: float | None = None,
        expected_status: str | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at = ?"]
        now = datetime.now()
        params: list[Any] = [now.isoformat(timespec="seconds")]

        if status is not None:
            sets.append("status = ?")
            params.append(str(status).strip().lower())
        if tainted is not None:
            sets.append("tainted = ?")
            params.append(1 if tainted else 0)
        if requires_approval is not None:
            sets.append("requires_approval = ?")
            params.append(1 if requires_approval else 0)
        if provider is not None:
            sets.append("provider = ?")
            params.append(str(provider))
        if model is not None:
            sets.append("model = ?")
            params.append(str(model))
        if interaction_id is not None:
            sets.append("interaction_id = ?")
            params.append(str(interaction_id))
        if answer_summary is not None:
            sets.append("answer_summary = ?")
            params.append(str(answer_summary))
        if approval_summary is not None:
            sets.append("approval_summary = ?")
            params.append(str(approval_summary))
        if steps is not None:
            sets.append("steps_json = ?")
            params.append(json.dumps(steps, ensure_ascii=False))
        if policy is not None:
            sets.append("policy_json = ?")
            params.append(json.dumps(policy, ensure_ascii=False))
        if result is not None:
            sets.append("result_json = ?")
            params.append(json.dumps(result, ensure_ascii=False))
        if error is not None:
            sets.append("error = ?")
            params.append(str(error))
        if ttl_secs is not None:
            expires_iso = (now + timedelta(seconds=max(30.0, float(ttl_secs)))).isoformat(timespec="seconds")
            sets.append("expires_at = ?")
            params.append(expires_iso)

        params.append(int(plan_id))
        with self._write_tx() as conn:
            if expected_status is not None:
                params.append(str(expected_status).strip().lower())
                cur = conn.execute(
                    f"UPDATE task_plans SET {', '.join(sets)} WHERE id = ? AND status = ?;",
                    params,
                )
                if cur.rowcount == 0:
                    return None
            else:
                conn.execute(f"UPDATE task_plans SET {', '.join(sets)} WHERE id = ?;", params)
            row = conn.execute("SELECT * FROM task_plans WHERE id = ?;", (int(plan_id),)).fetchone()
            return self._row_to_task_plan(row) if row is not None else None

    def get_task_plan(self, identifier: int | str) -> dict[str, Any] | None:
        raw = str(identifier).strip()
        if not raw:
            return None
        with self._write_tx() as conn:
            self._expire_stale_plans_unlocked(conn)
            if raw.isdigit():
                row = conn.execute("SELECT * FROM task_plans WHERE id = ?;", (int(raw),)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM task_plans WHERE approval_token = ?;", (raw,)
                ).fetchone()
            return self._row_to_task_plan(row) if row is not None else None

    def list_task_plans(
        self,
        *,
        statuses: tuple[str, ...] | list[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit)))
        with self._write_tx() as conn:
            self._expire_stale_plans_unlocked(conn)
            if statuses:
                norm = [str(s).strip().lower() for s in statuses if str(s).strip()]
                placeholders = ",".join("?" for _ in norm)
                rows = conn.execute(
                    f"SELECT * FROM task_plans WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT ?;",
                    (*norm, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM task_plans ORDER BY id DESC LIMIT ?;",
                    (safe_limit,),
                ).fetchall()
            return [self._row_to_task_plan(r) for r in rows]

    def claim_task_plan_for_execution(
        self,
        identifier: int | str,
        *,
        approval_token: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Atomically claim a pending_approval plan for execution (prevents double-approval races)."""
        raw = str(identifier).strip()
        if not raw:
            return None, "Please specify a task plan ID."
        with self._write_tx() as conn:
            self._expire_stale_plans_unlocked(conn)
            if raw.isdigit():
                row = conn.execute("SELECT * FROM task_plans WHERE id = ?;", (int(raw),)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM task_plans WHERE approval_token = ?;", (raw,)
                ).fetchone()
            if row is None:
                return None, f"No task plan matched '{raw}'."
            plan = self._row_to_task_plan(row)
            if approval_token is not None and not secrets.compare_digest(
                plan["approval_token"], str(approval_token).strip()
            ):
                return None, "Approval token mismatch."
            status = plan["status"]
            if status == "expired":
                return None, f"Task plan #{plan['id']} has expired. Please re-run the request."
            if status != "pending_approval":
                return None, f"Task plan #{plan['id']} cannot be approved (current status: {status})."
            now_iso = self._now_iso()
            cur = conn.execute(
                "UPDATE task_plans SET status = 'running', updated_at = ? "
                "WHERE id = ? AND status = 'pending_approval';",
                (now_iso, plan["id"]),
            )
            if (cur.rowcount or 0) != 1:
                return None, f"Task plan #{plan['id']} was already claimed."
            updated = conn.execute("SELECT * FROM task_plans WHERE id = ?;", (plan["id"],)).fetchone()
            assert updated is not None
            return self._row_to_task_plan(updated), "claimed"

    def reject_task_plan(
        self,
        identifier: int | str,
        *,
        reason: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        """Atomically reject/cancel a drafting or pending_approval plan."""
        raw = str(identifier).strip()
        if not raw:
            return None, "Please specify a task plan ID."
        with self._write_tx() as conn:
            self._expire_stale_plans_unlocked(conn)
            if raw.isdigit():
                row = conn.execute("SELECT * FROM task_plans WHERE id = ?;", (int(raw),)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM task_plans WHERE approval_token = ?;", (raw,)
                ).fetchone()
            if row is None:
                return None, f"No task plan matched '{raw}'."
            plan = self._row_to_task_plan(row)
            if plan["status"] not in {"drafting", "pending_approval"}:
                return None, f"Task plan #{plan['id']} cannot be rejected (current status: {plan['status']})."
            now_iso = self._now_iso()
            conn.execute(
                "UPDATE task_plans SET status = 'rejected', error = ?, updated_at = ? WHERE id = ?;",
                (str(reason or "Rejected by user"), now_iso, plan["id"]),
            )
            updated = conn.execute("SELECT * FROM task_plans WHERE id = ?;", (plan["id"],)).fetchone()
            assert updated is not None
            return self._row_to_task_plan(updated), "rejected"

    # --- Consumer Gemini Task Mode Handoffs (Part 1 & Part 2 Ready) ---

    @staticmethod
    def _now_tz_iso() -> str:
        return datetime.now().astimezone().isoformat(timespec="seconds")

    @staticmethod
    def _row_to_gemini_handoff(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        last_read_at = row["last_read_at"] if "last_read_at" in keys else None
        last_report_hash = row["last_report_hash"] if "last_report_hash" in keys else None
        return {
            "id": int(row["id"]),
            "plan_id": int(row["plan_id"]) if row["plan_id"] is not None else None,
            "title": str(row["title"]),
            "prompt_redacted": str(row["prompt_redacted"]),
            "is_scheduled": bool(row["is_scheduled"]),
            "report_target": str(row["report_target"]) if row["report_target"] is not None else None,
            "status": str(row["status"]),
            "created_at": str(row["created_at"]),
            "last_read_at": str(last_read_at) if last_read_at is not None else None,
            "last_report_hash": str(last_report_hash) if last_report_hash is not None else None,
        }

    def log_gemini_handoff(
        self,
        *,
        title: str,
        prompt_redacted: str,
        status: str = "staged",
        is_scheduled: bool = False,
        plan_id: int | None = None,
        report_target: str | None = None,
    ) -> dict[str, Any]:
        """Persist a redacted Gemini Task Mode handoff record atomically under BEGIN IMMEDIATE."""
        cleaned_title = " ".join(str(title or "").split()).strip()
        if not cleaned_title:
            raise ValueError("Gemini handoff title cannot be empty.")
        cleaned_prompt = str(prompt_redacted or "").strip()
        if not cleaned_prompt:
            raise ValueError("Gemini handoff prompt_redacted cannot be empty.")
        norm_status = str(status or "staged").strip().lower()
        if norm_status not in {"staged", "submitted", "aborted"}:
            raise ValueError(
                f"Invalid gemini handoff status {status!r}. Expected 'staged', 'submitted', or 'aborted'."
            )
        cleaned_report = str(report_target).strip() if report_target is not None else None
        if cleaned_report == "":
            cleaned_report = None
        safe_plan_id = int(plan_id) if plan_id is not None else None
        created_at = self._now_tz_iso()
        with self._write_tx() as conn:
            cur = conn.execute(
                "INSERT INTO gemini_handoffs("
                "plan_id, title, prompt_redacted, is_scheduled, report_target, status, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?);",
                (
                    safe_plan_id,
                    cleaned_title,
                    cleaned_prompt,
                    1 if is_scheduled else 0,
                    cleaned_report,
                    norm_status,
                    created_at,
                ),
            )
            handoff_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT * FROM gemini_handoffs WHERE id = ?;", (handoff_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_gemini_handoff(row)

    def list_gemini_handoffs(
        self,
        *,
        status: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List recent Gemini Task Mode handoffs (newest first)."""
        safe_limit = max(1, min(100, int(limit)))
        with self._lock:
            conn = self._connect_unlocked()
            if status:
                norm_status = str(status).strip().lower()
                rows = conn.execute(
                    "SELECT * FROM gemini_handoffs WHERE status = ? ORDER BY id DESC LIMIT ?;",
                    (norm_status, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM gemini_handoffs ORDER BY id DESC LIMIT ?;",
                    (safe_limit,),
                ).fetchall()
            return [self._row_to_gemini_handoff(r) for r in rows]

    def link_gemini_handoff_report(
        self,
        handoff_id: int | str,
        report_target: str,
    ) -> dict[str, Any] | None:
        """Bind a report_target (e.g. gdoc:... or file:...) to an existing gemini_handoffs row."""
        raw_id = str(handoff_id).strip()
        if not raw_id.isdigit():
            raise ValueError("Handoff ID must be a positive integer.")
        cleaned_target = str(report_target or "").strip()
        if not cleaned_target:
            raise ValueError("report_target cannot be empty.")
        hid = int(raw_id)
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM gemini_handoffs WHERE id = ?;", (hid,)).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE gemini_handoffs SET report_target = ? WHERE id = ?;",
                (cleaned_target, hid),
            )
            updated = conn.execute("SELECT * FROM gemini_handoffs WHERE id = ?;", (hid,)).fetchone()
            assert updated is not None
            return self._row_to_gemini_handoff(updated)

    def mark_gemini_handoff_read(
        self,
        handoff_id: int,
        *,
        report_hash: str,
        read_at: str | None = None,
    ) -> dict[str, Any] | None:
        """Record last_read_at and last_report_hash for freshness & deduplication."""
        ts = str(read_at).strip() if read_at else self._now_tz_iso()
        cleaned_hash = str(report_hash or "").strip()
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM gemini_handoffs WHERE id = ?;", (int(handoff_id),)).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE gemini_handoffs SET last_read_at = ?, last_report_hash = ? WHERE id = ?;",
                (ts, cleaned_hash, int(handoff_id)),
            )
            updated = conn.execute(
                "SELECT * FROM gemini_handoffs WHERE id = ?;", (int(handoff_id),)
            ).fetchone()
            assert updated is not None
            return self._row_to_gemini_handoff(updated)

    def list_linked_gemini_handoffs(self, *, limit: int = 10) -> list[dict[str, Any]]:
        """List gemini_handoffs rows that have a non-empty report_target (newest first)."""
        safe_limit = max(1, min(100, int(limit)))
        with self._lock:
            conn = self._connect_unlocked()
            rows = conn.execute(
                "SELECT * FROM gemini_handoffs "
                "WHERE report_target IS NOT NULL AND TRIM(report_target) != '' "
                "ORDER BY id DESC LIMIT ?;",
                (safe_limit,),
            ).fetchall()
            return [self._row_to_gemini_handoff(r) for r in rows]

    # --- Letta-style Core Memory Blocks & Agent-S Episodic Memory ---

    def upsert_memory_block(
        self,
        name: str,
        content: str,
        *,
        max_chars: int = 600,
        source: str = "reflection",
    ) -> dict[str, Any]:
        """Create or update a named, bounded, secret-scrubbed core memory block."""
        from jarvis.core.redactor import redact_secrets

        norm_name = re.sub(r"[^a-z0-9_]+", "_", str(name or "").strip().lower()).strip("_")[:48]
        if not norm_name:
            raise ValueError("Memory block name cannot be empty.")
        cap = max(80, min(2000, int(max_chars)))
        scrubbed = redact_secrets(str(content or "").strip())[:cap]
        ts = self._now_tz_iso()
        src = str(source or "reflection").strip().lower()[:32] or "reflection"
        with self._write_tx() as conn:
            conn.execute(
                "INSERT INTO memory_blocks(name, content, max_chars, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET "
                "content = excluded.content, max_chars = excluded.max_chars, "
                "source = excluded.source, updated_at = excluded.updated_at;",
                (norm_name, scrubbed, cap, src, ts),
            )
            row = conn.execute("SELECT * FROM memory_blocks WHERE name = ?;", (norm_name,)).fetchone()
            assert row is not None
            return dict(row)

    def get_memory_block(self, name: str) -> dict[str, Any] | None:
        norm_name = re.sub(r"[^a-z0-9_]+", "_", str(name or "").strip().lower()).strip("_")[:48]
        if not norm_name:
            return None
        with self._lock:
            conn = self._connect_unlocked()
            row = conn.execute("SELECT * FROM memory_blocks WHERE name = ?;", (norm_name,)).fetchone()
            return dict(row) if row is not None else None

    def list_memory_blocks(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect_unlocked()
            rows = conn.execute("SELECT * FROM memory_blocks ORDER BY name ASC;").fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _row_to_episode(row: sqlite3.Row) -> dict[str, Any]:
        try:
            steps = json.loads(row["steps_json"] or "[]")
            if not isinstance(steps, list):
                steps = []
        except json.JSONDecodeError:
            steps = []
        return {
            "id": int(row["id"]),
            "goal": str(row["goal"]),
            "app_context": str(row["app_context"]),
            "steps": steps,
            "outcome": str(row["outcome"]),
            "lesson": str(row["lesson"]),
            "use_count": int(row["use_count"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def record_episode(
        self,
        goal: str,
        steps: list[Any],
        *,
        outcome: str = "success",
        lesson: str = "",
        app_context: str = "",
    ) -> dict[str, Any]:
        """Record (or increment use_count on duplicate) an Agent-S episodic workflow memory."""
        from jarvis.core.redactor import redact_secrets

        cleaned_goal = redact_secrets(" ".join(str(goal or "").split()))[:240]
        if not cleaned_goal:
            raise ValueError("Episode goal cannot be empty.")
        cleaned_ctx = redact_secrets(str(app_context or "").strip())[:120]
        cleaned_lesson = redact_secrets(" ".join(str(lesson or "").split()))[:400]
        norm_outcome = str(outcome or "success").strip().lower()
        if norm_outcome not in {"success", "failure", "partial"}:
            norm_outcome = "partial"

        safe_steps: list[str] = []
        for s in list(steps or [])[:12]:
            if isinstance(s, dict):
                safe_steps.append(redact_secrets(json.dumps(s, ensure_ascii=True))[:200])
            else:
                txt = redact_secrets(" ".join(str(s).split()))[:200]
                if txt:
                    safe_steps.append(txt)
        steps_json = json.dumps(safe_steps, ensure_ascii=True)
        ts = self._now_tz_iso()

        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT id, use_count FROM episodes WHERE LOWER(goal) = LOWER(?) AND steps_json = ? LIMIT 1;",
                (cleaned_goal, steps_json),
            ).fetchone()
            if existing is not None:
                eid = int(existing["id"])
                conn.execute(
                    "UPDATE episodes SET use_count = use_count + 1, outcome = ?, lesson = ?, updated_at = ? "
                    "WHERE id = ?;",
                    (norm_outcome, cleaned_lesson or "", ts, eid),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO episodes(goal, app_context, steps_json, outcome, lesson, use_count, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?, ?);",
                    (cleaned_goal, cleaned_ctx, steps_json, norm_outcome, cleaned_lesson, ts, ts),
                )
                eid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM episodes WHERE id = ?;", (eid,)).fetchone()
            assert row is not None
            return self._row_to_episode(row)

    def search_episodes(
        self,
        query: str = "",
        *,
        limit: int = 5,
        outcome: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve relevant episodic workflows via FTS5 (or newest first when query is empty)."""
        safe_limit = max(1, min(50, int(limit)))
        cleaned = str(query or "").strip()
        norm_outcome = str(outcome).strip().lower() if outcome else None

        with self._lock:
            conn = self._connect_unlocked()
            if not cleaned:
                if norm_outcome:
                    rows = conn.execute(
                        "SELECT * FROM episodes WHERE outcome = ? ORDER BY use_count DESC, id DESC LIMIT ?;",
                        (norm_outcome, safe_limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM episodes ORDER BY use_count DESC, id DESC LIMIT ?;",
                        (safe_limit,),
                    ).fetchall()
                return [self._row_to_episode(r) for r in rows]

            tokens = _TOKEN_RE.findall(cleaned.lower())[:8]
            if tokens:
                fts_q = " OR ".join(f'"{t}"' for t in tokens)
                try:
                    if norm_outcome:
                        rows = conn.execute(
                            "SELECT e.* FROM episodes e "
                            "JOIN episodes_fts f ON f.rowid = e.id "
                            "WHERE episodes_fts MATCH ? AND e.outcome = ? "
                            "ORDER BY bm25(episodes_fts), e.use_count DESC LIMIT ?;",
                            (fts_q, norm_outcome, safe_limit),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT e.* FROM episodes e "
                            "JOIN episodes_fts f ON f.rowid = e.id "
                            "WHERE episodes_fts MATCH ? "
                            "ORDER BY bm25(episodes_fts), e.use_count DESC LIMIT ?;",
                            (fts_q, safe_limit),
                        ).fetchall()
                    if rows:
                        return [self._row_to_episode(r) for r in rows]
                except sqlite3.OperationalError:
                    pass

            escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_pat = f"%{escaped}%"
            if norm_outcome:
                rows = conn.execute(
                    "SELECT * FROM episodes WHERE outcome = ? AND "
                    "(goal LIKE ? ESCAPE '\\' OR lesson LIKE ? ESCAPE '\\' OR app_context LIKE ? ESCAPE '\\') "
                    "ORDER BY use_count DESC, id DESC LIMIT ?;",
                    (norm_outcome, like_pat, like_pat, like_pat, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM episodes WHERE "
                    "(goal LIKE ? ESCAPE '\\' OR lesson LIKE ? ESCAPE '\\' OR app_context LIKE ? ESCAPE '\\') "
                    "ORDER BY use_count DESC, id DESC LIMIT ?;",
                    (like_pat, like_pat, like_pat, safe_limit),
                ).fetchall()
            return [self._row_to_episode(r) for r in rows]

    def build_brain_prompt_context(self, *, max_chars: int = 900) -> str:
        """Render a compact, bounded prompt block of Letta memory blocks + top learned episodes."""
        blocks = self.list_memory_blocks()
        episodes = self.search_episodes("", limit=3)
        parts: list[str] = []
        for blk in blocks:
            content = str(blk.get("content") or "").strip()
            if content:
                parts.append(f"[{blk['name']}] {content}")
        if episodes:
            ep_lines = []
            for ep in episodes:
                lesson = f" — {ep['lesson']}" if ep.get("lesson") else ""
                ep_lines.append(f"{ep['goal']} ({ep['outcome']}, x{ep['use_count']}){lesson}")
            parts.append("[learned_episodes] " + "; ".join(ep_lines))
        if not parts:
            return ""
        combined = " | ".join(parts)
        return combined[: max(120, int(max_chars))]

    # --- Approval-Gated Code Evolution Proposals (Phase 3) ---

    @staticmethod
    def _row_to_code_proposal(row: sqlite3.Row) -> dict[str, Any]:
        try:
            files = json.loads(row["files_json"] or "[]")
            if not isinstance(files, list):
                files = []
        except json.JSONDecodeError:
            files = []
        return {
            "id": int(row["id"]),
            "slug": str(row["slug"]),
            "branch_name": str(row["branch_name"]),
            "worktree_path": str(row["worktree_path"]),
            "goal": str(row["goal"]),
            "status": str(row["status"]),
            "approval_token": str(row["approval_token"]),
            "diff_summary": str(row["diff_summary"]),
            "files": files,
            "test_output": str(row["test_output"]),
            "evals_passed": bool(row["evals_passed"]),
            "error": str(row["error"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def create_code_proposal(
        self,
        *,
        slug: str,
        branch_name: str,
        worktree_path: str,
        goal: str,
        status: str = "drafting",
        diff_summary: str = "",
        files: list[str] | None = None,
        test_output: str = "",
        evals_passed: bool = False,
        error: str = "",
    ) -> dict[str, Any]:
        from jarvis.core.redactor import redact_secrets

        ts = self._now_tz_iso()
        token = secrets.token_urlsafe(18)
        with self._write_tx() as conn:
            cur = conn.execute(
                "INSERT INTO code_proposals("
                "slug, branch_name, worktree_path, goal, status, approval_token, "
                "diff_summary, files_json, test_output, evals_passed, error, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
                (
                    str(slug).strip()[:64],
                    str(branch_name).strip()[:120],
                    str(worktree_path).strip(),
                    redact_secrets(str(goal).strip())[:400],
                    str(status).strip().lower()[:32],
                    token,
                    redact_secrets(str(diff_summary).strip())[:4000],
                    json.dumps(list(files or []), ensure_ascii=True),
                    redact_secrets(str(test_output).strip())[:4000],
                    1 if evals_passed else 0,
                    redact_secrets(str(error).strip())[:1000],
                    ts,
                    ts,
                ),
            )
            pid = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM code_proposals WHERE id = ?;", (pid,)).fetchone()
            assert row is not None
            return self._row_to_code_proposal(row)

    def get_code_proposal(self, proposal_id: int | str) -> dict[str, Any] | None:
        raw = str(proposal_id or "").strip()
        if not raw.isdigit():
            return None
        with self._lock:
            conn = self._connect_unlocked()
            row = conn.execute("SELECT * FROM code_proposals WHERE id = ?;", (int(raw),)).fetchone()
            return self._row_to_code_proposal(row) if row is not None else None

    def list_code_proposals(
        self,
        *,
        status: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(50, int(limit)))
        with self._lock:
            conn = self._connect_unlocked()
            if status:
                rows = conn.execute(
                    "SELECT * FROM code_proposals WHERE status = ? ORDER BY id DESC LIMIT ?;",
                    (str(status).strip().lower(), safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM code_proposals ORDER BY id DESC LIMIT ?;",
                    (safe_limit,),
                ).fetchall()
            return [self._row_to_code_proposal(r) for r in rows]

    def update_code_proposal(
        self,
        proposal_id: int,
        *,
        status: str | None = None,
        diff_summary: str | None = None,
        files: list[str] | None = None,
        test_output: str | None = None,
        evals_passed: bool | None = None,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        from jarvis.core.redactor import redact_secrets

        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [self._now_tz_iso()]
        if status is not None:
            updates.append("status = ?")
            params.append(str(status).strip().lower()[:32])
        if diff_summary is not None:
            updates.append("diff_summary = ?")
            params.append(redact_secrets(str(diff_summary).strip())[:4000])
        if files is not None:
            updates.append("files_json = ?")
            params.append(json.dumps(list(files), ensure_ascii=True))
        if test_output is not None:
            updates.append("test_output = ?")
            params.append(redact_secrets(str(test_output).strip())[:4000])
        if evals_passed is not None:
            updates.append("evals_passed = ?")
            params.append(1 if evals_passed else 0)
        if error is not None:
            updates.append("error = ?")
            params.append(redact_secrets(str(error).strip())[:1000])

        params.append(int(proposal_id))
        with self._write_tx() as conn:
            conn.execute(f"UPDATE code_proposals SET {', '.join(updates)} WHERE id = ?;", params)
            row = conn.execute("SELECT * FROM code_proposals WHERE id = ?;", (int(proposal_id),)).fetchone()
            return self._row_to_code_proposal(row) if row is not None else None

    def claim_code_proposal_approval(
        self,
        proposal_id: int | str,
        *,
        approval_token: str | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Atomically transition a verified pending_approval proposal to merging (single-use claim)."""
        raw = str(proposal_id or "").strip()
        if not raw.isdigit():
            return False, "Proposal ID must be a positive integer.", None
        pid = int(raw)
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM code_proposals WHERE id = ?;", (pid,)).fetchone()
            if row is None:
                return False, f"Code proposal #{pid} was not found.", None
            prop = self._row_to_code_proposal(row)
            if prop["status"] != "pending_approval":
                return False, f"Code proposal #{pid} cannot be approved (status={prop['status']}).", prop
            if not prop["evals_passed"]:
                return False, f"Code proposal #{pid} did not pass unittest + evals.py gate; merge blocked.", prop
            if approval_token is not None and approval_token != prop["approval_token"]:
                return False, "Invalid approval token for code proposal.", prop
            conn.execute(
                "UPDATE code_proposals SET status = 'merging', updated_at = ? WHERE id = ?;",
                (self._now_tz_iso(), pid),
            )
            updated = conn.execute("SELECT * FROM code_proposals WHERE id = ?;", (pid,)).fetchone()
            assert updated is not None
            return True, "Claimed approval.", self._row_to_code_proposal(updated)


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
