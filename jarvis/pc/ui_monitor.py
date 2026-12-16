"""Continuous local Windows UI Awareness monitor (0 cloud API calls, <50ms UIA snapshots).

Watches the active foreground window and maintains a bounded in-memory snapshot of
visible interactive UI Automation (UIA) controls so `screen_cursor` can resolve targets
locally without burning Gemini Vision quota (429). Sensitive windows (password managers,
incognito, `.env`) are automatically excluded.
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any, Callable

from jarvis.pc.uia_locator import (
    UIAElementSnapshot,
    collect_uia_elements,
    score_and_match_elements,
)
from jarvis.pc.vision_tools import (
    _is_sensitive_screen_context,
    format_active_window_context,
    get_active_window_info,
)

DEFAULT_POLL_INTERVAL_SECS = 1.0
DEFAULT_SNAPSHOT_TTL_SECS = 3.5
DEFAULT_MAX_CACHED_ELEMENTS = 140


@dataclass(frozen=True)
class LocalUISnapshot:
    window_title: str
    window_process: str
    app_hint: str
    elements: tuple[UIAElementSnapshot, ...]
    captured_at: float
    sensitive_skipped: bool = False


class LocalUIAObserver:
    """Thread-safe continuous local Windows UIA observer (0 network/API calls)."""

    def __init__(
        self,
        *,
        window_reader: Callable[[], dict[str, str]] | None = None,
        element_collector: Callable[..., list[UIAElementSnapshot]] | None = None,
        clock: Callable[[], float] | None = None,
        poll_interval_secs: float = DEFAULT_POLL_INTERVAL_SECS,
        snapshot_ttl_secs: float = DEFAULT_SNAPSHOT_TTL_SECS,
        max_elements: int = DEFAULT_MAX_CACHED_ELEMENTS,
    ) -> None:
        self._window_reader = window_reader or get_active_window_info
        self._element_collector = element_collector or collect_uia_elements
        self._clock = clock or time.monotonic
        self._poll_interval = max(0.25, float(poll_interval_secs))
        self._ttl_secs = max(0.5, float(snapshot_ttl_secs))
        self._max_elements = max(20, int(max_elements))

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._snapshot: LocalUISnapshot | None = None
        self._last_window_sig: tuple[str, str] = ("", "")

    def refresh_now(self, *, force: bool = False) -> LocalUISnapshot:
        """Refresh the local UIA snapshot if foreground window changed or TTL expired."""
        now = self._clock()
        try:
            win = self._window_reader() or {}
        except Exception:
            win = {}
        title = str(win.get("title") or "").strip()
        process = str(win.get("process") or "").strip()
        app_hint = str(win.get("app_hint") or "").strip()
        sig = (process.lower(), title)

        with self._lock:
            existing = self._snapshot
            if (
                not force
                and existing is not None
                and sig == self._last_window_sig
                and (now - existing.captured_at) < self._ttl_secs
            ):
                return existing

        ctx_str = format_active_window_context(win)
        if _is_sensitive_screen_context(ctx_str):
            snap = LocalUISnapshot(
                window_title="",
                window_process="",
                app_hint="",
                elements=(),
                captured_at=now,
                sensitive_skipped=True,
            )
            with self._lock:
                self._snapshot = snap
                self._last_window_sig = sig
            return snap

        try:
            elems = list(self._element_collector(max_elements=self._max_elements) or [])
        except Exception:
            elems = []

        snap = LocalUISnapshot(
            window_title=title,
            window_process=process,
            app_hint=app_hint,
            elements=tuple(elems[: self._max_elements]),
            captured_at=now,
            sensitive_skipped=False,
        )
        with self._lock:
            self._snapshot = snap
            self._last_window_sig = sig
        return snap

    def get_snapshot(self, *, refresh_if_stale: bool = True) -> LocalUISnapshot | None:
        now = self._clock()
        with self._lock:
            snap = self._snapshot
        if snap is not None and (now - snap.captured_at) < self._ttl_secs:
            return snap
        if refresh_if_stale:
            return self.refresh_now(force=False)
        return snap

    def find_cached_target(self, target: str) -> dict[str, Any] | None:
        """Attempt instant local UIA resolution from the cached snapshot (0 API calls)."""
        cleaned = str(target or "").strip()
        if not cleaned:
            return None
        snap = self.get_snapshot(refresh_if_stale=False)
        if snap is None or snap.sensitive_skipped or not snap.elements:
            return None
        res = score_and_match_elements(cleaned, list(snap.elements))
        if isinstance(res, dict) and str(res.get("status") or "").lower() in {"found", "ambiguous"}:
            res = dict(res)
            res["locator"] = "uia_cache"
            return res
        return None

    def start(self) -> None:
        """Start the lightweight background local UIA observer thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="jarvis-local-uia-observer",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 1.5) -> None:
        self._stop_event.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.refresh_now(force=False)
            except Exception:
                pass
            self._stop_event.wait(timeout=self._poll_interval)


_DEFAULT_OBSERVER_LOCK = threading.Lock()
_DEFAULT_OBSERVER: LocalUIAObserver | None = None


def get_default_ui_observer() -> LocalUIAObserver:
    """Return process-wide LocalUIAObserver singleton."""
    global _DEFAULT_OBSERVER
    with _DEFAULT_OBSERVER_LOCK:
        if _DEFAULT_OBSERVER is None:
            _DEFAULT_OBSERVER = LocalUIAObserver()
        return _DEFAULT_OBSERVER


__all__ = [
    "LocalUISnapshot",
    "LocalUIAObserver",
    "get_default_ui_observer",
]
