import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.redactor import contains_secret, redact_secrets, redact_structure
from jarvis.core.trace import TraceLogger


class TestRedactor(unittest.TestCase):
    def test_redacts_common_api_keys_and_tokens(self) -> None:
        raw = (
            "Keys: sk_live_1234567890abcdef1234, "
            "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123456, "
            "gsk_abcdefghijklmnopqrstuvwx1234, "
            "nvapi-abcdefghijklmnopqrstuvwx1234, "
            "sk-or-v1-abcdefghijklmnopqrstuvwx1234, "
            "123456789:AAHabcdefghijklmnopqrstuvwxy12345, "
            "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0In0.sig12345678"
        )
        self.assertTrue(contains_secret(raw))
        cleaned = redact_secrets(raw)
        for leaked in (
            "sk_live_1234567890",
            "AIzaSyAbCdEf",
            "gsk_abcdef",
            "nvapi-abcdef",
            "sk-or-v1-abcdef",
            "123456789:AAH",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        ):
            self.assertNotIn(leaked, cleaned)
        self.assertIn("[REDACTED:", cleaned)

    def test_redacts_nested_structures_and_trace_logs(self) -> None:
        payload = {
            "goal": "Check ZAI_API_KEY=supersecretvalue12345",
            "api_key": "raw-secret-token-value",
            "nested": ["normal text", {"authorization": "Bearer abcdefghijklmnop12345"}],
        }
        cleaned = redact_structure(payload)
        self.assertEqual(cleaned["api_key"], "[REDACTED:FIELD]")
        self.assertNotIn("supersecretvalue12345", cleaned["goal"])
        self.assertEqual(cleaned["nested"][0], "normal text")
        self.assertEqual(cleaned["nested"][1]["authorization"], "[REDACTED:FIELD]")

        with tempfile.TemporaryDirectory() as tmp:
            trace_path = Path(tmp) / "trace.jsonl"
            logger = TraceLogger(trace_path)
            logger.log_tool("save_note", {"content": "my key is gsk_1234567890abcdefghijklmnop"}, "ok")
            disk_text = trace_path.read_text(encoding="utf-8")
            self.assertNotIn("gsk_1234567890abcdefghijklmnop", disk_text)
            self.assertIn("[REDACTED:GROQ_KEY]", disk_text)

    def test_preserves_normal_text(self) -> None:
        normal = "Schedule standup tomorrow at 10:00 AM in Bengaluru."
        self.assertFalse(contains_secret(normal))
        self.assertEqual(redact_secrets(normal), normal)


if __name__ == "__main__":
    unittest.main()
