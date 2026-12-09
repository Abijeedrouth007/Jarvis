"""Unit tests for local pure-stdlib audio cues in audio_cues.py."""

from __future__ import annotations

import io
import os
import struct
import sys
import threading
import unittest
from unittest import mock
import wave

from jarvis.core import audio_cues
def _parse_wav(wav_bytes: bytes) -> tuple[wave.Wave_read, list[int]]:
    buf = io.BytesIO(wav_bytes)
    with wave.open(buf, "rb") as wf:
        params = wf.getparams()
        raw_frames = wf.readframes(params.nframes)
        samples = list(struct.unpack(f"<{params.nframes}h", raw_frames))
    return params, samples


class AudioCuesSynthesisTests(unittest.TestCase):
    def test_listening_chime_wav_format_duration_and_envelope(self) -> None:
        captured: list[bytes] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_AUDIO_CUES", None)
            played = audio_cues.play_listening_chime(player=captured.append)

        self.assertTrue(played)
        self.assertEqual(len(captured), 1)
        wav_bytes = captured[0]

        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertEqual(wav_bytes[8:12], b"WAVE")

        params, samples = _parse_wav(wav_bytes)
        self.assertEqual(params.nchannels, 1)
        self.assertEqual(params.sampwidth, 2)
        self.assertEqual(params.framerate, audio_cues.SAMPLE_RATE)

        duration_ms = (params.nframes / params.framerate) * 1000.0
        self.assertAlmostEqual(duration_ms, 150.0, delta=2.0)

        # Gentle volume (~0.15 of int16 max = ~4915) and zero endpoints (click-free)
        peak = max(abs(s) for s in samples)
        self.assertGreater(peak, 2000)
        self.assertLessEqual(peak, int(32767 * 0.20))
        self.assertEqual(samples[0], 0)
        self.assertEqual(samples[-1], 0)

    def test_action_chime_wav_format_duration_and_envelope(self) -> None:
        captured: list[bytes] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_AUDIO_CUES", None)
            played = audio_cues.play_action_chime(player=captured.append)

        self.assertTrue(played)
        self.assertEqual(len(captured), 1)
        wav_bytes = captured[0]

        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertEqual(wav_bytes[8:12], b"WAVE")

        params, samples = _parse_wav(wav_bytes)
        self.assertEqual(params.nchannels, 1)
        self.assertEqual(params.sampwidth, 2)
        self.assertEqual(params.framerate, audio_cues.SAMPLE_RATE)

        duration_ms = (params.nframes / params.framerate) * 1000.0
        self.assertAlmostEqual(duration_ms, 120.0, delta=2.0)

        peak = max(abs(s) for s in samples)
        self.assertGreater(peak, 1500)
        self.assertLessEqual(peak, int(32767 * 0.20))
        self.assertEqual(samples[0], 0)
        self.assertEqual(samples[-1], 0)

    def test_synthesized_wav_buffers_are_cached(self) -> None:
        first_listening = audio_cues._build_listening_chime_wav()
        second_listening = audio_cues._build_listening_chime_wav()
        self.assertIs(first_listening, second_listening)

        first_action = audio_cues._build_action_chime_wav()
        second_action = audio_cues._build_action_chime_wav()
        self.assertIs(first_action, second_action)
        self.assertNotEqual(first_listening, first_action)


