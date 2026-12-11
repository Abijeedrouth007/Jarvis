"""Pure-stdlib local audio cues for Jarvis voice mode.

Synthesizes gentle, click-free 16-bit mono PCM WAV chimes in memory (cached via
``functools.lru_cache``) and plays them on Windows using synchronous
``winsound.PlaySound(..., winsound.SND_MEMORY)`` inside a tiny daemon thread.

NOTE: We intentionally NEVER combine ``winsound.SND_MEMORY`` with
``winsound.SND_ASYNC`` because CPython raises
``RuntimeError: Cannot play asynchronously from memory`` for that combination.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
import io
import math
import os
import struct
import sys
import threading
import wave

try:
    import winsound
except ImportError:  # pragma: no cover - non-Windows platforms
    winsound = None  # type: ignore[assignment]

SAMPLE_RATE = 44100
DEFAULT_VOLUME = 0.15
FADE_MS = 10.0
_MAX_INT16 = 32767
_FALSY_ENV_VALUES = frozenset({"0", "false", "no", "off"})


def _raised_cosine_envelope(index: int, total_samples: int, fade_samples: int) -> float:
    """Return a smooth raised-cosine fade-in/fade-out multiplier in [0.0, 1.0]."""
    if total_samples <= 0:
        return 0.0
    effective_fade = min(fade_samples, total_samples // 2)
    if effective_fade <= 0:
        return 1.0
    if index < effective_fade:
        return 0.5 * (1.0 - math.cos(math.pi * index / effective_fade))
    tail_index = total_samples - 1 - index
    if tail_index < effective_fade:
        return 0.5 * (1.0 - math.cos(math.pi * tail_index / effective_fade))
    return 1.0


def _synthesize_tone_samples(
    frequency_hz: float,
    duration_ms: float,
    *,
    volume: float = DEFAULT_VOLUME,
    fade_ms: float = FADE_MS,
    decay_rate: float = 0.0,
    sample_rate: int = SAMPLE_RATE,
) -> list[int]:
    """Generate 16-bit signed PCM samples for a single sine tone."""
    total_samples = max(1, int(round(sample_rate * (duration_ms / 1000.0))))
    fade_samples = max(1, int(round(sample_rate * (fade_ms / 1000.0))))
    two_pi_f = 2.0 * math.pi * frequency_hz
    samples: list[int] = []

    for i in range(total_samples):
        t = i / sample_rate
        env = _raised_cosine_envelope(i, total_samples, fade_samples)
        if decay_rate > 0.0:
            env *= math.exp(-decay_rate * t)
        value = volume * env * math.sin(two_pi_f * t)
        sample = int(round(value * _MAX_INT16))
        if sample > _MAX_INT16:
            sample = _MAX_INT16
        elif sample < -_MAX_INT16:
            sample = -_MAX_INT16
        samples.append(sample)

    return samples


def _encode_pcm16_wav(samples: list[int], *, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Encode 16-bit mono PCM samples into an in-memory RIFF/WAVE buffer."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


@lru_cache(maxsize=2)
def _build_listening_chime_wav() -> bytes:
    """Build and cache the ~150ms rising two-tone listening chime (523.25Hz -> 659.25Hz)."""
    tone_1 = _synthesize_tone_samples(523.25, 70.0)
    tone_2 = _synthesize_tone_samples(659.25, 80.0)
    return _encode_pcm16_wav(tone_1 + tone_2)


@lru_cache(maxsize=2)
def _build_standby_chime_wav() -> bytes:
    """Build and cache the ~150ms gentle falling two-tone standby chime (659.25Hz -> 523.25Hz)."""
    tone_1 = _synthesize_tone_samples(659.25, 70.0)
    tone_2 = _synthesize_tone_samples(523.25, 80.0)
    return _encode_pcm16_wav(tone_1 + tone_2)


@lru_cache(maxsize=2)
def _build_action_chime_wav() -> bytes:
    """Build and cache the ~120ms crisp confirmation ping (880.0Hz with gentle decay)."""
    samples = _synthesize_tone_samples(880.0, 120.0, decay_rate=18.0)
    return _encode_pcm16_wav(samples)


def _is_running_under_tests() -> bool:
    """Return True when running inside unittest or pytest."""
    return "unittest" in sys.modules or bool(os.getenv("PYTEST_CURRENT_TEST"))


def _is_default_playback_allowed() -> bool:
    """Return True when default Windows audio playback is safe to run."""
    if sys.platform != "win32":
        return False
    if _is_running_under_tests():
        return False
    if winsound is None:
        return False
    return True


_PLAY_LOCK = threading.Lock()


def _play_wav_windows_daemon(wav_bytes: bytes) -> None:
    """Play an in-memory WAV buffer asynchronously via a daemon thread.

    Uses synchronous ``winsound.SND_MEMORY`` inside a daemon thread so the
    caller is never blocked and CPython never raises ``RuntimeError`` from
    ``SND_MEMORY | SND_ASYNC``.
    """
    if winsound is None:
        return

    def _worker() -> None:
        with _PLAY_LOCK:
            try:
                winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
            except Exception:
                pass

    thread = threading.Thread(
        target=_worker,
        name="jarvis-audio-cue",
        daemon=True,
    )
    thread.start()


def is_audio_cues_enabled(*, dry_run: bool = False, text_mode: bool = False) -> bool:
    """Return whether local audio cues are enabled for the current mode/env."""
    if dry_run or text_mode:
        return False
    raw = os.getenv("JARVIS_AUDIO_CUES")
    if raw is not None and raw.strip().lower() in _FALSY_ENV_VALUES:
        return False
    return True


def _play_chime(
    wav_bytes: bytes,
    *,
    dry_run: bool = False,
    text_mode: bool = False,
    player: Callable[[bytes], None] | None = None,
) -> bool:
    """Dispatch a synthesized WAV cue through either an injected or default player."""
    if not is_audio_cues_enabled(dry_run=dry_run, text_mode=text_mode):
        return False

    if player is None:
        if not _is_default_playback_allowed():
            return False
        target_player: Callable[[bytes], None] = _play_wav_windows_daemon
    else:
        target_player = player

    try:
        target_player(wav_bytes)
    except Exception:
        return False
    return True


def play_listening_chime(
    *,
    dry_run: bool = False,
    text_mode: bool = False,
    player: Callable[[bytes], None] | None = None,
) -> bool:
    """Play the soft rising two-tone chime indicating Jarvis is listening."""
    return _play_chime(
        _build_listening_chime_wav(),
        dry_run=dry_run,
        text_mode=text_mode,
        player=player,
    )


def play_action_chime(
    *,
    dry_run: bool = False,
    text_mode: bool = False,
    player: Callable[[bytes], None] | None = None,
) -> bool:
    """Play the crisp confirmation ping indicating an action completed."""
    return _play_chime(
        _build_action_chime_wav(),
        dry_run=dry_run,
        text_mode=text_mode,
        player=player,
    )


def play_standby_chime(
    dry_run: bool = False,
    text_mode: bool = False,
    player: Callable[[bytes], None] | None = None,
) -> bool:
    """Play the gentle falling two-tone chime indicating Jarvis entered standby."""
    return _play_chime(
        _build_standby_chime_wav(),
        dry_run=dry_run,
        text_mode=text_mode,
        player=player,
    )


__all__ = [
    "is_audio_cues_enabled",
    "play_listening_chime",
    "play_action_chime",
    "play_standby_chime",
]
