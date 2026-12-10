import sys
import unittest
from pathlib import Path
from typing import Any

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.integrations.llm_router import LLMRouter, LLMRouterError


class _FakeResponse:
    def __init__(self, status_code: int, body: dict[str, Any]) -> None:
        self.status_code = status_code
        self._body = body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def json(self) -> dict[str, Any]:
        return self._body


class TestLLMRouter(unittest.TestCase):
    def test_zai_glm52_primary_includes_thinking_and_redacts_secrets(self) -> None:
        captured: list[dict[str, Any]] = []

        def fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _FakeResponse:
            captured.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            return _FakeResponse(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": '{"answer_summary":"ok","steps":[]}',
                                "reasoning_content": "step-by-step analysis",
                            }
                        }
                    ]
                },
            )

        router = LLMRouter(
            env={"ZAI_API_KEY": "zai-test-key-12345678", "ZAI_REASONING_EFFORT": "max"},
            http_post=fake_post,
        )
        resp = router.complete(
            system_prompt="System prompt",
            user_prompt="My leaked key is AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456",
            profile="planner",
            json_mode=True,
        )
        self.assertEqual(resp.provider, "zai")
        self.assertEqual(resp.model, "glm-5.2")
        self.assertEqual(resp.reasoning, "step-by-step analysis")
        self.assertEqual(len(captured), 1)
        sent = captured[0]["json"]
        self.assertEqual(sent["thinking"], {"type": "enabled"})
        self.assertEqual(sent["reasoning_effort"], "max")
        self.assertNotIn("AIzaSyAbCdEf", sent["messages"][1]["content"])
        self.assertIn("[REDACTED:GOOGLE_KEY]", sent["messages"][1]["content"])

    def test_429_rotates_key_and_fails_over_with_cooldown(self) -> None:
        calls: list[tuple[str, str]] = []
        now = [100.0]

        def fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _FakeResponse:
            auth = headers.get("Authorization", "") or headers.get("X-goog-api-key", "")
            calls.append((url, auth))
            if "z.ai" in url:
                return _FakeResponse(429, {"error": "rate_limited"})
            if "nvidia" in url:
                return _FakeResponse(
                    200,
                    {"choices": [{"message": {"content": "NIM fallback succeeded"}}]},
                )
            raise AssertionError(f"Unexpected URL: {url}")

        router = LLMRouter(
            env={
                "ZAI_API_KEY": "zai-key-1",
                "ZAI_API_KEY_2": "zai-key-2",
                "NVIDIA_NIM_API_KEY": "nvapi-test-key-12345678901234567890",
            },
            http_post=fake_post,
            clock=lambda: now[0],
            cooldown_secs=60.0,
        )

        # First call tries zai key#1 (429), zai key#2 (429), then succeeds on nvidia_nim
        resp1 = router.complete(system_prompt="s", user_prompt="u", profile="planner")
        self.assertEqual(resp1.provider, "nvidia_nim")
        self.assertEqual(resp1.text, "NIM fallback succeeded")
        self.assertEqual(len(calls), 3)

        # Second call within cooldown skips zai completely and goes straight to nvidia_nim
        calls.clear()
        now[0] += 10.0
        resp2 = router.complete(system_prompt="s", user_prompt="u", profile="planner")
        self.assertEqual(resp2.provider, "nvidia_nim")
        self.assertEqual(len(calls), 1)
        self.assertIn("nvidia", calls[0][0])

    def test_openrouter_and_ollama_opt_in_failover(self) -> None:
        def fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _FakeResponse:
            if "openrouter.ai" in url:
                return _FakeResponse(503, {"error": "overloaded"})
            if "127.0.0.1:11434" in url:
                return _FakeResponse(200, {"choices": [{"message": {"content": "Local Ollama answer"}}]})
            raise AssertionError(f"Unexpected URL: {url}")

        router = LLMRouter(
            env={
                "OPENROUTER_API_KEY": "sk-or-v1-abcdefghijklmnopqrstuvwx1234",
                "OLLAMA_ENABLED": "true",
                "OLLAMA_MODEL": "qwen2.5:7b",
            },
            http_post=fake_post,
        )
        resp = router.complete(system_prompt="s", user_prompt="u", profile="planner")
        self.assertEqual(resp.provider, "ollama")
        self.assertEqual(resp.model, "qwen2.5:7b")
        self.assertEqual(resp.text, "Local Ollama answer")

    def test_unconfigured_router_raises_clear_error(self) -> None:
        router = LLMRouter(env={})
        with self.assertRaises(LLMRouterError):
            router.complete(system_prompt="s", user_prompt="u")


if __name__ == "__main__":
    unittest.main()
