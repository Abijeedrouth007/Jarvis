from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import requests
from websockets.exceptions import ConnectionClosedError, InvalidHandshake
from websockets.frames import Close

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from elevenlabs.conversational_ai.conversation import (
    ConversationInitiationData,
    DisconnectionDetails,
)
import voice_assistant as va_mod


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data: dict | list | None = None,
        text: str = "",
        json_exc: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
        self._json_exc = json_exc

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        if self._json_data is None:
            raise ValueError("No JSON body")
        return self._json_data


class _FakeWebSocket:
    def __init__(self, recv_items: list[object] | None = None) -> None:
        self._recv_items = list(recv_items or [])
        self.sent: list[str] = []
        self.closed = False

    def __enter__(self) -> "_FakeWebSocket":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def send(self, data: str) -> None:
        self.sent.append(data)

    def recv(self, timeout: float | None = None) -> str:
        if not self._recv_items:
            raise TimeoutError("No more fake WS frames")
        item = self._recv_items.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, str):
            return item
        return json.dumps(item)

    def close(self) -> None:
        self.closed = True


def _make_happy_http_get(
    *,
    subscription_resp: _FakeResponse | Exception | None = None,
    agent_resp: _FakeResponse | Exception | None = None,
    live_count_resp: _FakeResponse | Exception | None = None,
    conversations_resp: _FakeResponse | Exception | None = None,
    conversation_detail_resp: _FakeResponse | Exception | None = None,
    signed_url_resp: _FakeResponse | Exception | None = None,
    calls: list[tuple[str, dict | None]] | None = None,
):
    def _http_get(url: str, headers=None, timeout=None, **kwargs):
        if calls is not None:
            calls.append((url, headers))

        def _deliver(item, default_resp: _FakeResponse):
            if isinstance(item, BaseException):
                raise item
            return item if item is not None else default_resp

        if "/v1/user/subscription" in url:
            return _deliver(
                subscription_resp,
                _FakeResponse(
                    200,
                    {
                        "tier": "creator",
                        "status": "active",
                        "character_count": 1200,
                        "character_limit": 100000,
                    },
                ),
            )
        if "/v1/convai/analytics/live-count" in url:
            return _deliver(live_count_resp, _FakeResponse(200, {"count": 0}))
        if "/v1/convai/agents/" in url:
            return _deliver(
                agent_resp,
                _FakeResponse(
                    200,
                    {
                        "name": "jarvis",
                        "archived": False,
                        "ban": None,
                        "platform_settings": {
                            "auth": {"enable_auth": False, "allowlist": []},
                            "overrides": {"enable_conversation_initiation_client_data_from_webhook": False},
                        },
                        "conversation_config": {"agent": {"prompt": {}}},
                    },
                ),
            )
        if "/v1/convai/conversation/get-signed-url" in url:
            return _deliver(
                signed_url_resp,
                _FakeResponse(
                    200,
                    {
                        "signed_url": (
                            "wss://api.elevenlabs.io/v1/convai/conversation"
                            "?agent_id=agent_123&conversation_signature=sig_secret_token_999"
                        )
                    },
                ),
            )
        if "/v1/convai/conversations/" in url:
            return _deliver(
                conversation_detail_resp,
                _FakeResponse(200, {"conversation_id": "conv_prev", "status": "done", "metadata": {}}),
            )
        if "/v1/convai/conversations" in url:
            return _deliver(
                conversations_resp,
                _FakeResponse(200, {"conversations": [{"conversation_id": "conv_prev", "status": "done"}]}),
            )
        raise AssertionError(f"Unexpected URL requested in test: {url}")

    return _http_get


