"""Offline unit tests for wake_word.py and standby chime in audio_cues.py."""

from __future__ import annotations

import ctypes
import io
import math
import os
import struct
import threading
import time
import unittest
from unittest import mock
import wave

from jarvis.core import audio_cues
from jarvis.channels import wake_word
def _make_pcm_chunk(
    duration_secs: float = 0.1,
    *,
    amplitude: int = 0,
    sample_rate: int = wake_word.DEFAULT_SAMPLE_RATE,
    freq_hz: float = 440.0,
) -> bytes:
    """Synthesize a 16-bit mono PCM chunk (silence when amplitude == 0)."""
    n_samples = int(round(sample_rate * duration_secs))
    if amplitude == 0:
        return b"\x00\x00" * n_samples
    samples = [
        int(round(amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{n_samples}h", *samples)


def _feed_speech_utterance(
    detector: wake_word.VadGeminiWakeDetector,
    *,
    speech_chunks: int = 5,
    trailing_silence_chunks: int = 5,
    amplitude: int = 4000,
) -> bool:
    """Feed a synthetic speech burst followed by trailing silence into *detector*."""
    loud = _make_pcm_chunk(0.1, amplitude=amplitude)
    quiet = _make_pcm_chunk(0.1, amplitude=0)
    triggered = False
    for _ in range(speech_chunks):
        if detector.process_chunk(loud):
            triggered = True
    for _ in range(trailing_silence_chunks):
        if detector.process_chunk(quiet):
            triggered = True
    return triggered


class StandbyChimeTests(unittest.TestCase):
    def test_standby_chime_exported_and_valid_wav(self) -> None:
        self.assertIn("play_standby_chime", audio_cues.__all__)

        captured: list[bytes] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_AUDIO_CUES", None)
            played = audio_cues.play_standby_chime(player=captured.append)

        self.assertTrue(played)
        self.assertEqual(len(captured), 1)
        wav_bytes = captured[0]

        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertEqual(wav_bytes[8:12], b"WAVE")

        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            params = wf.getparams()
            raw = wf.readframes(params.nframes)
            samples = struct.unpack(f"<{params.nframes}h", raw)

        self.assertEqual(params.nchannels, 1)
        self.assertEqual(params.sampwidth, 2)
        self.assertEqual(params.framerate, audio_cues.SAMPLE_RATE)
        duration_ms = (params.nframes / params.framerate) * 1000.0
        self.assertAlmostEqual(duration_ms, 150.0, delta=2.0)

        peak = max(abs(s) for s in samples)
        self.assertGreater(peak, 2000)
        self.assertLessEqual(peak, int(32767 * 0.20))
        self.assertEqual(samples[0], 0)
        self.assertEqual(samples[-1], 0)

        # Cached via lru_cache and distinct from listening chime
        self.assertIs(
            audio_cues._build_standby_chime_wav(),
            audio_cues._build_standby_chime_wav(),
        )
        self.assertNotEqual(
            audio_cues._build_standby_chime_wav(),
            audio_cues._build_listening_chime_wav(),
        )

    def test_standby_chime_suppressed_by_flags_and_env(self) -> None:
        called: list[bytes] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_AUDIO_CUES", None)
            self.assertFalse(audio_cues.play_standby_chime(dry_run=True, player=called.append))
            self.assertFalse(audio_cues.play_standby_chime(text_mode=True, player=called.append))

        with mock.patch.dict(os.environ, {"JARVIS_AUDIO_CUES": "0"}, clear=False):
            self.assertFalse(audio_cues.play_standby_chime(player=called.append))

        self.assertEqual(called, [])


class PhraseMatcherTests(unittest.TestCase):
    def test_matches_wake_phrase(self) -> None:
        positives = [
            "Hey Jarvis",
            "hey, jarvis!",
            "HEY JARVIS WAKE UP.",
            "Um, Jarvis wake up please?",
            "Could you open Jarvis mode now!",
        ]
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(wake_word.matches_wake_phrase(text))

        negatives = [
            "",
            "   ",
            "hello world",
            "jarvis",
            "hey jarvison",
            "go to sleep",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(wake_word.matches_wake_phrase(text))

    def test_matches_sleep_phrase(self) -> None:
        positives = [
            "Go to sleep.",
            "Jarvis, sleep!",
            "standby",
            "Enter standby mode please",
            "That's all, Jarvis!",
            "Thats all jarvis",
            "That\u2019s all, Jarvis.",
            "switch to sleep mode",
        ]
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(wake_word.matches_sleep_phrase(text))

        negatives = [
            "",
            "hey jarvis",
            "standbyish",
            "I am not sleepy",
            "keep listening",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(wake_word.matches_sleep_phrase(text))


class VadGeminiWakeDetectorTests(unittest.TestCase):
    def test_silence_produces_zero_classifier_calls(self) -> None:
        calls: list[bytes] = []
        detector = wake_word.VadGeminiWakeDetector(
            classifier=lambda wav: (calls.append(wav), True)[1],
        )
        silence = _make_pcm_chunk(0.1, amplitude=0)
        for _ in range(30):
            self.assertFalse(detector.process_chunk(silence))
        self.assertEqual(len(calls), 0)

    def test_speech_burst_triggers_wake_with_valid_wav(self) -> None:
        calls: list[bytes] = []

        def fake_classifier(wav_bytes: bytes) -> bool:
            calls.append(wav_bytes)
            return True

        now = [100.0]
        detector = wake_word.VadGeminiWakeDetector(
            classifier=fake_classifier,
            clock=lambda: now[0],
        )

        self.assertTrue(_feed_speech_utterance(detector))
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith(b"RIFF"))
        with wave.open(io.BytesIO(calls[0]), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), wake_word.DEFAULT_SAMPLE_RATE)

    def test_cooldown_enforces_minimum_three_seconds(self) -> None:
        calls: list[bytes] = []
        now = [100.0]
        # Even if caller attempts a smaller cooldown, >= 3.0s floor is enforced
        detector = wake_word.VadGeminiWakeDetector(
            min_call_interval_secs=0.5,
            classifier=lambda wav: (calls.append(wav), False)[1],
            clock=lambda: now[0],
        )
        self.assertGreaterEqual(detector.min_call_interval_secs, 3.0)

        # First call at t=100.0 succeeds
        self.assertFalse(_feed_speech_utterance(detector))
        self.assertEqual(len(calls), 1)

        # Retry at t=102.5 (< 3.0s) is blocked
        now[0] = 102.5
        self.assertFalse(_feed_speech_utterance(detector))
        self.assertEqual(len(calls), 1)

        # Retry at t=103.1 (>= 3.0s) is allowed
        now[0] = 103.1
        self.assertFalse(_feed_speech_utterance(detector))
        self.assertEqual(len(calls), 2)

    def test_max_calls_per_minute_cap_blocks_excess_calls(self) -> None:
        calls: list[bytes] = []
        now = [100.0]
        detector = wake_word.VadGeminiWakeDetector(
            min_call_interval_secs=3.0,
            max_calls_per_minute=3,
            classifier=lambda wav: (calls.append(wav), False)[1],
            clock=lambda: now[0],
        )

        for _ in range(5):
            _feed_speech_utterance(detector)
            now[0] += 4.0

        # Only 3 calls allowed within the 60s window
        self.assertEqual(len(calls), 3)

        # Once 60s have passed since the first call (t=100.0), a new call is allowed
        now[0] = 161.0
        _feed_speech_utterance(detector)
        self.assertEqual(len(calls), 4)

    def test_http_429_triggers_exponential_backoff(self) -> None:
        attempts = [0]
        now = [100.0]

        def rate_limited_classifier(_wav: bytes) -> bool:
            attempts[0] += 1
            if attempts[0] <= 3:
                raise wake_word.GeminiRateLimitError("429 Too Many Requests")
            return True

        detector = wake_word.VadGeminiWakeDetector(
            min_call_interval_secs=3.0,
            max_calls_per_minute=20,
            backoff_base_secs=30.0,
            backoff_max_secs=120.0,
            classifier=rate_limited_classifier,
            clock=lambda: now[0],
        )

        # 1st 429 at t=100 -> backoff 30s (until t=130)
        self.assertFalse(_feed_speech_utterance(detector))
        self.assertEqual(attempts[0], 1)
        self.assertEqual(detector.consecutive_429, 1)
        self.assertAlmostEqual(detector.backoff_until, 130.0)

        # Blocked during backoff at t=120
        now[0] = 120.0
        self.assertFalse(_feed_speech_utterance(detector))
        self.assertEqual(attempts[0], 1)

        # 2nd 429 at t=131 -> backoff 60s (until t=191)
        now[0] = 131.0
        self.assertFalse(_feed_speech_utterance(detector))
        self.assertEqual(attempts[0], 2)
        self.assertEqual(detector.consecutive_429, 2)
        self.assertAlmostEqual(detector.backoff_until, 191.0)

        # 3rd 429 at t=192 -> backoff 120s (until t=312)
        now[0] = 192.0
        self.assertFalse(_feed_speech_utterance(detector))
        self.assertEqual(attempts[0], 3)
        self.assertEqual(detector.consecutive_429, 3)
        self.assertAlmostEqual(detector.backoff_until, 312.0)

        # Blocked at t=250
        now[0] = 250.0
        self.assertFalse(_feed_speech_utterance(detector))
        self.assertEqual(attempts[0], 3)

        # Succeeds after backoff at t=313 and resets consecutive_429
        now[0] = 313.0
        self.assertTrue(_feed_speech_utterance(detector))
        self.assertEqual(attempts[0], 4)
        self.assertEqual(detector.consecutive_429, 0)


class Win32HotkeyWatcherTests(unittest.TestCase):
    def test_hotkey_watcher_thread_safety_and_wm_quit_lifecycle(self) -> None:
        fake_tid = 424242
        register_thread_ids: list[int] = []
        get_msg_thread_ids: list[int] = []
        unregister_thread_ids: list[int] = []

        hotkey_fired = threading.Event()
        quit_posted = threading.Event()
        emit_hotkey = threading.Event()

        user32 = mock.MagicMock()
        kernel32 = mock.MagicMock()
        kernel32.GetCurrentThreadId.return_value = fake_tid

        def fake_register(_hwnd, _hid, _mods, _vk) -> int:
            register_thread_ids.append(threading.get_ident())
            return 1

        def fake_unregister(_hwnd, _hid) -> int:
            unregister_thread_ids.append(threading.get_ident())
            return 1

        def fake_post_thread_message(tid: int, msg_id: int, _wparam: int, _lparam: int) -> int:
            if tid == fake_tid and msg_id == wake_word.WM_QUIT:
                quit_posted.set()
            return 1

        def fake_get_message(msg_ptr, _hwnd, _min, _max) -> int:
            get_msg_thread_ids.append(threading.get_ident())
            if emit_hotkey.is_set():
                emit_hotkey.clear()
                # Populate MSG struct through ctypes pointer/byref
                msg_obj = ctypes.cast(msg_ptr, ctypes.POINTER(wake_word._MSG_TYPE)).contents
                msg_obj.message = wake_word.WM_HOTKEY
                msg_obj.wParam = wake_word.DEFAULT_HOTKEY_ID
                return 1
            quit_posted.wait(timeout=2.0)
            return 0  # WM_QUIT

        user32.RegisterHotKey.side_effect = fake_register
        user32.UnregisterHotKey.side_effect = fake_unregister
        user32.PostThreadMessageW.side_effect = fake_post_thread_message
        user32.GetMessageW.side_effect = fake_get_message
        user32.PeekMessageW.return_value = 0

        emit_hotkey.set()
        watcher = wake_word.Win32HotkeyWatcher(
            on_hotkey=hotkey_fired.set,
            user32=user32,
            kernel32=kernel32,
        )

        # Verify argtypes/restype were declared on Win32 functions
        self.assertIsNotNone(user32.RegisterHotKey.argtypes)
        self.assertIsNotNone(user32.UnregisterHotKey.argtypes)
        self.assertIsNotNone(user32.GetMessageW.argtypes)
        self.assertIsNotNone(user32.PeekMessageW.argtypes)
        self.assertIsNotNone(user32.PostThreadMessageW.argtypes)
        self.assertIsNotNone(kernel32.GetCurrentThreadId.restype)

        self.assertTrue(watcher.start())
        self.assertEqual(watcher.thread_id, fake_tid)
        self.assertTrue(hotkey_fired.wait(timeout=2.0))

        watcher.stop()
        self.assertFalse(watcher.is_running)

        # RegisterHotKey, GetMessageW, and UnregisterHotKey all ran on the SAME daemon thread
        self.assertEqual(len(register_thread_ids), 1)
        self.assertGreaterEqual(len(get_msg_thread_ids), 1)
        self.assertEqual(len(unregister_thread_ids), 1)
        self.assertEqual(register_thread_ids[0], get_msg_thread_ids[0])
        self.assertEqual(register_thread_ids[0], unregister_thread_ids[0])
        self.assertNotEqual(register_thread_ids[0], threading.get_ident())

        # Verified RegisterHotKey used Ctrl+Alt+NoRepeat + VK_J
        user32.RegisterHotKey.assert_called_once_with(
            None,
            wake_word.DEFAULT_HOTKEY_ID,
            wake_word.MOD_CONTROL | wake_word.MOD_ALT | wake_word.MOD_NOREPEAT,
            wake_word.VK_J,
        )
        # Verified PostThreadMessageW posted WM_QUIT to thread_id and UnregisterHotKey ran
        user32.PostThreadMessageW.assert_called_once_with(fake_tid, wake_word.WM_QUIT, 0, 0)
        user32.UnregisterHotKey.assert_called_once_with(None, wake_word.DEFAULT_HOTKEY_ID)


class WaitForWakeAndPorcupineTests(unittest.TestCase):
    def test_wait_for_wake_hotkey_backend_skips_mic_and_returns_hotkey(self) -> None:
        class FakeHotkeyWatcher:
            def __init__(self) -> None:
                self._on_hotkey = None
                self.stopped = False

            def start(self) -> bool:
                threading.Timer(0.02, lambda: self._on_hotkey and self._on_hotkey()).start()
                return True

            def stop(self) -> None:
                self.stopped = True

        watcher = FakeHotkeyWatcher()
        reason = wake_word.wait_for_wake(backend="hotkey", hotkey_watcher=watcher)  # type: ignore[arg-type]
        self.assertEqual(reason, "hotkey")
        self.assertTrue(watcher.stopped)

    def test_wait_for_wake_releases_mic_before_returning_voice(self) -> None:
        events: list[str] = []

        class FakeVoiceDetector:
            def start(self, on_wake, stop_event=None) -> None:
                events.append("mic_started")
                threading.Timer(0.02, on_wake).start()

            def stop(self) -> None:
                events.append("mic_stopped")

        class FakeHotkeyWatcher:
            def __init__(self) -> None:
                self._on_hotkey = None

            def start(self) -> bool:
                return True

            def stop(self) -> None:
                events.append("hotkey_stopped")

        reason = wake_word.wait_for_wake(
            backend="vad_gemini",
            voice_detector=FakeVoiceDetector(),
            hotkey_watcher=FakeHotkeyWatcher(),  # type: ignore[arg-type]
        )
        self.assertEqual(reason, "voice")
        self.assertIn("mic_stopped", events)
        self.assertIn("hotkey_stopped", events)

    def test_wait_for_wake_rejects_unknown_backend(self) -> None:
        with self.assertRaises(ValueError):
            wake_word.wait_for_wake(backend="invalid_backend")

    def test_porcupine_not_available_without_access_key(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PICOVOICE_ACCESS_KEY", None)
            self.assertFalse(wake_word.PorcupineWakeDetector.is_available())


class InactivityWatchdogTests(unittest.TestCase):
    def test_fires_after_short_timeout(self) -> None:
        fired = threading.Event()
        with wake_word.InactivityWatchdog(
            timeout=0.06,
            on_timeout=fired.set,
            check_interval=0.01,
        ):
            self.assertTrue(fired.wait(timeout=1.0))

    def test_touch_resets_timeout(self) -> None:
        fired = threading.Event()
        wd = wake_word.InactivityWatchdog(
            timeout=0.10,
            on_timeout=fired.set,
            check_interval=0.01,
        )
        wd.start()
        try:
            # Touch 3 times at 40ms intervals (120ms total > 100ms timeout) -> must NOT fire
            for _ in range(3):
                time.sleep(0.04)
                wd.touch()
            self.assertFalse(fired.is_set())

            # Stop touching -> fires shortly after
            self.assertTrue(fired.wait(timeout=1.0))
        finally:
            wd.stop()

    def test_does_not_fire_while_paused_for_slow_tool_call(self) -> None:
        fired = threading.Event()
        wd = wake_word.InactivityWatchdog(
            timeout=0.07,
            on_timeout=fired.set,
            check_interval=0.01,
        )
        wd.start()
        try:
            with wd.paused():
                self.assertTrue(wd.is_paused)
                # Simulate a slow tool call (e.g. screen_cursor) exceeding timeout
                time.sleep(0.14)
                self.assertFalse(fired.is_set())

            self.assertFalse(wd.is_paused)
            self.assertFalse(fired.is_set())

            # After resuming, inactivity should eventually trigger timeout
            self.assertTrue(fired.wait(timeout=1.0))
        finally:
            wd.stop()

    def test_non_positive_timeout_disables_watchdog(self) -> None:
        fired = threading.Event()
        wd = wake_word.InactivityWatchdog(timeout=0, on_timeout=fired.set)
        self.assertFalse(wd.is_enabled)
        wd.start()
        self.assertFalse(wd.is_running)
        time.sleep(0.03)
        self.assertFalse(fired.is_set())
        wd.stop()


if __name__ == "__main__":
    unittest.main()
