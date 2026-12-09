from __future__ import annotations

import asyncio
import os
import queue
import re
import threading
import time
from typing import Any, Callable

from jarvis.core.audio_cues import play_listening_chime
from jarvis.core.trace import TraceLogger
from jarvis.pc.vision_tools import capture_screen_jpeg
from jarvis.channels.wake_word import matches_sleep_phrase

DEFAULT_GEMINI_LIVE_MODEL = "gemini-4-live"
DEFAULT_GEMINI_LIVE_VOICE = "Charon"
DEFAULT_SCREEN_WATCH_TIMEOUT_SECS = 90.0
DEFAULT_SCREEN_FPS = 1.0
INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
INPUT_BLOCKSIZE = 1600  # 100ms @ 16kHz
OUTPUT_BLOCKSIZE = 1200  # 50ms @ 24kHz

# State-changing, gated, and vision tools that MUST run BLOCKING so Gemini waits for real tool output.
BLOCKING_TOOLS: frozenset[str] = frozenset(
    {
        "save_note",
        "delete_note",
        "add_task",
        "complete_task",
        "set_preference",
        "add_calendar_event",
        "reschedule_calendar_event",
        "delete_calendar_event",
        "open_app",
        "open_folder",
        "open_website",
        "pc_control",
        "read_clipboard",
        "ask_screen",
        "screen_cursor",
    }
)

