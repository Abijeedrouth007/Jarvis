import base64
import os
import struct
import sys
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.pc import vision_tools
from jarvis.pc.vision_tools import (
    _encode_png_rgb,
    ask_screen,
    debug_clipboard,
    read_clipboard,
)


class TestReadClipboard(unittest.TestCase):
    def test_reads_plain_text(self) -> None:
        result = read_clipboard(clipboard_reader=lambda: "  hello world\n  ")
        self.assertEqual(result, "hello world")

    def test_handles_empty_and_none_clipboard(self) -> None:
        for val in (None, "", "   \n\t  "):
            result = read_clipboard(clipboard_reader=lambda v=val: v)
            self.assertIn("empty", result.lower())

    def test_handles_reader_exception(self) -> None:
        def boom() -> str:
            raise OSError("clipboard busy")

        result = read_clipboard(clipboard_reader=boom)
        self.assertIn("couldn't read", result.lower())
        self.assertIn("clipboard busy", result)

    def test_truncates_to_max_chars(self) -> None:
        long_text = "x" * 200
        result = read_clipboard(max_chars=50, clipboard_reader=lambda: long_text)
        self.assertLessEqual(len(result), 50)
        self.assertIn("[truncated]", result)

        tiny = read_clipboard(max_chars=10, clipboard_reader=lambda: long_text)
        self.assertEqual(len(tiny), 10)

    def test_invalid_max_chars_falls_back_safely(self) -> None:
        result = read_clipboard(max_chars="invalid", clipboard_reader=lambda: "ok")  # type: ignore[arg-type]
        self.assertEqual(result, "ok")


class TestDebugClipboard(unittest.TestCase):
    def test_debug_clipboard_with_injected_gemini_caller(self) -> None:
        captured_parts: list[dict] = []

        def fake_gemini(parts: list[dict]) -> str:
            captured_parts.extend(parts)
            return "Root cause: key 'x' is missing. Fix: use data.get('x')."

        tb = "Traceback (most recent call last):\n  File 'app.py', line 3\nKeyError: 'x'"
        result = debug_clipboard(
            question="Why is this crashing?",
            clipboard_reader=lambda: tb,
            gemini_caller=fake_gemini,
        )
        self.assertIn("Root cause", result)
        self.assertEqual(len(captured_parts), 1)
        prompt_text = captured_parts[0]["text"]
        self.assertIn("KeyError: 'x'", prompt_text)
        self.assertIn("Why is this crashing?", prompt_text)

    def test_debug_clipboard_empty_skips_gemini(self) -> None:
        called = False

        def should_not_run(_parts: list[dict]) -> str:
            nonlocal called
            called = True
            return "nope"

        result = debug_clipboard(clipboard_reader=lambda: "   ", gemini_caller=should_not_run)
        self.assertFalse(called)
        self.assertIn("empty", result.lower())

    @patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False)
    @patch("jarvis.pc.vision_tools.requests.post")
    def test_debug_clipboard_missing_api_key_fallback(self, mock_post: MagicMock) -> None:
        snippet_text = "ValueError: invalid literal for int() with base 10: 'abc'"
        result = debug_clipboard(clipboard_reader=lambda: snippet_text, api_key="")
        mock_post.assert_not_called()
        self.assertIn("GEMINI_API_KEY", result)
        self.assertIn("ValueError", result)

    @patch("jarvis.pc.vision_tools.requests.post")
    def test_debug_clipboard_http_success(self, mock_post: MagicMock) -> None:
        resp = MagicMock()
        resp.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": "You divided by zero. Guard against denominator == 0."}]}}
            ]
        }
        mock_post.return_value = resp

        result = debug_clipboard(
            clipboard_reader=lambda: "ZeroDivisionError: division by zero",
            api_key="test-key",
        )
        self.assertIn("divided by zero", result)
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["headers"]["X-goog-api-key"], "test-key")

    @patch("jarvis.pc.vision_tools.requests.post")
    def test_debug_clipboard_quota_429_fallback(self, mock_post: MagicMock) -> None:
        err_resp = MagicMock()
        err_resp.status_code = 429
        http_err = requests.HTTPError("429 Too Many Requests", response=err_resp)
        mock_post.side_effect = http_err

        result = debug_clipboard(
            clipboard_reader=lambda: "NameError: name 'foo' is not defined",
            api_key="test-key",
        )
        self.assertIn("429", result)
        self.assertIn("NameError", result)

    @patch("jarvis.pc.vision_tools.requests.post")
    def test_debug_clipboard_network_error_fallback(self, mock_post: MagicMock) -> None:
        mock_post.side_effect = requests.ConnectionError("offline")
        result = debug_clipboard(
            clipboard_reader=lambda: "TypeError: NoneType is not subscriptable",
            api_key="test-key",
        )
        self.assertIn("TypeError", result)
        self.assertIn("couldn't analyze", result.lower())


