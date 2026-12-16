"""Standby wake-word detection, global Win32 hotkey, and inactivity watchdog for Jarvis.

Provides:
- Phrase matchers for wake and sleep phrases (case-insensitive, punctuation-tolerant).
- ``Win32HotkeyWatcher``: pure Win32 ctypes global hotkey (``Ctrl+Alt+J``) running
  ``RegisterHotKey`` + ``GetMessageW`` on a dedicated daemon thread with clean
  ``PostThreadMessageW(thread_id, WM_QUIT, 0, 0)`` shutdown and ``UnregisterHotKey``.
- ``VadGeminiWakeDetector``: 16 kHz mono ``sounddevice`` capture with pure-Python
  int16 RMS energy VAD (zero API calls during silence) and short-clip WAV
  verification via ``gemini-3.5-flash-lite`` (or an injectable offline classifier),
  guarded by a >=3s cooldown, per-minute call cap, and exponential 429 backoff.
- ``PorcupineWakeDetector``: strictly optional lazy-imported Porcupine detector.
- ``wait_for_wake``: parallel voice + hotkey standby listener that always releases
  the microphone stream before returning ``"voice"`` or ``"hotkey"``.
- ``InactivityWatchdog``: thread-safe inactivity timer with ``touch()``, ``pause()``,
  ``resume()``, and ``paused()`` context manager for active tool calls.
"""

from __future__ import annotations

import array
import base64
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
import ctypes
import importlib.util
import io
import math
import os
import re
import struct
import sys
import threading
import time
from typing import Any
import wave

import requests

if sys.platform == "win32":
    from ctypes import wintypes
else:  # pragma: no cover - non-Windows fallback stubs
    wintypes = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Wake & Sleep Phrase Constants / Matchers
# ---------------------------------------------------------------------------

DEFAULT_WAKE_PHRASES: tuple[str, ...] = (
    "hey jarvis",
    "hey jarvis wake up",
    "jarvis wake up",
    "open jarvis mode",
)

DEFAULT_SLEEP_PHRASES: tuple[str, ...] = (
    "go to sleep",
    "jarvis sleep",
    "standby",
    "standby mode",
    "jarvis standby",
    "that's all jarvis",
    "sleep mode",
)

DEFAULT_STOP_PHRASES: tuple[str, ...] = (
    "stop jarvis",
    "stop the jarvis",
    "jarvis stop",
    "end jarvis",
    "jarvis end",
    "shut down jarvis",
    "shutdown jarvis",
    "turn off jarvis",
    "jarvis offline",
    "go offline",
    "exit jarvis",
    "quit jarvis",
)

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _normalize_phrase(text: str) -> str:
    """Lowercase text and normalize away punctuation/apostrophes for tolerant matching."""
    if not text:
        return ""
    cleaned = text.lower().replace("\u2019", "'").replace("\u2018", "'").replace("'", "")
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned).strip()
    return cleaned


def _matches_any_phrase(text: str, phrases: Sequence[str]) -> bool:
    norm_text = _normalize_phrase(text)
    if not norm_text:
        return False
    padded_text = f" {norm_text} "
    for phrase in phrases:
        norm_phrase = _normalize_phrase(phrase)
        if norm_phrase and f" {norm_phrase} " in padded_text:
            return True
    return False


def matches_wake_phrase(
    text: str,
    phrases: Sequence[str] = DEFAULT_WAKE_PHRASES,
) -> bool:
    """Return True if *text* contains any configured wake phrase."""
    return _matches_any_phrase(text, phrases)


def matches_sleep_phrase(
    text: str,
    phrases: Sequence[str] = DEFAULT_SLEEP_PHRASES,
) -> bool:
    """Return True if *text* contains any configured standby/sleep phrase."""
    return _matches_any_phrase(text, phrases)


def matches_stop_phrase(
    text: str,
    phrases: Sequence[str] = DEFAULT_STOP_PHRASES,
) -> bool:
    """Return True if *text* contains any configured full shutdown/stop phrase."""
    return _matches_any_phrase(text, phrases)


