from __future__ import annotations

import asyncio
import os
import queue
import re
import threading
import time
from typing import Any, Callable

from jarvis.core.audio_cues import play_listening_chime
from jarvis.core.trace import TraceLogger, is_dry_run_enabled
from jarvis.pc.audio_routing import register_audio_output_refresh_hook
from jarvis.pc.vision_tools import (
    _is_sensitive_screen_context,
    capture_screen_jpeg,
    format_active_window_context,
    get_active_window_info,
)
from jarvis.channels.wake_word import matches_sleep_phrase, matches_stop_phrase

DEFAULT_GEMINI_LIVE_MODEL = "gemini-4-live"
DEFAULT_GEMINI_LIVE_VOICE = "Charon"
DEFAULT_SCREEN_WATCH_TIMEOUT_SECS = 90.0
DEFAULT_SCREEN_FPS = 1.0
INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
INPUT_BLOCKSIZE = 800  # 50ms @ 16kHz (low-latency streaming)
OUTPUT_BLOCKSIZE = 480  # 20ms @ 24kHz (fast playback & barge-in)

# Fast state-changing & gated tools that run BLOCKING so Gemini waits for real tool output.
BLOCKING_TOOLS: frozenset[str] = frozenset(
    {
        "manage_notes",
        "manage_tasks",
        "manage_calendar",
        "open_target",
        "set_preference",
        "pc_control",
        "read_clipboard",
        "ask_screen",
        "screen_cursor",
        "manage_task_plan",
        "handoff_gemini_task",
        "stage_whatsapp_draft_pc",
    }
)

# Slow background tools executed asynchronously by Agent-2 workers (NON_BLOCKING + WHEN_IDLE)
# so Agent-1 stays continuously listening and responsive without ever dropping the live WebSocket.
NON_BLOCKING_TOOLS: frozenset[str] = frozenset(
    {
        "web_search",
        "delegate_task",
        "manage_skills",
        "trigger_n8n_automation",
    }
)

