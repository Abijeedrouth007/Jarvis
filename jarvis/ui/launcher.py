from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, TextIO
import urllib.error
import urllib.request
import webbrowser

from dotenv import load_dotenv

from jarvis.core.memory import JarvisMemory
from jarvis.core.skill_diagnostics import diagnose_skills, format_targeted_skill_audit
from jarvis.core.skill_registry import SkillRegistry
from jarvis.core.task_orchestrator import (
    TaskOrchestrator,
    make_sync_client_tool_executor,
)
from jarvis.core.tools import VALID_MODES, create_client_tools
from jarvis.core.trace import TraceLogger, is_dry_run_enabled

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
UI_HTML_PATH = Path(__file__).resolve().parent / "control_page.html"
LOGS_DIR = PROJECT_ROOT / "logs"
DATA_DIR = PROJECT_ROOT / "data"
PID_FILE = DATA_DIR / "launcher.pid"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_LOG_LINES = 160
VALID_BACKENDS = frozenset({"live", "elevenlabs"})

VOICE_PROFILES: dict[str, dict[str, Any]] = {
    "voice_live": {
        "label": "Voice (Gemini Live)",
        "backend": "live",
        "args": ["voice_assistant.py", "--backend", "live"],
    },
    "voice_elevenlabs": {
        "label": "Voice (ElevenLabs)",
        "backend": "elevenlabs",
        "args": ["voice_assistant.py", "--backend", "elevenlabs"],
    },
    "wake_live": {
        "label": "Wake Standby (Gemini Live)",
        "backend": "live",
        "args": ["voice_assistant.py", "--wake", "--backend", "live"],
    },
    "wake_elevenlabs": {
        "label": "Wake Standby (ElevenLabs)",
        "backend": "elevenlabs",
        "args": ["voice_assistant.py", "--wake", "--backend", "elevenlabs"],
    },
}

VALID_ACTIONS = frozenset(
    {
        "start_voice",
        "start_wake",
        "start_voice_live",
        "start_voice_elevenlabs",
        "start_wake_live",
        "start_wake_elevenlabs",
        "stop_voice",
        "reload_voice",
        "start_telegram",
        "stop_telegram",
        "sync_mobile_bridge",
        "stop_all",
        "set_config",
    }
)