# ---------------------------------------------------------------------------
# Win32 Global Hotkey Watcher (Ctrl+Alt+J)
# ---------------------------------------------------------------------------

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

VK_J = 0x4A
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
PM_NOREMOVE = 0x0000

DEFAULT_HOTKEY_ID = 1
DEFAULT_HOTKEY_MODIFIERS = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
DEFAULT_HOTKEY_VK = VK_J


if wintypes is not None:
    _MSG_TYPE = wintypes.MSG
else:  # pragma: no cover - non-Windows fallback struct

    class _FallbackMSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("message", ctypes.c_uint),
            ("wParam", ctypes.c_size_t),
            ("lParam", ctypes.c_ssize_t),
            ("time", ctypes.c_uint),
            ("pt_x", ctypes.c_long),
            ("pt_y", ctypes.c_long),
        ]

    _MSG_TYPE = _FallbackMSG  # type: ignore[assignment]


def _configure_win32_apis(user32: Any, kernel32: Any) -> None:
    """Declare explicit .argtypes and .restype on all Win32 hotkey functions."""
    hwnd_t = wintypes.HWND if wintypes is not None else ctypes.c_void_p
    uint_t = wintypes.UINT if wintypes is not None else ctypes.c_uint
    bool_t = wintypes.BOOL if wintypes is not None else ctypes.c_int
    dword_t = wintypes.DWORD if wintypes is not None else ctypes.c_uint32
    wparam_t = wintypes.WPARAM if wintypes is not None else ctypes.c_size_t
    lparam_t = wintypes.LPARAM if wintypes is not None else ctypes.c_ssize_t

    user32.RegisterHotKey.argtypes = [hwnd_t, ctypes.c_int, uint_t, uint_t]
    user32.RegisterHotKey.restype = bool_t

    user32.UnregisterHotKey.argtypes = [hwnd_t, ctypes.c_int]
    user32.UnregisterHotKey.restype = bool_t

    user32.GetMessageW.argtypes = [
        ctypes.POINTER(_MSG_TYPE),
        hwnd_t,
        uint_t,
        uint_t,
    ]
    user32.GetMessageW.restype = ctypes.c_int

    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(_MSG_TYPE),
        hwnd_t,
        uint_t,
        uint_t,
        uint_t,
    ]
    user32.PeekMessageW.restype = bool_t

    user32.PostThreadMessageW.argtypes = [dword_t, uint_t, wparam_t, lparam_t]
    user32.PostThreadMessageW.restype = bool_t

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = dword_t


def _load_default_win32_apis() -> tuple[Any, Any] | tuple[None, None]:
    if sys.platform != "win32":
        return None, None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _configure_win32_apis(user32, kernel32)
    return user32, kernel32


