from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.channels.gemini_live import LiveAudioBridge, LiveSessionRunner
from jarvis.core.memory import JarvisMemory
from jarvis.core.skill_diagnostics import diagnose_skills, inspect_recent_trace_errors
from jarvis.core.skill_registry import SkillRegistry
from jarvis.integrations.llm_router import LLMRouter
from jarvis.pc.pc_control import BUILTIN_APPS, _validate_app_executable, open_app, pc_control
from jarvis.pc.uia_locator import UIAElementSnapshot, score_and_match_elements
from jarvis.pc.ui_monitor import LocalUIAObserver
from jarvis.pc.vision_tools import DEFAULT_CURSOR_MODEL, _call_gemini
from jarvis.ui.launcher import infer_live_orb_state


class _FakeHTTPResp:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def json(self) -> dict[str, Any]:
        return self._payload


class TestSessionReliabilityFixes(unittest.TestCase):
    def test_antigravity_builtin_and_directory_path_validation(self) -> None:
        self.assertIn("antigravity", BUILTIN_APPS)
        self.assertIn("antigravity_ide", BUILTIN_APPS)

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "antigravity"
            app_dir.mkdir()
            exe = app_dir / "Antigravity.exe"
            exe.write_bytes(b"MZ")

            # Directory path with optional surrounding quotes resolves safely to Antigravity.exe
            resolved = _validate_app_executable(f'"{app_dir}"', allow_env_template=False, allow_lnk=False)
            self.assertEqual(resolved, exe.resolve())

            # Directory containing only a blocked shell executable must still be rejected
            bad_dir = Path(tmp) / "powershell"
            bad_dir.mkdir()
            (bad_dir / "powershell.exe").write_bytes(b"MZ")
            self.assertIsNone(_validate_app_executable(str(bad_dir), allow_env_template=False, allow_lnk=False))

            # Stale custom app.antigravity preference falls back cleanly or resolves directory pref
            mem = JarvisMemory(Path(tmp) / "memory.db")
            try:
                mem.set_preference("app.antigravity", str(app_dir))
                launched: list[list[str]] = []
                msg = open_app("antigravity", mem, dry_run=False, launcher=launched.append)
                self.assertIn("Opened app 'antigravity'", msg)
                self.assertEqual(launched, [[str(exe.resolve())]])
            finally:
                mem.close()

    def test_vision_cursor_503_and_timeout_failover_to_fallback_model(self) -> None:
        called_urls: list[str] = []

        def fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _FakeHTTPResp:
            called_urls.append(url)
            if len(called_urls) == 1:
                return _FakeHTTPResp(503, {"error": "unavailable"})
            if len(called_urls) == 2:
                raise requests.ReadTimeout("read timed out")
            return _FakeHTTPResp(
                200,
                {"candidates": [{"content": {"parts": [{"text": "recovered"}]}}]},
            )

        with patch("jarvis.pc.vision_tools.requests.post", side_effect=fake_post):
            text, err = _call_gemini(
                [{"text": "locate button"}],
                api_key="test-key",
                timeout=14.0,
                model_override=DEFAULT_CURSOR_MODEL,
            )

        self.assertIsNone(err)
        self.assertEqual(text, "recovered")
        self.assertEqual(len(called_urls), 3)
        self.assertIn("gemini-3.5-flash-lite", called_urls[0])
        self.assertIn("gemini-3.5-flash:", called_urls[1])
        self.assertIn("gemini-flash-latest", called_urls[2])

    def test_llm_router_gemini_503_and_timeout_model_failover(self) -> None:
        called_urls: list[str] = []

        def fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _FakeHTTPResp:
            called_urls.append(url)
            if len(called_urls) == 1:
                raise requests.ReadTimeout("timed out")
            return _FakeHTTPResp(
                200,
                {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]},
            )

        router = LLMRouter(
            env={"GEMINI_API_KEY": "test-gemini-key"},
            http_post=fake_post,
            cooldown_secs=60.0,
        )
        resp = router.complete(system_prompt="sys", user_prompt="user", profile="planner")
        self.assertEqual(resp.provider, "gemini")
        self.assertEqual(resp.model, "gemini-3.5-flash")
        self.assertEqual(resp.text, '{"ok": true}')
        self.assertEqual(len(called_urls), 2)

    def test_skill_diagnostics_ignores_non_path_labels_and_self_echo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace_path = root / "logs" / "trace.jsonl"
            trace_path.parent.mkdir(parents=True)
            trace_path.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-16T16:21:52",
                        "event": "tool_call",
                        "tool": "manage_skills",
                        "output": "Diagnostics: found 5 recent error(s):\n- something",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "timestamp": "2026-12-16T16:22:00",
                        "event": "tool_call",
                        "tool": "open_target",
                        "output": "App 'antigravity' failed safety validation.",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            errors = inspect_recent_trace_errors(trace_path, limit=10)
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0]["tool"], "open_target")

            reg = SkillRegistry(root / "data" / "skills")
            report = diagnose_skills(
                registry=reg,
                trace_path=trace_path,
                project_root=root,
                target_slug="current_session",
            )
            self.assertEqual(report["mode"], "general")
            self.assertEqual(report["syntax_failures"], 0)

    def test_live_session_runner_stop_event_sets_without_attribute_error(self) -> None:
        stop_evt = threading.Event()
        runner = LiveSessionRunner(
            client_tools=None,
            audio_bridge=LiveAudioBridge(),
            stop_event=stop_evt,
        )
        runner._user_tx_buf.append("Jarvis, stop listening")
        runner._flush_user_transcript()
        self.assertTrue(stop_evt.is_set())

    def test_infer_live_orb_state_tracks_trace_activity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "trace.jsonl"
            active = {"running": True, "profile": "voice_live"}
            self.assertEqual(infer_live_orb_state(tp, {"running": False})["state"], "idle")

            tp.write_text(json.dumps({"timestamp": "2026-12-16T21:00:00+05:30", "event": "transcript", "speaker": "user", "text": "hi"}) + "\n", encoding="utf-8")
            from datetime import datetime
            now_ts = datetime.fromisoformat("2026-12-16T21:00:02+05:30").timestamp()
            self.assertEqual(infer_live_orb_state(tp, active, now_ts=now_ts)["state"], "thinking")

            tp.write_text(json.dumps({"timestamp": "2026-12-16T21:00:01+05:30", "event": "tool_call", "tool": "open_target"}) + "\n", encoding="utf-8")
            res = infer_live_orb_state(tp, active, now_ts=now_ts)
            self.assertEqual(res, {"state": "tool_running", "detail": "open_target"})

            tp.write_text(json.dumps({"timestamp": "2026-12-16T21:00:01+05:30", "event": "vision_error", "tool": "ask_screen"}) + "\n", encoding="utf-8")
            self.assertEqual(infer_live_orb_state(tp, active, now_ts=now_ts)["state"], "error")

            # Stale trace (>8s) falls back to listening
            self.assertEqual(infer_live_orb_state(tp, active, now_ts=now_ts + 20.0)["state"], "listening")

    def test_press_enter_and_ctrl_enter_shortcuts_local_zero_api(self) -> None:
        sent: list[tuple[str, ...]] = []
        r1 = pc_control("press_enter", dry_run=False, combo_sender=lambda keys: sent.append(tuple(keys)))
        r2 = pc_control("ctrl_enter", dry_run=False, combo_sender=lambda keys: sent.append(tuple(keys)))
        self.assertIn("Enter", r1)
        self.assertIn("Ctrl+Enter", r2)
        self.assertEqual(sent, [("enter",), ("ctrl", "enter")])

    def test_local_uia_observer_caches_skips_sensitive_and_matches_submit_zero_api(self) -> None:
        now = [100.0]
        collect_calls = [0]
        win_state = [{"title": "Jarvis - Antigravity", "process": "Antigravity.exe", "app_hint": "antigravity"}]

        def fake_collect(max_elements: int = 140) -> list[UIAElementSnapshot]:
            collect_calls[0] += 1
            return [
                UIAElementSnapshot(name="Send", control_type="Button", rect=(900, 700, 940, 735)),
                UIAElementSnapshot(name="Ask anything", control_type="Edit", rect=(200, 700, 880, 740)),
            ]

        obs = LocalUIAObserver(
            window_reader=lambda: win_state[0],
            element_collector=fake_collect,
            clock=lambda: now[0],
            snapshot_ttl_secs=5.0,
        )
        snap1 = obs.refresh_now()
        self.assertFalse(snap1.sensitive_skipped)
        self.assertEqual(collect_calls[0], 1)

        # Within TTL & same window -> cached without re-collecting
        now[0] += 1.0
        obs.refresh_now()
        self.assertEqual(collect_calls[0], 1)

        # Semantic submit button match from cache (0 Vision API calls)
        hit = obs.find_cached_target("submit button")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["status"], "found")
        self.assertEqual(hit["locator"], "uia_cache")
        self.assertEqual(hit["matches"][0]["label"], "Send")

        # Sensitive window automatically skipped
        win_state[0] = {"title": "1Password Vault", "process": "1Password.exe", "app_hint": ""}
        snap_sens = obs.refresh_now()
        self.assertTrue(snap_sens.sensitive_skipped)
        self.assertEqual(snap_sens.elements, ())
        self.assertIsNone(obs.find_cached_target("submit button"))


if __name__ == "__main__":
    unittest.main()
