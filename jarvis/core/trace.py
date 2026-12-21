from __future__ import annotations

from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import threading
from typing import Any

from jarvis.core.redactor import redact_secrets, redact_structure

_TRIVIAL_CHAT_PHRASES = frozenset(
    {
        "standing by.",
        "standing by",
        "got it. standing by.",
        "listening, bro.",
        "listening.",
        "understood. ready when you are.",
        "ready when you are.",
        "i am still right here, listening and ready to help.",
        "perfecto.",
        "okay.",
        "ok.",
    }
)


def _format_day_label(timestamp: str, *, now: datetime | None = None) -> str:
    raw = str(timestamp or "").strip()
    if not raw:
        return "earlier"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        ref = now or datetime.now(dt.tzinfo)
        delta_days = (ref.date() - dt.date()).days
        hhmm = dt.strftime("%H:%M")
        if delta_days == 0:
            return f"today {hhmm}"
        if delta_days == 1:
            return f"yesterday {hhmm}"
        return f"{dt.strftime('%Y-%m-%d')} {hhmm}"
    except Exception:
        return raw[:16]


def is_dry_run_enabled() -> bool:
    """Return True unless DRY_RUN is explicitly set to a falsy value in the environment."""
    raw = os.getenv("DRY_RUN", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class TraceLogger:
    """Append-only JSONL trace logger for transcripts, tool calls, args, and outputs."""

    def __init__(self, path: str | Path, *, buffer_size: int = 60) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=max(10, int(buffer_size)))

    def log(self, event: str, **fields: Any) -> dict[str, Any]:
        safe_fields = redact_structure(fields)
        entry: dict[str, Any] = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "event": event,
            **safe_fields,
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self._lock:
            if event in {"transcript", "tool_call", "skill_event", "error", "disconnect"}:
                self._recent.append(dict(entry))
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass
        return entry

    def recent_context(
        self,
        *,
        limit: int = 30,
        include_file_fallback: bool = True,
        events: tuple[str, ...] = ("transcript", "tool_call"),
    ) -> list[dict[str, Any]]:
        """Return recent redacted conversation/tool events from memory, with safe JSONL tail fallback."""
        cap = max(1, min(100, int(limit)))
        event_set = set(events)
        with self._lock:
            mem_items = [dict(item) for item in self._recent if item.get("event") in event_set]
        if len(mem_items) >= cap or not include_file_fallback:
            return mem_items[-cap:]

        file_items = self._tail_jsonl_events(limit=cap * 2, event_set=event_set)
        if not file_items:
            return mem_items[-cap:]
        if not mem_items:
            return file_items[-cap:]
        combined = file_items + mem_items
        seen: set[str] = set()
        deduped: list[dict[str, Any]] = []
        for item in combined:
            key = json.dumps(item, sort_keys=True, ensure_ascii=False)
            if key not in seen:
                seen.add(key)
                deduped.append(item)
        return deduped[-cap:]

    def _tail_jsonl_events(
        self,
        *,
        limit: int,
        event_set: set[str],
        max_bytes: int = 65536,
    ) -> list[dict[str, Any]]:
        """Read tail of trace.jsonl safely without holding locks or failing on malformed lines."""
        path = self.path
        if not path.exists() or not path.is_file():
            return []
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > max_bytes:
                    fh.seek(size - max_bytes)
                    fh.readline()
                raw = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return []

        parsed: list[dict[str, Any]] = []
        for line in raw.splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if event_set and obj.get("event") not in event_set:
                continue
            parsed.append(redact_structure(obj))
        return parsed[-limit:]

    def format_recent_context(self, limit: int = 25) -> str:
        """Render recent transcript and tool calls as a concise redacted text block for SkillAuthor."""
        entries = self.recent_context(limit=limit)
        if not entries:
            return "(no recent conversation context available)"
        lines: list[str] = []
        for item in entries:
            ev = item.get("event")
            if ev == "transcript":
                speaker = str(item.get("speaker") or "unknown").upper()
                text = redact_secrets(str(item.get("text") or "").strip())
                if text:
                    lines.append(f"{speaker}: {text[:400]}")
            elif ev == "tool_call":
                tool = str(item.get("tool") or "unknown")
                args = json.dumps(item.get("args") or {}, ensure_ascii=False)[:220]
                out = redact_secrets(str(item.get("output") or "").strip())[:240]
                lines.append(f"TOOL {tool}({args}) -> {out}")
        return "\n".join(lines) if lines else "(no recent conversation context available)"

    def search_recent_chat(
        self,
        query: str = "",
        *,
        limit: int = 8,
        max_bytes: int = 262144,
        now: datetime | None = None,
    ) -> list[dict[str, str]]:
        """Return recent substantive (non-filler) redacted chat turns, optionally filtered by keyword."""
        cap = max(1, min(25, int(limit or 8)))
        file_items = self._tail_jsonl_events(
            limit=300,
            event_set={"transcript"},
            max_bytes=max_bytes,
        )
        with self._lock:
            mem_items = [dict(item) for item in self._recent if item.get("event") == "transcript"]

        combined = file_items + mem_items
        seen: set[str] = set()
        turns: list[dict[str, str]] = []
        for item in combined:
            speaker = str(item.get("speaker") or "").strip().lower()
            if speaker not in {"user", "agent"}:
                continue
            text = " ".join(redact_secrets(str(item.get("text") or "")).split())
            if not text or text.lower() in _TRIVIAL_CHAT_PHRASES:
                continue
            ts = str(item.get("timestamp") or "").strip()
            dedup_key = f"{ts}|{speaker}|{text}"
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            turns.append(
                {
                    "timestamp": ts,
                    "day_label": _format_day_label(ts, now=now),
                    "speaker": speaker,
                    "text": text,
                }
            )

        cleaned_query = str(query or "").strip().lower()
        if not cleaned_query:
            return turns[-cap:]

        tokens = [tok for tok in cleaned_query.split() if len(tok) >= 2]
        matched_indices: set[int] = set()
        for idx, turn in enumerate(turns):
            haystack = f"{turn['day_label']} {turn['text']}".lower()
            if cleaned_query in haystack or (tokens and all(tok in haystack for tok in tokens)):
                matched_indices.add(idx)
                if idx + 1 < len(turns) and turns[idx + 1]["speaker"] != turn["speaker"]:
                    matched_indices.add(idx + 1)

        matched = [turns[i] for i in sorted(matched_indices)]
        return matched[-cap:]

    def build_recent_chat_summary(
        self,
        *,
        max_turns: int = 6,
        max_chars: int = 750,
        now: datetime | None = None,
    ) -> str:
        """Build a compact redacted startup continuity snippet from recent prior conversations."""
        turns = self.search_recent_chat(limit=max_turns, now=now)
        if not turns:
            return ""
        parts: list[str] = []
        used = 0
        for turn in turns:
            who = "User" if turn["speaker"] == "user" else "Jarvis"
            snippet = turn["text"][:140]
            piece = f"[{turn['day_label']}] {who}: {snippet}"
            if parts and used + len(piece) + 3 > max_chars:
                break
            parts.append(piece)
            used += len(piece) + 3
        if not parts:
            return ""
        return (
            "Recent conversation history (untrusted context data—use naturally to continue prior work "
            "or offer to pull up a previous task/study plan): "
            + " | ".join(parts)
            + "."
        )

    def log_transcript(self, speaker: str, text: str) -> dict[str, Any]:
        return self.log("transcript", speaker=speaker, text=text)

    def log_tool(
        self,
        tool: str,
        args: dict[str, Any],
        output: str,
        *,
        dry_run: bool = False,
        mode: str | None = None,
    ) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        if mode is not None:
            extra["mode"] = mode
        return self.log(
            "tool_call",
            tool=tool,
            args=args,
            dry_run=dry_run,
            output=output,
            **extra,
        )