class Win32HotkeyWatcher:
    """Thread-safe Win32 global hotkey watcher (default: Ctrl+Alt+J).

    ``RegisterHotKey`` is called inside the same daemon thread that pumps
    ``PeekMessageW`` / ``GetMessageW``. Calling ``stop()`` posts ``WM_QUIT`` to
    that thread via ``PostThreadMessageW``, and the thread's ``finally`` block
    always calls ``UnregisterHotKey``.
    """

    def __init__(
        self,
        on_hotkey: Callable[[], None] | None = None,
        *,
        hotkey_id: int = DEFAULT_HOTKEY_ID,
        modifiers: int = DEFAULT_HOTKEY_MODIFIERS,
        vk: int = DEFAULT_HOTKEY_VK,
        user32: Any | None = None,
        kernel32: Any | None = None,
    ) -> None:
        self._on_hotkey = on_hotkey
        self.hotkey_id = int(hotkey_id)
        self.modifiers = int(modifiers)
        self.vk = int(vk)
        self._user32 = user32
        self._kernel32 = kernel32
        if self._user32 is not None and self._kernel32 is not None:
            _configure_win32_apis(self._user32, self._kernel32)

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready_event = threading.Event()
        self._stop_event = threading.Event()
        self._registered = False

    @property
    def thread_id(self) -> int | None:
        with self._lock:
            return self._thread_id

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def _ensure_apis(self) -> tuple[Any, Any] | tuple[None, None]:
        if self._user32 is not None and self._kernel32 is not None:
            return self._user32, self._kernel32
        user32, kernel32 = _load_default_win32_apis()
        self._user32 = user32
        self._kernel32 = kernel32
        return user32, kernel32

    def start(self, *, ready_timeout: float = 2.0) -> bool:
        """Start the hotkey daemon thread and wait until hotkey registration completes."""
        user32, kernel32 = self._ensure_apis()
        if user32 is None or kernel32 is None:
            return False

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._registered
            self._ready_event.clear()
            self._stop_event.clear()
            self._registered = False
            self._thread_id = None
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(user32, kernel32),
                name="jarvis-hotkey-watcher",
                daemon=True,
            )
            self._thread.start()

        self._ready_event.wait(timeout=ready_timeout)
        with self._lock:
            return self._registered

    def _run_loop(self, user32: Any, kernel32: Any) -> None:
        msg = _MSG_TYPE()
        registered = False
        try:
            tid = int(kernel32.GetCurrentThreadId())
            with self._lock:
                self._thread_id = tid

            # Force creation of this thread's Win32 message queue before signaling ready
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_NOREMOVE)

            registered = bool(
                user32.RegisterHotKey(None, self.hotkey_id, self.modifiers, self.vk)
            )
            with self._lock:
                self._registered = registered
            self._ready_event.set()

            if not registered:
                return

            while not self._stop_event.is_set():
                result = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if result <= 0:
                    # 0 == WM_QUIT, -1 == Win32 error
                    break
                if int(msg.message) == WM_HOTKEY and int(msg.wParam) == self.hotkey_id:
                    cb = self._on_hotkey
                    if cb is not None:
                        try:
                            cb()
                        except Exception:
                            pass
        finally:
            if not self._ready_event.is_set():
                self._ready_event.set()
            if registered:
                try:
                    user32.UnregisterHotKey(None, self.hotkey_id)
                except Exception:
                    pass
            with self._lock:
                self._registered = False

    def stop(self, *, timeout: float = 2.0) -> None:
        """Signal the hotkey thread to exit via WM_QUIT and wait for cleanup."""
        self._stop_event.set()
        with self._lock:
            tid = self._thread_id
            thread = self._thread
            user32 = self._user32

        if tid is not None and user32 is not None:
            try:
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

        with self._lock:
            self._thread = None
            self._thread_id = None
            self._registered = False

    def __enter__(self) -> Win32HotkeyWatcher:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# VAD + Gemini Flash-Lite Wake Detector
# ---------------------------------------------------------------------------

GEMINI_WAKE_MODEL = "gemini-3.5-flash-lite"
DEFAULT_SAMPLE_RATE = 16000
MIN_GEMINI_CALL_INTERVAL_SECS = 3.0


class GeminiRateLimitError(RuntimeError):
    """Raised when the Gemini wake-word classifier hits HTTP 429."""

    status_code = 429


def compute_pcm16_rms(pcm_bytes: bytes) -> float:
    """Compute pure-Python RMS amplitude for little-endian 16-bit signed mono PCM."""
    usable_len = (len(pcm_bytes) // 2) * 2
    if usable_len <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable_len])
    if sys.byteorder != "little":  # pragma: no cover
        samples.byteswap()
    mean_sq = sum(s * s for s in samples) / len(samples)
    return math.sqrt(mean_sq)


def encode_pcm16_wav(pcm_bytes: bytes, *, sample_rate: int = DEFAULT_SAMPLE_RATE) -> bytes:
    """Wrap raw 16-bit mono PCM bytes in an in-memory RIFF/WAVE buffer."""
    usable_len = (len(pcm_bytes) // 2) * 2
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes[:usable_len])
    return buf.getvalue()


def _is_rate_limit_error(exc: Exception) -> bool:
    if isinstance(exc, GeminiRateLimitError):
        return True
    if getattr(exc, "status_code", None) == 429:
        return True
    resp = getattr(exc, "response", None)
    if getattr(resp, "status_code", None) == 429:
        return True
    return "429" in str(exc)