# Tool parameter schemas matching tools.py handlers (only active --mode tools are registered).
TOOL_SCHEMA_SPECS: dict[str, dict[str, Any]] = {
    "save_note": {
        "description": "Save a durable or ephemeral note into persistent memory.",
        "properties": {
            "content": {"type": "STRING", "description": "Note text to remember."},
            "durability": {
                "type": "STRING",
                "description": "Either 'durable' (default) or 'ephemeral' (24h TTL).",
            },
        },
        "required": ["content"],
    },
    "get_notes": {
        "description": "Search or list saved notes using BM25 full-text search.",
        "properties": {
            "query": {"type": "STRING", "description": "Optional search query."},
        },
        "required": [],
    },
    "delete_note": {
        "description": "Delete a saved note by numeric ID or keyword.",
        "properties": {
            "query": {"type": "STRING", "description": "Note ID or matching text."},
        },
        "required": ["query"],
    },
    "add_task": {
        "description": "Add a pending task (synced with Google Tasks when authorized).",
        "properties": {
            "title": {"type": "STRING", "description": "Task title."},
            "due_time": {"type": "STRING", "description": "Optional due time."},
        },
        "required": ["title"],
    },
    "complete_task": {
        "description": "Mark a pending task as completed.",
        "properties": {
            "title": {"type": "STRING", "description": "Task title or substring."},
        },
        "required": ["title"],
    },
    "get_schedule": {
        "description": "List pending tasks and local schedule items.",
        "properties": {},
        "required": [],
    },
    "set_preference": {
        "description": "Save a user preference or PC shortcut key/value.",
        "properties": {
            "key": {"type": "STRING", "description": "Preference key."},
            "value": {"type": "STRING", "description": "Preference value."},
        },
        "required": ["key", "value"],
    },
    "get_current_time": {
        "description": "Return the current local date and time.",
        "properties": {},
        "required": [],
    },
    "get_weather": {
        "description": "Fetch live current weather for a city.",
        "properties": {
            "city": {"type": "STRING", "description": "Optional city name."},
        },
        "required": [],
    },
    "web_search": {
        "description": "Search the web for live information. Use mode='quick' (default) for a brief spoken answer, or mode='deep' to save a Markdown research brief in research/ and speak a 3-bullet TL;DR.",
        "properties": {
            "query": {"type": "STRING", "description": "Web search or research query."},
            "mode": {"type": "STRING", "description": "Either 'quick' (default) or 'deep'."},
        },
        "required": ["query"],
    },
    "add_calendar_event": {
        "description": "Create a Google Calendar event with phone popup reminder.",
        "properties": {
            "title": {"type": "STRING", "description": "Event title."},
            "start_time": {"type": "STRING", "description": "Natural start date/time."},
            "duration_minutes": {"type": "INTEGER", "description": "Duration in minutes."},
            "reminder_minutes": {"type": "INTEGER", "description": "Popup reminder minutes before start."},
            "description": {"type": "STRING", "description": "Optional notes."},
        },
        "required": ["title", "start_time"],
    },
    "get_calendar_events": {
        "description": "List upcoming Google Calendar events.",
        "properties": {
            "days_ahead": {"type": "INTEGER", "description": "Number of days ahead (default 7)."},
        },
        "required": [],
    },
    "reschedule_calendar_event": {
        "description": "Move an existing Google Calendar event to a new start time.",
        "properties": {
            "title": {"type": "STRING", "description": "Event title or keyword."},
            "new_start_time": {"type": "STRING", "description": "New start date/time."},
            "duration_minutes": {"type": "INTEGER", "description": "Optional new duration in minutes."},
        },
        "required": ["title", "new_start_time"],
    },
    "delete_calendar_event": {
        "description": "Delete a Google Calendar event. Always call with confirm=false first.",
        "properties": {
            "title": {"type": "STRING", "description": "Event title or keyword."},
            "confirm": {"type": "BOOLEAN", "description": "Must be false to preview, true only after user confirms."},
        },
        "required": ["title"],
    },
    "open_app": {
        "description": "Launch an allowlisted Windows application.",
        "properties": {
            "app_name": {"type": "STRING", "description": "Allowlisted app name or alias."},
        },
        "required": ["app_name"],
    },
    "open_folder": {
        "description": "Open an allowlisted local folder in File Explorer, or list its non-sensitive files when list_only=true.",
        "properties": {
            "folder_name": {"type": "STRING", "description": "Allowlisted folder name or alias."},
            "list_only": {"type": "BOOLEAN", "description": "Set true to list files read-only instead of opening File Explorer."},
        },
        "required": ["folder_name"],
    },
    "open_website": {
        "description": (
            "Open an allowlisted HTTPS website, auto-play a track on youtube_music/youtube (autoplay=true), "
            "or discover an unknown web app's official https:// homepage (always call with confirm=false first, "
            "then confirm=true after user agrees to open and save site.<alias>)."
        ),
        "properties": {
            "site_name": {"type": "STRING", "description": "Website alias or web app name (e.g. youtube_music, youtube, google, github, figma)."},
            "query": {"type": "STRING", "description": "Optional search or song query (e.g. 'Paaro Aditya Rikhari' on youtube_music)."},
            "autoplay": {"type": "BOOLEAN", "description": "Set true to resolve and directly open the top YouTube Music/YouTube watch URL."},
            "confirm": {"type": "BOOLEAN", "description": "For unknown web apps: false first to preview the official domain, true only after user confirms."},
        },
        "required": ["site_name"],
    },
    "pc_control": {
        "description": (
            "Control Windows PC safely: status, set_volume (0-100), mute, unmute, "
            "media_play_pause, media_next, media_prev, coding_mode, deep_work, wrap_up, minimize_all, lock_screen. "
            "Always call with confirm=false first for lock_screen or volume > 80."
        ),
        "properties": {
            "action": {"type": "STRING", "description": "PC control action name."},
            "level": {"type": "INTEGER", "description": "Optional numeric level (e.g. volume 0-100)."},
            "confirm": {"type": "BOOLEAN", "description": "Confirmation flag for sensitive actions."},
        },
        "required": ["action"],
    },
    "read_clipboard": {
        "description": "Read or debug plain text on the Windows clipboard with active-window context.",
        "properties": {
            "debug": {"type": "BOOLEAN", "description": "Set true to analyze/debug clipboard text."},
            "question": {"type": "STRING", "description": "Optional debugging question."},
        },
        "required": [],
    },
    "ask_screen": {
        "description": "Capture a single on-demand screenshot and answer a question about the screen.",
        "properties": {
            "question": {"type": "STRING", "description": "Question about what is currently on screen."},
        },
        "required": [],
    },
    "screen_cursor": {
        "description": (
            "Visually locate a UI element on screen and glide the cursor to click, double_click, "
            "right_click, move (hover), scroll_up, or scroll_down. Always call with confirm=false "
            "first for destructive targets (Delete, Send, Purchase, Shutdown, Uninstall, Format)."
        ),
        "properties": {
            "target": {
                "type": "STRING",
                "description": "Visual description of the UI element on screen (optional for scroll_up/scroll_down).",
            },
            "action": {
                "type": "STRING",
                "description": "Cursor action: click (default), double_click, right_click, move, scroll_up, or scroll_down.",
            },
            "confirm": {
                "type": "BOOLEAN",
                "description": "Must be false first for destructive targets; true only after user explicitly confirms.",
            },
        },
        "required": [],
    },
}

