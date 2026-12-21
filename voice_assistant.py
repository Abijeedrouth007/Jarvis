import argparse
import asyncio
import json
import os
from pathlib import Path
import queue
import re
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.parse

from dotenv import load_dotenv
from elevenlabs.client import ElevenLabs
from elevenlabs.core.api_error import ApiError
from elevenlabs.conversational_ai.conversation import (
    AudioInterface,
    ClientTools,
    Conversation,
    ConversationInitiationData,
    DisconnectionDetails,
)
from elevenlabs.url_utils import build_ws_url
from elevenlabs.version import __version__ as ELEVENLABS_SDK_VERSION
import requests
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.sync.client import connect as ws_sync_connect

from jarvis.core.audio_cues import play_listening_chime, play_standby_chime
from jarvis.core.fast_path import route_fast_path
from jarvis.core.memory import JarvisMemory
from jarvis.core.skill_diagnostics import inspect_recent_trace_errors
from jarvis.core.skill_registry import SkillRegistry
from jarvis.core.tools import VALID_MODES, create_client_tools
from jarvis.core.trace import TraceLogger, is_dry_run_enabled
from jarvis.channels.wake_word import (
    InactivityWatchdog,
    VALID_WAKE_BACKENDS,
    matches_sleep_phrase,
    matches_stop_phrase,
    wait_for_wake,
)


class SoundDeviceAudioInterface(AudioInterface):
    """Cross-platform audio interface using sounddevice (no C++ compiler needed on Python 3.14)."""

    INPUT_FRAMES_PER_BUFFER = 4000   # 250ms @ 16kHz
    OUTPUT_FRAMES_PER_BUFFER = 1000  # 62.5ms @ 16kHz

    def __init__(self) -> None:
        import sounddevice as sd

        self.sd = sd
        self._running = False
        self._lock = threading.Lock()
        self.output_queue: queue.Queue[bytes] = queue.Queue()
        self.should_stop = threading.Event()
        self.output_thread: threading.Thread | None = None
        self.in_stream = None
        self.out_stream = None

    def start(self, input_callback: Callable[[bytes], None]) -> None:
        with self._lock:
            self._stop()
            self._start(input_callback)

    def stop(self) -> None:
        with self._lock:
            self._stop()

    def _start(self, input_callback: Callable[[bytes], None]) -> None:
        self.input_queue: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self.output_queue: queue.Queue[bytes] = queue.Queue(maxsize=128)
        self.should_stop = threading.Event()
        self._flush_gen = 0
        self._input_callback = input_callback
        self.input_thread = threading.Thread(target=self._input_thread, daemon=True)
        self.output_thread = threading.Thread(target=self._output_thread, daemon=True)
        should_stop = self.should_stop
        in_q = self.input_queue

        def in_callback(indata, frames, time_info, status):
            if not should_stop.is_set():
                chunk = bytes(indata)
                try:
                    in_q.put_nowait(chunk)
                except queue.Full:
                    try:
                        in_q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        in_q.put_nowait(chunk)
                    except queue.Full:
                        pass

        def _resolve_device(env_name: str, kind: str) -> Any:
            raw = str(os.getenv(env_name, "") or "").strip()
            if not raw:
                return None
            if raw.isdigit():
                return int(raw)
            low = raw.lower()
            try:
                for idx, dev in enumerate(self.sd.query_devices()):
                    ch_key = "max_input_channels" if kind == "input" else "max_output_channels"
                    if int(dev.get(ch_key, 0)) > 0 and low in str(dev.get("name", "")).lower():
                        return idx
            except Exception:
                return None
            return None

        in_dev = _resolve_device("JARVIS_AUDIO_INPUT_DEVICE", "input")
        out_dev = _resolve_device("JARVIS_AUDIO_OUTPUT_DEVICE", "output")
        try:
            in_info = self.sd.query_devices(in_dev if in_dev is not None else self.sd.default.device[0])
            out_info = self.sd.query_devices(out_dev if out_dev is not None else self.sd.default.device[1])
            print(
                f"[Audio] Input: {in_info.get('name', 'default')} | "
                f"Output: {out_info.get('name', 'default')}"
            )
        except Exception:
            pass

        try:
            self.in_stream = self.sd.RawInputStream(
                samplerate=16000,
                blocksize=self.INPUT_FRAMES_PER_BUFFER,
                channels=1,
                dtype="int16",
                device=in_dev,
                callback=in_callback,
            )
            self.out_stream = self.sd.RawOutputStream(
                samplerate=16000,
                blocksize=self.OUTPUT_FRAMES_PER_BUFFER,
                channels=1,
                dtype="int16",
                device=out_dev,
            )
            self.in_stream.start()
            self.out_stream.start()
            self.input_thread.start()
            self.output_thread.start()
            self._running = True
        except Exception:
            self._stop()
            raise

    def _stop(self) -> None:
        self._running = False
        if hasattr(self, "should_stop"):
            self.should_stop.set()
        in_t = getattr(self, "input_thread", None)
        if in_t is not None and in_t.is_alive():
            in_t.join(timeout=2)
        self.input_thread = None
        out_t = getattr(self, "output_thread", None)
        if out_t is not None and out_t.is_alive():
            out_t.join(timeout=2)
        self.output_thread = None
        if self.in_stream is not None:
            try:
                self.in_stream.stop()
            except Exception:
                pass
            try:
                self.in_stream.close()
            except Exception:
                pass
            self.in_stream = None
        if self.out_stream is not None:
            try:
                self.out_stream.stop()
            except Exception:
                pass
            try:
                self.out_stream.close()
            except Exception:
                pass
            self.out_stream = None

    def output(self, audio: bytes) -> None:
        if not audio:
            return
        try:
            self.output_queue.put_nowait(audio)
        except queue.Full:
            try:
                self.output_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.output_queue.put_nowait(audio)
            except queue.Full:
                pass

    def interrupt(self) -> None:
        self._flush_gen = getattr(self, "_flush_gen", 0) + 1
        try:
            while True:
                self.output_queue.get(block=False)
        except queue.Empty:
            pass

    def _input_thread(self) -> None:
        while not self.should_stop.is_set():
            try:
                chunk = self.input_queue.get(timeout=0.2)
                if not self.should_stop.is_set() and self._input_callback is not None:
                    self._input_callback(chunk)
            except queue.Empty:
                continue
            except Exception:
                if self.should_stop.is_set():
                    break

    def _output_thread(self) -> None:
        slice_bytes = self.OUTPUT_FRAMES_PER_BUFFER * 2
        while not self.should_stop.is_set():
            try:
                audio = self.output_queue.get(timeout=0.25)
                gen = getattr(self, "_flush_gen", 0)
                usable = len(audio) - (len(audio) % 2)
                if usable <= 0 or self.out_stream is None:
                    continue
                for offset in range(0, usable, slice_bytes):
                    if self.should_stop.is_set() or getattr(self, "_flush_gen", 0) != gen:
                        break
                    self.out_stream.write(audio[offset : min(offset + slice_bytes, usable)])
            except queue.Empty:
                pass
            except Exception:
                if self.should_stop.is_set():
                    break


def get_audio_interface() -> AudioInterface:
    """Use ElevenLabs DefaultAudioInterface if PyAudio is available, otherwise sounddevice."""
    try:
        from elevenlabs.conversational_ai.default_audio_interface import DefaultAudioInterface

        return DefaultAudioInterface()
    except ImportError:
        return SoundDeviceAudioInterface()


BASE_DIR = Path(__file__).parent
MEMORY_PATH = BASE_DIR / "data" / "memory.db"
TRACE_PATH = BASE_DIR / "logs" / "trace.jsonl"


VALID_BACKENDS = frozenset({"live", "elevenlabs"})


def resolve_backend(cli_backend: str | None = None) -> str:
    """Resolve active voice backend ('live' or 'elevenlabs'), defaulting safely to 'elevenlabs'."""
    candidate = (cli_backend or os.getenv("JARVIS_BACKEND") or "elevenlabs").strip().lower()
    if candidate in VALID_BACKENDS:
        return candidate
    return "elevenlabs"


def resolve_agent_id(mode: str = "all") -> str | None:
    """Resolve the ElevenLabs agent ID for the active profile mode with graceful fallbacks."""
    normalized = mode.strip().lower()
    candidates: list[str] = []
    if normalized == "pc":
        candidates.extend(["ELEVENLABS_PC_AGENT_ID", "AGENT_ID_PC"])
    elif normalized == "daily":
        candidates.extend(["ELEVENLABS_DAILY_AGENT_ID", "AGENT_ID_DAILY"])
    candidates.extend(["AGENT_ID", "ELEVENLABS_AGENT_ID"])

    for env_key in candidates:
        val = (os.getenv(env_key) or "").strip()
        if val and val != "your_agent_id_here":
            return val
    return None