# Tool parameter schemas matching tools.py handlers (only active --mode tools are registered).
TOOL_SCHEMA_SPECS: dict[str, dict[str, Any]] = {
    "manage_notes": {
        "description": "Save, search/list, or delete notes in persistent memory.",
        "properties": {
            "action": {"type": "STRING", "description": "One of: 'save', 'get', or 'delete'."},
            "content": {"type": "STRING", "description": "Note text to remember (for action='save')."},
            "query": {"type": "STRING", "description": "Search query or note ID (for action='get' or 'delete')."},
            "durability": {
                "type": "STRING",
                "description": "Either 'durable' (default) or 'ephemeral' (24h TTL, for action='save').",
            },
        },
        "required": ["action"],
    },
    "manage_tasks": {
        "description": (
            "Add, complete, or list pending tasks (synced with Google Tasks), OR run the unified daily briefing "
            "(action='briefing') fusing today's Google Calendar + Google Tasks + local tasks + linked Gemini scheduled reports."
        ),
        "properties": {
            "action": {"type": "STRING", "description": "One of: 'add', 'complete', 'list', or 'briefing'."},
            "title": {"type": "STRING", "description": "Task title or substring (for action='add' or 'complete')."},
            "due_time": {"type": "STRING", "description": "Optional due time (for action='add')."},
            "include_gemini_report": {
                "type": "BOOLEAN",
                "description": "For action='briefing' (default true) or 'list': include linked Gemini scheduled reports.",
            },
            "days_ahead": {
                "type": "INTEGER",
                "description": "Days of calendar events to include in briefing (default 1).",
            },
        },
        "required": ["action"],
    },
    "manage_calendar": {
        "description": (
            "Manage Google Calendar events: 'add' (with phone popup reminder), 'get' (list upcoming), "
            "'reschedule', or 'delete' (always call with confirm=false first for delete)."
        ),
        "properties": {
            "action": {"type": "STRING", "description": "One of: 'add', 'get', 'reschedule', or 'delete'."},
            "title": {"type": "STRING", "description": "Event title or keyword."},
            "start_time": {"type": "STRING", "description": "Natural start date/time (for action='add')."},
            "new_start_time": {"type": "STRING", "description": "New start date/time (for action='reschedule')."},
            "duration_minutes": {"type": "INTEGER", "description": "Duration in minutes."},
            "reminder_minutes": {"type": "INTEGER", "description": "Popup reminder minutes before start."},
            "days_ahead": {"type": "INTEGER", "description": "Days ahead to list (default 7, for action='get')."},
            "description": {"type": "STRING", "description": "Optional notes."},
            "confirm": {"type": "BOOLEAN", "description": "For delete: false first to preview, true only after user confirms."},
        },
        "required": ["action"],
    },
    "open_target": {
        "description": (
            "Open an installed Windows desktop app (kind='app' — automatically discovers Desktop & Start Menu apps like "
            "WhatsApp, CapCut, Zoom, WPS Office, Antigravity, Spotify, Chrome, VS Code, plus saved app.* shortcuts; "
            "always use kind='app', name='whatsapp' for 'Open WhatsApp' unless the user explicitly asks for WhatsApp Web), "
            "local folder (kind='folder', including desktop, documents, downloads, pictures, videos, music, jarvis, or list_only=true), "
            "or HTTPS website (kind='website'). To search Google in a browser tab, ALWAYS use kind='website', "
            "name='google', query='<search terms>'—NEVER substitute an unrelated saved shortcut like google_ai_studio. "
            "To open an unknown website by name, pass kind='website', name='<exact site name>', "
            "confirm=false first so Jarvis finds the official URL and asks the user 'Is this the website you need?' before opening with confirm=true. "
            "Supports autoplay=true on youtube_music/youtube."
        ),
        "properties": {
            "kind": {"type": "STRING", "description": "One of: 'app', 'folder', or 'website'."},
            "name": {"type": "STRING", "description": "Allowlisted app, folder, or website alias (use 'google' for browser Google search, or the exact requested site name)."},
            "list_only": {"type": "BOOLEAN", "description": "For kind='folder': true to list files read-only instead of opening File Explorer."},
            "query": {"type": "STRING", "description": "For kind='website': search query (supported on google, youtube, youtube_music, wikipedia, github)."},
            "autoplay": {"type": "BOOLEAN", "description": "For kind='website': true to directly play top YouTube Music/YouTube result."},
            "confirm": {"type": "BOOLEAN", "description": "For unknown websites: false first to preview and ask user, true only after user confirms."},
        },
        "required": ["kind", "name"],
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
    "pc_control": {
        "description": (
            "Control Windows PC safely: status, set_volume (0-100), mute, unmute, "
            "switch_audio_bluetooth (switch Windows & Jarvis audio output to Bluetooth earbuds/headphones), "
            "switch_audio_speakers (switch audio output back to PC speakers), list_audio_devices, "
            "media_play_pause, media_next, media_prev, coding_mode, deep_work, wrap_up, "
            "minimize_window, minimize_all, close_window, close_tab, new_tab, address_bar, "
            "select_all (Ctrl+A), copy (Ctrl+C), copy_all (Ctrl+A then Ctrl+C), paste (Ctrl+V), "
            "undo (Ctrl+Z), redo (Ctrl+Y), find (Ctrl+F), refresh (Ctrl+R), lock_screen, or any allowlisted shortcut. "
            "Always use pc_control for Windows keyboard shortcuts—never pass '^a' or '^c' to screen_cursor(action='type'). "
            "Always call with confirm=false first for close_window, lock_screen, or volume > 80."
        ),
        "properties": {
            "action": {"type": "STRING", "description": "PC control action name."},
            "level": {"type": "INTEGER", "description": "Optional numeric level (e.g. volume 0-100)."},
            "confirm": {"type": "BOOLEAN", "description": "Confirmation flag for sensitive actions."},
        },
        "required": ["action"],
    },
    "read_clipboard": {
        "description": (
            "Read, analyze, or clear plain text on the Windows clipboard. "
            "Leave debug=false (default) to read the exact raw clipboard text directly; "
            "pass debug=true or question='...' to analyze code, errors, or general text/documents; "
            "pass clear=true to empty the clipboard."
        ),
        "properties": {
            "debug": {"type": "BOOLEAN", "description": "Set true only to analyze/summarize/debug clipboard text; leave false to read raw text."},
            "question": {"type": "STRING", "description": "Optional question to answer about the clipboard text."},
            "clear": {"type": "BOOLEAN", "description": "Set true to empty/clear the Windows clipboard."},
        },
        "required": [],
    },
    "ask_screen": {
        "description": (
            "Capture a single on-demand screenshot and answer a question about the screen, "
            "or set save_only=true to capture and save a screenshot directly to disk without calling Gemini Vision."
        ),
        "properties": {
            "question": {"type": "STRING", "description": "Question about what is currently on screen."},
            "save_only": {
                "type": "BOOLEAN",
                "description": "Set true to save the screenshot directly to data/screenshots/ without analyzing it.",
            },
        },
        "required": [],
    },
    "screen_cursor": {
        "description": (
            "Visually locate a UI element on screen and click, double_click, right_click, move (hover), "
            "scroll_up, scroll_down, copy text/prompt to clipboard ('copy'), or paste/enter text into a text area "
            "('paste' / 'type'). Set refine=true to upgrade a rough idea into a high-quality prompt via Jarvis's LLM router "
            "before copying/pasting, and press_enter=true to submit after pasting. Always call with confirm=false "
            "first for destructive targets (Delete, Send, Purchase, Shutdown, Uninstall, Format)."
        ),
        "properties": {
            "target": {
                "type": "STRING",
                "description": "Visual description of the UI element on screen (optional for scroll_up/scroll_down/copy, or for paste into the already-focused text box).",
            },
            "action": {
                "type": "STRING",
                "description": "Action: click (default), double_click, right_click, move, scroll_up, scroll_down, copy, paste, or type.",
            },
            "text": {
                "type": "STRING",
                "description": "Text or prompt to copy to clipboard or paste into the target text area (optional for paste if clipboard already has the text).",
            },
            "refine": {
                "type": "BOOLEAN",
                "description": "Set true to send 'text' through Jarvis's LLM router to refine it into a high-quality prompt before copying/pasting.",
            },
            "press_enter": {
                "type": "BOOLEAN",
                "description": "Set true on paste/type to press Enter right after pasting.",
            },
            "confirm": {
                "type": "BOOLEAN",
                "description": "Must be false first for destructive targets; true only after user explicitly confirms.",
            },
        },
        "required": [],
    },
    "delegate_task": {
        "description": (
            "Start an asynchronous System-2 deep planning job (powered by GLM-5.2 / multi-provider router) "
            "for complex multi-step research, debugging, or automation. Returns immediately with a plan ID "
            "and prepares a concise approval summary before executing any mutating actions."
        ),
        "properties": {
            "goal": {"type": "STRING", "description": "The complex goal or multi-step task to plan."},
            "context": {"type": "STRING", "description": "Optional untrusted extra context (snippets, logs)."},
        },
        "required": ["goal"],
    },
    "manage_skills": {
        "description": (
            "Diagnose recent errors, list, propose/upgrade from recent conversation, inspect, approve, reject, "
            "run, rollback, or delete self-authored Jarvis skills. Always preview pending skills (confirm=false) "
            "and only pass confirm=true for approve, rollback, delete, or mutating runs after explicit user approval."
        ),
        "properties": {
            "action": {
                "type": "STRING",
                "description": "One of: diagnose, list, propose, inspect, approve, reject, run, rollback, delete.",
            },
            "name": {"type": "STRING", "description": "Skill slug or name (or optional file path for diagnose)."},
            "goal": {"type": "STRING", "description": "Goal or upgrade instructions when proposing a skill."},
            "tier": {"type": "STRING", "description": "Optional tier preference: 'auto', '1', or '2'."},
            "args": {"type": "STRING", "description": "Optional JSON object string of arguments when running a skill."},
            "confirm": {
                "type": "BOOLEAN",
                "description": "Explicit user confirmation for approve, rollback, delete, or mutating runs.",
            },
            "allow_network": {
                "type": "BOOLEAN",
                "description": "Whether a Tier 2 skill may make public HTTPS GET requests (default false).",
            },
        },
        "required": ["action"],
    },
    "manage_task_plan": {
        "description": (
            "Check status, list, approve, or reject System-2 task plans. "
            "Only pass action='approve' after reading the approval summary and getting explicit user confirmation."
        ),
        "properties": {
            "action": {
                "type": "STRING",
                "description": "One of: 'list', 'pending', 'status', 'approve', 'reject'.",
            },
            "plan_id": {"type": "STRING", "description": "Optional numeric task plan ID."},
            "reason": {"type": "STRING", "description": "Optional reason when rejecting a plan."},
        },
        "required": ["action"],
    },
    "trigger_n8n_automation": {
        "description": (
            "Trigger an n8n Automation Hub workflow: WhatsApp ('send_whatsapp'), Gmail ('draft_gmail', 'send_gmail', "
            "'search_gmail' / 'summarize_unread'), Notion ('search_notion', 'save_notion_page'), Google Drive ('search_drive'), "
            "or future workflows. Always call with confirm=false first for external sends ('send_whatsapp', 'send_gmail', or custom actions) "
            "and only pass confirm=true after the user explicitly confirms."
        ),
        "properties": {
            "action": {
                "type": "STRING",
                "description": "Action name routed by n8n: 'send_whatsapp', 'draft_gmail', 'send_gmail', 'search_gmail', 'search_notion', 'save_notion_page', 'search_drive', or custom.",
            },
            "to": {
                "type": "STRING",
                "description": "Recipient phone number (for WhatsApp, with country code or saved alias like 'self') or email address (for Gmail).",
            },
            "subject": {
                "type": "STRING",
                "description": "Email subject (for Gmail) or page title (for 'save_notion_page').",
            },
            "message": {
                "type": "STRING",
                "description": "Message, email body, or Notion page content.",
            },
            "query": {
                "type": "STRING",
                "description": "Search query for 'search_gmail' (e.g. 'is:unread'), 'search_notion', or 'search_drive'.",
            },
            "payload": {
                "type": "STRING",
                "description": "Optional JSON object string with extra fields for custom/future n8n actions.",
            },
            "confirm": {
                "type": "BOOLEAN",
                "description": "Must be false first for sends/custom actions; true only after explicit user confirmation.",
            },
        },
        "required": ["action"],
    },
    "stage_whatsapp_draft_pc": {
        "description": (
            "Open a pre-filled WhatsApp Desktop composer on Windows, and optionally send the message "
            "after explicit user confirmation. By default (send=false) it stages a draft only. "
            "To send the message (press Enter or click Send via cursor control), ALWAYS call with "
            "send=true, confirm=false first to ask the user for confirmation, and only pass "
            "send=true, confirm=true (optionally use_cursor=true) after explicit user confirmation."
        ),
        "properties": {
            "to": {"type": "STRING", "description": "Recipient phone number (e.g., '+91 62811 88133') or saved contact alias."},
            "message": {"type": "STRING", "description": "Message text to pre-fill (and optionally send) in WhatsApp Desktop."},
            "send": {
                "type": "BOOLEAN",
                "description": "Set false (default) to stage a draft only, or true to actually send after confirmation.",
            },
            "confirm": {
                "type": "BOOLEAN",
                "description": "Must be false first when send=true; set true only after the user explicitly confirms sending.",
            },
            "use_cursor": {
                "type": "BOOLEAN",
                "description": "Optional: when send=true and confirm=true, click the WhatsApp Send button using screen_cursor (falls back to Enter if needed).",
            },
        },
        "required": ["to", "message"],
    },
    "handoff_gemini_task": {
        "description": (
            "Stage & Release handoff to Consumer Gemini Task Mode (https://gemini.google.com/app) for cloud, "
            "Google-ecosystem, scheduled/recurring, or multi-step web chores. Always call with confirm=false first "
            "to preview the redacted brief, and only pass confirm=true after explicit user confirmation. "
            "Use action='list' to inspect previously logged handoffs."
        ),
        "properties": {
            "action": {
                "type": "STRING",
                "description": "One of: 'stage'/'handoff' (default), 'list' (logged handoffs), or 'link_report' (bind report_target to a handoff ID).",
            },
            "handoff_id": {
                "type": "INTEGER",
                "description": "Logged handoff ID when action='link_report'.",
            },
            "goal": {
                "type": "STRING",
                "description": "The cloud/web/scheduled task objective to hand off to Gemini Task Mode.",
            },
            "schedule": {
                "type": "STRING",
                "description": "Optional schedule or recurring trigger (e.g. 'Every weekday at 8:00 AM').",
            },
            "output_format": {
                "type": "STRING",
                "description": "Optional desired output structure.",
            },
            "guardrails": {
                "type": "STRING",
                "description": "Optional extra safety constraints for Gemini.",
            },
            "context": {
                "type": "STRING",
                "description": "Optional untrusted extra context (automatically sets tainted=true and forces stage-only).",
            },
            "report_target": {
                "type": "STRING",
                "description": "Optional destination/report tag for Part-2 daily report integration.",
            },
            "tainted": {
                "type": "BOOLEAN",
                "description": "True if prompt contains untrusted web/clipboard/external text (hard-forces auto_submit=false).",
            },
            "confirm": {
                "type": "BOOLEAN",
                "description": "Must be false first to preview; true only after explicit user confirmation.",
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
        elif include_behavior and name in NON_BLOCKING_TOOLS:
            non_blocking = getattr(types.Behavior, "NON_BLOCKING", None)
            if non_blocking is not None:
                decl_kwargs["behavior"] = non_blocking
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

    extra_kwargs: dict[str, Any] = {}
    rt_cls = getattr(types, "RealtimeInputConfig", None)
    aad_cls = getattr(types, "AutomaticActivityDetection", None)
    end_sens_enum = getattr(types, "EndSensitivity", None)
    if rt_cls is not None and aad_cls is not None:
        try:
            aad_kwargs: dict[str, Any] = {
                "silence_duration_ms": 450,
                "prefix_padding_ms": 100,
            }
            if end_sens_enum is not None and hasattr(end_sens_enum, "END_SENSITIVITY_HIGH"):
                aad_kwargs["end_of_speech_sensitivity"] = end_sens_enum.END_SENSITIVITY_HIGH
            extra_kwargs["realtime_input_config"] = rt_cls(
                automatic_activity_detection=aad_cls(**aad_kwargs)
            )
        except Exception:
            pass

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
        **extra_kwargs,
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
        self.output_queue: queue.Queue[bytes] = queue.Queue(maxsize=256)
        self.should_stop = threading.Event()
        self._rebind_output_event = threading.Event()
        self._unregister_audio_hook: Callable[[], None] | None = None
        self._flush_gen = 0
        self._in_stream = None
        self._out_stream = None
        self._output_thread: threading.Thread | None = None
        self._running = False

    def request_output_rebind(self) -> None:
        """Signal the output worker to re-open the playback stream on the new Windows default audio device."""
        self._rebind_output_event.set()

    def _rebind_output_stream(self) -> None:
        try:
            import sounddevice as sd
        except Exception:
            return
        if self._out_stream is not None:
            try:
                self._out_stream.stop()
                self._out_stream.close()
            except Exception:
                pass
            self._out_stream = None
        try:
            new_stream = sd.RawOutputStream(
                samplerate=OUTPUT_SAMPLE_RATE,
                blocksize=OUTPUT_BLOCKSIZE,
                channels=1,
                dtype="int16",
            )
            new_stream.start()
            self._out_stream = new_stream
            print("[Audio] Rebound live voice output stream to new default Windows device.")
        except Exception as exc:
            print(f"[Audio] Could not rebind live voice output stream: {exc}")

    def start(self, loop: asyncio.AbstractEventLoop, mic_queue: asyncio.Queue[bytes]) -> None:
        import sounddevice as sd

        self.should_stop.clear()
        self._output_thread = threading.Thread(target=self._output_worker, daemon=True)

        def _enqueue_mic_bounded(chunk: bytes) -> None:
            if mic_queue.full():
                try:
                    mic_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                mic_queue.put_nowait(chunk)
            except asyncio.QueueFull:
                pass

        def in_callback(indata, frames, time_info, status) -> None:
            if not self.should_stop.is_set():
                chunk = bytes(indata)
                try:
                    loop.call_soon_threadsafe(_enqueue_mic_bounded, chunk)
                except Exception:
                    pass

        try:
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
            self._unregister_audio_hook = register_audio_output_refresh_hook(self.request_output_rebind)
            self._running = True
        except Exception:
            self.stop()
            raise

    def enqueue_output(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        try:
            self.output_queue.put_nowait(pcm_bytes)
        except queue.Full:
            try:
                self.output_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.output_queue.put_nowait(pcm_bytes)
            except queue.Full:
                pass

    def flush_output(self) -> int:
        """Immediately clear all queued output audio chunks (true barge-in). Returns flushed chunk count."""
        self._flush_gen += 1
        flushed = 0
        while True:
            try:
                self.output_queue.get_nowait()
                flushed += 1
            except queue.Empty:
                break
        return flushed

    def _output_worker(self) -> None:
        slice_bytes = OUTPUT_BLOCKSIZE * 2
        while not self.should_stop.is_set():
            if self._rebind_output_event.is_set():
                self._rebind_output_event.clear()
                self._rebind_output_stream()
            try:
                chunk = self.output_queue.get(timeout=0.1)
                if self._rebind_output_event.is_set():
                    self._rebind_output_event.clear()
                    self._rebind_output_stream()
                gen = self._flush_gen
                usable = len(chunk) - (len(chunk) % 2)
                if usable <= 0 or self._out_stream is None:
                    continue
                for offset in range(0, usable, slice_bytes):
                    if self.should_stop.is_set() or self._flush_gen != gen:
                        break
                    self._out_stream.write(chunk[offset : min(offset + slice_bytes, usable)])
            except queue.Empty:
                continue
            except Exception:
                if self.should_stop.is_set():
                    break

    def stop(self) -> None:
        self.should_stop.set()
        if self._unregister_audio_hook is not None:
            try:
                self._unregister_audio_hook()
            except Exception:
                pass
            self._unregister_audio_hook = None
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
        stop_event: threading.Event | None = None,
    ) -> None:
        self.client_tools = client_tools
        self.audio_bridge = audio_bridge
        self.trace_logger = trace_logger
        self.screen_watch = screen_watch or ScreenWatchController(initial_enabled=False)
        self.frame_capturer = frame_capturer or (lambda: capture_screen_jpeg(max_dim=768, quality=70))
        self.screen_interval = max(1.0, 1.0 / max(0.1, float(screen_fps)))
        self.watchdog = watchdog
        self.sleep_callback = sleep_callback
        self.stop_event = stop_event
        self._tool_call_pending = False
        self.latest_resumption_handle: str | None = None
        self._user_tx_buf: list[str] = []
        self._agent_tx_buf: list[str] = []
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self.live_vision_enabled = True

    def _flush_user_transcript(self) -> str:
        text = "".join(self._user_tx_buf).strip()
        self._user_tx_buf.clear()
        if text:
            print(f"User: {text}")
            if self.trace_logger is not None:
                self.trace_logger.log_transcript("user", text)
            if self.watchdog is not None:
                self.watchdog.touch()
            if matches_stop_phrase(text) or matches_sleep_phrase(text):
                if self.sleep_callback is not None:
                    self.sleep_callback(text)
                elif self.stop_event is not None:
                    self.stop_event.set()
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

    async def _run_non_blocking_tool(
        self,
        session: Any,
        *,
        name: str,
        call_id: Any,
        args: dict[str, Any],
    ) -> None:
        """Agent-2 background worker: executes a slow tool without blocking Agent-1 audio/conversation."""
        _, types = _import_genai()
        try:
            output = str(await self.client_tools.handle(name, args))
        except Exception as exc:
            output = f"Sorry, I ran into an error while running {name}: {exc}"
        resp_kwargs: dict[str, Any] = {
            "id": call_id,
            "name": name,
            "response": {"result": output},
        }
        sched_enum = getattr(types, "FunctionResponseScheduling", None)
        when_idle = getattr(sched_enum, "WHEN_IDLE", None) if sched_enum is not None else None
        if when_idle is not None:
            resp_kwargs["scheduling"] = when_idle
        try:
            await session.send_tool_response(function_responses=[types.FunctionResponse(**resp_kwargs)])
        except Exception as exc:
            if self.trace_logger is not None:
                self.trace_logger.log("live_bg_tool_error", tool=name, error=str(exc))

    async def _try_instant_live_vision(self, session: Any, args: dict[str, Any]) -> str | None:
        """Push one fresh JPEG frame directly into the active Gemini Live stream (<200ms, 0 REST calls)."""
        if not self.live_vision_enabled or is_dry_run_enabled():
            return None
        if str(args.get("save_only", "")).strip().lower() in {"1", "true", "yes"}:
            return None
        try:
            win_info = await asyncio.to_thread(get_active_window_info)
            win_ctx = format_active_window_context(win_info) if win_info else ""
            if win_ctx and _is_sensitive_screen_context(win_ctx):
                return (
                    "I paused screen capture because the active window appears to contain sensitive credentials "
                    "(password manager, private browsing, or .env file)."
                )
            frame_bytes, mime_type = await asyncio.to_thread(self.frame_capturer)
            if not frame_bytes:
                return None
            _, types = _import_genai()
            await session.send_realtime_input(
                video=types.Blob(data=frame_bytes, mime_type=mime_type)
            )
            if self.trace_logger is not None:
                self.trace_logger.log_tool(
                    tool="ask_screen",
                    args=args,
                    output=f"[Live 1-frame vision sent ({len(frame_bytes)} bytes)]",
                    dry_run=False,
                    mode="live",
                )
            ctx_note = f" Active window: {win_ctx}." if win_ctx else ""
            return (
                f"Captured a fresh screenshot and sent it directly to your live video stream.{ctx_note} "
                "Answer the user's question directly from the image frame you just received."
            )
        except Exception:
            return None

    def cancel_background_tasks(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()

    async def handle_tool_call(self, session: Any, tool_call: Any) -> list[Any]:
        """Dispatch slow tools to Agent-2 background workers; run fast/gated tools inline with audio gating."""
        _, types = _import_genai()
        all_calls = list(getattr(tool_call, "function_calls", None) or [])
        blocking_calls = []
        for fn_call in all_calls:
            name = str(getattr(fn_call, "name", "") or "")
            call_id = getattr(fn_call, "id", None)
            args = dict(getattr(fn_call, "args", None) or {})
            if name in NON_BLOCKING_TOOLS:
                task = asyncio.create_task(
                    self._run_non_blocking_tool(session, name=name, call_id=call_id, args=args),
                    name=f"jarvis-agent2-{name}",
                )
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            else:
                blocking_calls.append((name, call_id, args))

        if not blocking_calls:
            return []

        self._tool_call_pending = True
        if self.watchdog is not None:
            self.watchdog.pause()
        function_responses: list[Any] = []
        try:
            for name, call_id, args in blocking_calls:
                output: str | None = None
                if name == "ask_screen":
                    output = await self._try_instant_live_vision(session, args)
                if output is None:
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
                if self.watchdog is not None:
                    self.watchdog.touch()
                self._flush_agent_transcript()
                self._user_tx_buf.append(str(in_tx.text))

            out_tx = getattr(server_content, "output_transcription", None)
            if out_tx and getattr(out_tx, "text", None):
                if self.watchdog is not None:
                    self.watchdog.touch()
                self._flush_user_transcript()
                self._agent_tx_buf.append(str(out_tx.text))

            model_turn = getattr(server_content, "model_turn", None)
            if model_turn is not None:
                self._flush_user_transcript()
                for part in getattr(model_turn, "parts", None) or []:
                    inline = getattr(part, "inline_data", None)
                    data = getattr(inline, "data", None) if inline is not None else None
                    mime = str(getattr(inline, "mime_type", "") or "").lower()
                    if data and (not mime or mime.startswith("audio/pcm")):
                        if self.watchdog is not None:
                            self.watchdog.touch()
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
        stop_event=stop_event,
    )

    loop = asyncio.get_running_loop()
    mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=12)

    if play_chime and play_listening_chime(dry_run=dry_run, text_mode=False):
        await asyncio.sleep(0.18)

    attempts = 0
    try:
        audio_bridge.start(loop, mic_queue)
        print(
            f"Starting Voice Assistant (BACKEND=live, MODEL={model}, VOICE={voice_name}, "
            f"MODE={mode}, DRY_RUN={dry_run}, SCREEN={screen_enabled})... "
            "Speak into your microphone (Press Ctrl+C to exit)."
        )
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            # Drain any stale mic chunks accumulated before connecting/reconnecting
            while not mic_queue.empty():
                try:
                    mic_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            config = build_live_connect_config(
                system_prompt=system_prompt,
                client_tools=client_tools,
                voice_name=voice_name,
                resumption_handle=runner.latest_resumption_handle,
            )
            received_any_in_session = False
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
                        nonlocal received_any_in_session
                        while True:
                            if stop_event is not None and stop_event.is_set():
                                break
                            received_any = False
                            async for response in session.receive():
                                received_any = True
                                received_any_in_session = True
                                await runner.process_server_message(session, response)
                                if stop_event is not None and stop_event.is_set():
                                    return
                            if not received_any:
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
                    # Clean server close (e.g. goAway/session rotation) -> resume if we have a handle
                    if runner.latest_resumption_handle:
                        audio_bridge.flush_output()
                        print("[Gemini Live] Server rotated session; resuming...")
                        await asyncio.sleep(0.5)
                        continue
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop_event is not None and stop_event.is_set():
                    break
                audio_bridge.flush_output()
                runner.cancel_background_tasks()
                err_low = str(exc).lower()
                is_already_connected = "1008" in err_low or "already connected" in err_low
                if (not received_any_in_session or is_already_connected) and runner.latest_resumption_handle:
                    # Clear stale/conflicting resumption handle before next retry
                    runner.latest_resumption_handle = None
                attempts += 1
                if trace_logger is not None:
                    trace_logger.log("live_disconnect", model=model, attempt=attempts, error=str(exc))
                if attempts > max_reconnects:
                    print(f"Gemini Live session ended with error: {exc}")
                    raise
                backoff = 2.0 if is_already_connected else 1.0
                print(f"[Gemini Live] Connection dropped ({exc}); reconnecting ({attempts}/{max_reconnects})...")
                await asyncio.sleep(backoff)
    finally:
        runner.cancel_background_tasks()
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
        if stop_event is not None:
            raise
        return 0
    except Exception as exc:
        print(f"Gemini Live session failed to start or run: {exc}")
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