class TestDiagnoseDisconnect(unittest.TestCase):
    def test_code_3000_returns_actionable_hint(self) -> None:
        details = DisconnectionDetails(
            reason="error",
            close_code=3000,
            close_reason="The AI agent you are trying to reach is not available.",
        )
        hint = va_mod.diagnose_disconnect(details)
        self.assertIsNotNone(hint)
        assert hint is not None
        lowered = hint.lower()
        self.assertTrue(
            any(word in lowered for word in ("billing", "credit", "quota")),
            msg=f"Expected billing/credit/quota guidance in hint: {hint!r}",
        )
        self.assertIn("--check", hint)
        self.assertIn("--text", hint)
        self.assertIn("\n", hint)

    def test_not_available_in_reason_or_message_triggers_hint(self) -> None:
        by_close_reason = DisconnectionDetails(
            reason="error",
            close_code=1008,
            close_reason="The AI agent you are trying to reach is NOT AVAILABLE.",
        )
        hint1 = va_mod.diagnose_disconnect(by_close_reason)
        self.assertIsNotNone(hint1)

        by_message = DisconnectionDetails(
            reason="error",
            close_code=None,
            close_reason=None,
            message="Agent is not available right now",
        )
        hint2 = va_mod.diagnose_disconnect(by_message)
        self.assertIsNotNone(hint2)

    def test_non_3000_error_returns_none(self) -> None:
        details = DisconnectionDetails(
            reason="error",
            close_code=1006,
            close_reason="Abnormal closure",
            message="Socket dropped unexpectedly",
        )
        self.assertIsNone(va_mod.diagnose_disconnect(details))

    def test_user_and_agent_disconnects_return_none(self) -> None:
        for reason in ("user", "agent"):
            with self.subTest(reason=reason):
                normal = DisconnectionDetails(reason=reason, close_code=1000, close_reason="Normal closure")
                self.assertIsNone(va_mod.diagnose_disconnect(normal))

                even_with_3000_fields = DisconnectionDetails(
                    reason=reason,
                    close_code=3000,
                    close_reason="The AI agent you are trying to reach is not available.",
                )
                self.assertIsNone(va_mod.diagnose_disconnect(even_with_3000_fields))


class TestMainDisconnectExitAndCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.db"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _run_main_with_disconnect(self, details: DisconnectionDetails | None) -> tuple[int | None, str, MagicMock, MagicMock]:
        captured_cb = {}
        mock_conv = MagicMock()
        stop_spy = MagicMock()
        close_spy = MagicMock()

        def _fake_conversation(**kwargs):
            captured_cb["on_disconnect"] = kwargs["callback_disconnect"]
            return mock_conv

        def _wait_for_session_end():
            if details is not None:
                captured_cb["on_disconnect"](details)

        mock_conv.wait_for_session_end.side_effect = _wait_for_session_end

        real_create_tools = va_mod.create_client_tools
        real_memory_cls = va_mod.JarvisMemory

        def _wrapped_create_tools(*args, **kwargs):
            ct = real_create_tools(*args, **kwargs)
            orig_stop = ct.stop

            def _stop_and_record():
                stop_spy()
                orig_stop()

            ct.stop = _stop_and_record
            return ct

        def _wrapped_memory(*args, **kwargs):
            mem = real_memory_cls(*args, **kwargs)
            orig_close = mem.close

            def _close_and_record():
                close_spy()
                orig_close()

            mem.close = _close_and_record
            return mem

        stdout_buf = io.StringIO()
        exit_code: int | None = None
        with (
            patch.object(va_mod, "load_dotenv"),
            patch.object(va_mod, "resolve_agent_id", return_value="agent_test"),
            patch.object(va_mod, "ElevenLabs", return_value=MagicMock()),
            patch.object(va_mod, "get_audio_interface", return_value=MagicMock()),
            patch.object(va_mod, "play_listening_chime", return_value=False),
            patch.object(va_mod, "Conversation", side_effect=_fake_conversation),
            patch.object(va_mod, "create_client_tools", side_effect=_wrapped_create_tools),
            patch.object(va_mod, "JarvisMemory", side_effect=_wrapped_memory),
            patch.object(va_mod, "MEMORY_PATH", self.mem_path),
            patch.object(va_mod, "TRACE_PATH", self.trace_path),
            redirect_stdout(stdout_buf),
        ):
            try:
                va_mod.main(["--live", "--mode", "pc"])
            except SystemExit as exc:
                exit_code = exc.code if isinstance(exc.code, int) else 1

        return exit_code, stdout_buf.getvalue(), stop_spy, close_spy

    def test_main_exits_1_on_code_3000_error_disconnect_and_cleans_up(self) -> None:
        details = DisconnectionDetails(
            reason="error",
            close_code=3000,
            close_reason="The AI agent you are trying to reach is not available.",
        )
        exit_code, out, stop_spy, close_spy = self._run_main_with_disconnect(details)
        self.assertEqual(exit_code, 1)
        self.assertIn("Disconnected with error (code=3000):", out)
        self.assertIn("--check", out)
        stop_spy.assert_called_once()
        close_spy.assert_called_once()

    def test_main_exits_1_on_other_error_disconnect_and_cleans_up(self) -> None:
        details = DisconnectionDetails(
            reason="error",
            close_code=1006,
            close_reason="Connection lost",
        )
        exit_code, out, stop_spy, close_spy = self._run_main_with_disconnect(details)
        self.assertEqual(exit_code, 1)
        self.assertIn("Disconnected with error (code=1006):", out)
        stop_spy.assert_called_once()
        close_spy.assert_called_once()

    def test_main_returns_normally_without_error_disconnect_and_cleans_up(self) -> None:
        for details in (
            None,
            DisconnectionDetails(reason="user", close_code=1000, close_reason="Client disconnected"),
            DisconnectionDetails(reason="agent", close_code=1000, close_reason="Agent done"),
        ):
            with self.subTest(details=details):
                exit_code, _out, stop_spy, close_spy = self._run_main_with_disconnect(details)
                self.assertIsNone(exit_code)
                stop_spy.assert_called_once()
                close_spy.assert_called_once()


class TestRunConnectionCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.db"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_happy_path_returns_0_and_redacts_secrets(self) -> None:
        secret_key = "sk_live_secret_value_1234567890"
        http_calls: list[tuple[str, dict | None]] = []
        ws_calls: list[tuple[str, dict]] = []
        fake_ws = _FakeWebSocket(
            [
                {
                    "type": "conversation_initiation_metadata",
                    "conversation_initiation_metadata_event": {"conversation_id": "conv_happy_001"},
                }
            ]
        )

        def _ws_connect(url: str, **kwargs):
            ws_calls.append((url, kwargs))
            return fake_ws

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with (
            patch.object(va_mod, "MEMORY_PATH", self.mem_path),
            patch.object(va_mod, "TRACE_PATH", self.trace_path),
            redirect_stdout(out_buf),
            redirect_stderr(err_buf),
        ):
            rc = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key=secret_key,
                http_get=_make_happy_http_get(calls=http_calls),
                ws_connect=_ws_connect,
                timeout=5.0,
            )

        combined = out_buf.getvalue() + err_buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("PASS", combined)
        self.assertIn("conv_happy_001", combined)
        self.assertTrue(fake_ws.closed)
        self.assertEqual(len(ws_calls), 1)
        self.assertNotIn(secret_key, combined)
        self.assertNotIn("sig_secret_token_999", combined)
        self.assertFalse(self.mem_path.exists())

    def test_invalid_mode_raises_value_error_and_resolves_mode_agent_id(self) -> None:
        with self.assertRaises(ValueError):
            va_mod.run_connection_check(
                mode="invalid_mode",
                agent_id="agent_123",
                api_key="",
                http_get=_make_happy_http_get(),
                ws_connect=lambda url, **kw: _FakeWebSocket(),
            )

        ws_urls: list[str] = []
        fake_ws = _FakeWebSocket(
            [{"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_pc_1"}}]
        )

        def _ws_connect(url: str, **kwargs):
            ws_urls.append(url)
            return fake_ws

        with (
            patch.dict(
                os.environ,
                {"ELEVENLABS_PC_AGENT_ID": "agent_pc_only", "AGENT_ID": "agent_fallback"},
                clear=False,
            ),
            redirect_stdout(io.StringIO()),
        ):
            rc = va_mod.run_connection_check(
                mode="pc",
                agent_id=None,
                api_key="",
                http_get=_make_happy_http_get(),
                ws_connect=_ws_connect,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(len(ws_urls), 1)
        self.assertIn("agent_id=agent_pc_only", ws_urls[0])

    def test_mode_aware_initiation_payload_omits_conversation_text_only(self) -> None:
        fake_ws = _FakeWebSocket(
            [{"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_cfg_1"}}]
        )
        with (
            patch.object(va_mod, "MEMORY_PATH", self.mem_path),
            patch.object(va_mod, "TRACE_PATH", self.trace_path),
            redirect_stdout(io.StringIO()),
        ):
            rc = va_mod.run_connection_check(
                mode="pc",
                agent_id="agent_123",
                api_key="",
                initiation_data=None,
                http_get=_make_happy_http_get(),
                ws_connect=lambda url, **kw: fake_ws,
            )

        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(fake_ws.sent), 1)
        payload = json.loads(fake_ws.sent[0])
        self.assertEqual(payload["type"], "conversation_initiation_client_data")
        self.assertIn("conversation_config_override", payload)
        self.assertIn("custom_llm_extra_body", payload)
        self.assertIn("dynamic_variables", payload)
        self.assertIn("source_info", payload)
        override = payload["conversation_config_override"]
        self.assertNotIn("conversation", override)
        prompt = override["agent"]["prompt"]["prompt"]
        self.assertIn("PC Controller", prompt)
        self.assertNotIn("Daily Assistant", prompt)
        self.assertFalse(self.mem_path.exists())

    def test_missing_agent_id_returns_1(self) -> None:
        http_calls: list[tuple[str, dict | None]] = []
        ws_mock = MagicMock()
        out_buf = io.StringIO()
        secret_key = "sk_missing_agent_secret_999"

        with (
            patch.object(va_mod, "resolve_agent_id", return_value=None),
            redirect_stdout(out_buf),
        ):
            rc = va_mod.run_connection_check(
                mode="all",
                agent_id=None,
                api_key=secret_key,
                http_get=_make_happy_http_get(calls=http_calls),
                ws_connect=ws_mock,
            )

        self.assertEqual(rc, 1)
        self.assertEqual(http_calls, [])
        ws_mock.assert_not_called()
        self.assertNotIn(secret_key, out_buf.getvalue())

    def test_exhausted_credits_warns_and_continues_through_steps_3_to_5(self) -> None:
        http_calls: list[tuple[str, dict | None]] = []
        fake_ws = _FakeWebSocket(
            [{"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_after_warn"}}]
        )
        http_get = _make_happy_http_get(
            subscription_resp=_FakeResponse(
                200,
                {
                    "tier": "free",
                    "status": "active",
                    "character_count": 10000,
                    "character_limit": 10000,
                },
            ),
            calls=http_calls,
        )
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            rc = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key="sk_test_123456",
                http_get=http_get,
                ws_connect=lambda url, **kw: fake_ws,
            )

        self.assertEqual(rc, 0)
        urls = [u for u, _ in http_calls]
        self.assertTrue(any("/v1/convai/agents/" in u for u in urls))
        self.assertTrue(any("/v1/convai/analytics/live-count" in u for u in urls))
        self.assertTrue(any("/v1/convai/conversations" in u for u in urls))
        self.assertTrue(any("/v1/convai/conversation/get-signed-url" in u for u in urls))
        lowered = out_buf.getvalue().lower()
        self.assertTrue("10000" in lowered or "credit" in lowered or "quota" in lowered or "exhaust" in lowered)

    def test_401_user_read_handled_gracefully_and_continues(self) -> None:
        http_calls: list[tuple[str, dict | None]] = []
        fake_ws = _FakeWebSocket(
            [{"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_401_ok"}}]
        )
        http_get = _make_happy_http_get(
            subscription_resp=_FakeResponse(
                401,
                {"detail": {"status": "missing_permissions", "message": "missing user_read"}},
            ),
            calls=http_calls,
        )
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            rc = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key="sk_test_123456",
                http_get=http_get,
                ws_connect=lambda url, **kw: fake_ws,
            )

        self.assertEqual(rc, 0)
        self.assertTrue(any("/v1/convai/conversation/get-signed-url" in u for u, _ in http_calls))
        out_401 = out_buf.getvalue()
        self.assertTrue(
            "user_read" in out_401 or "401" in out_401,
            msg=f"Expected 401/user_read warning in output: {out_401!r}",
        )

    def test_fatal_agent_state_still_runs_step_5_and_returns_1(self) -> None:
        http_calls: list[tuple[str, dict | None]] = []
        fake_ws = _FakeWebSocket(
            [{"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_archived"}}]
        )
        http_get = _make_happy_http_get(
            agent_resp=_FakeResponse(
                200,
                {
                    "name": "jarvis",
                    "archived": True,
                    "ban": None,
                    "platform_settings": {"auth": {"enable_auth": False, "allowlist": []}},
                    "conversation_config": {"agent": {"prompt": {}}},
                },
            ),
            calls=http_calls,
        )
        with redirect_stdout(io.StringIO()):
            rc = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key="sk_test_123456",
                http_get=http_get,
                ws_connect=lambda url, **kw: fake_ws,
            )

        self.assertEqual(rc, 1)
        self.assertTrue(any("/v1/convai/conversation/get-signed-url" in u for u, _ in http_calls))

    def test_diagnostic_endpoint_errors_continue_to_step_5(self) -> None:
        scenarios = [
            (
                "request_exception",
                requests.RequestException("sub net fail"),
                requests.RequestException("agent net fail"),
                requests.RequestException("live net fail"),
                requests.RequestException("conv net fail"),
            ),
            (
                "timeout_error",
                TimeoutError("sub timeout"),
                TimeoutError("agent timeout"),
                TimeoutError("live timeout"),
                TimeoutError("conv timeout"),
            ),
            (
                "non_json_value_error",
                _FakeResponse(200, text="<html>bad</html>", json_exc=ValueError("invalid json")),
                _FakeResponse(200, text="<html>bad</html>", json_exc=ValueError("invalid json")),
                _FakeResponse(200, text="<html>bad</html>", json_exc=ValueError("invalid json")),
                _FakeResponse(200, text="<html>bad</html>", json_exc=ValueError("invalid json")),
            ),
        ]
        for label, sub_r, agent_r, live_r, conv_r in scenarios:
            with self.subTest(scenario=label):
                fake_ws = _FakeWebSocket(
                    [{"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": f"conv_{label}"}}]
                )
                http_get = _make_happy_http_get(
                    subscription_resp=sub_r,
                    agent_resp=agent_r,
                    live_count_resp=live_r,
                    conversations_resp=conv_r,
                )
                with redirect_stdout(io.StringIO()):
                    rc = va_mod.run_connection_check(
                        mode="all",
                        agent_id="agent_123",
                        api_key="sk_test_123456",
                        http_get=http_get,
                        ws_connect=lambda url, **kw: fake_ws,
                    )
                self.assertEqual(rc, 0)

    def test_signed_url_errors_return_1_without_ws_connect(self) -> None:
        failures = [
            ("request_exception", requests.RequestException("signed url network err")),
            ("timeout_error", TimeoutError("signed url timeout")),
            ("non_json_value_error", _FakeResponse(200, text="not json", json_exc=ValueError("bad json"))),
            ("http_500", _FakeResponse(500, {"detail": "server error"})),
            ("missing_signed_url", _FakeResponse(200, {"other": "value"})),
        ]
        for label, signed_resp in failures:
            with self.subTest(failure=label):
                ws_mock = MagicMock()
                with redirect_stdout(io.StringIO()):
                    rc = va_mod.run_connection_check(
                        mode="all",
                        agent_id="agent_123",
                        api_key="sk_test_123456",
                        http_get=_make_happy_http_get(signed_url_resp=signed_resp),
                        ws_connect=ws_mock,
                    )
                self.assertEqual(rc, 1)
                ws_mock.assert_not_called()

    def test_ws_ping_pong_before_conversation_initiation_metadata(self) -> None:
        fake_ws = _FakeWebSocket(
            [
                {"type": "ping", "ping_event": {"event_id": 42}},
                {"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_ping_ok"}},
            ]
        )
        with redirect_stdout(io.StringIO()):
            rc = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key="sk_test_123456",
                http_get=_make_happy_http_get(),
                ws_connect=lambda url, **kw: fake_ws,
            )

        self.assertEqual(rc, 0)
        sent_frames = [json.loads(raw) for raw in fake_ws.sent]
        pong_frames = [f for f in sent_frames if f.get("type") == "pong"]
        self.assertEqual(pong_frames, [{"type": "pong", "event_id": 42}])

    def test_ws_connection_closed_3000_timeout_and_invalid_handshake_return_1(self) -> None:
        # 1. ConnectionClosed code=3000 with remediation output
        closed_ws = _FakeWebSocket(
            [
                ConnectionClosedError(
                    Close(3000, "The AI agent you are trying to reach is not available."),
                    None,
                )
            ]
        )
        out_3000 = io.StringIO()
        with redirect_stdout(out_3000):
            rc_3000 = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key="sk_test_123456",
                http_get=_make_happy_http_get(),
                ws_connect=lambda url, **kw: closed_ws,
            )
        self.assertEqual(rc_3000, 1)
        out_text = out_3000.getvalue()
        self.assertIn("3000", out_text)
        self.assertIn("not available", out_text.lower())
        self.assertIn("--check", out_text)
        self.assertIn("--text", out_text)

        # 2. TimeoutError on WS recv / connect
        timeout_ws = _FakeWebSocket([TimeoutError("WS timed out")])
        with redirect_stdout(io.StringIO()):
            rc_timeout = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key="sk_test_123456",
                http_get=_make_happy_http_get(),
                ws_connect=lambda url, **kw: timeout_ws,
                timeout=1.0,
            )
        self.assertEqual(rc_timeout, 1)

        # 3. InvalidHandshake on ws_connect
        def _raise_handshake(url: str, **kwargs):
            raise InvalidHandshake("HTTP 403 rejected handshake")

        with redirect_stdout(io.StringIO()):
            rc_hs = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key="sk_test_123456",
                http_get=_make_happy_http_get(),
                ws_connect=_raise_handshake,
            )
        self.assertEqual(rc_hs, 1)

    def test_build_ws_url_for_public_mode_and_custom_base_url(self) -> None:
        http_calls: list[tuple[str, dict | None]] = []
        ws_urls: list[str] = []
        fake_ws = _FakeWebSocket(
            [{"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {"conversation_id": "conv_pub"}}]
        )

        def _ws_connect(url: str, **kwargs):
            ws_urls.append(url)
            return fake_ws

        with redirect_stdout(io.StringIO()):
            rc = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_public_1",
                api_key="",
                base_url="https://api.us.elevenlabs.io/proxy",
                http_get=_make_happy_http_get(calls=http_calls),
                ws_connect=_ws_connect,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(http_calls, [])
        self.assertEqual(len(ws_urls), 1)
        self.assertTrue(ws_urls[0].startswith("wss://api.us.elevenlabs.io/proxy/v1/convai/conversation?"))
        self.assertIn("agent_id=agent_public_1", ws_urls[0])
        self.assertIn("source=python_sdk", ws_urls[0])

    def test_secret_redaction_in_error_messages_and_logs(self) -> None:
        secret_key = "sk_super_secret_key_abcdef123456"
        signed_tok = "sig_very_secret_query_token_xyz789"
        extra_tok = "tok_another_secret_000"

        leaky_ws_exc = InvalidHandshake(
            f"Rejected wss://api.elevenlabs.io/v1/convai/conversation?agent_id=agent_123"
            f"&conversation_signature={signed_tok}&token={extra_tok} with xi-api-key={secret_key}"
        )

        def _raise_leaky_ws(url: str, **kwargs):
            raise leaky_ws_exc

        http_get = _make_happy_http_get(
            signed_url_resp=_FakeResponse(
                200,
                {
                    "signed_url": (
                        f"wss://api.elevenlabs.io/v1/convai/conversation?agent_id=agent_123"
                        f"&conversation_signature={signed_tok}"
                    )
                },
            )
        )

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key=secret_key,
                http_get=http_get,
                ws_connect=_raise_leaky_ws,
            )
        self.assertEqual(rc, 1)
        combined = out_buf.getvalue() + err_buf.getvalue()
        self.assertNotIn(secret_key, combined)
        self.assertNotIn(signed_tok, combined)
        self.assertNotIn(extra_tok, combined)

        # Also check secret redaction when get-signed-url raises an exception embedding secrets
        out_buf2 = io.StringIO()
        err_buf2 = io.StringIO()
        leaky_http_exc = requests.RequestException(
            f"GET https://api.elevenlabs.io/v1/convai/conversation/get-signed-url"
            f"?conversation_signature={signed_tok}&xi-api-key={secret_key} failed"
        )
        with redirect_stdout(out_buf2), redirect_stderr(err_buf2):
            rc2 = va_mod.run_connection_check(
                mode="all",
                agent_id="agent_123",
                api_key=secret_key,
                http_get=_make_happy_http_get(signed_url_resp=leaky_http_exc),
                ws_connect=lambda url, **kw: _FakeWebSocket(),
            )
        self.assertEqual(rc2, 1)
        combined2 = out_buf2.getvalue() + err_buf2.getvalue()
        self.assertNotIn(secret_key, combined2)
        self.assertNotIn(signed_tok, combined2)


class TestMainCheckFlagAndBaseUrl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.db"
        self.trace_path = Path(self.tmp_dir.name) / "trace.jsonl"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_main_check_never_touches_memory_tools_chime_or_audio_and_exits_with_rc(self) -> None:
        for expected_rc in (0, 1):
            with self.subTest(expected_rc=expected_rc):
                with (
                    patch.object(va_mod, "load_dotenv"),
                    patch.object(va_mod, "MEMORY_PATH", self.mem_path),
                    patch.object(va_mod, "TRACE_PATH", self.trace_path),
                    patch.object(va_mod, "JarvisMemory") as m_mem,
                    patch.object(va_mod, "create_client_tools") as m_tools,
                    patch.object(va_mod, "play_listening_chime") as m_chime,
                    patch.object(va_mod, "get_audio_interface") as m_audio,
                    patch.object(va_mod, "run_text_dev_mode") as m_text,
                    patch.object(va_mod, "Conversation") as m_conv,
                    patch.object(va_mod, "run_connection_check", return_value=expected_rc) as m_check,
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        va_mod.main(["--check", "--mode", "pc"])
                    self.assertEqual(ctx.exception.code, expected_rc)
                    m_check.assert_called_once()
                    self.assertEqual(m_check.call_args.kwargs.get("mode"), "pc")
                    m_mem.assert_not_called()
                    m_tools.assert_not_called()
                    m_chime.assert_not_called()
                    m_audio.assert_not_called()
                    m_text.assert_not_called()
                    m_conv.assert_not_called()
                    self.assertFalse(self.mem_path.exists())
                    self.assertFalse(self.trace_path.exists())

    def test_resolve_elevenlabs_base_url(self) -> None:
        env_without = {k: v for k, v in os.environ.items() if k != "ELEVENLABS_BASE_URL"}
        with patch.dict(os.environ, env_without, clear=True):
            self.assertIsNone(va_mod.resolve_elevenlabs_base_url())

        for blank in ("", "   ", "\t\n"):
            with patch.dict(os.environ, {"ELEVENLABS_BASE_URL": blank}, clear=False):
                self.assertIsNone(va_mod.resolve_elevenlabs_base_url())

        with patch.dict(
            os.environ,
            {"ELEVENLABS_BASE_URL": "  https://api.us.elevenlabs.io  "},
            clear=False,
        ):
            self.assertEqual(va_mod.resolve_elevenlabs_base_url(), "https://api.us.elevenlabs.io")


if __name__ == "__main__":
    unittest.main()