_START_WATCH_RE = re.compile(
    r"\b(?:watch\s+my\s+screen|start\s+watching(?:\s+my\s+screen)?|share\s+my\s+screen)\b",
    re.IGNORECASE,
)
_STOP_WATCH_RE = re.compile(
    r"\b(?:stop\s+watching(?:\s+my\s+screen)?|stop\s+sharing(?:\s+my\s+screen)?|turn\s+off\s+screen(?:\s+watch)?)\b",
    re.IGNORECASE,
)


def resolve_gemini_live_model() -> str:
    return (os.getenv("GEMINI_LIVE_MODEL") or "").strip() or DEFAULT_GEMINI_LIVE_MODEL


def resolve_gemini_live_voice() -> str:
    return (os.getenv("GEMINI_LIVE_VOICE") or "").strip() or DEFAULT_GEMINI_LIVE_VOICE


def _import_genai():
    from google import genai
    from google.genai import types

    return genai, types


def build_gemini_tool_declarations(
    client_tools: Any,
    *,
    include_behavior: bool = True,
) -> list[Any]:
    """Build google.genai FunctionDeclaration objects strictly for the active ClientTools subset.

    Set `include_behavior=False` for standard REST `generate_content` calls (which reject the
    Live-API-only `behavior` field).
    """
    _, types = _import_genai()
    active_names = list(getattr(client_tools, "tools", {}).keys())
    declarations: list[Any] = []

    for name in active_names:
        spec = TOOL_SCHEMA_SPECS.get(
            name,
            {"description": f"Execute Jarvis tool '{name}'.", "properties": {}, "required": []},
        )
        props: dict[str, Any] = {}
        for prop_name, prop_meta in spec.get("properties", {}).items():
            props[prop_name] = types.Schema(
                type=prop_meta["type"],
                description=prop_meta.get("description", ""),
            )

        schema = types.Schema(
            type="OBJECT",
            properties=props,
            required=list(spec.get("required", [])),
        )
        decl_kwargs: dict[str, Any] = {
            "name": name,
            "description": spec["description"],
            "parameters": schema,
        }
        if include_behavior and name in BLOCKING_TOOLS:
            decl_kwargs["behavior"] = types.Behavior.BLOCKING
        declarations.append(types.FunctionDeclaration(**decl_kwargs))

    return declarations


def build_live_connect_config(
    *,
    system_prompt: str,
    client_tools: Any,
    voice_name: str | None = None,
    resumption_handle: str | None = None,
) -> Any:
    """Build types.LiveConnectConfig with compression, resumption, low media resolution, and BLOCKING tools.

    Note: `thinking_config` / `thinking_level` is intentionally omitted so `Behavior.BLOCKING`
    function calls remain enabled on `gemini-4-live`.
    """
    _, types = _import_genai()
    declarations = build_gemini_tool_declarations(client_tools)
    resolved_voice = (voice_name or resolve_gemini_live_voice()).strip() or DEFAULT_GEMINI_LIVE_VOICE

    tools_list = [types.Tool(function_declarations=declarations)] if declarations else []

    return types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=system_prompt,
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=resolved_voice)
            )
        ),
        tools=tools_list,
        media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
        context_window_compression=types.ContextWindowCompressionConfig(
            sliding_window=types.SlidingWindow()
        ),
        session_resumption=types.SessionResumptionConfig(handle=resumption_handle),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )


class ScreenWatchController:
    """Trigger-only live screen-watch state with idle auto-off (never 24/7 by default)."""

    def __init__(
        self,
        *,
        initial_enabled: bool = False,
        timeout_secs: float = DEFAULT_SCREEN_WATCH_TIMEOUT_SECS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._timeout_secs = max(5.0, float(timeout_secs))
        self._clock = clock or time.monotonic
        self._enabled = bool(initial_enabled)
        self._expires_at = (self._clock() + self._timeout_secs) if self._enabled else 0.0

    def start(self) -> None:
        self._enabled = True
        self._expires_at = self._clock() + self._timeout_secs

    def stop(self) -> None:
        self._enabled = False
        self._expires_at = 0.0

    def is_active(self) -> bool:
        if not self._enabled:
            return False
        if self._clock() >= self._expires_at:
            self._enabled = False
            self._expires_at = 0.0
            return False
        return True

    def handle_transcript(self, text: str) -> str | None:
        """Inspect user transcript for screen-watch toggle phrases. Returns 'started', 'stopped', or None."""
        cleaned = (text or "").strip()
        if not cleaned:
            return None
        if _STOP_WATCH_RE.search(cleaned):
            if self._enabled:
                self.stop()
                return "stopped"
            return None
        if _START_WATCH_RE.search(cleaned):
            self.start()
            return "started"
        return None


class LiveAudioBridge:
    """Full-duplex 16kHz input / 24kHz output PCM bridge using sounddevice with instant barge-in flush."""

    def __init__(self) -> None:
        self.output_queue: queue.Queue[bytes] = queue.Queue()
        self.should_stop = threading.Event()
        self._in_stream = None
        self._out_stream = None
        self._output_thread: threading.Thread | None = None
        self._running = False

    def start(self, loop: asyncio.AbstractEventLoop, mic_queue: asyncio.Queue[bytes]) -> None:
        import sounddevice as sd

        self.should_stop.clear()
        self._output_thread = threading.Thread(target=self._output_worker, daemon=True)

        def in_callback(indata, frames, time_info, status) -> None:
            if not self.should_stop.is_set():
                chunk = bytes(indata)
                try:
                    loop.call_soon_threadsafe(mic_queue.put_nowait, chunk)
                except Exception:
                    pass

        self._in_stream = sd.RawInputStream(
            samplerate=INPUT_SAMPLE_RATE,
            blocksize=INPUT_BLOCKSIZE,
            channels=1,
            dtype="int16",
            callback=in_callback,
        )
        self._out_stream = sd.RawOutputStream(
            samplerate=OUTPUT_SAMPLE_RATE,
            blocksize=OUTPUT_BLOCKSIZE,
            channels=1,
            dtype="int16",
        )
        self._in_stream.start()
        self._out_stream.start()
        self._output_thread.start()
        self._running = True

    def enqueue_output(self, pcm_bytes: bytes) -> None:
        if pcm_bytes:
            self.output_queue.put(pcm_bytes)

    def flush_output(self) -> int:
        """Immediately clear all queued output audio chunks (true barge-in). Returns flushed chunk count."""
        flushed = 0
        while True:
            try:
                self.output_queue.get_nowait()
                flushed += 1
            except queue.Empty:
                break
        return flushed

    def _output_worker(self) -> None:
        while not self.should_stop.is_set():
            try:
                chunk = self.output_queue.get(timeout=0.1)
                if self._out_stream is not None and not self.should_stop.is_set():
                    self._out_stream.write(chunk)
            except queue.Empty:
                continue
            except Exception:
                if self.should_stop.is_set():
                    break

    def stop(self) -> None:
        self.should_stop.set()
        self.flush_output()
        if self._output_thread is not None:
            self._output_thread.join(timeout=2.0)
            self._output_thread = None
        if self._in_stream is not None:
            try:
                self._in_stream.stop()
                self._in_stream.close()
            except Exception:
                pass
            self._in_stream = None
        if self._out_stream is not None:
            try:
                self._out_stream.stop()
                self._out_stream.close()
            except Exception:
                pass
            self._out_stream = None
        self._running = False


class LiveSessionRunner:
    """Coordinates Gemini Live audio/video streaming, barge-in, and WebSocket-1008-safe tool execution."""

    def __init__(
        self,
        *,
        client_tools: Any,
        audio_bridge: LiveAudioBridge,
        trace_logger: TraceLogger | None = None,
        screen_watch: ScreenWatchController | None = None,
        frame_capturer: Callable[[], tuple[bytes, str]] | None = None,
        screen_fps: float = DEFAULT_SCREEN_FPS,
        watchdog: Any | None = None,
        sleep_callback: Callable[[str], None] | None = None,
    ) -> None:
        self.client_tools = client_tools
        self.audio_bridge = audio_bridge
        self.trace_logger = trace_logger
        self.screen_watch = screen_watch or ScreenWatchController(initial_enabled=False)
        self.frame_capturer = frame_capturer or (lambda: capture_screen_jpeg(max_dim=768, quality=70))
        self.screen_interval = max(1.0, 1.0 / max(0.1, float(screen_fps)))
        self.watchdog = watchdog
        self.sleep_callback = sleep_callback
        self._tool_call_pending = False
        self.latest_resumption_handle: str | None = None
        self._user_tx_buf: list[str] = []
        self._agent_tx_buf: list[str] = []

    def _flush_user_transcript(self) -> str:
        text = "".join(self._user_tx_buf).strip()
        self._user_tx_buf.clear()
        if text:
            print(f"User: {text}")
            if self.trace_logger is not None:
                self.trace_logger.log_transcript("user", text)
            if self.watchdog is not None:
                self.watchdog.touch()
            if self.sleep_callback is not None and matches_sleep_phrase(text):
                self.sleep_callback(text)
            toggle = self.screen_watch.handle_transcript(text)
            if toggle == "started":
                print("[Screen Watch] ON (<=1 FPS, auto-off in 90s; say 'stop watching' to end).")
            elif toggle == "stopped":
                print("[Screen Watch] OFF.")
        return text

    def _flush_agent_transcript(self, *, interrupted: bool = False) -> str:
        text = "".join(self._agent_tx_buf).strip()
        self._agent_tx_buf.clear()
        if text:
            if self.watchdog is not None:
                self.watchdog.touch()
            if interrupted:
                print(f"Agent interrupted, truncated response: {text}")
                if self.trace_logger is not None:
                    self.trace_logger.log_transcript("agent_interrupted", text)
            else:
                print(f"Agent: {text}")
                if self.trace_logger is not None:
                    self.trace_logger.log_transcript("agent", text)
        return text

    @property
    def tool_call_pending(self) -> bool:
        return self._tool_call_pending

    async def send_audio_chunk(self, session: Any, pcm_bytes: bytes) -> bool:
        """Send 16kHz PCM audio unless gated by a pending tool call (prevents WebSocket 1008)."""
        if self._tool_call_pending or not pcm_bytes:
            return False
        _, types = _import_genai()
        await session.send_realtime_input(
            audio=types.Blob(data=pcm_bytes, mime_type=f"audio/pcm;rate={INPUT_SAMPLE_RATE}")
        )
        return True

    async def send_screen_frame(self, session: Any) -> bool:
        """Send one <=768px JPEG frame when screen watch is active and no tool call is pending."""
        if self._tool_call_pending or not self.screen_watch.is_active():
            return False
        frame_bytes, mime_type = await asyncio.to_thread(self.frame_capturer)
        if not frame_bytes or self._tool_call_pending:
            return False
        _, types = _import_genai()
        await session.send_realtime_input(
            video=types.Blob(data=frame_bytes, mime_type=mime_type)
        )
        return True

    async def handle_tool_call(self, session: Any, tool_call: Any) -> list[Any]:
        """Execute function calls via tools.py while gating all realtime input to prevent WebSocket 1008."""
        _, types = _import_genai()
        self._tool_call_pending = True
        if self.watchdog is not None:
            self.watchdog.pause()
        function_responses: list[Any] = []
        try:
            for fn_call in getattr(tool_call, "function_calls", None) or []:
                name = str(getattr(fn_call, "name", "") or "")
                call_id = getattr(fn_call, "id", None)
                args = dict(getattr(fn_call, "args", None) or {})
                try:
                    output = str(await self.client_tools.handle(name, args))
                except Exception as exc:
                    output = f"Sorry, I ran into an error while running {name}: {exc}"
                function_responses.append(
                    types.FunctionResponse(
                        id=call_id,
                        name=name,
                        response={"result": output},
                    )
                )
            if function_responses:
                await session.send_tool_response(function_responses=function_responses)
        finally:
            self._tool_call_pending = False
            if self.watchdog is not None:
                self.watchdog.resume()
        return function_responses

    async def process_server_message(self, session: Any, response: Any) -> None:
        """Handle one incoming Gemini Live server message (audio, barge-in, transcriptions, tools, resumption)."""
        resumption = getattr(response, "session_resumption_update", None)
        if resumption is not None:
            new_handle = getattr(resumption, "new_handle", None)
            if new_handle:
                self.latest_resumption_handle = str(new_handle)

        server_content = getattr(response, "server_content", None)
        if server_content is not None:
            if getattr(server_content, "interrupted", False):
                self.audio_bridge.flush_output()
                self._flush_agent_transcript(interrupted=True)
                if self.trace_logger is not None:
                    self.trace_logger.log("barge_in", backend="live")

            in_tx = getattr(server_content, "input_transcription", None)
            if in_tx and getattr(in_tx, "text", None):
                self._flush_agent_transcript()
                self._user_tx_buf.append(str(in_tx.text))

            out_tx = getattr(server_content, "output_transcription", None)
            if out_tx and getattr(out_tx, "text", None):
                self._flush_user_transcript()
                self._agent_tx_buf.append(str(out_tx.text))

            model_turn = getattr(server_content, "model_turn", None)
            if model_turn is not None:
                self._flush_user_transcript()
                for part in getattr(model_turn, "parts", None) or []:
                    inline = getattr(part, "inline_data", None)
                    data = getattr(inline, "data", None) if inline is not None else None
                    if data:
                        self.audio_bridge.enqueue_output(bytes(data))

            if getattr(server_content, "turn_complete", False):
                self._flush_user_transcript()
                self._flush_agent_transcript()

        tool_call = getattr(response, "tool_call", None)
        if tool_call is not None:
            self._flush_user_transcript()
            await self.handle_tool_call(session, tool_call)


async def _run_live_session_async(
    *,
    api_key: str,
    model: str,
    voice_name: str,
    system_prompt: str,
    client_tools: Any,
    trace_logger: TraceLogger | None,
    dry_run: bool,
    mode: str,
    screen_enabled: bool,
    max_reconnects: int = 3,
    watchdog: Any | None = None,
    sleep_callback: Callable[[str], None] | None = None,
    stop_event: threading.Event | None = None,
    play_chime: bool = True,
) -> None:
    genai, _ = _import_genai()
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    audio_bridge = LiveAudioBridge()
    screen_watch = ScreenWatchController(initial_enabled=screen_enabled)
    runner = LiveSessionRunner(
        client_tools=client_tools,
        audio_bridge=audio_bridge,
        trace_logger=trace_logger,
        screen_watch=screen_watch,
        watchdog=watchdog,
        sleep_callback=sleep_callback,
    )

    loop = asyncio.get_running_loop()
    mic_queue: asyncio.Queue[bytes] = asyncio.Queue()

    if play_chime and play_listening_chime(dry_run=dry_run, text_mode=False):
        await asyncio.sleep(0.18)

    audio_bridge.start(loop, mic_queue)
    print(
        f"Starting Voice Assistant (BACKEND=live, MODEL={model}, VOICE={voice_name}, "
        f"MODE={mode}, DRY_RUN={dry_run}, SCREEN={screen_enabled})... "
        "Speak into your microphone (Press Ctrl+C to exit)."
    )

    attempts = 0
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            config = build_live_connect_config(
                system_prompt=system_prompt,
                client_tools=client_tools,
                voice_name=voice_name,
                resumption_handle=runner.latest_resumption_handle,
            )
            try:
                async with client.aio.live.connect(model=model, config=config) as session:
                    attempts = 0

                    async def mic_sender() -> None:
                        while True:
                            chunk = await mic_queue.get()
                            await runner.send_audio_chunk(session, chunk)

                    async def screen_sender() -> None:
                        while True:
                            await asyncio.sleep(runner.screen_interval)
                            await runner.send_screen_frame(session)

                    async def receiver() -> None:
                        async for response in session.receive():
                            await runner.process_server_message(session, response)
                            if stop_event is not None and stop_event.is_set():
                                break

                    tasks = [
                        asyncio.create_task(mic_sender()),
                        asyncio.create_task(screen_sender()),
                        asyncio.create_task(receiver()),
                    ]
                    if stop_event is not None:
                        async def stop_watcher() -> None:
                            while not stop_event.is_set():
                                await asyncio.sleep(0.15)

                        tasks.append(asyncio.create_task(stop_watcher()))

                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for p in pending:
                        p.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if stop_event is not None and stop_event.is_set():
                        break
                    for d in done:
                        exc = d.exception()
                        if exc is not None:
                            raise exc
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop_event is not None and stop_event.is_set():
                    break
                attempts += 1
                if trace_logger is not None:
                    trace_logger.log("live_disconnect", model=model, attempt=attempts, error=str(exc))
                if attempts > max_reconnects:
                    print(f"Gemini Live session ended with error: {exc}")
                    raise
                print(f"[Gemini Live] Connection dropped ({exc}); reconnecting ({attempts}/{max_reconnects})...")
                await asyncio.sleep(1.0)
    finally:
        audio_bridge.stop()


def run_gemini_live_session(
    *,
    api_key: str,
    system_prompt: str,
    client_tools: Any,
    trace_logger: TraceLogger | None = None,
    dry_run: bool = False,
    mode: str = "all",
    screen_enabled: bool = False,
    model: str | None = None,
    voice_name: str | None = None,
    watchdog: Any | None = None,
    sleep_callback: Callable[[str], None] | None = None,
    stop_event: threading.Event | None = None,
    play_chime: bool = True,
) -> int:
    """Run an interactive Gemini Live bidirectional voice session. Returns process exit code."""
    resolved_model = (model or resolve_gemini_live_model()).strip()
    resolved_voice = (voice_name or resolve_gemini_live_voice()).strip()
    try:
        asyncio.run(
            _run_live_session_async(
                api_key=api_key,
                model=resolved_model,
                voice_name=resolved_voice,
                system_prompt=system_prompt,
                client_tools=client_tools,
                trace_logger=trace_logger,
                dry_run=dry_run,
                mode=mode,
                screen_enabled=screen_enabled,
                watchdog=watchdog,
                sleep_callback=sleep_callback,
                stop_event=stop_event,
                play_chime=play_chime,
            )
        )
        return 0
    except KeyboardInterrupt:
        print("\nEnding Gemini Live session...")
        return 0
    except Exception:
        return 1


def run_live_connection_check(
    *,
    api_key: str | None,
    system_prompt: str,
    client_tools: Any,
    mode: str = "all",
    model: str | None = None,
    voice_name: str | None = None,
    timeout_secs: float = 12.0,
) -> int:
    """Non-interactive preflight check for Gemini Live (`--backend live --check`). Returns 0 on PASS, 1 on FAIL."""
    resolved_model = (model or resolve_gemini_live_model()).strip()
    resolved_voice = (voice_name or resolve_gemini_live_voice()).strip()
    key = (api_key or "").strip()

    key_kind = "EMPTY"
    if key.startswith("AIza"):
        key_kind = "AIza... (Google AI Studio)"
    elif key.startswith("AQ."):
        key_kind = "AQ... (Vertex Express)"
    elif key:
        key_kind = "SET (redacted)"

    print(
        f"[1/3] Gemini Live Config: mode={mode} | model={resolved_model} | "
        f"voice={resolved_voice} | api_version=v1beta | key={key_kind}"
    )
    if not key:
        print("FAIL: GEMINI_API_KEY is not set in .env.")
        return 1

    try:
        genai, _ = _import_genai()
    except Exception as exc:
        print(f"FAIL: google-genai is not installed ({exc}). Run: pip install google-genai Pillow")
        return 1

    config = build_live_connect_config(
        system_prompt=system_prompt,
        client_tools=client_tools,
        voice_name=resolved_voice,
    )
    decl_count = len(config.tools[0].function_declarations) if config.tools else 0
    print(f"[2/3] Tool Declarations: {decl_count} active tools (BLOCKING gates enabled, thinking_level omitted)")

    async def _probe() -> None:
        client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
        async with asyncio.timeout(timeout_secs):
            async with client.aio.live.connect(model=resolved_model, config=config) as session:
                await session.send_client_content(turns=[], turn_complete=False)

    print(f"[3/3] Live Handshake Probe: connecting to {resolved_model} (v1beta)...")
    try:
        asyncio.run(_probe())
        print(f"PASS (Gemini Live connected cleanly with model={resolved_model}, voice={resolved_voice})")
        return 0
    except Exception as exc:
        print(f"FAIL: Gemini Live handshake failed: {exc}")
        if key.startswith("AQ."):
            print(
                "Hint: Your GEMINI_API_KEY starts with 'AQ.' (Vertex Express key), which typically does not "
                "support Gemini Live API (bidiGenerateContent). Create a free Google AI Studio key "
                "(starts with 'AIza...') at https://aistudio.google.com/apikey and set GEMINI_API_KEY in .env."
            )
        else:
            print(
                f"Hint: Verify GEMINI_LIVE_MODEL ({resolved_model}) is enabled for your API key, "
                "or set GEMINI_LIVE_MODEL in .env."
            )
        return 1