def _classify_wav_with_gemini(
    wav_bytes: bytes,
    *,
    api_key: str | None = None,
    model: str | None = None,
    wake_phrases: Sequence[str] = DEFAULT_WAKE_PHRASES,
    timeout: float = 8.0,
) -> bool:
    """Verify whether a short WAV clip contains a wake phrase using Gemini."""
    key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        return False

    resolved_model = (
        (model or os.getenv("GEMINI_WAKE_MODEL") or "").strip() or GEMINI_WAKE_MODEL
    )
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{resolved_model}:generateContent"
    )
    phrases_str = ", ".join(f'"{p}"' for p in wake_phrases)
    prompt = (
        f"Listen to this short audio clip. Did the speaker clearly say one of these "
        f"wake phrases: {phrases_str}? Reply with ONLY YES or NO."
    )
    payload: dict[str, Any] = {
        "contents": [
            {
                "parts": [
                    {
                        "inline_data": {
                            "mime_type": "audio/wav",
                            "data": base64.b64encode(wav_bytes).decode("ascii"),
                        }
                    },
                    {"text": prompt},
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": 16,
        },
    }

    resp = requests.post(
        endpoint,
        headers={
            "Content-Type": "application/json",
            "X-goog-api-key": key,
        },
        json=payload,
        timeout=timeout,
    )
    if resp.status_code == 429:
        raise GeminiRateLimitError("Gemini wake classifier rate limited (HTTP 429)")
    resp.raise_for_status()

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        return False
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = " ".join(str(p.get("text", "")).strip() for p in parts if p.get("text")).strip()
    if not text:
        return False
    upper = text.upper()
    if upper.startswith("YES"):
        return True
    return matches_wake_phrase(text, wake_phrases)


class VadGeminiWakeDetector:
    """Energy-VAD + Gemini Flash-Lite wake-word detector with strict quota guards.

    Quota protections:
    - Zero API calls during silence (pure-Python int16 RMS gate).
    - Minimum cooldown >= 3.0s between Gemini calls (``min_call_interval_secs``).
    - Sliding-window per-minute call cap (``max_calls_per_minute``).
    - Automatic exponential backoff on HTTP 429 (30s -> 60s -> 120s).
    """

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        chunk_duration_secs: float = 0.1,
        rms_threshold: float = 500.0,
        min_speech_secs: float = 0.3,
        max_clip_secs: float = 2.5,
        silence_end_secs: float = 0.4,
        pre_roll_chunks: int = 3,
        min_call_interval_secs: float = MIN_GEMINI_CALL_INTERVAL_SECS,
        max_calls_per_minute: int = 10,
        backoff_base_secs: float = 30.0,
        backoff_max_secs: float = 120.0,
        wake_phrases: Sequence[str] = DEFAULT_WAKE_PHRASES,
        api_key: str | None = None,
        model: str | None = None,
        classifier: Callable[[bytes], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
        stream_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.chunk_duration_secs = float(chunk_duration_secs)
        self.chunk_frames = max(160, int(round(self.sample_rate * self.chunk_duration_secs)))
        self.rms_threshold = float(rms_threshold)
        self.min_speech_secs = float(min_speech_secs)
        self.max_clip_secs = float(max_clip_secs)
        self.silence_end_secs = float(silence_end_secs)
        self.pre_roll_chunks = max(0, int(pre_roll_chunks))

        # Enforce hard floor of >= 3.0s between wake-check API calls
        self.min_call_interval_secs = max(
            MIN_GEMINI_CALL_INTERVAL_SECS, float(min_call_interval_secs)
        )
        self.max_calls_per_minute = max(1, int(max_calls_per_minute))
        self.backoff_base_secs = max(1.0, float(backoff_base_secs))
        self.backoff_max_secs = max(self.backoff_base_secs, float(backoff_max_secs))

        self.wake_phrases = tuple(wake_phrases)
        self._api_key = api_key
        self._model = model
        self._classifier = classifier
        self._clock = clock
        self._stream_factory = stream_factory

        # VAD buffering state
        self._pre_roll: deque[bytes] = deque(maxlen=self.pre_roll_chunks)
        self._in_speech = False
        self._speech_buffer: list[bytes] = []
        self._speech_bytes = 0
        self._silence_bytes = 0

        # Quota guard state
        self._last_call_ts: float | None = None
        self._call_timestamps: deque[float] = deque()
        self._consecutive_429 = 0
        self._backoff_until: float = 0.0

        # Thread / stream lifecycle
        self._thread: threading.Thread | None = None
        self._local_stop = threading.Event()

    @property
    def backoff_until(self) -> float:
        return self._backoff_until

    @property
    def consecutive_429(self) -> int:
        return self._consecutive_429

    def _can_call_classifier(self, now: float) -> bool:
        if now < self._backoff_until:
            return False
        if (
            self._last_call_ts is not None
            and (now - self._last_call_ts) < self.min_call_interval_secs
        ):
            return False
        cutoff = now - 60.0
        while self._call_timestamps and self._call_timestamps[0] <= cutoff:
            self._call_timestamps.popleft()
        if len(self._call_timestamps) >= self.max_calls_per_minute:
            return False
        return True

    def _verify_clip(self, wav_bytes: bytes) -> bool:
        now = self._clock()
        if not self._can_call_classifier(now):
            return False

        self._last_call_ts = now
        self._call_timestamps.append(now)

        try:
            if self._classifier is not None:
                matched = bool(self._classifier(wav_bytes))
            else:
                matched = _classify_wav_with_gemini(
                    wav_bytes,
                    api_key=self._api_key,
                    model=self._model,
                    wake_phrases=self.wake_phrases,
                )
        except Exception as exc:
            if _is_rate_limit_error(exc):
                delay = min(
                    self.backoff_max_secs,
                    self.backoff_base_secs * (2 ** self._consecutive_429),
                )
                self._consecutive_429 += 1
                self._backoff_until = now + delay
            return False

        self._consecutive_429 = 0
        return matched

    def reset_vad(self) -> None:
        self._pre_roll.clear()
        self._in_speech = False
        self._speech_buffer.clear()
        self._speech_bytes = 0
        self._silence_bytes = 0

    def process_chunk(self, pcm_bytes: bytes) -> bool:
        """Process one 16-bit mono PCM chunk. Returns True if wake phrase verified."""
        if not pcm_bytes:
            return False

        rms = compute_pcm16_rms(pcm_bytes)
        bytes_per_sec = self.sample_rate * 2

        if not self._in_speech:
            if rms >= self.rms_threshold:
                self._in_speech = True
                self._speech_buffer = list(self._pre_roll)
                self._speech_buffer.append(pcm_bytes)
                self._speech_bytes = len(pcm_bytes)
                self._silence_bytes = 0
            else:
                if self.pre_roll_chunks > 0:
                    self._pre_roll.append(pcm_bytes)
                return False
        else:
            self._speech_buffer.append(pcm_bytes)
            if rms >= self.rms_threshold:
                self._speech_bytes += len(pcm_bytes)
                self._silence_bytes = 0
            else:
                self._silence_bytes += len(pcm_bytes)

        total_secs = sum(len(c) for c in self._speech_buffer) / bytes_per_sec
        speech_secs = self._speech_bytes / bytes_per_sec
        silence_secs = self._silence_bytes / bytes_per_sec

        if silence_secs >= self.silence_end_secs or total_secs >= self.max_clip_secs:
            raw_pcm = b"".join(self._speech_buffer)
            self._in_speech = False
            self._speech_buffer.clear()
            self._pre_roll.clear()
            self._speech_bytes = 0
            self._silence_bytes = 0
            if speech_secs >= self.min_speech_secs:
                wav_bytes = encode_pcm16_wav(raw_pcm, sample_rate=self.sample_rate)
                return self._verify_clip(wav_bytes)
        return False

    def _open_stream(self) -> Any:
        if self._stream_factory is not None:
            return self._stream_factory(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=self.chunk_frames,
            )
        import sounddevice as sd

        return sd.RawInputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="int16",
            blocksize=self.chunk_frames,
        )

    def start(
        self,
        on_wake: Callable[[], None],
        stop_event: threading.Event | None = None,
    ) -> None:
        """Start listening on the microphone in a background daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._local_stop.clear()
        self.reset_vad()
        self._stream_lock = getattr(self, "_stream_lock", threading.Lock())
        self._active_stream: Any = None

        def _close_stream_safe() -> None:
            with self._stream_lock:
                s = self._active_stream
                self._active_stream = None
            if s is not None:
                try:
                    s.stop()
                except Exception:
                    pass
                try:
                    s.close()
                except Exception:
                    pass

        def _worker() -> None:
            try:
                stream = self._open_stream()
                with self._stream_lock:
                    self._active_stream = stream
                stream.start()
                while not self._local_stop.is_set() and not (
                    stop_event is not None and stop_event.is_set()
                ):
                    data, overflowed = stream.read(self.chunk_frames)
                    if overflowed:
                        self.reset_vad()
                        continue
                    pcm = bytes(data)
                    if self.process_chunk(pcm):
                        on_wake()
                        break
            except Exception:
                pass
            finally:
                _close_stream_safe()

        self._close_stream_safe = _close_stream_safe
        self._thread = threading.Thread(
            target=_worker,
            name="jarvis-vad-gemini-wake",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout: float = 2.0) -> None:
        """Stop listening and ensure the microphone stream is released before returning."""
        self._local_stop.set()
        closer = getattr(self, "_close_stream_safe", None)
        if callable(closer):
            closer()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None


# ---------------------------------------------------------------------------
# Optional Porcupine Wake Detector (strictly lazy import)
# ---------------------------------------------------------------------------


class PorcupineWakeDetector:
    """Strictly optional Picovoice Porcupine wake-word detector.

    ``pvporcupine`` is never imported unless ``start()`` is called AND both
    ``pvporcupine`` is installed and ``PICOVOICE_ACCESS_KEY`` is configured.
    """

    def __init__(
        self,
        *,
        access_key: str | None = None,
        keywords: Sequence[str] = ("jarvis",),
        sensitivities: Sequence[float] | None = None,
    ) -> None:
        self._access_key = access_key
        self.keywords = tuple(keywords)
        self.sensitivities = tuple(sensitivities) if sensitivities is not None else None
        self._thread: threading.Thread | None = None
        self._local_stop = threading.Event()

    @classmethod
    def is_available(cls, access_key: str | None = None) -> bool:
        key = (access_key or os.getenv("PICOVOICE_ACCESS_KEY") or "").strip()
        if not key:
            return False
        return importlib.util.find_spec("pvporcupine") is not None

    def start(
        self,
        on_wake: Callable[[], None],
        stop_event: threading.Event | None = None,
    ) -> None:
        key = (self._access_key or os.getenv("PICOVOICE_ACCESS_KEY") or "").strip()
        if not key:
            raise RuntimeError("PICOVOICE_ACCESS_KEY is not set.")
        if importlib.util.find_spec("pvporcupine") is None:
            raise RuntimeError("pvporcupine is not installed.")

        if self._thread is not None and self._thread.is_alive():
            return
        self._local_stop.clear()

        def _worker() -> None:
            import pvporcupine  # type: ignore[import-not-found]
            import sounddevice as sd

            porcupine = None
            stream = None
            try:
                kwargs: dict[str, Any] = {
                    "access_key": key,
                    "keywords": list(self.keywords),
                }
                if self.sensitivities is not None:
                    kwargs["sensitivities"] = list(self.sensitivities)
                porcupine = pvporcupine.create(**kwargs)
                frame_len = int(porcupine.frame_length)
                stream = sd.RawInputStream(
                    samplerate=int(porcupine.sample_rate),
                    channels=1,
                    dtype="int16",
                    blocksize=frame_len,
                )
                stream.start()
                while not self._local_stop.is_set() and not (
                    stop_event is not None and stop_event.is_set()
                ):
                    data, _overflowed = stream.read(frame_len)
                    pcm = struct.unpack(f"<{frame_len}h", bytes(data))
                    if porcupine.process(pcm) >= 0:
                        on_wake()
                        break
            except Exception:
                pass
            finally:
                if stream is not None:
                    try:
                        stream.stop()
                    except Exception:
                        pass
                    try:
                        stream.close()
                    except Exception:
                        pass
                if porcupine is not None:
                    try:
                        porcupine.delete()
                    except Exception:
                        pass

        self._thread = threading.Thread(
            target=_worker,
            name="jarvis-porcupine-wake",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout: float = 2.0) -> None:
        self._local_stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None


# ---------------------------------------------------------------------------
# Unified Standby Waiter
# ---------------------------------------------------------------------------

VALID_WAKE_BACKENDS = frozenset({"auto", "vad_gemini", "porcupine", "hotkey"})


def _resolve_voice_detector(
    backend: str,
    *,
    voice_detector: Any | None = None,
) -> Any | None:
    normalized = backend.strip().lower()
    if normalized not in VALID_WAKE_BACKENDS:
        raise ValueError(
            f"Unsupported wake backend {backend!r}; expected one of {sorted(VALID_WAKE_BACKENDS)}."
        )
    if normalized == "hotkey":
        return None
    if voice_detector is not None:
        return voice_detector
    if normalized == "porcupine":
        if not PorcupineWakeDetector.is_available():
            raise RuntimeError(
                "Porcupine backend requested, but pvporcupine is not installed or "
                "PICOVOICE_ACCESS_KEY is not set."
            )
        return PorcupineWakeDetector()
    if normalized == "vad_gemini":
        return VadGeminiWakeDetector()

    # backend == "auto"
    if PorcupineWakeDetector.is_available():
        return PorcupineWakeDetector()
    if (
        importlib.util.find_spec("sounddevice") is not None
        and bool((os.getenv("GEMINI_API_KEY") or "").strip())
    ):
        return VadGeminiWakeDetector()
    return None


def wait_for_wake(
    backend: str = "auto",
    wake_event: threading.Event | None = None,
    stop_event: threading.Event | None = None,
    *,
    hotkey_watcher: Win32HotkeyWatcher | None = None,
    voice_detector: Any | None = None,
    poll_interval: float = 0.05,
) -> str:
    """Wait in standby until woken by voice or global hotkey (``Ctrl+Alt+J``).

    Runs the selected voice detector (skipped when ``backend="hotkey"``) and
    ``Win32HotkeyWatcher`` in parallel, and ALWAYS stops and releases the
    microphone stream and hotkey watcher before returning the wake reason
    (``"voice"``, ``"hotkey"``, or ``"stopped"``).
    """
    detector = _resolve_voice_detector(backend, voice_detector=voice_detector)
    active_wake_event = wake_event if wake_event is not None else threading.Event()
    local_stop = threading.Event()
    reason_lock = threading.Lock()
    wake_reason: list[str] = []

    def _trigger(reason: str) -> None:
        with reason_lock:
            if not wake_reason:
                wake_reason.append(reason)
        active_wake_event.set()
        local_stop.set()

    owns_hotkey = hotkey_watcher is None
    watcher = (
        hotkey_watcher
        if hotkey_watcher is not None
        else Win32HotkeyWatcher(on_hotkey=lambda: _trigger("hotkey"))
    )
    existing_cb = getattr(watcher, "_on_hotkey", None) if not owns_hotkey else None
    if not owns_hotkey:
        if existing_cb is None:
            watcher._on_hotkey = lambda: _trigger("hotkey")
        else:

            def _chained_hotkey() -> None:
                _trigger("hotkey")
                existing_cb()

            watcher._on_hotkey = _chained_hotkey

    try:
        watcher.start()
        if detector is not None:
            detector.start(on_wake=lambda: _trigger("voice"), stop_event=local_stop)

        while not local_stop.is_set() and not active_wake_event.is_set():
            if stop_event is not None and stop_event.is_set():
                break
            local_stop.wait(timeout=poll_interval)
    finally:
        local_stop.set()
        if not owns_hotkey:
            watcher._on_hotkey = existing_cb
        if detector is not None:
            try:
                detector.stop()
            except Exception:
                pass
        try:
            watcher.stop()
        except Exception:
            pass

    with reason_lock:
        if wake_reason:
            return wake_reason[0]
    if stop_event is not None and stop_event.is_set():
        return "stopped"
    return "hotkey" if backend.strip().lower() == "hotkey" else "voice"


# ---------------------------------------------------------------------------
# Inactivity Watchdog
# ---------------------------------------------------------------------------


class InactivityWatchdog:
    """Thread-safe inactivity watchdog with pause/resume support for tool calls.

    - ``timeout <= 0`` disables the watchdog completely.
    - ``touch()`` resets the inactivity deadline.
    - ``pause()`` / ``resume()`` (and ``with watchdog.paused():``) suspend timeout
      checks during slow tool execution and reset the deadline on resume.
    """

    def __init__(
        self,
        timeout: float = 45.0,
        on_timeout: Callable[[], None] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        check_interval: float | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self._on_timeout = on_timeout
        self._clock = clock
        if check_interval is not None:
            self._check_interval = max(0.005, float(check_interval))
        elif self.timeout > 0:
            self._check_interval = min(0.25, max(0.01, self.timeout / 5.0))
        else:
            self._check_interval = 0.25

        self._lock = threading.Lock()
        self._last_activity: float = self._clock()
        self._pause_count: int = 0
        self._fired: bool = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_enabled(self) -> bool:
        return self.timeout > 0.0

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._pause_count > 0

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def touch(self) -> None:
        """Record user/agent activity and reset the inactivity timer."""
        with self._lock:
            self._last_activity = self._clock()

    def pause(self) -> None:
        """Pause the watchdog (re-entrant). Timeout will not fire while paused."""
        with self._lock:
            self._pause_count += 1

    def resume(self) -> None:
        """Resume the watchdog and reset the inactivity deadline."""
        with self._lock:
            if self._pause_count > 0:
                self._pause_count -= 1
            self._last_activity = self._clock()

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Context manager that pauses the watchdog for the duration of a tool call."""
        self.pause()
        try:
            yield
        finally:
            self.resume()

    def start(self) -> None:
        """Start the watchdog background thread (no-op when ``timeout <= 0``)."""
        if self.timeout <= 0.0:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._last_activity = self._clock()
            self._fired = False
            self._thread = threading.Thread(
                target=self._run_loop,
                name="jarvis-inactivity-watchdog",
                daemon=True,
            )
            self._thread.start()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            should_fire = False
            with self._lock:
                if (
                    not self._fired
                    and self._pause_count == 0
                    and (self._clock() - self._last_activity) >= self.timeout
                ):
                    self._fired = True
                    should_fire = True

            if should_fire:
                cb = self._on_timeout
                if cb is not None:
                    try:
                        cb()
                    except Exception:
                        pass
                return

            self._stop_event.wait(timeout=self._check_interval)

    def stop(self, *, timeout: float = 2.0) -> None:
        """Stop the watchdog thread cleanly."""
        self._stop_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lock:
            self._thread = None

    def __enter__(self) -> InactivityWatchdog:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


__all__ = [
    "DEFAULT_HOTKEY_ID",
    "DEFAULT_HOTKEY_MODIFIERS",
    "DEFAULT_HOTKEY_VK",
    "DEFAULT_SAMPLE_RATE",
    "DEFAULT_SLEEP_PHRASES",
    "DEFAULT_STOP_PHRASES",
    "DEFAULT_WAKE_PHRASES",
    "GEMINI_WAKE_MODEL",
    "GeminiRateLimitError",
    "InactivityWatchdog",
    "MIN_GEMINI_CALL_INTERVAL_SECS",
    "MOD_ALT",
    "MOD_CONTROL",
    "MOD_NOREPEAT",
    "MOD_SHIFT",
    "MOD_WIN",
    "PorcupineWakeDetector",
    "VALID_WAKE_BACKENDS",
    "VK_J",
    "WM_HOTKEY",
    "WM_QUIT",
    "VadGeminiWakeDetector",
    "Win32HotkeyWatcher",
    "compute_pcm16_rms",
    "encode_pcm16_wav",
    "matches_sleep_phrase",
    "matches_stop_phrase",
    "matches_wake_phrase",
    "wait_for_wake",
]