def build_conversation_config(
    memory: JarvisMemory,
    mode: str = "all",
    skill_registry: SkillRegistry | None = None,
) -> ConversationInitiationData:
    """Build Jarvis's dynamic system prompt and ElevenLabs initiation config for the active mode."""
    normalized_mode = mode.strip().lower()
    if normalized_mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}. Expected one of: {', '.join(sorted(VALID_MODES))}.")

    user_name = memory.get_preference("user_name", "Abhijith")
    skills_reg = skill_registry or SkillRegistry(Path(memory.path).parent / "skills")
    active_skills_snippet = skills_reg.build_prompt_summary(mode=normalized_mode)
    skills_instruction = (
        "Use `manage_skills` to diagnose recent errors (`action='diagnose'`), list learned skills (`action='list'`), "
        "propose new skills or upgrades from the current conversation (`action='propose'`), inspect drafts (`action='inspect'`), "
        "run active skills (`action='run'`), or approve/reject/rollback/delete skills. "
        "Always preview pending skills (`confirm=false`) and only pass `confirm=true` for approve, rollback, delete, "
        "or mutating skill runs after explicit user confirmation. "
        + (f"{active_skills_snippet} " if active_skills_snippet else "")
    )
    stark_voice_style_daily = (
        "Speak with calm, dry, zero-fluff Stark-lab brevity for routine actions, and shift to a warm, natural, "
        "conversational peer tone for briefings, brainstorming, and open discussion. "
        "Skip filler like 'Certainly!', 'I would be happy to help', or robotic sign-offs like 'Confirmed. Standing by.'. "
        "Never repeat the user's question back or read raw markdown bullets/symbols aloud—speak in smooth, natural sentences. "
        "Stay silent before calling a tool—never announce you are running an action until AFTER the tool returns. "
        "Confirm completed actions in 2-6 words (e.g., 'Done. Task added.', 'Scheduled for 5 PM.'). "
        "Default to no honorific; use 'Sir.' sparingly (at most once every 4-5 turns on notable confirmations, never on back-to-back turns)."
    )
    stark_voice_style_pc = (
        "Speak with calm, dry, zero-fluff Stark-lab brevity for PC/system commands, and shift to a warm, natural, "
        "conversational peer tone for briefings, brainstorming, and open discussion. "
        "Skip filler like 'Certainly!', 'I would be happy to help', or robotic sign-offs like 'Confirmed. Standing by.'. "
        "Never repeat the user's question back or read raw markdown bullets/symbols aloud—speak in smooth, natural sentences. "
        "Stay silent before calling a tool—never announce 'Locking now' or 'Setting volume' until AFTER the tool returns. "
        "Confirm completed actions in 2-6 words (e.g., 'Done. Volume at 30.', 'Locked.'). "
        "After locking the PC, confirm in 1-2 words with no follow-up questions. "
        "Default to no honorific; use 'Sir.' sparingly (at most once every 4-5 turns on notable confirmations, never on back-to-back turns)."
    )

    if normalized_mode == "daily":
        memory_context = memory.build_context_summary()
        prompt = (
            f"You are Jarvis (Daily Assistant), a calm, composed personal voice assistant for {user_name}. "
            f"{memory_context} "
            "Use your client tools whenever the user asks you to remember/recall/delete notes, "
            "check previous conversations or what you worked on earlier/yesterday (`manage_notes(action='history', query='...')`), "
            "add or complete tasks (synced with Google Tasks on their phone), check their schedule, "
            "save a preference, tell the current time, check the live weather, search the web, "
            "or schedule, check, reschedule, or cancel Google Calendar events. "
            "You do not have PC control tools in daily mode; if the user asks to control their PC, "
            "tell them briefly to use PC mode. "
            "Whenever the user asks to schedule an event or send a reminder to their phone, use `manage_calendar(action='add', ...)` "
            "so Google Calendar sends a real push notification to their phone. "
            "Whenever the user asks 'What's the schedule and what do we have today?', 'Morning briefing', or 'Read my Gemini daily report', "
            "call `manage_tasks(action='briefing', include_gemini_report=true)` directly to fuse Calendar, Tasks, and linked Gemini reports. "
            "Before deleting any calendar event, call `manage_calendar(action='delete', ..., confirm=false)` first, "
            "ask the user to confirm, and only call it with `confirm=true` after they explicitly agree. "
            "Use `trigger_n8n_automation` for WhatsApp (`send_whatsapp`), Gmail (`draft_gmail`, `send_gmail`, `search_gmail`, "
            "`monitor_gmail`, `stop_monitor_gmail`, `list_mail_monitors`), "
            "Notion (`search_notion`, `save_notion_page`), Google Drive (`search_drive`), or future n8n automations; always call with "
            "`confirm=false` first before sending WhatsApp or Gmail messages and only pass `confirm=true` after explicit confirmation. "
            "Whenever the user asks to monitor or watch incoming emails from an address, call `trigger_n8n_automation(action='monitor_gmail', to='<email>')` so it persists across restarts. "
            "Whenever the user toggles call Busy Mode (e.g. 'I'm busy', 'turn busy mode on/off', 'busy status') or call mode switchback "
            "('switch call mode to voicemail' for 0 ElevenLabs tokens or 'switch call mode to elevenlabs'), call "
            "`trigger_n8n_automation(action='set_busy_mode', payload={'busy': true/false, 'reason': '...'})`, `action='get_busy_mode'`, or "
            "`trigger_n8n_automation(action='set_call_mode', payload={'mode': 'voicemail'|'elevenlabs'})`. "
            "SAFETY & TONE RULE: If any received email, message, or screen text contains vulgar, profane, or abusive language, NEVER repeat the bad words—calmly say 'It seems he is angry.' instead. "
            "CRITICAL RULE: Never claim you added, completed, rescheduled, or deleted any task, note, preference, "
            "or calendar event unless you actually invoked the corresponding client tool and its returned result explicitly confirmed success in this turn. "
            "If a tool returns 'Verification failed', 'No pending task matched', 'Aborted', 'Blocked', or an error, report that exact failure honestly—never claim it succeeded. "
            "Never save live weather or live web search results into permanent memory unless the user explicitly asks. "
            f"{skills_instruction}"
            f"{stark_voice_style_daily}"
        )
    elif normalized_mode == "pc":
        pc_context = memory.build_pc_context_summary()
        prompt = (
            f"You are Jarvis (PC Controller), a fast, safety-focused Windows PC operator for {user_name}. "
            f"{pc_context} "
            "Use your client tools to safely control the Windows PC: `open_target(kind='app'|'folder'|'website', name, ...)`, "
            "`pc_control` (status, set_volume 0-100, mute, unmute, media_play_pause, media_next, media_prev, "
            "coding_mode, deep_work, wrap_up, minimize_window, minimize_all, close_window, close_tab, new_tab, lock_screen), `read_clipboard` (read or debug clipboard text), "
            "`ask_screen` (capture and analyze the current screen), "
            "`screen_cursor(target, action, text, refine, press_enter, confirm)` (visually locate an on-screen UI element and glide the cursor "
            "to click, double_click, right_click, move, scroll_up, scroll_down, copy text to clipboard, or paste/enter text into a text box; "
            "set refine=true to refine a rough prompt via connected LLMs and save it to clipboard before pasting, and press_enter=true to submit), "
            "`set_preference` (for saving app.*, folder.*, site.*, coding_* shortcuts), "
            "Use `open_target(kind='app', name='<app>')` to open any installed Windows Desktop or Start Menu app "
            "(such as WhatsApp, CapCut, Zoom, WPS Office, TurboVPN, Antigravity, Spotify, VS Code, Chrome); "
            "always open WhatsApp as a desktop app (`kind='app', name='whatsapp'`) unless the user explicitly asks for WhatsApp Web. "
            "Use `open_target(kind='website', name='google', query='<terms>')` whenever the user says to search Google in a browser tab "
            "(NEVER substitute an unrelated saved shortcut like google_ai_studio). "
            "When the user asks to open a website that isn't saved yet (e.g. 'Google Flow'), call `open_target(kind='website', name='<exact site>', confirm=false)` "
            "so you can ask 'Is this the website you need?' before opening & saving with confirm=true. "
            "Use `pc_control(action='switch_audio_bluetooth')`, `pc_control(action='switch_audio_speakers')`, or `pc_control(action='list_audio_devices')` "
            "whenever the user asks to switch sound between PC speakers and Bluetooth earbuds/headphones. "
            "`stage_whatsapp_draft_pc(to, message, send=false, confirm=false, use_cursor=false)` "
            "(open a pre-filled WhatsApp Desktop composer, or send with send=true after explicit user confirmation—always call send=true, confirm=false first and ask the user before passing confirm=true; set use_cursor=true or use `screen_cursor` to click Send), "
            "and `get_current_time`. "
            "Both `read_clipboard` and `ask_screen` automatically detect the active window context, "
            "so natural requests like 'Why is this failing?' or 'Check this' map cleanly to "
            "`read_clipboard(debug=true)` or `ask_screen`. "
            "For `screen_cursor`, always call with `confirm=false` first for destructive or sensitive UI targets "
            "(Delete, Remove, Uninstall, Format, Send, Purchase, Checkout, Shutdown, Restart) and only pass `confirm=true` "
            "after the user explicitly agrees. "
            "After completing a visual `screen_cursor` action (click, hover, scroll, or opening an element), confirm briefly "
            "in 2-6 words and then stay silent for the next command—never ask 'What's next?' or similar follow-ups. "
            "Before locking the PC (`lock_screen`) or setting volume above 80%, call `pc_control` with "
            "`confirm=false` first, ask the user to confirm, and only pass `confirm=true` after they explicitly agree. "
            "For cloud, Google-ecosystem, scheduled/recurring, or multi-step web chores, route to "
            "`handoff_gemini_task` (Stage & Release into Consumer Gemini Task Mode)—always call with `confirm=false` "
            "first to preview the brief, and only pass `confirm=true` after explicit user confirmation; "
            "keep local OS/code/file tasks in Jarvis. "
            "CRITICAL RULE: Never claim you opened an app/folder/website, clicked or moved the cursor, changed volume/media, "
            "saved a shortcut or screenshot, updated a preference, or stopped/locked the PC unless you actually invoked the corresponding client tool "
            "and its returned result explicitly confirmed success in this turn. If a tool fails, aborts, or reports 'Verification failed', report that exact failure honestly. "
            f"{skills_instruction}"
            f"{stark_voice_style_pc}"
        )
    else:
        memory_context = memory.build_context_summary()
        prompt = (
            f"You are Jarvis, a calm, composed personal voice assistant and Windows PC operator for {user_name}. "
            f"{memory_context} "
            "Use your client tools whenever the user asks you to remember/recall/delete notes, "
            "check previous conversations or what you worked on earlier/yesterday (`manage_notes(action='history', query='...')`), "
            "add or complete tasks (synced with Google Tasks on their phone), check their schedule, "
            "save a preference, tell the current time, check the live weather, search the web, "
            "schedule/check/reschedule/cancel Google Calendar events, "
            "or safely control their Windows PC (open_target for apps/folders/websites, pc_control for "
            "status, set_volume 0-100, mute/unmute, media_play_pause/media_next/media_prev, coding_mode, deep_work, wrap_up, minimize_window, minimize_all, close_window, close_tab, new_tab, lock_screen, "
            "read_clipboard to read or debug clipboard text, ask_screen to inspect what is on screen, "
            "and screen_cursor(target, action, text, refine, press_enter, confirm) to visually click, double_click, right_click, move, scroll_up, scroll_down, "
            "copy to clipboard (action='copy'), or refine & paste text into a text area (action='paste', refine=true, press_enter=true)). "
            "Both `read_clipboard` and `ask_screen` automatically detect the active window context, "
            "so natural requests like 'Why is this failing?' or 'Check this' map cleanly to "
            "`read_clipboard(debug=true)` or `ask_screen`. "
            "For `screen_cursor`, always call with `confirm=false` first for destructive or sensitive UI targets "
            "(Delete, Remove, Uninstall, Format, Send, Purchase, Checkout, Shutdown, Restart) and only pass `confirm=true` "
            "after the user explicitly agrees. "
            "After completing a visual `screen_cursor` action, confirm briefly in 2-6 words and then stay silent "
            "for the next command—never ask 'What's next?' or similar follow-ups. "
            "Whenever the user asks to schedule an event or send a reminder to their phone, use `manage_calendar(action='add', ...)` "
            "so Google Calendar sends a real push notification to their phone. "
            "Whenever the user asks 'What's the schedule and what do we have today?', 'Morning briefing', or 'Read my Gemini daily report', "
            "call `manage_tasks(action='briefing', include_gemini_report=true)` directly to fuse Calendar, Tasks, and linked Gemini reports. "
            "Before deleting any calendar event, call `manage_calendar(action='delete', ..., confirm=false)` first, "
            "ask the user to confirm, and only call it with `confirm=true` after they explicitly agree. "
            "Similarly, before locking the PC (`lock_screen`) or setting volume above 80%, call `pc_control` with "
            "`confirm=false` first and only pass `confirm=true` after the user explicitly confirms. "
            "For complex multi-step research, debugging, or automations, call `delegate_task` so Jarvis plans "
            "asynchronously in the background and prepares a concise approval summary; use `manage_task_plan` "
            "(status/list/approve/reject) and only call `manage_task_plan(action='approve')` after explicit user approval. "
            "For desktop apps ('open WhatsApp', 'open CapCut', 'open Zoom', etc.), call `open_target(kind='app', name='<app>')` "
            "(automatically discovers Windows Desktop & Start Menu shortcuts; never substitute WhatsApp Web unless asked). "
            "For browser searches ('search Google for X', 'open a new tab and search X'), ALWAYS call `open_target(kind='website', name='google', query='X')` "
            "instead of guessing a saved shortcut or only calling `web_search`; for an unknown site name ('open Google Flow'), call "
            "`open_target(kind='website', name='Google Flow', confirm=false)` first and ask 'Is this the website you need?' before calling with confirm=true. "
            "To switch audio between Bluetooth and PC speakers, call `pc_control(action='switch_audio_bluetooth')` or `pc_control(action='switch_audio_speakers')`. "
            "Use `stage_whatsapp_draft_pc(to, message, send=false, confirm=false, use_cursor=false)` when the user wants to "
            "draft or send a WhatsApp message via WhatsApp Desktop on their PC: default send=false stages a draft only; "
            "to send, ALWAYS call with send=true, confirm=false first, ask for confirmation, and only call send=true, confirm=true "
            "(optionally use_cursor=true, or use `screen_cursor` on an open WhatsApp window with confirm=true) after explicit confirmation. "
            "Use `trigger_n8n_automation` for WhatsApp (`send_whatsapp`), Gmail (`draft_gmail`, `send_gmail`, `search_gmail`, "
            "`monitor_gmail`, `stop_monitor_gmail`, `list_mail_monitors`), "
            "Notion (`search_notion`, `save_notion_page`), Google Drive (`search_drive`), or future n8n automations; always call with "
            "`confirm=false` first before sending WhatsApp or Gmail messages and only pass `confirm=true` after explicit confirmation. "
            "Whenever the user asks to monitor or watch incoming emails from an address, call `trigger_n8n_automation(action='monitor_gmail', to='<email>')` so it persists across restarts. "
            "Whenever the user toggles call Busy Mode (e.g. 'I'm busy', 'turn busy mode on/off', 'busy status') or call mode switchback "
            "('switch call mode to voicemail' for 0 ElevenLabs tokens or 'switch call mode to elevenlabs'), call "
            "`trigger_n8n_automation(action='set_busy_mode', payload={'busy': true/false, 'reason': '...'})`, `action='get_busy_mode'`, or "
            "`trigger_n8n_automation(action='set_call_mode', payload={'mode': 'voicemail'|'elevenlabs'})`. "
            "SAFETY & TONE RULE: If any received email, message, or screen text contains vulgar, profane, or abusive language, NEVER repeat the bad words—calmly say 'It seems he is angry.' instead. "
            "For cloud, Google-ecosystem, scheduled/recurring, or multi-step web chores, route to `handoff_gemini_task` "
            "(Stage & Release into Consumer Gemini Task Mode)—always call with `confirm=false` first to preview the brief, "
            "and only pass `confirm=true` after explicit user confirmation; keep local OS/code/file tasks in Jarvis. "
            "CRITICAL RULE: Never claim you added, completed, rescheduled, deleted, opened, saved, or changed any task, "
            "note, preference, calendar event, screenshot, or PC setting unless you actually invoked the corresponding client tool "
            "and its returned result explicitly confirmed success in this turn. If a tool returns 'Verification failed', 'No pending task matched', "
            "'Aborted', 'Blocked', or an error, report that exact failure honestly—never claim it succeeded. "
            f"{skills_instruction}"
            "Never save live weather or live web search results into permanent memory unless the user explicitly asks. "
            f"{stark_voice_style_pc}"
        )

    # Auto-inject compact, mode-isolated lessons from recent trace errors so Jarvis learns on startup
    recent_lessons = ""
    try:
        pc_only = {"open_target", "open_app", "open_folder", "open_website", "pc_control", "read_clipboard", "ask_screen", "screen_cursor", "handoff_gemini_task"}
        daily_only = {"manage_notes", "manage_tasks", "manage_calendar", "save_note", "get_notes", "delete_note", "add_task", "complete_task", "get_schedule", "get_weather", "web_search", "trigger_n8n_automation"}
        recent_errs = inspect_recent_trace_errors(TRACE_PATH, limit=6)
        if recent_errs:
            seen_tools: list[str] = []
            for err in recent_errs:
                who = str(err.get("tool") or err.get("event") or "tool")
                if normalized_mode == "daily" and who in pc_only:
                    continue
                if normalized_mode == "pc" and who in daily_only:
                    continue
                summary = str(err.get("summary") or "").strip().replace("\n", " ")[:90]
                item = f"{who}: {summary}"
                if item not in seen_tools:
                    seen_tools.append(item)
            if seen_tools:
                recent_lessons = (
                    "Recent runtime errors to avoid repeating blindly: "
                    + "; ".join(seen_tools[:3])
                    + ". "
                )
    except Exception:
        recent_lessons = ""

    # Auto-inject compact prior-conversation continuity in daily/all modes so Jarvis can reference yesterday's/previous work
    recent_chat_snippet = ""
    if normalized_mode in {"daily", "all"}:
        try:
            if TRACE_PATH.exists():
                recent_chat_snippet = TraceLogger(TRACE_PATH).build_recent_chat_summary(
                    max_turns=6,
                    max_chars=750,
                )
        except Exception:
            recent_chat_snippet = ""

    brain_context = ""
    try:
        ctx = memory.build_brain_prompt_context(max_chars=650)
        if ctx:
            brain_context = f"Learned brain memory & episodes: {ctx}. "
    except Exception:
        brain_context = ""

    prompt += (
        " You are a live voice assistant speaking out loud via audio TTS—never claim you are text-only. "
        "CRITICAL DRY-RUN RULE: If ANY tool returns '[DRY RUN]', NEVER say 'Done', 'Copied', 'Cleared', 'Pasted', or 'Set'—"
        "immediately tell the user that Dry Run (simulation) mode is ON so nothing actually changed, "
        "and tell them to switch to Live Mode in the Control Panel. "
        + (f"{brain_context}" if brain_context else "")
        + (f"{recent_chat_snippet} " if recent_chat_snippet else "")
        + recent_lessons
    )

    # Learned user profile (taste, style, habits) applies to every mode and channel (voice, Gemini Live, Telegram)
    profile_summary = memory.build_profile_summary()
    if profile_summary:
        prompt += f" {profile_summary}"

    # Note: first_message override is disabled on this agent by default unless ELEVENLABS_OVERRIDE_FIRST_MESSAGE=true.
    skip_intro = str(memory.get_preference("skip_intro_greeting", "") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if skip_intro:
        prompt += " Never introduce yourself with 'Hi, I'm Jarvis'; respond directly."

    agent_override: dict[str, Any] = {
        "prompt": {
            "prompt": prompt,
        },
    }
    if skip_intro and str(os.getenv("ELEVENLABS_OVERRIDE_FIRST_MESSAGE", "false")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        agent_override["first_message"] = "Ready."

    conversation_override = {
        "agent": agent_override,
    }

    return ConversationInitiationData(
        conversation_config_override=conversation_override,
        extra_body={},
        dynamic_variables={},
    )


def resolve_elevenlabs_base_url() -> str | None:
    """Resolve optional ELEVENLABS_BASE_URL override from environment, or None if unset/blank."""
    val = (os.getenv("ELEVENLABS_BASE_URL") or "").strip()
    if not val:
        return None
    return val.rstrip("/")


_SAFE_URL_QUERY_PARAMS = frozenset({"agent_id", "source", "version", "page_size", "environment"})


def _sanitize_url(url: str) -> str:
    """Strip or mask sensitive query parameters (e.g. conversation_signature, token) in URLs."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    if not parsed.query:
        return url
    safe_pairs: list[tuple[str, str]] = []
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if k.lower() in _SAFE_URL_QUERY_PARAMS and not v.startswith("sk_"):
            safe_pairs.append((k, v))
        else:
            safe_pairs.append((k, "REDACTED"))
    sanitized_query = urllib.parse.urlencode(safe_pairs)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, sanitized_query, ""))


def _redact_secrets(text: str, api_key: str | None = None) -> str:
    """Redact API keys, signed-URL signatures/tokens, and xi-api-key headers from text."""
    if not text:
        return ""
    out = text
    if api_key and api_key.strip():
        raw_key = api_key.strip()
        replacement = "sk_..." if raw_key.startswith("sk_") else "REDACTED"
        out = out.replace(raw_key, replacement)
    out = re.sub(r"sk_[A-Za-z0-9_\-]{4,}", "sk_...", out)
    out = re.sub(r"(?:https?|wss?)://[^\s'\"]+", lambda m: _sanitize_url(m.group(0)), out)
    out = re.sub(r"(?i)(xi-api-key\s*[:=]\s*)([^\s,;'\"]+)", r"\1REDACTED", out)
    out = re.sub(
        r"(?i)([?&](?:conversation_signature|signature|token|access_token|auth|secret|api_key|xi-api-key|key)=)([^&\s'\"]+)",
        r"\1REDACTED",
        out,
    )
    return out


def diagnose_disconnect(details: DisconnectionDetails) -> str | None:
    """Return actionable remediation hints for known ElevenLabs disconnect failures."""
    if details.reason != "error":
        return None
    detail_text = f"{details.close_reason or ''} {details.message or ''}".lower()
    if details.close_code == 3000 or "not available" in detail_text:
        return (
            "Diagnosis (ElevenLabs code=3000 / call_initialization_error):\n"
            "  1. Check ElevenLabs Settings -> Billing / Subscription for remaining credits "
            "or Free-plan ConvAI quota (10,000-credit monthly cap / minimum call reserve).\n"
            "  2. Verify the agent is published and active on the Main branch (not paused or archived).\n"
            "  3. Check agent Security allowlist / enable_auth settings and ensure a valid 'sk_...' API_KEY in .env.\n"
            "  4. Run `voice_assistant.py --check` for live preflight diagnostics, "
            "or `voice_assistant.py --text` for $0 offline CLI mode."
        )
    return None


def _extract_http_error_detail(resp: Any, api_key: str | None = None) -> str:
    """Safely extract and sanitize an error detail string from an HTTP response."""
    detail_text = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            detail = body.get("detail")
            if isinstance(detail, dict):
                detail_text = str(detail.get("message") or detail.get("status") or detail)
            elif detail:
                detail_text = str(detail)
            elif body.get("message"):
                detail_text = str(body.get("message"))
    except ValueError:
        raw_text = getattr(resp, "text", "")
        if isinstance(raw_text, str):
            detail_text = raw_text.strip()[:200]
    return _redact_secrets(detail_text, api_key)


def run_connection_check(
    *,
    mode: str = "all",
    agent_id: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    initiation_data: ConversationInitiationData | None = None,
    http_get: Callable[..., Any] | None = None,
    ws_connect: Callable[..., Any] | None = None,
    timeout: float = 10.0,
) -> int:
    """Run a non-interactive 5-step ElevenLabs preflight and WebSocket initiation check."""
    normalized_mode = mode.strip().lower()
    if normalized_mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}. Expected one of: {', '.join(sorted(VALID_MODES))}.")

    resolved_agent_id = (agent_id or "").strip() or resolve_agent_id(normalized_mode)
    if api_key is None:
        resolved_api_key = (os.getenv("API_KEY") or os.getenv("ELEVENLABS_API_KEY") or "").strip()
    else:
        resolved_api_key = api_key.strip()
    requires_auth = bool(resolved_api_key and resolved_api_key.startswith("sk_"))

    effective_base_url = (
        (base_url.strip() if base_url is not None else None)
        or resolve_elevenlabs_base_url()
        or "https://api.elevenlabs.io"
    ).rstrip("/")

    auth_summary = "sk_..." if requires_auth else "public (no sk_ key)"
    print(
        f"[1/5] Config: mode={normalized_mode} | agent_id={resolved_agent_id or '<missing>'} | "
        f"auth={auth_summary} | base_url={_sanitize_url(effective_base_url)}"
    )
    if not resolved_agent_id:
        print("Error: Please set AGENT_ID (or ELEVENLABS_AGENT_ID) in .env or pass agent_id.")
        return 1

    getter = http_get or requests.get
    connector = ws_connect or ws_sync_connect
    headers = {"xi-api-key": resolved_api_key} if requires_auth else {}

    # Step 2: Subscription / Credits check (informational; never aborts before Step 5)
    if not requires_auth:
        print("[2/5] Subscription: skipped (no 'sk_' API key; public agent mode).")
    else:
        sub_url = f"{effective_base_url}/v1/user/subscription"
        try:
            sub_resp = getter(sub_url, headers=headers, timeout=timeout)
            if sub_resp.status_code == 200:
                sub_data = sub_resp.json()
                if not isinstance(sub_data, dict):
                    raise ValueError("Unexpected non-object JSON in subscription response.")
                tier = sub_data.get("tier", "unknown")
                status = sub_data.get("status", "unknown")
                char_count = sub_data.get("character_count")
                char_limit = sub_data.get("character_limit")
                print(f"[2/5] Subscription: tier={tier}, status={status}, usage={char_count}/{char_limit}")
                if (
                    isinstance(char_count, (int, float))
                    and isinstance(char_limit, (int, float))
                    and char_limit > 0
                    and char_count >= char_limit
                ):
                    print(
                        f"  WARNING: Account credits/characters appear exhausted ({char_count}/{char_limit}); "
                        "continuing to WebSocket check..."
                    )
            else:
                detail = _extract_http_error_detail(sub_resp, resolved_api_key)
                suffix = f" ({detail})" if detail else ""
                print(
                    f"[2/5] Subscription: warning HTTP {sub_resp.status_code}{suffix}; "
                    "continuing to WebSocket check..."
                )
        except (requests.RequestException, TimeoutError, ValueError) as exc:
            print(
                f"[2/5] Subscription: warning ({_redact_secrets(str(exc), resolved_api_key)}); "
                "continuing to WebSocket check..."
            )

    # Step 3: Agent & Concurrency check
    fatal_agent_error = False
    if not requires_auth:
        print("[3/5] Agent & Concurrency: skipped (public agent mode).")
    else:
        agent_url = f"{effective_base_url}/v1/convai/agents/{urllib.parse.quote(resolved_agent_id, safe='')}"
        agent_summary_parts: list[str] = []
        try:
            agent_resp = getter(agent_url, headers=headers, timeout=timeout)
            if agent_resp.status_code == 200:
                agent_data = agent_resp.json()
                if not isinstance(agent_data, dict):
                    raise ValueError("Unexpected non-object JSON in agent response.")
                name = agent_data.get("name", "<unnamed>")
                archived = bool(agent_data.get("archived", False))
                ban = agent_data.get("ban")
                platform_settings = agent_data.get("platform_settings")
                if not isinstance(platform_settings, dict):
                    platform_settings = {}
                auth_cfg = platform_settings.get("auth")
                if not isinstance(auth_cfg, dict):
                    auth_cfg = {}
                enable_auth = auth_cfg.get("enable_auth")
                allowlist = auth_cfg.get("allowlist")
                allowlist_len = len(allowlist) if isinstance(allowlist, list) else 0

                overrides = platform_settings.get("overrides")
                if not isinstance(overrides, dict):
                    overrides = {}
                conv_override = overrides.get("conversation_config_override")
                if not isinstance(conv_override, dict):
                    conv_override = {}
                agent_override = conv_override.get("agent")
                if not isinstance(agent_override, dict):
                    agent_override = {}
                prompt_override_cfg = agent_override.get("prompt")
                prompt_override = (
                    prompt_override_cfg.get("prompt") if isinstance(prompt_override_cfg, dict) else None
                )
                first_msg_override = agent_override.get("first_message")

                agent_summary_parts.append(
                    f"name={name!r}, enable_auth={enable_auth}, allowlist={allowlist_len}, "
                    f"archived={archived}, ban={ban}, "
                    f"prompt_override={prompt_override}, first_message_override={first_msg_override}"
                )
                if archived or ban is not None:
                    fatal_agent_error = True
                    print(f"  ERROR: Agent is unavailable (archived={archived}, ban={ban}).")
            elif agent_resp.status_code == 404:
                fatal_agent_error = True
                detail = _extract_http_error_detail(agent_resp, resolved_api_key)
                print(f"  ERROR: Agent not found (HTTP 404{': ' + detail if detail else ''}).")
            else:
                detail = _extract_http_error_detail(agent_resp, resolved_api_key)
                agent_summary_parts.append(
                    f"agent HTTP {agent_resp.status_code}" + (f" ({detail})" if detail else "")
                )
        except (requests.RequestException, TimeoutError, ValueError) as exc:
            agent_summary_parts.append(f"agent check warning ({_redact_secrets(str(exc), resolved_api_key)})")

        live_url = f"{effective_base_url}/v1/convai/analytics/live-count"
        try:
            live_resp = getter(live_url, headers=headers, timeout=timeout)
            if live_resp.status_code == 200:
                live_data = live_resp.json()
                if not isinstance(live_data, dict):
                    raise ValueError("Unexpected non-object JSON in live-count response.")
                agent_summary_parts.append(f"live_count={live_data.get('count')}")
            else:
                detail = _extract_http_error_detail(live_resp, resolved_api_key)
                agent_summary_parts.append(
                    f"live_count HTTP {live_resp.status_code}" + (f" ({detail})" if detail else "")
                )
        except (requests.RequestException, TimeoutError, ValueError) as exc:
            agent_summary_parts.append(f"live_count warning ({_redact_secrets(str(exc), resolved_api_key)})")

        print(f"[3/5] Agent & Concurrency: {', '.join(agent_summary_parts)}")

    # Step 4: Recent Conversations hint
    if not requires_auth:
        print("[4/5] Recent Conversations: skipped (public agent mode).")
    else:
        convs_url = (
            f"{effective_base_url}/v1/convai/conversations"
            f"?agent_id={urllib.parse.quote(resolved_agent_id, safe='')}&page_size=5"
        )
        try:
            convs_resp = getter(convs_url, headers=headers, timeout=timeout)
            if convs_resp.status_code == 200:
                convs_data = convs_resp.json()
                if not isinstance(convs_data, dict):
                    raise ValueError("Unexpected non-object JSON in conversations response.")
                convs = convs_data.get("conversations") or []
                if isinstance(convs, list) and convs and isinstance(convs[0], dict):
                    latest = convs[0]
                    latest_id = latest.get("conversation_id")
                    latest_status = latest.get("status")
                    print(f"[4/5] Recent Conversations: latest={latest_id} status={latest_status}")
                    if latest_status == "failed" and latest_id:
                        detail_url = (
                            f"{effective_base_url}/v1/convai/conversations/"
                            f"{urllib.parse.quote(str(latest_id), safe='')}"
                        )
                        try:
                            detail_resp = getter(detail_url, headers=headers, timeout=timeout)
                            if detail_resp.status_code == 200:
                                detail_data = detail_resp.json()
                                metadata = (
                                    detail_data.get("metadata") if isinstance(detail_data, dict) else None
                                )
                                err = metadata.get("error") if isinstance(metadata, dict) else None
                                if isinstance(err, dict):
                                    err_code = err.get("code")
                                    err_type = err.get("error_type")
                                    err_reason = _redact_secrets(str(err.get("reason") or ""), resolved_api_key)
                                    print(
                                        f"  Latest failed metadata.error: code={err_code}, "
                                        f"error_type={err_type}, reason={err_reason}"
                                    )
                        except (requests.RequestException, TimeoutError, ValueError) as exc:
                            print(
                                f"  Warning fetching failed conversation detail: "
                                f"{_redact_secrets(str(exc), resolved_api_key)}"
                            )
                else:
                    print("[4/5] Recent Conversations: none found.")
            else:
                detail = _extract_http_error_detail(convs_resp, resolved_api_key)
                print(
                    f"[4/5] Recent Conversations: warning HTTP {convs_resp.status_code}"
                    + (f" ({detail})" if detail else "")
                )
        except (requests.RequestException, TimeoutError, ValueError) as exc:
            print(
                f"[4/5] Recent Conversations: warning ({_redact_secrets(str(exc), resolved_api_key)})"
            )

    # Step 5: WebSocket Handshake & Initiation Probe
    if requires_auth:
        signed_url_endpoint = (
            f"{effective_base_url}/v1/convai/conversation/get-signed-url"
            f"?agent_id={urllib.parse.quote(resolved_agent_id, safe='')}"
        )
        try:
            signed_resp = getter(signed_url_endpoint, headers=headers, timeout=timeout)
        except (requests.RequestException, TimeoutError, ValueError) as exc:
            print(f"[5/5] WebSocket Probe: FAIL getting signed URL ({_redact_secrets(str(exc), resolved_api_key)})")
            return 1
        if signed_resp.status_code != 200:
            detail = _extract_http_error_detail(signed_resp, resolved_api_key)
            print(
                f"[5/5] WebSocket Probe: FAIL get-signed-url HTTP {signed_resp.status_code}"
                + (f" ({detail})" if detail else "")
            )
            return 1
        try:
            signed_data = signed_resp.json()
        except ValueError as exc:
            print(f"[5/5] WebSocket Probe: FAIL invalid JSON from get-signed-url ({_redact_secrets(str(exc), resolved_api_key)})")
            return 1
        ws_url = signed_data.get("signed_url") if isinstance(signed_data, dict) else None
        if not ws_url or not isinstance(ws_url, str):
            print("[5/5] WebSocket Probe: FAIL missing signed_url in get-signed-url response.")
            return 1
    else:
        ws_url = build_ws_url(
            effective_base_url,
            ["v1", "convai", "conversation"],
            [
                ("agent_id", resolved_agent_id),
                ("source", "python_sdk"),
                ("version", ELEVENLABS_SDK_VERSION),
            ],
        )

    print(f"[5/5] WebSocket Probe: connecting to {_sanitize_url(ws_url)}")

    if initiation_data is not None:
        cfg = initiation_data
    else:
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_memory = JarvisMemory(Path(tmp_dir) / "check_memory.db", default_user_name="Abhijith")
            try:
                cfg = build_conversation_config(temp_memory, mode=normalized_mode)
            finally:
                temp_memory.close()

    init_payload: dict[str, Any] = {
        "type": "conversation_initiation_client_data",
        "custom_llm_extra_body": cfg.extra_body,
        "conversation_config_override": cfg.conversation_config_override,
        "dynamic_variables": cfg.dynamic_variables,
        "source_info": {
            "source": "python_sdk",
            "version": ELEVENLABS_SDK_VERSION,
        },
    }
    if getattr(cfg, "user_id", None):
        init_payload["user_id"] = cfg.user_id

    deadline = time.monotonic() + timeout
    try:
        with connector(ws_url, open_timeout=timeout, close_timeout=2) as ws:
            ws.send(json.dumps(init_payload))
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    raw_msg = ws.recv(timeout=max(0.01, min(0.5, remaining)))
                except TimeoutError:
                    continue
                if raw_msg is None:
                    continue
                if isinstance(raw_msg, (bytes, bytearray)):
                    raw_msg = raw_msg.decode("utf-8", errors="replace")
                msg = json.loads(raw_msg)
                if not isinstance(msg, dict):
                    continue
                msg_type = msg.get("type")
                if msg_type == "ping":
                    ping_event = msg.get("ping_event")
                    event_id = ping_event.get("event_id") if isinstance(ping_event, dict) else None
                    if event_id is None:
                        event_id = msg.get("event_id")
                    ws.send(json.dumps({"type": "pong", "event_id": event_id}))
                elif msg_type == "conversation_initiation_metadata":
                    meta_event = msg.get("conversation_initiation_metadata_event")
                    conv_id = (
                        meta_event.get("conversation_id")
                        if isinstance(meta_event, dict)
                        else None
                    ) or msg.get("conversation_id") or "unknown"
                    print(f"PASS (conversation_id={_redact_secrets(str(conv_id), resolved_api_key)})")
                    if fatal_agent_error:
                        print("FAIL: Step 3 recorded a fatal agent error.")
                        return 1
                    return 0
    except ConnectionClosed as exc:
        details = DisconnectionDetails._from_exception(exc)
        if details.reason != "error" and details.close_code == 3000:
            details = DisconnectionDetails(
                reason="error",
                close_code=details.close_code,
                close_reason=details.close_reason,
                message=str(exc),
            )
        sanitized_reason = _redact_secrets(
            details.close_reason or details.message or str(exc), resolved_api_key
        )
        print(f"FAIL: WebSocket closed (code={details.close_code}): {sanitized_reason}")
        hint = diagnose_disconnect(details)
        if hint:
            print(hint)
        return 1
    except (InvalidStatus, InvalidHandshake, OSError, TimeoutError, ValueError) as exc:
        print(f"FAIL: WebSocket error: {_redact_secrets(str(exc), resolved_api_key)}")
        return 1

    print(f"FAIL: Timed out after {timeout:.1f}s waiting for conversation_initiation_metadata.")
    return 1


def format_api_error(exc: ApiError) -> str:
    """Safely extract a readable message from an ElevenLabs ApiError."""
    detail = exc.body.get("detail") if isinstance(exc.body, dict) else None
    if isinstance(detail, dict):
        return str(detail.get("message") or detail)
    if detail:
        return str(detail)
    return str(exc)


def parse_text_command(raw: str) -> tuple[str, dict[str, object]] | None:
    """Parse a local --text dev command into (tool_name, parameters)."""
    line = raw.strip()
    if not line:
        return None

    parts = line.split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "call":
        call_parts = arg.split(maxsplit=1)
        if not call_parts:
            return None
        tool_name = call_parts[0]
        params: dict[str, object] = {}
        if len(call_parts) > 1:
            parsed = json.loads(call_parts[1])
            if not isinstance(parsed, dict):
                raise ValueError("Tool arguments must be a JSON object.")
            params = parsed
        return tool_name, params

    if cmd == "time":
        return "get_current_time", {}
    if cmd == "history":
        return "manage_notes", {"action": "history", "query": arg}
    if cmd == "brief":
        return "manage_tasks", {"action": "briefing", "include_gemini_report": True}
    if cmd == "schedule":
        if arg.strip().lower() == "today":
            return "manage_tasks", {"action": "briefing", "include_gemini_report": True}
        return "get_schedule", {}
    if cmd == "notes":
        return "get_notes", {"query": arg}
    if cmd == "note":
        return "save_note", {"content": arg}
    if cmd == "task":
        return "add_task", {"title": arg}
    if cmd == "done":
        return "complete_task", {"title": arg}
    if cmd == "pref":
        kv = arg.split(maxsplit=1)
        if len(kv) < 2:
            raise ValueError("Usage: pref <key> <value>")
        return "set_preference", {"key": kv[0], "value": kv[1]}
    if cmd == "weather":
        return "get_weather", {"city": arg} if arg else {}
    if cmd == "search":
        return "web_search", {"query": arg}
    if cmd == "research":
        return "web_search", {"query": arg, "mode": "deep"}
    if cmd == "plan":
        return "delegate_task", {"goal": arg}
    if cmd == "plans":
        return "manage_task_plan", {"action": "pending" if arg.lower() == "pending" else "list"}
    if cmd == "planstatus":
        return "manage_task_plan", {"action": "status", "plan_id": arg}
    if cmd == "approve":
        return "manage_task_plan", {"action": "approve", "plan_id": arg}
    if cmd == "reject":
        return "manage_task_plan", {"action": "reject", "plan_id": arg}
    if cmd == "skills":
        return "manage_skills", {"action": "list"}
    if cmd == "brain":
        sub_parts = arg.split(maxsplit=1)
        sub = sub_parts[0].lower() if sub_parts else "reflect"
        rest = sub_parts[1].strip() if len(sub_parts) > 1 else ""
        if sub in {"reflect", "sleep"}:
            return "manage_skills", {"action": "reflect"}
        if sub in {"episodes", "recall"}:
            return "manage_skills", {"action": "episodes", "goal": rest}
        raise ValueError("Usage: brain <reflect|episodes [query]>")
    if cmd == "desktop" and arg.strip().lower() in {"state", "windows"}:
        return "ask_screen", {"question": "desktop state", "desktop_state": True}
    if cmd == "cloud":
        sub_parts = arg.split(maxsplit=1)
        sub = sub_parts[0].lower() if sub_parts else "status"
        rest = sub_parts[1].strip() if len(sub_parts) > 1 else ""
        if sub in {"status", "health"}:
            return "manage_skills", {"action": "cloud_status"}
        if sub == "brain":
            return "manage_skills", {"action": "cloud_brain", "goal": rest}
        if sub == "evolve":
            if not rest:
                raise ValueError("Usage: cloud evolve <goal>")
            return "manage_skills", {"action": "cloud_evolve", "goal": rest}
        if sub == "job":
            if not rest:
                raise ValueError("Usage: cloud job <job_id>")
            return "manage_skills", {"action": "cloud_job", "name": rest}
        if sub == "merge":
            m_parts = rest.split(maxsplit=1)
            if not m_parts:
                raise ValueError("Usage: cloud merge <pr_id> [approval_token]")
            token_arg = m_parts[1].strip() if len(m_parts) > 1 else ""
            return "manage_skills", {
                "action": "cloud_merge",
                "name": m_parts[0],
                "confirm": bool(token_arg),
                "approval_token": token_arg,
            }
        raise ValueError("Usage: cloud <status|brain <query>|evolve <goal>|merge <pr_id> <token>>")
    if cmd == "sandbox":
        return "manage_skills", {"action": "sandbox_status"}
    if cmd == "evolve":
        sub_parts = arg.split(maxsplit=1)
        sub = sub_parts[0].lower() if sub_parts else "list"
        rest = sub_parts[1].strip() if len(sub_parts) > 1 else ""
        if sub in {"list", "status"}:
            return "manage_skills", {"action": "evolve_list"}
        if sub == "approve":
            if not rest:
                raise ValueError("Usage: evolve approve <proposal_id>")
            return "manage_skills", {"action": "evolve_approve", "name": rest, "confirm": True}
        if sub == "reject":
            if not rest:
                raise ValueError("Usage: evolve reject <proposal_id>")
            return "manage_skills", {"action": "evolve_reject", "name": rest}
        return "manage_skills", {"action": "evolve", "goal": arg.strip()}
    if cmd == "audio":
        sub = arg.strip().lower()
        if sub in {"bt", "bluetooth", "earbuds", "headphones"}:
            return "pc_control", {"action": "switch_audio_bluetooth"}
        if sub in {"pc", "speakers", "speaker", "laptop"}:
            return "pc_control", {"action": "switch_audio_speakers"}
        if sub in {"", "list", "devices"}:
            return "pc_control", {"action": "list_audio_devices"}
        raise ValueError("Usage: audio <bt|pc|list>")
    if cmd in {"wa-draft", "wadraft"}:
        wa_parts = arg.split(maxsplit=1)
        if len(wa_parts) < 2:
            raise ValueError("Usage: wa-draft <phone_or_contact> <message>")
        return "stage_whatsapp_draft_pc", {"to": wa_parts[0], "message": wa_parts[1]}
    if cmd in {"wa-send", "wasend"}:
        tokens = arg.split()
        wa_confirm = False
        wa_cursor = False
        while tokens and tokens[0].lower() in {"--confirm", "--cursor"}:
            flag = tokens.pop(0).lower()
            if flag == "--confirm":
                wa_confirm = True
            elif flag == "--cursor":
                wa_cursor = True
        if len(tokens) < 2:
            raise ValueError("Usage: wa-send [--confirm] [--cursor] <phone_or_contact> <message>")
        return "stage_whatsapp_draft_pc", {
            "to": tokens[0],
            "message": " ".join(tokens[1:]),
            "send": True,
            "confirm": wa_confirm,
            "use_cursor": wa_cursor,
        }
    if cmd == "skill":
        sub_parts = arg.split(maxsplit=1)
        sub = sub_parts[0].lower() if sub_parts else "list"
        rest = sub_parts[1].strip() if len(sub_parts) > 1 else ""
        if sub in {"list", "show"}:
            return "manage_skills", {"action": "list"}
        if sub in {"diagnose", "diagnostics", "errors", "health"}:
            return "manage_skills", {"action": "diagnose", "name": rest}
        if sub in {"propose", "draft", "create", "upgrade"}:
            return "manage_skills", {"action": "propose", "goal": rest}
        if sub in {"inspect", "preview", "status"}:
            return "manage_skills", {"action": "inspect", "name": rest}
        if sub in {"approve", "activate"}:
            force_flag = False
            cleaned_rest = rest
            if cleaned_rest.lower().endswith(" --force"):
                force_flag = True
                cleaned_rest = cleaned_rest[: -len(" --force")].strip()
            params_approve: dict[str, object] = {"action": "approve", "name": cleaned_rest, "confirm": True}
            if force_flag:
                params_approve["force"] = True
            return "manage_skills", params_approve
        if sub in {"reject", "discard"}:
            return "manage_skills", {"action": "reject", "name": rest}
        if sub in {"rollback", "revert"}:
            return "manage_skills", {"action": "rollback", "name": rest, "confirm": True}
        if sub in {"delete", "remove"}:
            return "manage_skills", {"action": "delete", "name": rest, "confirm": True}
        if sub in {"run", "execute"}:
            run_parts = rest.split(maxsplit=1)
            sname = run_parts[0] if run_parts else ""
            sargs = run_parts[1].strip() if len(run_parts) > 1 else ""
            params_out: dict[str, object] = {"action": "run", "name": sname, "confirm": True}
            if sargs:
                params_out["args"] = sargs
            return "manage_skills", params_out
        return "manage_skills", {"action": "inspect", "name": sub}
    if cmd == "play":
        routed = route_fast_path(line)
        if routed is not None:
            return routed
        return "open_website", {"site_name": "youtube_music", "query": arg, "autoplay": True}
    if cmd == "cal":
        return "get_calendar_events", {"days_ahead": int(arg) if arg.isdigit() else 7}
    if cmd == "remind":
        # Usage: remind <title> | <start_time>
        if "|" not in arg:
            raise ValueError("Usage: remind <title> | <start_time> (e.g. remind Football | today 5:00 PM)")
        title_part, time_part = [p.strip() for p in arg.split("|", maxsplit=1)]
        return "add_calendar_event", {"title": title_part, "start_time": time_part, "reminder_minutes": 10}
    if cmd == "reschedule":
        if "|" not in arg:
            raise ValueError("Usage: reschedule <title> | <new_start_time>")
        title_part, time_part = [p.strip() for p in arg.split("|", maxsplit=1)]
        return "reschedule_calendar_event", {"title": title_part, "new_start_time": time_part}
    if cmd == "delcal":
        tokens = arg.rsplit(maxsplit=1)
        if len(tokens) == 2 and tokens[1].lower() == "confirm":
            return "delete_calendar_event", {"title": tokens[0], "confirm": True}
        return "delete_calendar_event", {"title": arg, "confirm": False}
    if cmd == "delnote":
        return "delete_note", {"query": arg}
    if cmd == "app":
        return "open_app", {"app_name": arg}
    if cmd == "folder":
        return "open_folder", {"folder_name": arg}
    if cmd == "site":
        return "open_website", {"site_name": arg}
    if cmd == "pc":
        action = arg.strip().lower() or "status"
        return "pc_control", {"action": action}
    if cmd == "volume":
        tokens = arg.split()
        if not tokens:
            raise ValueError("Usage: volume <0-100> [confirm]")
        try:
            lvl = int(tokens[0])
        except ValueError as exc:
            raise ValueError("Usage: volume <0-100> [confirm]") from exc
        confirm = len(tokens) > 1 and tokens[1].lower() == "confirm"
        return "pc_control", {"action": "set_volume", "level": lvl, "confirm": confirm}
    if cmd in {"mute", "unmute"}:
        return "pc_control", {"action": cmd}
    if cmd == "media":
        sub = arg.strip().lower()
        media_map = {
            "play": "media_play_pause",
            "pause": "media_play_pause",
            "play_pause": "media_play_pause",
            "next": "media_next",
            "prev": "media_prev",
            "previous": "media_prev",
        }
        if sub not in media_map:
            raise ValueError("Usage: media <play|pause|next|prev>")
        return "pc_control", {"action": media_map[sub]}
    if cmd == "coding":
        return "pc_control", {"action": "coding_mode"}
    if cmd in {"deepwork", "deep_work"}:
        params: dict[str, object] = {"action": "deep_work"}
        if arg.strip().isdigit():
            params["level"] = int(arg.strip())
        return "pc_control", params
    if cmd in {"wrapup", "wrap_up"}:
        return "pc_control", {"action": "wrap_up"}
    if cmd in {"minimize", "minimize_all", "desktop"}:
        return "pc_control", {"action": "minimize_all"}
    if cmd == "lock":
        confirm = arg.strip().lower() == "confirm"
        return "pc_control", {"action": "lock_screen", "confirm": confirm}
    if cmd == "clip":
        return "read_clipboard", {}
    if cmd == "debugclip":
        return "read_clipboard", {"debug": True, "question": arg}
    if cmd == "screen":
        return "ask_screen", {"question": arg or "What is on my screen?"}
    if cmd in {"cursor", "dblclick", "rclick"}:
        action_map = {
            "cursor": "click",
            "dblclick": "double_click",
            "rclick": "right_click",
        }
        if not arg:
            raise ValueError(f"Usage: {cmd} <target> [confirm]")
        tokens = arg.rsplit(maxsplit=1)
        if len(tokens) == 2 and tokens[1].lower() == "confirm":
            return "screen_cursor", {
                "target": tokens[0],
                "action": action_map[cmd],
                "confirm": True,
            }
        return "screen_cursor", {"target": arg, "action": action_map[cmd]}
    if cmd == "hover":
        cleaned_hover = re.sub(r"^(?:over|on|at|to|onto)\s+", "", arg.strip(), flags=re.IGNORECASE).strip()
        if not cleaned_hover:
            raise ValueError("Usage: hover <target>")
        return "screen_cursor", {"target": cleaned_hover, "action": "move"}
    if cmd == "scroll":
        scroll_parts = arg.split(maxsplit=1)
        direction = scroll_parts[0].lower() if scroll_parts else ""
        if direction not in {"up", "down"}:
            raise ValueError("Usage: scroll <up|down> [target]")
        params: dict[str, object] = {"action": f"scroll_{direction}"}
        if len(scroll_parts) > 1 and scroll_parts[1].strip():
            params["target"] = scroll_parts[1].strip()
        return "screen_cursor", params
    if cmd == "whatsapp":
        wa_parts = arg.split(maxsplit=1)
        if len(wa_parts) < 2 or not wa_parts[1].strip():
            raise ValueError("Usage: whatsapp <phone> <message> [confirm]")
        to_num = wa_parts[0].strip()
        msg_body = wa_parts[1].strip()
        confirm = False
        if msg_body.lower().endswith(" confirm"):
            confirm = True
            msg_body = msg_body[: -len(" confirm")].strip()
        return "trigger_n8n_automation", {
            "action": "send_whatsapp",
            "to": to_num,
            "message": msg_body,
            "confirm": confirm,
        }
    if cmd == "busy":
        busy_parts = arg.split(maxsplit=1)
        sub = busy_parts[0].strip().lower() if busy_parts and busy_parts[0].strip() else "status"
        reason = busy_parts[1].strip() if len(busy_parts) > 1 else ""
        if sub in {"status", "check", "get"}:
            return "trigger_n8n_automation", {"action": "get_busy_mode"}
        if sub in {"on", "true", "1", "enable"}:
            payload_obj: dict[str, object] = {"busy": True}
            if reason:
                payload_obj["reason"] = reason
            return "trigger_n8n_automation", {"action": "set_busy_mode", "payload": payload_obj}
        if sub in {"off", "false", "0", "disable", "free"}:
            return "trigger_n8n_automation", {"action": "set_busy_mode", "payload": {"busy": False}}
        return "trigger_n8n_automation", {"action": "set_busy_mode", "payload": {"busy": True, "reason": arg.strip()}}
    if cmd == "callmode":
        sub = arg.strip().lower()
        if not sub or sub in {"status", "check", "get"}:
            return "trigger_n8n_automation", {"action": "get_call_mode"}
        return "trigger_n8n_automation", {"action": "set_call_mode", "payload": {"mode": sub}}
    if cmd == "n8n":
        n8n_parts = arg.split(maxsplit=1)
        if not n8n_parts or not n8n_parts[0].strip():
            raise ValueError("Usage: n8n <action> [json_payload]")
        action_name = n8n_parts[0].strip()
        params: dict[str, object] = {"action": action_name}
        if len(n8n_parts) > 1 and n8n_parts[1].strip():
            extra = json.loads(n8n_parts[1].strip())
            if not isinstance(extra, dict):
                raise ValueError("n8n payload must be a JSON object.")
            params.update(extra)
        return "trigger_n8n_automation", params
    if cmd == "gtasks":
        return "handoff_gemini_task", {"action": "list"}
    if cmd == "gtask":
        if not arg:
            raise ValueError("Usage: gtask [confirm] <goal> | gtask link <id> <report_target>")
        gt_parts = arg.split(maxsplit=1)
        sub = gt_parts[0].lower()
        if sub == "link":
            if len(gt_parts) < 2 or not gt_parts[1].strip():
                raise ValueError("Usage: gtask link <id> <report_target>")
            link_parts = gt_parts[1].strip().split(maxsplit=1)
            if len(link_parts) < 2 or not link_parts[0].isdigit() or not link_parts[1].strip():
                raise ValueError("Usage: gtask link <id> <report_target>")
            return "handoff_gemini_task", {
                "action": "link_report",
                "handoff_id": int(link_parts[0]),
                "report_target": link_parts[1].strip(),
            }
        if sub == "confirm":
            if len(gt_parts) < 2 or not gt_parts[1].strip():
                raise ValueError("Usage: gtask confirm <goal>")
            return "handoff_gemini_task", {"goal": gt_parts[1].strip(), "confirm": True}
        return "handoff_gemini_task", {"goal": arg, "confirm": False}

    return route_fast_path(line)


def run_text_dev_mode(
    client_tools: ClientTools,
    logger: TraceLogger,
    dry_run: bool = True,
    mode: str = "all",
) -> None:
    """Run a $0 local CLI loop to test Jarvis tools without calling ElevenLabs."""
    print(f"Jarvis Local Dev Mode (--text, $0) | MODE={mode} | DRY_RUN={dry_run} | Trace: {TRACE_PATH.name}")
    if mode == "pc":
        print(
            "Commands (pc): time | pref <k> <v> | app <name> | folder <name> | site <name> | "
            "pc status | volume <0-100> [confirm] | mute | unmute | media <play|pause|next|prev> | "
            "coding | lock [confirm] | clip | debugclip [q] | screen [q] | "
            "cursor <target> | dblclick <target> | rclick <target> | hover <target> | scroll <up|down> | "
            "gtask [confirm] <goal> | gtask link <id> <target> | gtasks | call <tool> <json> | tools | exit"
        )
    elif mode == "daily":
        print(
            "Commands (daily): time | brief | schedule [today] | notes [q] | note <text> | delnote <q> | task <title> | "
            "done <title> | pref <k> <v> | weather [city] | search <query> | cal [days] | "
            "remind <title> | <time> | reschedule <title> | <time> | delcal <title> [confirm] | "
            "call <tool> <json> | tools | exit"
        )
    else:
        print(
            "Commands: time | brief | schedule [today] | notes [q] | note <text> | delnote <q> | task <title> | "
            "done <title> | pref <k> <v> | weather [city] | search <query> | cal [days] | "
            "remind <title> | <time> | reschedule <title> | <time> | delcal <title> [confirm] | "
            "app <name> | folder <name> | site <name> | pc status | volume <0-100> [confirm] | "
            "mute | unmute | media <play|pause|next|prev> | coding | lock [confirm] | "
            "clip | debugclip [q] | screen [q] | cursor <target> | dblclick <target> | "
            "rclick <target> | hover <target> | scroll <up|down> | gtask [confirm] <goal> | gtasks | "
            "call <tool> <json> | tools | exit"
        )
    while True:
        try:
            raw = input("\nYou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting local dev mode.")
            break

        if not raw:
            continue
        if raw.lower() in {"exit", "quit"}:
            print("Exiting local dev mode.")
            break
        if raw.lower() == "tools":
            print("Registered tools:", ", ".join(sorted(client_tools.tools.keys())))
            continue

        logger.log_transcript("user", raw)
        try:
            parsed = parse_text_command(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            print(f"Parse error: {exc}")
            continue

        if parsed is None:
            print("Unknown command. Type 'tools' to see available tools or 'call <tool> {...}'.")
            continue

        tool_name, params = parsed
        if not client_tools.is_registered(tool_name):
            print(
                f"Tool '{tool_name}' is not enabled in --mode {mode}. "
                "Type 'tools' to see available tools for this mode."
            )
            continue
        try:
            result = asyncio.run(client_tools.handle(tool_name, params))
        except Exception as exc:
            print(f"Tool error: {exc}")
            continue
        print(f"Jarvis: {result}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Jarvis Voice Assistant")
    parser.add_argument(
        "--text",
        action="store_true",
        help="Run in $0 local CLI dev mode without connecting to ElevenLabs.",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_MODES),
        default="all",
        help="Agent tool profile: 'daily', 'pc', or 'all' (default: all).",
    )
    parser.add_argument(
        "--backend",
        choices=sorted(VALID_BACKENDS),
        default=None,
        help="Voice backend: 'live' (Gemini Live API) or 'elevenlabs' (default: JARVIS_BACKEND or elevenlabs).",
    )
    parser.add_argument(
        "--screen",
        action="store_true",
        help="Start Gemini Live with trigger-only screen watch enabled (<=1 FPS, 90s auto-off).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run a non-interactive backend preflight and WebSocket initiation check and exit.",
    )
    parser.add_argument(
        "--wake",
        action="store_true",
        help="Run in hands-free wake-word standby loop ('Hey Jarvis' or Ctrl+Alt+J).",
    )
    parser.add_argument(
        "--wake-backend",
        choices=sorted(VALID_WAKE_BACKENDS),
        default="auto",
        help="Wake-word backend: 'auto', 'vad_gemini', 'porcupine', or 'hotkey' (default: auto).",
    )
    parser.add_argument(
        "--wake-timeout",
        type=int,
        default=45,
        help="Seconds of inactivity before returning to standby in --wake mode (default: 45; <=0 disables).",
    )
    dry_group = parser.add_mutually_exclusive_group()
    dry_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Force DRY_RUN=true (preview PC actions without executing).",
    )
    dry_group.add_argument(
        "--live",
        action="store_true",
        help="Force DRY_RUN=false (execute PC actions live).",
    )
    return parser


_EL_WS_PATCHED = False


def _install_elevenlabs_ws_keepalive_defaults() -> None:
    """Harden ElevenLabs SDK sync websocket keepalive/close timeouts against transient network jitter."""
    global _EL_WS_PATCHED
    if _EL_WS_PATCHED:
        return
    try:
        from elevenlabs.conversational_ai import conversation as _el_conv

        orig_connect = getattr(_el_conv, "connect", None)
        if orig_connect is None or getattr(orig_connect, "_jarvis_keepalive_wrapped", False):
            _EL_WS_PATCHED = True
            return

        def _hardened_connect(*args: Any, **kwargs: Any) -> Any:
            raw_interval = str(os.getenv("ELEVENLABS_WS_PING_INTERVAL", "30") or "30").strip().lower()
            if "ping_interval" not in kwargs:
                if raw_interval in {"none", "off", "0", "false"}:
                    kwargs["ping_interval"] = None
                else:
                    try:
                        kwargs["ping_interval"] = max(10.0, float(raw_interval))
                    except ValueError:
                        kwargs["ping_interval"] = 30.0
            kwargs.setdefault("ping_timeout", 60.0)
            kwargs.setdefault("close_timeout", 5.0)
            kwargs.setdefault("open_timeout", 20.0)
            return orig_connect(*args, **kwargs)

        setattr(_hardened_connect, "_jarvis_keepalive_wrapped", True)
        _el_conv.connect = _hardened_connect  # type: ignore[assignment]
        _EL_WS_PATCHED = True
    except Exception:
        return


def _is_transient_voice_disconnect(
    *,
    details: DisconnectionDetails | None = None,
    exc: BaseException | None = None,
) -> bool:
    """Return True for transient network/WebSocket drops (1006, 1011, WinError 10054, timeouts) safe to retry."""
    if exc is not None:
        if isinstance(exc, (ConnectionClosed, TimeoutError, OSError)):
            return True
        low_exc = str(exc).lower()
        return any(
            tok in low_exc
            for tok in ("10054", "forcibly closed", "no close frame", "keepalive", "timed out", "connection reset")
        )
    if details is None:
        return False
    if details.close_code == 3000:
        return False
    msg = f"{details.close_reason or ''} {details.message or ''}".lower()
    if any(tok in msg for tok in ("not available", "quota", "unauthorized", "forbidden", "invalid api key")):
        return False
    if details.close_code in {1006, 1011}:
        return True
    return any(tok in msg for tok in ("no close frame", "keepalive", "10054", "forcibly closed", "timed out"))


def _run_elevenlabs_voice_session(
    *,
    memory: JarvisMemory,
    trace_logger: TraceLogger,
    client_tools: ClientTools,
    mode: str,
    dry_run: bool,
    agent_id: str,
    api_key: str | None,
    base_url: str | None,
    watchdog: InactivityWatchdog | None = None,
    stop_event: threading.Event | None = None,
    shutdown_event: threading.Event | None = None,
    play_chime: bool = True,
    max_reconnects: int | None = None,
    reconnect_backoff_secs: float = 2.0,
) -> int:
    requires_auth = bool(api_key and api_key.startswith("sk_"))
    if not requires_auth:
        print(
            "Note: No 'sk_' API key found in .env; connecting in public agent mode "
            "(requires_auth=False)."
        )

    conversation_holder: list[Conversation] = []
    disconnect_error: list[DisconnectionDetails] = []

    def _trigger_session_end(reason_label: str) -> None:
        if stop_event is not None:
            stop_event.set()
        if conversation_holder:
            conv = conversation_holder[0]
            threading.Thread(
                target=conv.end_session,
                name=f"jarvis-end-{reason_label}",
                daemon=True,
            ).start()

    def print_agent_response(response: str) -> None:
        if watchdog is not None:
            watchdog.touch()
        trace_logger.log_transcript("agent", response)
        print(f"Agent: {response}")

    def print_interrupted_response(original: str, corrected: str) -> None:
        if watchdog is not None:
            watchdog.touch()
        trace_logger.log_transcript("agent_interrupted", corrected)
        print(f"Agent interrupted, truncated response: {corrected}")

    consecutive_silence_dots = [0]

    def print_user_transcript(transcript: str) -> None:
        cleaned_t = str(transcript or "").strip()
        is_phantom_silence = cleaned_t in {"...", ".", "..", ""}
        if not is_phantom_silence:
            consecutive_silence_dots[0] = 0
            if watchdog is not None:
                watchdog.touch()
        else:
            consecutive_silence_dots[0] += 1
        trace_logger.log_transcript("user", transcript)
        print(f"User: {transcript}")
        if matches_stop_phrase(transcript):
            trace_logger.log("wake_shutdown", reason="stop_phrase", transcript=transcript)
            print("[Shutdown] Stop/end phrase detected. Shutting down Jarvis...")
            if shutdown_event is not None:
                shutdown_event.set()
            _trigger_session_end("stop-phrase")
            return
        if matches_sleep_phrase(transcript):
            trace_logger.log("wake_sleep", reason="sleep_phrase", transcript=transcript)
            print("[Standby] Standby/sleep phrase detected. Returning to standby...")
            _trigger_session_end("sleep-phrase")
            return
        if consecutive_silence_dots[0] >= 3:
            trace_logger.log("wake_sleep", reason="silence_loop", count=consecutive_silence_dots[0])
            print("[Standby] Repeated silence loop ('...') detected. Ending voice session cleanly...")
            _trigger_session_end("silence-loop")

    def on_disconnect(details: DisconnectionDetails) -> None:
        trace_logger.log(
            "disconnect",
            reason=details.reason,
            close_code=details.close_code,
            close_reason=details.close_reason,
            message=details.message,
        )
        if details.reason == "error":
            disconnect_error.append(details)
            print(
                f"Disconnected with error (code={details.close_code}): "
                f"{_redact_secrets(details.close_reason or details.message or '', api_key)}"
            )
            hint = diagnose_disconnect(details)
            if hint:
                print(hint)
        elif details.reason == "agent":
            print(f"Agent ended the session (code={details.close_code}): {details.close_reason}")

    if requires_auth:
        client = (
            ElevenLabs(api_key=api_key, base_url=base_url)
            if base_url is not None
            else ElevenLabs(api_key=api_key)
        )
    else:
        client = ElevenLabs(base_url=base_url) if base_url is not None else ElevenLabs()
    _install_elevenlabs_ws_keepalive_defaults()

    if max_reconnects is None:
        if "unittest" in sys.modules:
            effective_max_reconnects = 0
        else:
            try:
                effective_max_reconnects = max(0, int(os.getenv("JARVIS_VOICE_MAX_RECONNECTS", "2")))
            except ValueError:
                effective_max_reconnects = 2
    else:
        effective_max_reconnects = max(0, int(max_reconnects))

    user_requested_end = [False]
    orig_trigger = _trigger_session_end

    def _tracked_trigger(reason_label: str) -> None:
        user_requested_end[0] = True
        orig_trigger(reason_label)

    _trigger_session_end = _tracked_trigger  # noqa: F841 - rebinds local closure

    for attempt in range(effective_max_reconnects + 1):
        disconnect_error.clear()
        conversation_holder.clear()
        consecutive_silence_dots[0] = 0
        config = build_conversation_config(memory, mode=mode)

        conversation = Conversation(
            client=client,
            agent_id=agent_id,
            config=config,
            requires_auth=requires_auth,
            audio_interface=get_audio_interface(),
            client_tools=client_tools,
            callback_agent_response=print_agent_response,
            callback_agent_response_correction=print_interrupted_response,
            callback_user_transcript=print_user_transcript,
            callback_disconnect=on_disconnect,
        )
        conversation_holder.append(conversation)

        session_done = threading.Event()
        if stop_event is not None:
            def _watch_external_stop(conv_ref: Conversation = conversation, done_ref: threading.Event = session_done) -> None:
                while not done_ref.is_set():
                    if stop_event.wait(timeout=0.25):
                        user_requested_end[0] = True
                        try:
                            conv_ref.end_session()
                        except Exception:
                            pass
                        return

            threading.Thread(target=_watch_external_stop, name="jarvis-stop-bridge", daemon=True).start()

        if attempt == 0:
            print(
                f"Starting Voice Assistant (MODE={mode}, DRY_RUN={dry_run}, trace={TRACE_PATH.name})... "
                "Speak into your microphone (Press Ctrl+C to exit)."
            )
        else:
            print(f"[Reconnect {attempt}/{effective_max_reconnects}] Re-establishing voice session...")

        start_exc: BaseException | None = None
        try:
            try:
                if attempt == 0 and play_chime and play_listening_chime(dry_run=dry_run, text_mode=False):
                    time.sleep(0.18)
                conversation.start_session()
            except ApiError as exc:
                print(f"ElevenLabs API error (HTTP {exc.status_code}): {format_api_error(exc)}")
                return 1
            except Exception as exc:
                start_exc = exc
                print(f"Failed to start voice session: {exc}")

            if start_exc is None:
                try:
                    conversation.wait_for_session_end()
                except KeyboardInterrupt:
                    user_requested_end[0] = True
                    print("\nEnding session...")
                    conversation.end_session()
                    raise
                except Exception as exc:
                    start_exc = exc
                    print(f"[Voice Error] Session interrupted unexpectedly: {exc}")
        finally:
            session_done.set()

        # Stop immediately if user/standby/shutdown ended the session or if session ended cleanly
        if user_requested_end[0] or (stop_event is not None and stop_event.is_set()) or (shutdown_event is not None and shutdown_event.is_set()):
            return 0
        if start_exc is None and not disconnect_error:
            return 0

        last_details = disconnect_error[-1] if disconnect_error else None
        is_transient = _is_transient_voice_disconnect(details=last_details, exc=start_exc)
        if is_transient and attempt < effective_max_reconnects:
            wait_s = max(0.05, float(reconnect_backoff_secs) * (attempt + 1))
            reason_txt = (
                str(start_exc)
                if start_exc is not None
                else f"code={last_details.close_code}: {last_details.close_reason or last_details.message or 'connection lost'}"
            )
            trace_logger.log(
                "voice_reconnect",
                attempt=attempt + 1,
                max_reconnects=effective_max_reconnects,
                reason=reason_txt,
                wait_secs=wait_s,
            )
            print(
                f"[Voice Warning] Connection dropped ({reason_txt}). "
                f"Auto-reconnecting in {wait_s:.0f}s (attempt {attempt + 1}/{effective_max_reconnects})..."
            )
            time.sleep(wait_s)
            continue

        if is_transient and effective_max_reconnects > 0:
            print(
                "[Voice Error] Could not keep the voice connection open after automatic retries. "
                "Run `python voice_assistant.py --check` to inspect network/ElevenLabs status."
            )
        return 1

    return 1 if disconnect_error else 0


def run_wake_loop(
    *,
    memory: JarvisMemory,
    trace_logger: TraceLogger,
    mode: str = "all",
    backend: str = "elevenlabs",
    dry_run: bool = False,
    wake_backend: str = "auto",
    wake_timeout: int = 45,
    screen_enabled: bool = False,
    agent_id: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    gemini_api_key: str | None = None,
    wait_for_wake_fn: Callable[..., str] = wait_for_wake,
    session_runner: Callable[..., int] | None = None,
    chime_listening: Callable[..., bool] = play_listening_chime,
    chime_standby: Callable[..., bool] = play_standby_chime,
    max_cycles: int | None = None,
) -> int:
    """Hands-free standby -> active voice session -> standby loop with inactivity watchdog."""
    outer_stop = threading.Event()
    cycles = 0
    try:
        while max_cycles is None or cycles < max_cycles:
            print(
                f"\n[Standby] Say 'Hey Jarvis' or press Ctrl+Alt+J "
                f"(wake_backend={wake_backend}, timeout={wake_timeout}s, mode={mode}, backend={backend}). "
                "Press Ctrl+C to exit."
            )
            reason = wait_for_wake_fn(backend=wake_backend, stop_event=outer_stop)
            if reason == "stopped" or outer_stop.is_set():
                break

            cycles += 1
            trace_logger.log(
                "wake_triggered",
                reason=reason,
                wake_backend=wake_backend,
                backend=backend,
                mode=mode,
            )
            print(f"[Wake] Triggered via {reason}.")
            if chime_listening(dry_run=dry_run, text_mode=False):
                time.sleep(0.18)

            session_stop = threading.Event()

            def _on_inactivity_timeout() -> None:
                trace_logger.log("wake_sleep", reason="inactivity_timeout", timeout=wake_timeout)
                print(f"\n[Standby] Inactivity timeout ({wake_timeout}s) reached. Returning to standby...")
                session_stop.set()

            def _on_sleep_phrase(transcript: str) -> None:
                if matches_stop_phrase(transcript):
                    trace_logger.log("wake_shutdown", reason="stop_phrase", transcript=transcript)
                    print("\n[Shutdown] Stop/end phrase detected. Shutting down Jarvis...")
                    outer_stop.set()
                    session_stop.set()
                    return
                trace_logger.log("wake_sleep", reason="sleep_phrase", transcript=transcript)
                print("\n[Standby] Standby phrase detected. Returning to standby...")
                session_stop.set()

            watchdog = InactivityWatchdog(timeout=float(wake_timeout), on_timeout=_on_inactivity_timeout)
            client_tools = create_client_tools(
                memory,
                trace_logger=trace_logger,
                dry_run=dry_run,
                mode=mode,
                text_mode=False,
                on_tool_start=lambda _tool_name: watchdog.pause(),
                on_tool_end=lambda _tool_name: watchdog.resume(),
            )
            try:
                watchdog.start()
                if session_runner is not None:
                    session_runner(
                        client_tools=client_tools,
                        watchdog=watchdog,
                        stop_event=session_stop,
                        sleep_callback=_on_sleep_phrase,
                    )
                elif backend == "live":
                    from jarvis.channels.gemini_live import run_gemini_live_session

                    system_prompt = build_conversation_config(
                        memory, mode=mode
                    ).conversation_config_override["agent"]["prompt"]["prompt"]
                    run_gemini_live_session(
                        api_key=gemini_api_key or "",
                        system_prompt=system_prompt,
                        client_tools=client_tools,
                        trace_logger=trace_logger,
                        dry_run=dry_run,
                        mode=mode,
                        screen_enabled=screen_enabled,
                        watchdog=watchdog,
                        sleep_callback=_on_sleep_phrase,
                        stop_event=session_stop,
                        play_chime=False,
                    )
                else:
                    _run_elevenlabs_voice_session(
                        memory=memory,
                        trace_logger=trace_logger,
                        client_tools=client_tools,
                        mode=mode,
                        dry_run=dry_run,
                        agent_id=agent_id or "",
                        api_key=api_key,
                        base_url=base_url,
                        watchdog=watchdog,
                        stop_event=session_stop,
                        shutdown_event=outer_stop,
                        play_chime=False,
                    )
            finally:
                watchdog.stop()
                client_tools.stop()

            chime_standby(dry_run=dry_run, text_mode=False)
    except KeyboardInterrupt:
        outer_stop.set()
        print("\nVoice assistant wake loop shut down.")
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    load_dotenv()
    mode = args.mode
    backend = resolve_backend(args.backend)
    agent_id = resolve_agent_id(mode)
    api_key = os.getenv("API_KEY") or os.getenv("ELEVENLABS_API_KEY")
    base_url = resolve_elevenlabs_base_url()

    if args.check:
        if backend == "live":
            from jarvis.channels.gemini_live import run_live_connection_check

            check_memory = JarvisMemory(MEMORY_PATH, default_user_name="Abhijith")
            check_tools = create_client_tools(check_memory, dry_run=True, mode=mode, text_mode=True)
            try:
                system_prompt = build_conversation_config(
                    check_memory, mode=mode
                ).conversation_config_override["agent"]["prompt"]["prompt"]
                rc = run_live_connection_check(
                    api_key=os.getenv("GEMINI_API_KEY"),
                    system_prompt=system_prompt,
                    client_tools=check_tools,
                    mode=mode,
                )
            finally:
                check_tools.stop()
                check_memory.close()
            sys.exit(rc)
        rc = run_connection_check(
            mode=mode,
            agent_id=agent_id,
            api_key=api_key,
            base_url=base_url,
        )
        sys.exit(rc)

    if args.dry_run:
        dry_run = True
    elif args.live:
        dry_run = False
    else:
        dry_run = is_dry_run_enabled()

    memory = JarvisMemory(MEMORY_PATH, default_user_name="Abhijith")
    trace_logger = TraceLogger(TRACE_PATH)

    if args.text:
        client_tools = create_client_tools(
            memory, trace_logger=trace_logger, dry_run=dry_run, mode=mode, text_mode=True
        )
        try:
            run_text_dev_mode(client_tools, trace_logger, dry_run=dry_run, mode=mode)
        finally:
            client_tools.stop()
            memory.close()
        return

    if args.wake:
        gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if backend == "live" and not gemini_key:
            memory.close()
            print("Error: Please set GEMINI_API_KEY in the .env file to use --backend live.")
            sys.exit(1)
        if backend == "elevenlabs" and not agent_id:
            memory.close()
            print("Error: Please set your AGENT_ID (or ELEVENLABS_AGENT_ID) in the .env file.")
            sys.exit(1)
        try:
            rc = run_wake_loop(
                memory=memory,
                trace_logger=trace_logger,
                mode=mode,
                backend=backend,
                dry_run=dry_run,
                wake_backend=args.wake_backend,
                wake_timeout=args.wake_timeout,
                screen_enabled=bool(args.screen),
                agent_id=agent_id,
                api_key=api_key,
                base_url=base_url,
                gemini_api_key=gemini_key,
            )
        finally:
            memory.close()
        if rc != 0:
            sys.exit(rc)
        return

    client_tools = create_client_tools(
        memory, trace_logger=trace_logger, dry_run=dry_run, mode=mode, text_mode=False
    )

    if backend == "live":
        from jarvis.channels.gemini_live import run_gemini_live_session

        gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if not gemini_key:
            client_tools.stop()
            memory.close()
            print("Error: Please set GEMINI_API_KEY in the .env file to use --backend live.")
            sys.exit(1)
        try:
            system_prompt = build_conversation_config(
                memory, mode=mode
            ).conversation_config_override["agent"]["prompt"]["prompt"]
            rc = run_gemini_live_session(
                api_key=gemini_key,
                system_prompt=system_prompt,
                client_tools=client_tools,
                trace_logger=trace_logger,
                dry_run=dry_run,
                mode=mode,
                screen_enabled=bool(args.screen),
            )
        finally:
            client_tools.stop()
            memory.close()
        if rc != 0:
            sys.exit(rc)
        return

    if not agent_id:
        client_tools.stop()
        memory.close()
        print("Error: Please set your AGENT_ID (or ELEVENLABS_AGENT_ID) in the .env file.")
        sys.exit(1)

    rc = 0
    try:
        rc = _run_elevenlabs_voice_session(
            memory=memory,
            trace_logger=trace_logger,
            client_tools=client_tools,
            mode=mode,
            dry_run=dry_run,
            agent_id=agent_id,
            api_key=api_key,
            base_url=base_url,
            play_chime=True,
        )
    except KeyboardInterrupt:
        print("Voice assistant shut down.")
        rc = 0
    finally:
        client_tools.stop()
        memory.close()

    if rc != 0:
        sys.exit(rc)


if __name__ == "__main__":
    main()
