from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from google.genai import types

from jarvis.channels import gemini_live
from jarvis.channels.gemini_live import (
    BLOCKING_TOOLS,
    LiveAudioBridge,
    LiveSessionRunner,
    ScreenWatchController,
    build_gemini_tool_declarations,
    build_live_connect_config,
)
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools
from jarvis.core.trace import TraceLogger
from jarvis.pc import vision_tools
from voice_assistant import resolve_backend
from jarvis.channels.wake_word import InactivityWatchdog


class TestGeminiLiveConfigAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.db"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_live_connect_config_compression_resumption_resolution_blocking_and_no_thinking_level(self) -> None:
        all_tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="all", text_mode=True)
        try:
            cfg = build_live_connect_config(
                system_prompt="You are Jarvis.",
                client_tools=all_tools,
                voice_name="Charon",
                resumption_handle="handle_123",
            )
            self.assertEqual(cfg.response_modalities, ["AUDIO"])
            self.assertEqual(cfg.media_resolution, types.MediaResolution.MEDIA_RESOLUTION_LOW)
            self.assertIsNotNone(cfg.context_window_compression)
            self.assertIsNotNone(cfg.context_window_compression.sliding_window)
            self.assertIsNotNone(cfg.session_resumption)
            self.assertEqual(cfg.session_resumption.handle, "handle_123")
            self.assertIsNotNone(cfg.input_audio_transcription)
            self.assertIsNotNone(cfg.output_audio_transcription)
            self.assertEqual(
                cfg.speech_config.voice_config.prebuilt_voice_config.voice_name,
                "Charon",
            )
            # Critical gemini-4-live safeguard: thinking_config / thinking_level must be omitted
            self.assertIsNone(cfg.thinking_config)

            from evals import DAILY_ONLY_TOOLS, PC_ONLY_TOOLS, SHARED_TOOLS

            decls = {d.name: d for d in cfg.tools[0].function_declarations}
            self.assertEqual(set(decls.keys()), DAILY_ONLY_TOOLS | PC_ONLY_TOOLS | SHARED_TOOLS)
            self.assertIn("screen_cursor", BLOCKING_TOOLS)
            self.assertIn("screen_cursor", decls)
            self.assertEqual(decls["screen_cursor"].behavior, types.Behavior.BLOCKING)
            sc_props = set(decls["screen_cursor"].parameters.properties.keys())
            self.assertEqual(sc_props, {"target", "action", "text", "refine", "press_enter", "confirm"})
            for gated_name in BLOCKING_TOOLS:
                self.assertIn(gated_name, decls)
                self.assertEqual(decls[gated_name].behavior, types.Behavior.BLOCKING)
        finally:
            all_tools.stop()

    def test_pattern_a_mode_isolation_in_gemini_tool_declarations(self) -> None:
        daily_tools = create_client_tools(self.memory, dry_run=True, mode="daily", text_mode=True)
        pc_tools = create_client_tools(self.memory, dry_run=True, mode="pc", text_mode=True)
        try:
            daily_names = {d.name for d in build_gemini_tool_declarations(daily_tools)}
            pc_names = {d.name for d in build_gemini_tool_declarations(pc_tools)}

            from evals import DAILY_ONLY_TOOLS, PC_ONLY_TOOLS, SHARED_TOOLS

            self.assertEqual(daily_names, DAILY_ONLY_TOOLS | SHARED_TOOLS)
            self.assertEqual(pc_names, PC_ONLY_TOOLS | SHARED_TOOLS)
            for pc_only in (
                "open_target",
                "pc_control",
                "read_clipboard",
                "ask_screen",
                "screen_cursor",
            ):
                self.assertNotIn(pc_only, daily_names)
                self.assertIn(pc_only, pc_names)
            for daily_only in ("manage_notes", "manage_tasks", "manage_calendar", "web_search", "trigger_n8n_automation"):
                self.assertNotIn(daily_only, pc_names)
                self.assertIn(daily_only, daily_names)
        finally:
            daily_tools.stop()
            pc_tools.stop()

    def test_resolve_backend_defaults_safely_to_elevenlabs_and_respects_env(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_backend(None), "elevenlabs")
            self.assertEqual(resolve_backend("live"), "live")
        with patch.dict(os.environ, {"JARVIS_BACKEND": "live"}, clear=True):
            self.assertEqual(resolve_backend(None), "live")
            self.assertEqual(resolve_backend("elevenlabs"), "elevenlabs")


