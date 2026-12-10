from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import threading
from typing import Any, Callable

from jarvis.core.redactor import redact_secrets


@dataclass(frozen=True)
class BackgroundNotification:
    source: str  # "skill" | "task_plan" | "system"
    message: str
    status: str = "ready"
    timestamp: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "source": self.source,
            "message": self.message,
            "status": self.status,
            "timestamp": self.timestamp,
        }


class NotificationCenter:
    """Thread-safe queue for non-interrupting background completion notices (skills, deep tasks, docs)."""

    def __init__(
        self,
        *,
        max_items: int = 20,
        on_notify: Callable[[BackgroundNotification], None] | None = None,
    ) -> None:
        self._queue: deque[BackgroundNotification] = deque(maxlen=max(5, int(max_items)))
        self._lock = threading.Lock()
        self._on_notify = on_notify

    def push(self, *, source: str, message: str, status: str = "ready") -> BackgroundNotification:
        clean_msg = redact_secrets(str(message or "").strip())
        note = BackgroundNotification(
            source=str(source or "system").strip().lower(),
            message=clean_msg,
            status=str(status or "ready").strip().lower(),
            timestamp=datetime.now().isoformat(timespec="seconds"),
        )
        with self._lock:
            self._queue.append(note)
        if self._on_notify is not None:
            try:
                self._on_notify(note)
            except Exception:
                pass
        return note

    def peek(self) -> list[BackgroundNotification]:
        with self._lock:
            return list(self._queue)

    def drain(self, *, limit: int = 5) -> list[BackgroundNotification]:
        cap = max(1, int(limit))
        drained: list[BackgroundNotification] = []
        with self._lock:
            while self._queue and len(drained) < cap:
                drained.append(self._queue.popleft())
        return drained

    def drain_formatted(self, *, limit: int = 5) -> str:
        items = self.drain(limit=limit)
        if not items:
            return ""
        joined = " | ".join(item.message for item in items if item.message)
        return f"[Background updates] {joined}" if joined else ""
