from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import threading
from typing import Any


def is_dry_run_enabled() -> bool:
    """Return True unless DRY_RUN is explicitly set to a falsy value in the environment."""
    raw = os.getenv("DRY_RUN", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class TraceLogger:
    """Append-only JSONL trace logger for transcripts, tool calls, args, and outputs."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def log(self, event: str, **fields: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "event": event,
            **fields,
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return entry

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