class TestGeminiLiveRuntimeBehavior(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.db"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"
        self.memory = JarvisMemory(self.mem_path)
        self.trace = TraceLogger(self.trace_path)
        self.tools = create_client_tools(self.memory, trace_logger=self.trace, dry_run=True, mode="all", text_mode=True)

    def tearDown(self) -> None:
        self.tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_barge_in_flushes_audio_playback_queue(self) -> None:
        bridge = LiveAudioBridge()
        bridge.enqueue_output(b"\x01\x02" * 100)
        bridge.enqueue_output(b"\x03\x04" * 100)
        runner = LiveSessionRunner(client_tools=self.tools, audio_bridge=bridge, trace_logger=self.trace)
        fake_session = MagicMock()

        msg = SimpleNamespace(
            session_resumption_update=None,
            server_content=SimpleNamespace(
                interrupted=True,
                input_transcription=None,
                output_transcription=None,
                model_turn=None,
            ),
            tool_call=None,
        )
        asyncio.run(runner.process_server_message(fake_session, msg))
        self.assertTrue(bridge.output_queue.empty())

    def test_tool_call_pending_gates_realtime_audio_and_video_and_resets_in_finally(self) -> None:
        bridge = LiveAudioBridge()
        watch = ScreenWatchController(initial_enabled=True, timeout_secs=90.0)
        runner = LiveSessionRunner(
            client_tools=self.tools,
            audio_bridge=bridge,
            screen_watch=watch,
            frame_capturer=lambda: (b"\xff\xd8\xff\xd9", "image/jpeg"),
        )
        fake_session = SimpleNamespace(
            send_realtime_input=AsyncMock(),
            send_tool_response=AsyncMock(),
        )

        observed_audio_gated: list[bool] = []
        observed_video_gated: list[bool] = []

        orig_handle = self.tools.handle

        async def slow_handle(name: str, params: dict) -> str:
            # While tool is executing, realtime audio and video MUST be gated (return False)
            observed_audio_gated.append(await runner.send_audio_chunk(fake_session, b"\x00\x01" * 10))
            observed_video_gated.append(await runner.send_screen_frame(fake_session))
            return await orig_handle(name, params)

        self.tools.handle = slow_handle  # type: ignore[method-assign]

        tool_call = SimpleNamespace(
            function_calls=[SimpleNamespace(id="tc_1", name="get_current_time", args={})]
        )
        responses = asyncio.run(runner.handle_tool_call(fake_session, tool_call))
        self.assertEqual(len(responses), 1)
        self.assertEqual(observed_audio_gated, [False])
        self.assertEqual(observed_video_gated, [False])
        fake_session.send_realtime_input.assert_not_awaited()
        fake_session.send_tool_response.assert_awaited_once()
        # Flag must be reset after tool call completes
        self.assertFalse(runner.tool_call_pending)
        self.assertTrue(asyncio.run(runner.send_audio_chunk(fake_session, b"\x00\x01" * 10)))

        # Also verify finally resets flag even if send_tool_response raises
        fake_session.send_tool_response = AsyncMock(side_effect=RuntimeError("ws boom"))
        with self.assertRaises(RuntimeError):
            asyncio.run(runner.handle_tool_call(fake_session, tool_call))
        self.assertFalse(runner.tool_call_pending)

    def test_trigger_only_screen_watch_toggle_and_90s_auto_off(self) -> None:
        now = [100.0]
        watch = ScreenWatchController(initial_enabled=False, timeout_secs=90.0, clock=lambda: now[0])
        self.assertFalse(watch.is_active())

        self.assertEqual(watch.handle_transcript("Hey Jarvis, watch my screen"), "started")
        self.assertTrue(watch.is_active())

        now[0] = 189.0
        self.assertTrue(watch.is_active())

        # Auto-off at 90s
        now[0] = 190.1
        self.assertFalse(watch.is_active())

        # Explicit stop phrase
        watch.handle_transcript("watch my screen")
        self.assertTrue(watch.is_active())
        self.assertEqual(watch.handle_transcript("stop watching"), "stopped")
        self.assertFalse(watch.is_active())

    def test_jpeg_frame_resizing_and_vision_error_trace_logging(self) -> None:
        # Build a 1920x1080 RGB test image in memory and verify resize_image_to_jpeg bounds it to <=768x768
        img = Image.new("RGB", (1920, 1080), color=(40, 80, 120))
        raw_buf = io.BytesIO()
        img.save(raw_buf, format="PNG")
        jpeg_bytes = vision_tools.resize_image_to_jpeg(raw_buf.getvalue(), max_dim=768, quality=70)

        self.assertTrue(jpeg_bytes.startswith(b"\xff\xd8"))
        self.assertTrue(jpeg_bytes.endswith(b"\xff\xd9"))
        with Image.open(io.BytesIO(jpeg_bytes)) as resized:
            self.assertLessEqual(resized.width, 768)
            self.assertLessEqual(resized.height, 768)

        # Verify ask_screen logs exact API errors to trace.jsonl
        res = vision_tools.ask_screen(
            question="What is on my screen?",
            screen_capturer=lambda: jpeg_bytes,
            gemini_caller=lambda _parts: (_ for _ in ()).throw(RuntimeError("HTTP 503 overloaded")),
            dry_run=False,
            trace_logger=self.trace,
        )
        self.assertIn("503 overloaded", res)
        lines = [json.loads(line) for line in self.trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        vision_errors = [entry for entry in lines if entry.get("event") == "vision_error"]
        self.assertEqual(len(vision_errors), 1)
        self.assertIn("503 overloaded", vision_errors[0]["error"])

    def test_live_session_runner_watchdog_and_sleep_phrase_callback(self) -> None:
        bridge = LiveAudioBridge()
        wd = InactivityWatchdog(timeout=45.0)
        sleep_hits: list[str] = []
        runner = LiveSessionRunner(
            client_tools=self.tools,
            audio_bridge=bridge,
            trace_logger=self.trace,
            watchdog=wd,
            sleep_callback=sleep_hits.append,
        )
        fake_session = SimpleNamespace(
            send_realtime_input=AsyncMock(),
            send_tool_response=AsyncMock(),
        )
        msg = SimpleNamespace(
            session_resumption_update=None,
            server_content=SimpleNamespace(
                interrupted=False,
                input_transcription=SimpleNamespace(text="Jarvis, go to sleep"),
                output_transcription=None,
                model_turn=None,
                turn_complete=True,
            ),
            tool_call=None,
        )
        asyncio.run(runner.process_server_message(fake_session, msg))
        self.assertEqual(sleep_hits, ["Jarvis, go to sleep"])

        # Verify handle_tool_call pauses and resumes watchdog cleanly
        paused_during_tool: list[bool] = []
        orig_handle = self.tools.handle

        async def spy_handle(name: str, params: dict) -> str:
            paused_during_tool.append(wd.is_paused)
            return await orig_handle(name, params)

        self.tools.handle = spy_handle  # type: ignore[method-assign]
        tool_call = SimpleNamespace(
            function_calls=[SimpleNamespace(id="tc_wd", name="get_current_time", args={})]
        )
        asyncio.run(runner.handle_tool_call(fake_session, tool_call))
        self.assertEqual(paused_during_tool, [True])
        self.assertFalse(wd.is_paused)

    def test_live_session_survives_multiple_turns_until_stop_event(self) -> None:
        """Verify _run_live_session_async loops session.receive() across turns instead of exiting after turn 1."""
        import threading
        from contextlib import asynccontextmanager
        from jarvis.channels import gemini_live as gl

        turns_delivered = 0
        stop_evt = threading.Event()
        turn_messages = [
            SimpleNamespace(
                session_resumption_update=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    input_transcription=SimpleNamespace(text="First command"),
                    output_transcription=SimpleNamespace(text="Done first."),
                    model_turn=None,
                    turn_complete=True,
                ),
                tool_call=None,
            ),
            SimpleNamespace(
                session_resumption_update=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    input_transcription=SimpleNamespace(text="Second command"),
                    output_transcription=SimpleNamespace(text="Done second."),
                    model_turn=None,
                    turn_complete=True,
                ),
                tool_call=None,
            ),
        ]

        class FakeSession:
            async def receive(self):
                nonlocal turns_delivered
                if turns_delivered < len(turn_messages):
                    msg = turn_messages[turns_delivered]
                    turns_delivered += 1
                    yield msg
                    if turns_delivered >= len(turn_messages):
                        stop_evt.set()
                    return

            async def send_realtime_input(self, **kwargs):
                return None

            async def send_tool_response(self, **kwargs):
                return None

        @asynccontextmanager
        async def fake_connect(**kwargs):
            yield FakeSession()

        fake_client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=fake_connect)))
        fake_genai = SimpleNamespace(Client=lambda **kwargs: fake_client)

        class DummyBridge:
            def start(self, loop, mic_queue):
                return None

            def stop(self):
                return None

            def enqueue_output(self, data):
                return None

            def flush_output(self):
                return 0

        with (
            patch.object(gl, "_import_genai", return_value=(fake_genai, MagicMock())),
            patch.object(gl, "build_live_connect_config", return_value=MagicMock()),
            patch.object(gl, "LiveAudioBridge", return_value=DummyBridge()),
        ):
            asyncio.run(
                gl._run_live_session_async(
                    api_key="AIza_fake",
                    model="gemini-4-live",
                    voice_name="Charon",
                    system_prompt="test",
                    client_tools=self.tools,
                    trace_logger=self.trace,
                    dry_run=True,
                    mode="all",
                    screen_enabled=False,
                    stop_event=stop_evt,
                    play_chime=False,
                )
            )

        self.assertEqual(turns_delivered, 2)

    def test_agent2_non_blocking_tool_dispatch_and_instant_live_vision(self) -> None:
        from jarvis.channels import gemini_live as gl

        sent_responses: list[Any] = []
        sent_videos: list[Any] = []

        class FakeSession:
            async def send_tool_response(self, *, function_responses):
                sent_responses.extend(function_responses)

            async def send_realtime_input(self, **kwargs):
                if "video" in kwargs:
                    sent_videos.append(kwargs["video"])

        class SlowTools:
            async def handle(self, name: str, args: dict):
                if name == "web_search":
                    await asyncio.sleep(0.05)
                    return "Async search result"
                raise AssertionError(f"REST fallback should not run for live ask_screen: {name}")

        runner = LiveSessionRunner(
            audio_bridge=MagicMock(),
            client_tools=SlowTools(),
            trace_logger=self.trace,
            frame_capturer=lambda: (b"\xff\xd8fakejpeg", "image/jpeg"),
        )

        async def _scenario() -> None:
            session = FakeSession()
            # 1. Slow tool (web_search) runs via Agent-2 non-blocking worker without setting tool_call_pending
            tc_slow = SimpleNamespace(
                function_calls=[SimpleNamespace(id="c1", name="web_search", args={"query": "ReLU"})]
            )
            immediate = await runner.handle_tool_call(session, tc_slow)
            self.assertEqual(immediate, [])
            self.assertFalse(runner.tool_call_pending)
            await asyncio.sleep(0.12)
            self.assertEqual(len(sent_responses), 1)
            self.assertEqual(sent_responses[0].name, "web_search")
            self.assertIn("Async search result", sent_responses[0].response["result"])

            # 2. ask_screen pushes 1 JPEG frame directly into the live stream (<100ms, 0 REST calls)
            tc_vision = SimpleNamespace(
                function_calls=[SimpleNamespace(id="c2", name="ask_screen", args={"question": "What formula?"})]
            )
            with (
                patch.object(gl, "is_dry_run_enabled", return_value=False),
                patch.object(gl, "get_active_window_info", return_value={"title": "Chrome", "process": "chrome.exe", "app_hint": "chrome"}),
            ):
                vis_resps = await runner.handle_tool_call(session, tc_vision)
            self.assertEqual(len(sent_videos), 1)
            self.assertEqual(len(vis_resps), 1)
            self.assertIn("live video stream", vis_resps[0].response["result"])

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