def _resolve_mobile_app_url(env: dict[str, str] | None = None) -> str:
    """Derive the live Mobile Companion PWA URL (/app) from N8N_CALL_BUSY_WEBHOOK_URL."""
    from urllib.parse import urlparse

    source = env if env is not None else os.environ
    raw = (source.get("N8N_CALL_BUSY_WEBHOOK_URL") or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/app"
    return ""


def guard_windowless_stdio(log_path: Path | None = None) -> None:
    """Guard sys.stdout/sys.stderr when running under pythonw.exe (where they may be None)."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    target = os.devnull
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            target = str(log_path)
        except Exception:
            target = os.devnull
    if sys.stdout is None:
        sys.stdout = open(target, "a", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(target, "a", encoding="utf-8", errors="replace")


def resolve_venv_python(project_root: Path = PROJECT_ROOT) -> Path:
    """Return the workspace .venv Python executable if present, else sys.executable."""
    candidates = [
        project_root / ".venv" / "Scripts" / "python.exe",
        project_root / ".venv" / "bin" / "python",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return Path(sys.executable)


def _creation_flags() -> int:
    if os.name == "nt":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _read_env_readiness(env: dict[str, str] | None = None) -> dict[str, bool]:
    source = env if env is not None else os.environ
    has_gemini = bool((source.get("GEMINI_API_KEY") or "").strip())
    has_elevenlabs = bool(
        (source.get("AGENT_ID") or source.get("ELEVENLABS_AGENT_ID") or "").strip()
    )
    has_telegram = bool(
        (source.get("TELEGRAM_BOT_TOKEN") or "").strip()
        and (source.get("TELEGRAM_ALLOWED_USER_IDS") or "").strip()
    )
    return {
        "gemini_live": has_gemini,
        "elevenlabs": has_elevenlabs,
        "telegram": has_telegram,
    }


def is_valid_local_host(host_header: str | None, port: int) -> bool:
    """Validate Host header strictly against 127.0.0.1 / localhost to block DNS rebinding."""
    raw = (host_header or "").strip().lower()
    if not raw:
        return False
    allowed = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        "127.0.0.1",
        "localhost",
    }
    return raw in allowed


def is_valid_local_origin(origin_header: str | None, port: int) -> bool:
    """If an Origin header is sent by a browser, require it to match our exact localhost origin."""
    raw = (origin_header or "").strip().lower()
    if not raw:
        return True
    allowed = {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
    }
    return raw in allowed


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                if int(exit_code.value) != STILL_ACTIVE:
                    return False
                # Verify recycled PIDs aren't non-Python processes (e.g. svchost/chrome)
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(len(buf))
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    exe_name = Path(buf.value[: int(size.value)]).name.lower()
                    if "python" not in exe_name:
                        return False
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_pid_lock(pid_file: Path = PID_FILE) -> bool:
    """Write current PID to pid_file if no live launcher PID holds it. Returns False if already held."""
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    if pid_file.exists():
        try:
            existing_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if existing_pid != os.getpid() and _is_pid_alive(existing_pid):
                return False
        except Exception:
            pass
    try:
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
        return True
    except Exception:
        return False


def release_pid_lock(pid_file: Path = PID_FILE) -> None:
    try:
        if pid_file.exists():
            stored = int(pid_file.read_text(encoding="utf-8").strip())
            if stored == os.getpid():
                pid_file.unlink(missing_ok=True)
    except Exception:
        pass


def tail_log_file(path: Path, max_lines: int = 40) -> list[str]:
    """Read the last max_lines non-empty lines from a log file safely."""
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            dq: deque[str] = deque(maxlen=max_lines)
            for line in fh:
                cleaned = line.rstrip()
                if cleaned:
                    dq.append(cleaned[:500])
            return list(dq)
    except Exception:
        return []


def infer_live_orb_state(
    trace_path: Path,
    voice_status: dict[str, Any],
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Derive live HUD orb state from voice slot status + recent logs/trace.jsonl events."""
    running = bool(voice_status.get("running"))
    profile = str(voice_status.get("profile") or "")
    is_wake = profile.startswith("wake_")
    if not running:
        return {"state": "idle", "detail": ""}

    base_state = "standby" if is_wake else "listening"
    if not trace_path.exists() or not trace_path.is_file():
        return {"state": base_state, "detail": ""}

    ref_ts = time.time() if now_ts is None else float(now_ts)
    try:
        size = trace_path.stat().st_size
        with trace_path.open("rb") as fh:
            if size > 4096:
                fh.seek(size - 4096)
                fh.readline()
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return {"state": base_state, "detail": ""}

    from datetime import datetime

    latest_entry: dict[str, Any] | None = None
    for line in reversed(raw.splitlines()):
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("event"):
            latest_entry = obj
            break

    if not latest_entry:
        return {"state": base_state, "detail": ""}

    ts_raw = str(latest_entry.get("timestamp") or "").strip()
    age_secs: float | None = None
    if ts_raw:
        try:
            dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            age_secs = max(0.0, ref_ts - dt.timestamp())
        except ValueError:
            age_secs = None

    # Ignore stale trace events older than 8s so the orb returns smoothly to listening/standby
    if age_secs is not None and age_secs > 8.0:
        return {"state": base_state, "detail": ""}

    ev = str(latest_entry.get("event") or "").strip().lower()
    tool_name = str(latest_entry.get("tool") or "").strip()
    speaker = str(latest_entry.get("speaker") or "").strip().lower()

    if ev in {"error", "tool_error", "vision_error", "live_disconnect", "task_plan_failed"} or (
        ev == "cursor_locate" and str(latest_entry.get("status") or "").lower() == "error"
    ):
        return {"state": "error", "detail": tool_name or ev}
    if ev in {"tool_call", "cursor_locate"} and (age_secs is None or age_secs <= 4.5):
        return {"state": "tool_running", "detail": tool_name or "tool"}
    if ev == "transcript" and speaker == "agent" and (age_secs is None or age_secs <= 5.0):
        return {"state": "speaking", "detail": ""}
    if ev == "transcript" and speaker == "user" and (age_secs is None or age_secs <= 6.0):
        return {"state": "thinking", "detail": ""}
    return {"state": base_state, "detail": ""}


@dataclass
class ManagedSlot:
    name: str
    log_path: Path
    profile: str | None = None
    label: str = "Idle"
    process: Any = None
    log_handle: TextIO | None = None
    started_at: float | None = None
    last_exit_code: int | None = None
    last_error: str | None = None

    def close_log_handle(self) -> None:
        if self.log_handle is not None:
            try:
                self.log_handle.close()
            except Exception:
                pass
            self.log_handle = None

    def is_running(self) -> bool:
        if self.process is None:
            return False
        rc = self.process.poll()
        if rc is None:
            return True
        self.last_exit_code = int(rc)
        self.process = None
        self.started_at = None
        self.close_log_handle()
        return False

    def to_dict(self) -> dict[str, Any]:
        running = self.is_running()
        uptime = round(time.time() - self.started_at, 1) if (running and self.started_at) else 0.0
        return {
            "running": running,
            "profile": self.profile if running else None,
            "label": self.label if running else "Idle",
            "pid": getattr(self.process, "pid", None) if running else None,
            "uptime_secs": uptime,
            "last_exit_code": self.last_exit_code,
            "last_error": self.last_error,
            "log_file": str(self.log_path.name),
        }


class JarvisProcessManager:
    """Single-instance subprocess supervisor for Jarvis Voice & Telegram Bridge."""

    def __init__(
        self,
        *,
        project_root: Path = PROJECT_ROOT,
        logs_dir: Path | None = None,
        python_executable: Path | None = None,
        backend: str | None = None,
        mode: str = "all",
        dry_run: bool | None = None,
        launcher_url: str | None = None,
        launcher_token: str | None = None,
        popen_factory: Callable[..., Any] | None = None,
        memory_path: Path | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        self.logs_dir = Path(logs_dir) if logs_dir else (self.project_root / "logs")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.memory_path = Path(memory_path) if memory_path else (self.project_root / "data" / "memory.db")
        self.python_executable = (
            Path(python_executable) if python_executable else resolve_venv_python(self.project_root)
        )
        default_backend = (backend or os.getenv("JARVIS_BACKEND") or "live").strip().lower()
        self.backend = default_backend if default_backend in VALID_BACKENDS else "live"
        self.mode = mode if mode in VALID_MODES else "all"
        self.dry_run = is_dry_run_enabled() if dry_run is None else bool(dry_run)
        self.launcher_url = launcher_url or f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
        self.launcher_token = launcher_token or secrets.token_urlsafe(24)
        self._popen_factory = popen_factory or subprocess.Popen

        self._lock = threading.RLock()
        self._started_at = time.time()
        self._launcher_log_path = self.logs_dir / "launcher.log"
        self._voice = ManagedSlot(name="voice", log_path=self.logs_dir / "launcher_voice.log")
        self._telegram = ManagedSlot(name="telegram", log_path=self.logs_dir / "launcher_telegram.log")
        self._events: deque[dict[str, str]] = deque(maxlen=MAX_LOG_LINES)
        self._log("launcher", "Jarvis background launcher initialized.")

    def _log(self, source: str, message: str) -> None:
        cleaned = str(message or "").rstrip()
        if not cleaned:
            return
        ts = time.strftime("%H:%M:%S")
        entry = {
            "ts": ts,
            "source": source,
            "message": cleaned[:500],
        }
        with self._lock:
            self._events.append(entry)
            try:
                with self._launcher_log_path.open("a", encoding="utf-8", errors="replace") as fh:
                    fh.write(f"[{ts}] {source}: {entry['message']}\n")
            except Exception:
                pass

    def _build_child_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["JARVIS_LAUNCHER_URL"] = self.launcher_url
        env["JARVIS_LAUNCHER_TOKEN"] = self.launcher_token
        return env

    def _spawn_slot(self, slot: ManagedSlot, *, profile: str, label: str, cmd: list[str]) -> dict[str, Any]:
        self._stop_slot(slot)
        self._log("launcher", f"Starting {label}...")
        log_fh: TextIO | None = None
        try:
            slot.log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = slot.log_path.open("a", encoding="utf-8", errors="replace")
            log_fh.write(f"\n--- [{time.strftime('%Y-%m-%d %H:%M:%S')}] Starting {label} ---\n")
            log_fh.flush()

            proc = self._popen_factory(
                cmd,
                cwd=str(self.project_root),
                env=self._build_child_env(),
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                shell=False,
                creationflags=_creation_flags(),
            )
        except Exception as exc:
            if log_fh is not None:
                try:
                    log_fh.close()
                except Exception:
                    pass
            slot.last_error = str(exc)
            self._log(slot.name, f"Failed to start {label}: {exc}")
            return {"ok": False, "message": f"Failed to start {label}: {exc}", "status": self.status()}

        slot.process = proc
        slot.log_handle = log_fh
        slot.profile = profile
        slot.label = label
        slot.started_at = time.time()
        slot.last_exit_code = None
        slot.last_error = None
        return {"ok": True, "message": f"Started {label}.", "status": self.status()}

    def _stop_slot(self, slot: ManagedSlot) -> bool:
        proc = slot.process
        if proc is None:
            slot.close_log_handle()
            return False
        was_running = proc.poll() is None
        if was_running:
            self._log("launcher", f"Stopping {slot.label}...")
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
            except Exception as exc:
                self._log("launcher", f"Error stopping {slot.name}: {exc}")
        slot.last_exit_code = proc.poll()
        slot.process = None
        slot.started_at = None
        slot.profile = None
        slot.label = "Idle"
        slot.close_log_handle()
        return was_running

    def build_voice_command(self, profile: str) -> list[str]:
        spec = VOICE_PROFILES[profile]
        cmd = [str(self.python_executable), *spec["args"], "--mode", self.mode]
        cmd.append("--dry-run" if self.dry_run else "--live")
        return cmd

    def build_telegram_command(self) -> list[str]:
        cmd = [
            str(self.python_executable),
            "-m",
            "jarvis.channels.telegram_bridge",
            "--mode",
            self.mode,
        ]
        cmd.append("--dry-run" if self.dry_run else "--live")
        return cmd

    def update_config(
        self,
        *,
        backend: str | None = None,
        mode: str | None = None,
        dry_run: bool | None = None,
        restart_running: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            changed: list[str] = []
            if backend is not None:
                norm_backend = str(backend).strip().lower()
                if norm_backend not in VALID_BACKENDS:
                    return {
                        "ok": False,
                        "message": f"Invalid backend '{backend}'. Choose from: {', '.join(sorted(VALID_BACKENDS))}.",
                        "status": self.status(),
                    }
                if norm_backend != self.backend:
                    self.backend = norm_backend
                    changed.append(f"backend={self.backend}")
            if mode is not None:
                normalized = str(mode).strip().lower()
                if normalized not in VALID_MODES:
                    return {
                        "ok": False,
                        "message": f"Invalid mode '{mode}'. Choose from: {', '.join(sorted(VALID_MODES))}.",
                        "status": self.status(),
                    }
                if normalized != self.mode:
                    self.mode = normalized
                    changed.append(f"mode={self.mode}")
            if dry_run is not None:
                flag = bool(dry_run)
                if flag != self.dry_run:
                    self.dry_run = flag
                    changed.append(f"dry_run={self.dry_run}")
            if changed:
                self._log("launcher", f"Updated settings: {', '.join(changed)}.")
            reloaded: list[str] = []
            if changed and restart_running:
                if self._voice.is_running():
                    profile = self._voice.profile
                    if backend is not None and profile in {"voice_live", "voice_elevenlabs"}:
                        profile = f"voice_{self.backend}"
                    elif profile not in VOICE_PROFILES:
                        profile = f"voice_{self.backend}"
                    self.start_voice(profile)
                    reloaded.append("voice")
                if self._telegram.is_running() and (mode is not None or dry_run is not None):
                    self._stop_slot(self._telegram)
                    self.start_telegram()
                    reloaded.append("telegram")
            msg = f"Settings updated ({', '.join(changed)})." if changed else "Settings unchanged."
            if reloaded:
                msg += f" Reloaded {', '.join(reloaded)} to apply immediately."
            return {
                "ok": True,
                "message": msg,
                "reloaded": reloaded,
                "status": self.status(),
            }

    def start_voice(self, profile: str) -> dict[str, Any]:
        if profile not in VOICE_PROFILES:
            return {"ok": False, "message": f"Unknown voice profile: {profile}", "status": self.status()}
        with self._lock:
            cmd = self.build_voice_command(profile)
            label = VOICE_PROFILES[profile]["label"]
            return self._spawn_slot(self._voice, profile=profile, label=label, cmd=cmd)

    def stop_voice(self) -> dict[str, Any]:
        with self._lock:
            stopped = self._stop_slot(self._voice)
            msg = "Stopped Jarvis voice session." if stopped else "Jarvis voice is already idle."
            return {"ok": True, "message": msg, "status": self.status()}

    def reload_voice(self) -> dict[str, Any]:
        """Restart only the voice subprocess cleanly without interrupting the launcher, HUD, or Telegram."""
        with self._lock:
            profile = self._voice.profile if self._voice.is_running() else f"voice_{self.backend}"
            if profile not in VOICE_PROFILES:
                profile = f"voice_{self.backend}"
            return self.start_voice(profile)

    def start_telegram(self) -> dict[str, Any]:
        with self._lock:
            if self._telegram.is_running():
                return {"ok": True, "message": "Telegram Bridge is already running.", "status": self.status()}
            cmd = self.build_telegram_command()
            return self._spawn_slot(
                self._telegram,
                profile="telegram",
                label="Telegram Bridge",
                cmd=cmd,
            )

    def stop_telegram(self) -> dict[str, Any]:
        with self._lock:
            stopped = self._stop_slot(self._telegram)
            msg = "Stopped Telegram Bridge." if stopped else "Telegram Bridge is already stopped."
            return {"ok": True, "message": msg, "status": self.status()}

    def stop_all(self) -> dict[str, Any]:
        with self._lock:
            v = self._stop_slot(self._voice)
            t = self._stop_slot(self._telegram)
            if v or t:
                msg = "Stopped all Jarvis processes."
            else:
                msg = "All Jarvis processes are already stopped."
            return {"ok": True, "message": msg, "status": self.status()}

    def handle_action(
        self,
        action: str,
        *,
        backend: str | None = None,
        mode: str | None = None,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in VALID_ACTIONS:
            return {"ok": False, "message": f"Unknown action: {action}", "status": self.status()}

        if backend is not None or mode is not None or dry_run is not None:
            cfg = self.update_config(
                backend=backend,
                mode=mode,
                dry_run=dry_run,
                restart_running=(act == "set_config"),
            )
            if not cfg["ok"]:
                return cfg
            if act == "set_config":
                return cfg

        if act == "set_config":
            return {"ok": True, "message": "Settings saved.", "status": self.status()}
        if act == "start_voice":
            return self.start_voice(f"voice_{self.backend}")
        if act == "start_wake":
            return self.start_voice(f"wake_{self.backend}")
        if act == "start_voice_live":
            return self.start_voice("voice_live")
        if act == "start_voice_elevenlabs":
            return self.start_voice("voice_elevenlabs")
        if act == "start_wake_live":
            return self.start_voice("wake_live")
        if act == "start_wake_elevenlabs":
            return self.start_voice("wake_elevenlabs")
        if act == "stop_voice":
            return self.stop_voice()
        if act == "reload_voice":
            return self.reload_voice()
        if act == "start_telegram":
            return self.start_telegram()
        if act == "stop_telegram":
            return self.stop_telegram()
        if act == "sync_mobile_bridge":
            return self.sync_mobile_bridge()
        if act == "stop_all":
            return self.stop_all()
        return {"ok": False, "message": f"Unhandled action: {act}", "status": self.status()}

    def execute_mobile_commands(self, queued_commands: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Execute drained Mobile Jarvis PC commands safely via fast_path/text router + client_tools."""
        if not queued_commands:
            return []
        import re as _re
        from jarvis.core.fast_path import route_fast_path
        from voice_assistant import parse_text_command

        suffix_re = _re.compile(
            r"\s+(?:on\s+(?:my\s+)?(?:pc|computer|laptop|desktop)|for\s+me)\s*[.!?]*$",
            _re.IGNORECASE,
        )
        results: list[dict[str, Any]] = []
        trace_logger = TraceLogger(self.logs_dir / "trace.jsonl")
        with JarvisMemory(self.memory_path) as mem:
            client_tools = create_client_tools(
                mem,
                trace_logger=trace_logger,
                dry_run=self.dry_run,
                mode=self.mode,
                text_mode=True,
            )
            try:
                executor = make_sync_client_tool_executor(client_tools)
                # Worker prepends newest first; execute oldest-first (FIFO)
                for item in reversed(list(queued_commands)):
                    cmd_id = str(item.get("id") or "")
                    raw_cmd = str(item.get("command") or "").strip()
                    if not raw_cmd:
                        continue
                    cleaned_cmd = suffix_re.sub("", raw_cmd).strip() or raw_cmd
                    routed = route_fast_path(cleaned_cmd)
                    if routed is None:
                        try:
                            routed = parse_text_command(cleaned_cmd)
                        except Exception:
                            routed = None
                    if routed is None:
                        msg = f"Ignored unrecognized mobile PC command: '{raw_cmd}'"
                        self._log("mobile", msg)
                        results.append({"id": cmd_id, "command": raw_cmd, "ok": False, "output": msg})
                        continue
                    tool_name, params = routed
                    try:
                        out = executor(tool_name, dict(params))
                        ok = True
                    except Exception as exc:
                        out = f"Failed to run {tool_name}: {exc}"
                        ok = False
                    self._log("mobile", f"Mobile PC cmd '{raw_cmd}' -> {tool_name}: {out}")
                    results.append(
                        {"id": cmd_id, "command": raw_cmd, "tool": tool_name, "ok": ok, "output": out}
                    )
            finally:
                client_tools.stop()
        return results

    def sync_mobile_bridge(self) -> dict[str, Any]:
        """Push PC online heartbeat to Mobile Companion Worker, execute queued PC commands, and pull Call Control."""
        from jarvis.core.busy_mode import pull_remote_call_state, send_pc_heartbeat

        hb_ok, drained = send_pc_heartbeat(drain_queue=True)
        executed = self.execute_mobile_commands(drained) if (hb_ok and drained) else []
        pulled_mode = ""
        if self.memory_path.exists():
            with JarvisMemory(self.memory_path) as mem:
                _ok, state = pull_remote_call_state(mem)
                pulled_mode = str(state.get("call_control_mode") or "off")
        if hb_ok:
            extra = f" | executed {len(executed)}/{len(drained)} queued PC command(s)" if drained else ""
            msg = f"Mobile App synced (PC ONLINE, Call Control={pulled_mode or 'off'}{extra})."
            self._log("mobile", msg)
            return {
                "ok": True,
                "message": msg,
                "drained": drained,
                "executed": executed,
                "status": self.status(),
            }
        msg = "Could not reach Mobile App Worker. Check N8N_CALL_BUSY_WEBHOOK_URL in .env."
        self._log("mobile", msg)
        return {"ok": False, "message": msg, "drained": [], "executed": [], "status": self.status()}

    def status(self) -> dict[str, Any]:
        with self._lock:
            voice_dict = self._voice.to_dict()
            return {
                "voice": voice_dict,
                "telegram": self._telegram.to_dict(),
                "orb_state": infer_live_orb_state(self.logs_dir / "trace.jsonl", voice_dict),
                "config": {
                    "backend": self.backend,
                    "mode": self.mode,
                    "dry_run": self.dry_run,
                },
                "env_ready": _read_env_readiness(),
                "mobile_app": {
                    "url": _resolve_mobile_app_url(),
                    "configured": bool(_resolve_mobile_app_url()),
                },
                "launcher_uptime_secs": round(time.time() - self._started_at, 1),
                "url": self.launcher_url,
            }

    def recent_logs(self, limit: int = 80) -> list[dict[str, str]]:
        """Return launcher events plus recent tailed lines from child log files under logs/."""
        with self._lock:
            events = list(self._events)[-30:]
            voice_tail = tail_log_file(self._voice.log_path, max_lines=25)
            tg_tail = tail_log_file(self._telegram.log_path, max_lines=25)

        combined: list[dict[str, str]] = list(events)
        for line in voice_tail:
            combined.append({"ts": "voice", "source": "voice.log", "message": line})
        for line in tg_tail:
            combined.append({"ts": "tg", "source": "telegram.log", "message": line})
        return combined[-max(1, min(limit, MAX_LOG_LINES)) :]

    def list_task_plans(self, limit: int = 10) -> list[dict[str, Any]]:
        """Read recent System-2 task plans from the single authoritative SQLite store."""
        if not self.memory_path.exists():
            return []
        with JarvisMemory(self.memory_path) as mem:
            return mem.list_task_plans(limit=limit)

    def _skill_registry(self) -> SkillRegistry:
        return SkillRegistry(self.memory_path.parent / "skills")

    def list_skills(self) -> dict[str, list[dict[str, Any]]]:
        """Read active and pending learned skills from the single authoritative SkillRegistry."""
        reg = self._skill_registry()
        listing = reg.list_skills(mode="all", include_pending=True)
        return {
            "active": [s.to_dict() for s in listing["active"]],
            "pending": [s.to_dict() for s in listing["pending"]],
        }

    def diagnose_skill(self, slug: str) -> dict[str, Any]:
        """Run pre-approval adversarial diagnostics & fuzzing on a skill from the Control UI."""
        cleaned = str(slug or "").strip()
        if not cleaned:
            return {"ok": False, "message": "Please provide a skill name to diagnose.", "audit": None, "skill": None}
        reg = self._skill_registry()
        audit = diagnose_skills(
            registry=reg,
            trace_path=self.logs_dir / "trace.jsonl",
            project_root=self.project_root,
            target_slug=cleaned,
        )
        if audit.get("mode") != "targeted":
            msg = f"Skill '{cleaned}' was not found."
            self._log("skills", msg)
            return {"ok": False, "message": msg, "audit": audit, "skill": None}
        ok = bool(audit.get("adversarial_passed"))
        msg = format_targeted_skill_audit(audit)
        self._log("skills", msg.splitlines()[0] if msg else f"Diagnosed skill '{cleaned}'.")
        updated = reg.get_latest(cleaned)
        return {
            "ok": ok,
            "message": msg,
            "audit": audit,
            "skill": updated.to_dict() if updated else None,
        }

    def approve_skill(self, slug: str, *, version: int | None = None) -> dict[str, Any]:
        """Atomically approve a pending learned skill from the Control UI."""
        reg = self._skill_registry()
        try:
            ok, msg, manifest = reg.approve(slug, version=version)
        except ValueError as exc:
            return {"ok": False, "message": str(exc), "skill": None}
        self._log("skills", msg)
        return {"ok": ok, "message": msg, "skill": manifest.to_dict() if manifest else None}

    def reject_skill(self, slug: str) -> dict[str, Any]:
        """Atomically reject a pending learned skill from the Control UI."""
        reg = self._skill_registry()
        try:
            ok, msg = reg.reject(slug)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        self._log("skills", msg)
        return {"ok": ok, "message": msg}

    def approve_task_plan(
        self,
        plan_id: int | str,
        *,
        approval_token: str | None = None,
    ) -> dict[str, Any]:
        """Atomically approve and execute a pending System-2 task plan from the Control UI."""
        if not self.memory_path.exists():
            return {"ok": False, "message": "No task plans exist yet."}
        with JarvisMemory(self.memory_path) as mem:
            existing = mem.get_task_plan(plan_id)
            if existing is None:
                return {"ok": False, "message": f"No task plan matched '{plan_id}'."}
            plan_mode = str(existing.get("mode") or self.mode).strip().lower()
            if plan_mode not in VALID_MODES:
                plan_mode = self.mode
            trace_logger = TraceLogger(self.logs_dir / "trace.jsonl")
            orch = TaskOrchestrator(
                memory=mem,
                trace_logger=trace_logger,
                dry_run=self.dry_run,
            )
            client_tools = create_client_tools(
                mem,
                trace_logger=trace_logger,
                dry_run=self.dry_run,
                mode=plan_mode,
                text_mode=True,
                orchestrator=orch,
            )
            try:
                executor = make_sync_client_tool_executor(client_tools)
                ok, msg, updated = orch.approve_and_execute(
                    plan_id,
                    tool_executor=executor,
                    approval_token=approval_token,
                )
            finally:
                try:
                    client_tools.stop()
                finally:
                    pool = getattr(client_tools, "thread_pool", None)
                    if pool is not None:
                        pool.shutdown(wait=False)
        self._log("plans", msg)
        return {"ok": ok, "message": msg, "plan": updated}

    def reject_task_plan(
        self,
        plan_id: int | str,
        *,
        reason: str = "Rejected from Control UI",
    ) -> dict[str, Any]:
        """Atomically reject a pending System-2 task plan from the Control UI."""
        if not self.memory_path.exists():
            return {"ok": False, "message": "No task plans exist yet."}
        with JarvisMemory(self.memory_path) as mem:
            trace_logger = TraceLogger(self.logs_dir / "trace.jsonl")
            orch = TaskOrchestrator(
                memory=mem,
                trace_logger=trace_logger,
                dry_run=self.dry_run,
            )
            ok, msg, updated = orch.reject_plan(plan_id, reason=reason)
        self._log("plans", msg)
        return {"ok": ok, "message": msg, "plan": updated}


def create_launcher_server(
    manager: JarvisProcessManager,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    html_path: Path = UI_HTML_PATH,
) -> ThreadingHTTPServer:
    """Create a strictly localhost-bound ThreadingHTTPServer with Host/Origin/Token guardrails."""
    if host != "127.0.0.1":
        raise ValueError("Jarvis launcher must bind strictly to 127.0.0.1.")

    class JarvisControlHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _server_port(self) -> int:
            return int(self.server.server_address[1])

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html: str, status: int = HTTPStatus.OK) -> None:
            raw = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _validate_host_and_origin(self) -> bool:
            port_num = self._server_port()
            if not is_valid_local_host(self.headers.get("Host"), port_num):
                self._send_json(
                    {"ok": False, "message": "Forbidden: invalid Host header."},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            if not is_valid_local_origin(self.headers.get("Origin"), port_num):
                self._send_json(
                    {"ok": False, "message": "Forbidden: cross-origin request rejected."},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            return True

        def _require_token(self) -> bool:
            provided = (self.headers.get("X-Jarvis-Token") or "").strip()
            if not (provided and secrets.compare_digest(provided, manager.launcher_token)):
                self._send_json(
                    {"ok": False, "message": "Unauthorized: missing or invalid X-Jarvis-Token."},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._validate_host_and_origin():
                return

            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                if not html_path.exists():
                    self._send_html("<h1>Jarvis Control Page missing</h1>", status=HTTPStatus.NOT_FOUND)
                    return
                template = html_path.read_text(encoding="utf-8")
                rendered = template.replace("__JARVIS_TOKEN__", manager.launcher_token)
                self._send_html(rendered)
                return

            if path == "/api/health":
                self._send_json({"ok": True, "service": "jarvis-launcher"})
                return

            if path == "/api/status":
                if not self._require_token():
                    return
                self._send_json(manager.status())
                return

            if path == "/api/logs":
                if not self._require_token():
                    return
                self._send_json({"logs": manager.recent_logs()})
                return

            if path == "/api/plans":
                if not self._require_token():
                    return
                self._send_json({"ok": True, "plans": manager.list_task_plans()})
                return

            if path == "/api/skills":
                if not self._require_token():
                    return
                self._send_json({"ok": True, "skills": manager.list_skills()})
                return

            self._send_json({"ok": False, "message": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            if not self._validate_host_and_origin():
                return

            path = self.path.split("?", 1)[0]
            if path not in (
                "/api/action",
                "/api/plans/approve",
                "/api/plans/reject",
                "/api/skills/diagnose",
                "/api/skills/approve",
                "/api/skills/reject",
            ):
                self._send_json({"ok": False, "message": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return

            if not self._require_token():
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > 32768:
                self._send_json({"ok": False, "message": "Invalid request body."}, status=HTTPStatus.BAD_REQUEST)
                return

            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                self._send_json({"ok": False, "message": "Malformed JSON body."}, status=HTTPStatus.BAD_REQUEST)
                return

            if not isinstance(body, dict):
                self._send_json({"ok": False, "message": "JSON object expected."}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/plans/approve":
                pid = str(body.get("plan_id") or "").strip()
                tok = str(body.get("approval_token") or "").strip() or None
                result = manager.approve_task_plan(pid, approval_token=tok)
                code = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
                self._send_json(result, status=code)
                return

            if path == "/api/plans/reject":
                pid = str(body.get("plan_id") or "").strip()
                reason = str(body.get("reason") or "Rejected from Control UI").strip()
                result = manager.reject_task_plan(pid, reason=reason)
                code = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
                self._send_json(result, status=code)
                return

            if path == "/api/skills/diagnose":
                slug = str(body.get("name") or body.get("slug") or "").strip()
                result = manager.diagnose_skill(slug)
                code = HTTPStatus.OK if result.get("audit") and result["audit"].get("mode") == "targeted" else HTTPStatus.BAD_REQUEST
                self._send_json(result, status=code)
                return

            if path == "/api/skills/approve":
                slug = str(body.get("name") or body.get("slug") or "").strip()
                raw_v = body.get("version")
                ver = int(raw_v) if isinstance(raw_v, int) or (isinstance(raw_v, str) and raw_v.isdigit()) else None
                result = manager.approve_skill(slug, version=ver)
                code = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
                self._send_json(result, status=code)
                return

            if path == "/api/skills/reject":
                slug = str(body.get("name") or body.get("slug") or "").strip()
                result = manager.reject_skill(slug)
                code = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
                self._send_json(result, status=code)
                return

            result = manager.handle_action(
                action=str(body.get("action") or ""),
                backend=body.get("backend"),
                mode=body.get("mode"),
                dry_run=body.get("dry_run"),
            )
            code = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
            self._send_json(result, status=code)

    server = ThreadingHTTPServer((host, port), JarvisControlHandler)
    server.daemon_threads = True
    return server


def is_launcher_running(url: str, timeout: float = 1.0) -> bool:
    """Return True if a Jarvis launcher HTTP server is already responding at url."""
    health_url = f"{url.rstrip('/')}/api/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(health_url, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok") and data.get("service") == "jarvis-launcher")
    except Exception:
        return False


def open_control_page(url: str) -> bool:
    """Open the Jarvis Control Page in a clean browser app window (Edge/Chrome) or default browser."""
    if os.name == "nt":
        browser_candidates = [
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
            / "Microsoft"
            / "Edge"
            / "Application"
            / "msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Microsoft"
            / "Edge"
            / "Application"
            / "msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
        ]
        for exe in browser_candidates:
            if exe.exists():
                try:
                    subprocess.Popen(
                        [str(exe), f"--app={url}", "--window-size=540,800"],
                        shell=False,
                        creationflags=_creation_flags(),
                    )
                    return True
                except Exception:
                    continue
    else:
        for name in ("google-chrome", "chromium", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                try:
                    subprocess.Popen([found, f"--app={url}"], shell=False)
                    return True
                except Exception:
                    continue

    return bool(webbrowser.open(url))


def main(argv: list[str] | None = None) -> None:
    guard_windowless_stdio(LOGS_DIR / "launcher.log")

    parser = argparse.ArgumentParser(description="Jarvis Background Launcher & Local Control Page")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Localhost port for the control page (default: {DEFAULT_PORT} or JARVIS_LAUNCHER_PORT).",
    )
    parser.add_argument(
        "--backend",
        choices=sorted(VALID_BACKENDS),
        default=None,
        help="Default voice backend: 'live' or 'elevenlabs'.",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_MODES),
        default="all",
        help="Default agent tool profile (default: all).",
    )
    dry_group = parser.add_mutually_exclusive_group()
    dry_group.add_argument("--dry-run", action="store_true", help="Force DRY_RUN=true.")
    dry_group.add_argument("--live", action="store_true", help="Force DRY_RUN=false.")
    parser.add_argument(
        "--auto-telegram",
        action="store_true",
        help="Automatically start Telegram Bridge on launcher startup if configured in .env.",
    )
    parser.add_argument(
        "--open",
        dest="open_ui",
        action="store_true",
        help="Open the Jarvis Control Page window immediately.",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="Stop any existing background launcher PID and start a fresh instance.",
    )
    args = parser.parse_args(argv)

    load_dotenv(PROJECT_ROOT / ".env")
    port = args.port or int(os.getenv("JARVIS_LAUNCHER_PORT") or DEFAULT_PORT)
    url = f"http://{DEFAULT_HOST}:{port}"

    if args.restart and PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _pid_is_alive(old_pid):
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/PID", str(old_pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5.0,
                        check=False,
                    )
                else:
                    os.kill(old_pid, 15)
                time.sleep(0.8)
        except Exception:
            pass
        release_pid_lock(PID_FILE)

    # Single-instance check (health probe + PID lock): bring up existing Control Page instead of duplicating.
    if is_launcher_running(url):
        if args.open_ui:
            open_control_page(url)
        return

    if not acquire_pid_lock(PID_FILE):
        if args.open_ui:
            open_control_page(url)
        return

    if args.dry_run:
        dry_run = True
    elif args.live:
        dry_run = False
    else:
        dry_run = is_dry_run_enabled()

    manager = JarvisProcessManager(
        project_root=PROJECT_ROOT,
        logs_dir=LOGS_DIR,
        backend=args.backend,
        mode=args.mode,
        dry_run=dry_run,
        launcher_url=url,
    )

    try:
        server = create_launcher_server(manager, host=DEFAULT_HOST, port=port)
    except OSError:
        release_pid_lock(PID_FILE)
        if args.open_ui and is_launcher_running(url):
            open_control_page(url)
        return

    # Auto-start Telegram Bridge on boot (Voice Assistant stays stopped by default until activated on demand).
    if args.auto_telegram:
        ready = _read_env_readiness()
        if ready["telegram"]:
            manager.start_telegram()
        else:
            manager._log(
                "launcher",
                "Telegram auto-start skipped: set TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USER_IDS in .env.",
            )

    if args.open_ui:
        threading.Timer(0.35, open_control_page, args=(url,)).start()

    profile_stop_evt = threading.Event()

    def _weekly_profile_loop() -> None:
        from jarvis.core.memory import JarvisMemory
        from jarvis.core.profile_updater import update_user_profile_if_due

        # Wait briefly after boot so UI & Telegram come up first, then check every 12h
        if profile_stop_evt.wait(15.0):
            return
        while not profile_stop_evt.is_set():
            try:
                mem = JarvisMemory(manager.memory_path)
                try:
                    res = update_user_profile_if_due(mem, manager.logs_dir / "trace.jsonl")
                finally:
                    mem.close()
                if res.get("status") in {"updated", "error"}:
                    manager._log("profile", str(res.get("message") or ""))
            except Exception as exc:
                manager._log("profile", f"Weekly profile check error: {exc}")
            if profile_stop_evt.wait(12 * 3600.0):
                return

    threading.Thread(target=_weekly_profile_loop, name="jarvis-weekly-profile", daemon=True).start()

    def _mail_monitor_loop() -> None:
        from jarvis.core.mail_monitor import list_mail_watchers, poll_watched_emails
        from jarvis.core.memory import JarvisMemory

        if profile_stop_evt.wait(8.0):
            return
        try:
            mem = JarvisMemory(manager.memory_path)
            try:
                watchers = list_mail_watchers(mem)
            finally:
                mem.close()
            if watchers:
                manager._log("mail", f"Persistent mail monitor active for: {', '.join(watchers)}")
        except Exception:
            pass

        while not profile_stop_evt.is_set():
            try:
                mem = JarvisMemory(manager.memory_path)
                try:
                    alerts = poll_watched_emails(mem)
                finally:
                    mem.close()
                for alert in alerts:
                    manager._log("mail", alert)
            except Exception as exc:
                manager._log("mail", f"Mail monitor check error: {exc}")
            if profile_stop_evt.wait(60.0):
                return

    threading.Thread(target=_mail_monitor_loop, name="jarvis-mail-monitor", daemon=True).start()

    def _mobile_heartbeat_loop() -> None:
        from jarvis.core.busy_mode import pull_remote_call_state, send_pc_heartbeat
        from jarvis.core.memory import JarvisMemory

        if profile_stop_evt.wait(2.0):
            return
        tick = 0
        announced_online = False
        while not profile_stop_evt.is_set():
            try:
                hb_ok, drained = send_pc_heartbeat(drain_queue=True)
                if hb_ok and not announced_online:
                    announced_online = True
                    manager._log("mobile", "Mobile bridge heartbeat active (8s poll, PC ONLINE).")
                if hb_ok and drained:
                    manager.execute_mobile_commands(drained)
                if tick % 5 == 0 and manager.memory_path.exists():
                    mem = JarvisMemory(manager.memory_path)
                    try:
                        pull_remote_call_state(mem)
                    finally:
                        mem.close()
            except Exception as exc:
                manager._log("mobile", f"Mobile bridge poll error: {exc}")
            tick += 1
            if profile_stop_evt.wait(8.0):
                return

    threading.Thread(target=_mobile_heartbeat_loop, name="jarvis-mobile-heartbeat", daemon=True).start()

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        profile_stop_evt.set()
        manager.stop_all()
        server.server_close()
        release_pid_lock(PID_FILE)


if __name__ == "__main__":
    main()