class TestAskScreen(unittest.TestCase):
    def test_dry_run_skips_capture_and_gemini(self) -> None:
        capturer = MagicMock()
        gemini = MagicMock()

        result = ask_screen(
            "What error is shown?",
            screen_capturer=capturer,
            gemini_caller=gemini,
            dry_run=True,
        )
        self.assertEqual(
            result,
            "[DRY RUN] Would capture screen and analyze with Gemini: What error is shown?",
        )
        capturer.assert_not_called()
        gemini.assert_not_called()

    def test_dry_run_blank_question_uses_default(self) -> None:
        result = ask_screen("   ", dry_run=True)
        self.assertEqual(
            result,
            "[DRY RUN] Would capture screen and analyze with Gemini: What is on my screen?",
        )

    def test_ask_screen_with_injected_capturer_and_gemini(self) -> None:
        fake_png = _encode_png_rgb(2, 2, bytes([255, 0, 0] * 4))
        captured_parts: list[dict] = []

        def fake_gemini(parts: list[dict]) -> str:
            captured_parts.extend(parts)
            return "You have VS Code open with a failing unit test."

        result = ask_screen(
            "What IDE is open?",
            screen_capturer=lambda: fake_png,
            gemini_caller=fake_gemini,
        )
        self.assertIn("VS Code", result)
        self.assertEqual(len(captured_parts), 2)
        self.assertIn("What IDE is open?", captured_parts[0]["text"])
        inline = captured_parts[1]["inline_data"]
        self.assertEqual(inline["mime_type"], "image/png")
        self.assertEqual(base64.b64decode(inline["data"]), fake_png)

    @patch("jarvis.pc.vision_tools.requests.post")
    def test_ask_screen_http_success(self, mock_post: MagicMock) -> None:
        fake_png = _encode_png_rgb(1, 1, bytes([10, 20, 30]))
        resp = MagicMock()
        resp.json.return_value = {
            "candidates": [
                {"content": {"parts": [{"text": "A terminal window showing all tests passed."}]}}
            ]
        }
        mock_post.return_value = resp

        result = ask_screen(
            "Did the tests pass?",
            screen_capturer=lambda: fake_png,
            api_key="test-key",
        )
        self.assertIn("tests passed", result)
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        parts = kwargs["json"]["contents"][0]["parts"]
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/png")

    @patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False)
    @patch("jarvis.pc.vision_tools.requests.post")
    def test_ask_screen_missing_api_key(self, mock_post: MagicMock) -> None:
        fake_png = _encode_png_rgb(1, 1, bytes([0, 0, 0]))
        result = ask_screen(screen_capturer=lambda: fake_png, api_key="")
        mock_post.assert_not_called()
        self.assertIn("GEMINI_API_KEY", result)

    @patch("jarvis.pc.vision_tools.requests.post")
    def test_ask_screen_quota_429(self, mock_post: MagicMock) -> None:
        fake_png = _encode_png_rgb(1, 1, bytes([0, 0, 0]))
        err_resp = MagicMock()
        err_resp.status_code = 429
        mock_post.side_effect = requests.HTTPError("429", response=err_resp)

        result = ask_screen(screen_capturer=lambda: fake_png, api_key="test-key")
        self.assertIn("429", result)

    def test_ask_screen_capture_error_and_empty_bytes(self) -> None:
        gemini = MagicMock()

        def fail_capture() -> bytes:
            raise RuntimeError("display locked")

        r1 = ask_screen(screen_capturer=fail_capture, gemini_caller=gemini)
        self.assertIn("couldn't capture", r1.lower())
        self.assertIn("display locked", r1)

        r2 = ask_screen(screen_capturer=lambda: b"", gemini_caller=gemini)
        self.assertIn("valid screenshot", r2.lower())
        gemini.assert_not_called()


class TestPngEncoderAndSafety(unittest.TestCase):
    def test_encode_png_rgb_produces_valid_png_structure(self) -> None:
        rgb = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255])
        png = _encode_png_rgb(2, 2, rgb)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        # Parse chunks: IHDR, IDAT, IEND
        offset = 8
        chunks: list[tuple[bytes, bytes]] = []
        while offset < len(png):
            length = struct.unpack(">I", png[offset : offset + 4])[0]
            ctype = png[offset + 4 : offset + 8]
            data = png[offset + 8 : offset + 8 + length]
            crc_stored = struct.unpack(">I", png[offset + 8 + length : offset + 12 + length])[0]
            crc_calc = zlib.crc32(ctype + data) & 0xFFFFFFFF
            self.assertEqual(crc_stored, crc_calc)
            chunks.append((ctype, data))
            offset += 12 + length

        self.assertEqual([c[0] for c in chunks], [b"IHDR", b"IDAT", b"IEND"])
        width, height, depth, color_type = struct.unpack(">IIBB", chunks[0][1][:10])
        self.assertEqual((width, height, depth, color_type), (2, 2, 8, 2))

        raw_scanlines = zlib.decompress(chunks[1][1])
        self.assertEqual(raw_scanlines, b"\x00" + rgb[:6] + b"\x00" + rgb[6:])

    def test_encode_png_rgb_rejects_bad_inputs(self) -> None:
        with self.assertRaises(ValueError):
            _encode_png_rgb(0, 2, b"")
        with self.assertRaises(ValueError):
            _encode_png_rgb(2, 2, b"\x00" * 5)

    def test_safety_no_banned_calls_or_memory_persistence(self) -> None:
        src = Path(vision_tools.__file__).read_text(encoding="utf-8")
        for banned in ("os.system", "eval(", "exec(", "shell=True", "memory.json"):
            self.assertNotIn(banned, src)


if __name__ == "__main__":
    unittest.main()
