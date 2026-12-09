import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.integrations.live_info import fetch_weather, gemini_web_search
from jarvis.core.memory import JarvisMemory
from jarvis.core.tools import create_client_tools


class TestLiveInfo(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_path = Path(self.tmp_dir.name) / "memory.json"
        self.memory = JarvisMemory(self.mem_path)
        self.client_tools = create_client_tools(self.memory)

    def tearDown(self) -> None:
        self.client_tools.stop()
        self.memory.close()
        self.tmp_dir.cleanup()

    @patch("jarvis.integrations.live_info.requests.get")
    def test_fetch_weather_success(self, mock_get: MagicMock) -> None:
        geo_resp = MagicMock()
        geo_resp.json.return_value = {
            "results": [{"name": "Bengaluru", "country": "India", "latitude": 12.97, "longitude": 77.59}]
        }
        weather_resp = MagicMock()
        weather_resp.json.return_value = {
            "current": {
                "temperature_2m": 26.5,
                "apparent_temperature": 27.0,
                "relative_humidity_2m": 60,
                "weather_code": 2,
                "wind_speed_10m": 12.4,
            }
        }
        mock_get.side_effect = [geo_resp, weather_resp]

        result = fetch_weather("Bengaluru")
        self.assertIn("Bengaluru, India", result)
        self.assertIn("26.5°C", result)
        self.assertIn("partly cloudy", result)

    @patch("jarvis.integrations.live_info.requests.post")
    def test_gemini_web_search_success(self, mock_post: MagicMock) -> None:
        post_resp = MagicMock()
        post_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "- Python 3.14 was released with improved speed.\n- Includes better error messages."}
                        ]
                    },
                    "groundingMetadata": {
                        "groundingChunks": [
                            {"web": {"title": "Python.org", "uri": "https://www.python.org"}}
                        ]
                    },
                }
            ]
        }
        mock_post.return_value = post_resp

        answer, sources = gemini_web_search("What is new in Python 3.14?", api_key="test_key")
        self.assertIn("Python 3.14", answer)
        self.assertEqual(sources, [("Python.org", "https://www.python.org")])

    @patch("jarvis.integrations.live_info._fallback_web_search", return_value=("- Tokyo is the capital of Japan.", [("Wikipedia", "https://en.wikipedia.org/wiki/Tokyo")]))
    @patch("jarvis.integrations.live_info.requests.post")
    def test_gemini_web_search_falls_back_on_quota_error(
        self, mock_post: MagicMock, mock_fallback: MagicMock
    ) -> None:
        import requests as req

        mock_post.side_effect = req.HTTPError("429 Too Many Requests")
        answer, sources = gemini_web_search("Capital of Japan", api_key="test_key")
        self.assertIn("Tokyo", answer)
        self.assertEqual(len(sources), 1)
        mock_fallback.assert_called_once()

    @patch("jarvis.core.tools.fetch_weather", return_value="In Bengaluru, India, it's currently 25°C.")
    @patch(
        "jarvis.core.tools.gemini_web_search",
        return_value=("- Fact one\n- Fact two", [("Example", "https://example.com")]),
    )
    def test_live_info_client_tools_integration(
        self, mock_search: MagicMock, mock_weather: MagicMock
    ) -> None:
        self.memory.set_preference("city", "Bengaluru")
        self.assertTrue(self.client_tools.is_registered("get_weather"))
        self.assertTrue(self.client_tools.is_registered("web_search"))

        async def run_tools() -> None:
            # Should fall back to saved city preference when city is omitted
            w = await self.client_tools.handle("get_weather", {})
            self.assertIn("Bengaluru", w)
            mock_weather.assert_called_once_with("Bengaluru")

            s = await self.client_tools.handle("web_search", {"query": "latest AI news"})
            self.assertIn("Fact one", s)
            mock_search.assert_called_once_with("latest AI news")

        asyncio.run(run_tools())


if __name__ == "__main__":
    unittest.main()