class AudioCuesSuppressionTests(unittest.TestCase):
    def test_dry_run_and_text_mode_suppress_playback(self) -> None:
        called: list[bytes] = []
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_AUDIO_CUES", None)
            self.assertFalse(audio_cues.is_audio_cues_enabled(dry_run=True))
            self.assertFalse(audio_cues.is_audio_cues_enabled(text_mode=True))
            self.assertFalse(audio_cues.is_audio_cues_enabled(dry_run=True, text_mode=True))
            self.assertTrue(audio_cues.is_audio_cues_enabled())

            self.assertFalse(audio_cues.play_listening_chime(dry_run=True, player=called.append))
            self.assertFalse(audio_cues.play_listening_chime(text_mode=True, player=called.append))
            self.assertFalse(audio_cues.play_action_chime(dry_run=True, player=called.append))
            self.assertFalse(audio_cues.play_action_chime(text_mode=True, player=called.append))

        self.assertEqual(called, [])

    def test_env_var_falsy_values_suppress_playback(self) -> None:
        for val in ("0", "false", "False", "FALSE", "no", "NO", "off", " Off "):
            with self.subTest(env=val):
                called: list[bytes] = []
                with mock.patch.dict(os.environ, {"JARVIS_AUDIO_CUES": val}, clear=False):
                    self.assertFalse(audio_cues.is_audio_cues_enabled())
                    self.assertFalse(audio_cues.play_listening_chime(player=called.append))
                    self.assertFalse(audio_cues.play_action_chime(player=called.append))
                self.assertEqual(called, [])

    def test_injected_player_exception_is_swallowed(self) -> None:
        def exploding_player(_wav: bytes) -> None:
            raise RuntimeError("speaker exploded")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_AUDIO_CUES", None)
            self.assertFalse(audio_cues.play_listening_chime(player=exploding_player))
            self.assertFalse(audio_cues.play_action_chime(player=exploding_player))

    def test_default_player_suppressed_under_unittest_and_non_windows(self) -> None:
        with mock.patch.object(audio_cues, "winsound") as fake_winsound:
            fake_winsound.SND_MEMORY = 4
            fake_winsound.SND_ASYNC = 1

            # Under unittest, default player (player=None) must be suppressed
            self.assertFalse(audio_cues.play_listening_chime())
            self.assertFalse(audio_cues.play_action_chime())
            fake_winsound.PlaySound.assert_not_called()

            # On non-Windows, default player must also be suppressed even if not under tests
            with (
                mock.patch.object(audio_cues, "_is_running_under_tests", return_value=False),
                mock.patch.object(sys, "platform", "linux"),
            ):
                self.assertFalse(audio_cues.play_listening_chime())
                self.assertFalse(audio_cues.play_action_chime())
                fake_winsound.PlaySound.assert_not_called()

            # Under PYTEST_CURRENT_TEST, _is_running_under_tests returns True
            with mock.patch.dict(os.environ, {"PYTEST_CURRENT_TEST": "test_x.py::test_y"}, clear=False):
                self.assertTrue(audio_cues._is_running_under_tests())


class AudioCuesWindowsDaemonRegressionTests(unittest.TestCase):
    def test_default_player_uses_sync_snd_memory_on_daemon_thread_never_snd_async(self) -> None:
        """Regression test: NEVER combine winsound.SND_MEMORY with winsound.SND_ASYNC."""
        done_event = threading.Event()
        calls: list[tuple[bytes, int, bool, int]] = []
        main_thread_id = threading.get_ident()

        def fake_play_sound(sound: bytes, flags: int) -> None:
            cur = threading.current_thread()
            calls.append((sound, flags, cur.daemon, threading.get_ident()))
            done_event.set()

        fake_winsound = mock.MagicMock()
        fake_winsound.SND_MEMORY = 0x0004
        fake_winsound.SND_ASYNC = 0x0001
        fake_winsound.PlaySound.side_effect = fake_play_sound

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(audio_cues, "winsound", fake_winsound),
            mock.patch.object(audio_cues, "_is_running_under_tests", return_value=False),
            mock.patch.object(sys, "platform", "win32"),
        ):
            os.environ.pop("JARVIS_AUDIO_CUES", None)
            played = audio_cues.play_listening_chime()
            self.assertTrue(played)
            self.assertTrue(done_event.wait(timeout=2.0), "Daemon thread did not invoke PlaySound")

        self.assertEqual(len(calls), 1)
        wav_bytes, flags, is_daemon, thread_id = calls[0]
        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertEqual(flags, fake_winsound.SND_MEMORY)
        self.assertEqual(flags & fake_winsound.SND_ASYNC, 0)
        self.assertTrue(is_daemon)
        self.assertNotEqual(thread_id, main_thread_id)

    def test_default_player_swallows_winsound_errors_in_daemon_thread(self) -> None:
        done_event = threading.Event()

        def failing_play_sound(_sound: bytes, _flags: int) -> None:
            done_event.set()
            raise RuntimeError("audio device busy")

        fake_winsound = mock.MagicMock()
        fake_winsound.SND_MEMORY = 0x0004
        fake_winsound.SND_ASYNC = 0x0001
        fake_winsound.PlaySound.side_effect = failing_play_sound

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(audio_cues, "winsound", fake_winsound),
            mock.patch.object(audio_cues, "_is_running_under_tests", return_value=False),
            mock.patch.object(sys, "platform", "win32"),
        ):
            os.environ.pop("JARVIS_AUDIO_CUES", None)
            played = audio_cues.play_action_chime()
            self.assertTrue(played)
            self.assertTrue(done_event.wait(timeout=2.0))


if __name__ == "__main__":
    unittest.main()
