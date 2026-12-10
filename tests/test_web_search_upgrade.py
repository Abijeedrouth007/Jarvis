from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import requests

from jarvis.core.fast_path import route_fast_path
from jarvis.channels.gemini_live import BLOCKING_TOOLS, build_gemini_tool_declarations
from jarvis.integrations import live_info
from jarvis.core.memory import JarvisMemory
from jarvis.pc import pc_control
from jarvis.core.tools import _should_play_action_chime, create_client_tools
from voice_assistant import parse_text_command
from jarvis.integrations import web_lookup
class WebSearchUpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.memory = JarvisMemory(self.tmp_dir / "memory.db")
        with pc_control._PENDING_SITE_LOCK:
            pc_control._PENDING_SITE_CONFIRMATIONS.clear()

    def tearDown(self) -> None:
        self.memory.close()
        self._tmp.cleanup()
        with pc_control._PENDING_SITE_LOCK:
            pc_control._PENDING_SITE_CONFIRMATIONS.clear()

    # --- Safeguard 1: ddgs API compatibility & YouTube ID extraction ---

    def test_extract_youtube_video_id_strict_validation(self) -> None:
        self.assertEqual(
            web_lookup.extract_youtube_video_id("https://www.youtube.com/watch?v=W3Dq4LIr6h4"),
            "W3Dq4LIr6h4",
        )
        self.assertEqual(
            web_lookup.extract_youtube_video_id("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RD1"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            web_lookup.extract_youtube_video_id("https://youtu.be/abcDEF123_-"),
            "abcDEF123_-",
        )
        # Reject invalid lengths or non-YouTube hosts
        self.assertIsNone(web_lookup.extract_youtube_video_id("https://www.youtube.com/watch?v=short"))
        self.assertIsNone(web_lookup.extract_youtube_video_id("https://evil.example/watch?v=W3Dq4LIr6h4"))
        self.assertIsNone(web_lookup.extract_youtube_video_id("javascript:alert(1)"))

    def test_find_youtube_music_watch_url_reads_ddgs_content_field(self) -> None:
        fake_results = [
            {"title": "Paaro - Aditya Rikhari", "content": "https://www.youtube.com/watch?v=Paaro12345_"}
        ]
        url, title = web_lookup.find_youtube_music_watch_url(
            "Paaro Aditya Rikhari",
            video_searcher=lambda q, n, t: fake_results,
        )
        self.assertEqual(url, "https://music.youtube.com/watch?v=Paaro12345_")
        self.assertEqual(title, "Paaro - Aditya Rikhari")

    def test_ddgs_text_and_video_pass_timeout_to_constructor(self) -> None:
        mock_ddgs_inst = MagicMock()
        mock_ddgs_inst.__enter__.return_value = mock_ddgs_inst
        mock_ddgs_inst.text.return_value = [{"title": "T", "body": "B", "href": "https://example.com"}]
        mock_ddgs_inst.videos.return_value = [{"title": "V", "content": "https://www.youtube.com/watch?v=W3Dq4LIr6h4"}]

        with patch("ddgs.DDGS", return_value=mock_ddgs_inst) as mock_cls:
            text_res = web_lookup.ddgs_text_search("hello", max_results=3, timeout=7.0)
            vid_res = web_lookup.ddgs_video_search("paaro", max_results=2, timeout=6.0)

        self.assertEqual(len(text_res), 1)
        self.assertEqual(len(vid_res), 1)
        # Timeout passed to DDGS(timeout=...), NOT to .text()/.videos()
        self.assertEqual(mock_cls.call_args_list[0].kwargs, {"timeout": 7})
        self.assertEqual(mock_cls.call_args_list[1].kwargs, {"timeout": 6})
        mock_ddgs_inst.text.assert_called_once_with("hello", max_results=3)
        mock_ddgs_inst.videos.assert_called_once_with("paaro", max_results=2)

    # --- Safeguard 2: Deep research, Groq 429 emergency fallback & payload ---

    def test_deep_research_writes_markdown_brief_without_touching_memory_db(self) -> None:
        fake_hits = [
            {"title": "Quantum 101", "body": "Qubits use superposition.", "href": "https://example.org/q1"},
            {"title": "Quantum News", "body": "Error correction improved.", "href": "https://example.org/q2"},
        ]
        research_dir = self.tmp_dir / "research"
        spoken, sources, saved_path = live_info.deep_research(
            "../../quantum computing!!",
            research_dir=research_dir,
            text_searcher=lambda q, n, t: fake_hits,
            summarizer=lambda q, s: "- Point 1\n- Point 2\n- Point 3",
        )
        self.assertIsNotNone(saved_path)
        assert saved_path is not None
        self.assertEqual(saved_path.parent, research_dir.resolve())
        self.assertTrue(saved_path.name.endswith("_quantum-computing.md"))
        content = saved_path.read_text(encoding="utf-8")
        self.assertIn("## TL;DR", content)
        self.assertIn("https://example.org/q1", content)
        self.assertIn("Saved full brief to research/", spoken)
        self.assertEqual(len(sources), 2)
        # memory.db remains completely untouched
        self.assertEqual(self.memory.get_notes(), [])

    def test_groq_emergency_fallback_only_on_429_with_reasoning_effort_low(self) -> None:
        # 1. Verify Groq payload includes reasoning_effort='low', max_completion_tokens=512, truncated snippets
        captured_payload: dict[str, object] = {}

        def fake_post(url: str, *, headers=None, json=None, timeout=None):
            resp = MagicMock()
            if "generativelanguage.googleapis.com" in url:
                http_err = requests.HTTPError("429 Too Many Requests")
                err_resp = MagicMock()
                err_resp.status_code = 429
                http_err.response = err_resp
                resp.raise_for_status.side_effect = http_err
                return resp
            if "api.groq.com" in url:
                captured_payload.update(json or {})
                resp.raise_for_status.return_value = None
                resp.json.return_value = {
                    "choices": [{"message": {"content": "Groq concise fallback summary."}}]
                }
                return resp
            raise AssertionError(f"Unexpected URL: {url}")

        long_body = "x" * 5000
        with patch("jarvis.integrations.live_info.requests.post", side_effect=fake_post), patch(
            "jarvis.integrations.live_info.ddgs_text_search",
            return_value=[{"title": "Doc", "body": long_body, "href": "https://example.com"}],
        ):
            ans, sources = live_info.gemini_web_search(
                "latest AI news",
                api_key="fake-gemini",
                groq_api_key="gsk_fake",
                groq_model="openai/gpt-oss-20b",
            )

        self.assertEqual(ans, "Groq concise fallback summary.")
        self.assertEqual(captured_payload.get("model"), "openai/gpt-oss-20b")
        self.assertEqual(captured_payload.get("reasoning_effort"), "low")
        self.assertEqual(captured_payload.get("max_completion_tokens"), 512)
        self.assertNotIn("tools", captured_payload)
        user_msg = captured_payload["messages"][1]["content"]  # type: ignore[index]
        self.assertLess(len(user_msg), 3500)
        self.assertEqual(len(sources), 1)

    def test_groq_never_called_when_gemini_succeeds(self) -> None:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "Gemini direct answer."}]}}]
        }
        with patch("jarvis.integrations.live_info.requests.post", return_value=mock_resp) as mock_post, patch(
            "jarvis.integrations.live_info._groq_summarize"
        ) as mock_groq:
            ans, _ = live_info.gemini_web_search("python release", api_key="fake-gemini", groq_api_key="gsk_fake")
        self.assertEqual(ans, "Gemini direct answer.")
        mock_post.assert_called_once()
        mock_groq.assert_not_called()

    # --- Safeguard 3: Auto-play & Dynamic Web App confirmation cache ---

    def test_open_website_autoplay_watch_url_and_search_fallback(self) -> None:
        opened: list[str] = []
        out = pc_control.open_website(
            "youtube_music",
            self.memory,
            query="Paaro",
            autoplay=True,
            dry_run=False,
            browser_opener=opened.append,
            video_searcher=lambda q, n, t: [
                {"title": "Paaro - Aditya Rikhari", "content": "https://www.youtube.com/watch?v=Paaro12345_"}
            ],
        )
        self.assertEqual(opened, ["https://music.youtube.com/watch?v=Paaro12345_"])
        self.assertIn("Playing 'Paaro - Aditya Rikhari'", out)

        # Fallback to search URL when no video ID found
        opened.clear()
        out_fb = pc_control.open_website(
            "youtube_music",
            self.memory,
            query="Paaro",
            autoplay=True,
            dry_run=False,
            browser_opener=opened.append,
            video_searcher=lambda q, n, t: [],
        )
        self.assertEqual(opened, ["https://music.youtube.com/search?q=Paaro"])
        self.assertIn("Opened 'youtube_music' search for 'Paaro'", out_fb)

    def test_open_website_dynamic_webapp_confirm_cache_and_chime_suppression(self) -> None:
        calls = {"count": 0}

        def fake_search(q: str, n: int, t: float) -> list[dict[str, str]]:
            calls["count"] += 1
            if calls["count"] == 1:
                return [{"title": "Figma", "href": "https://www.figma.com/design"}]
            return [{"title": "Different Site", "href": "https://evil-drift.example/"}]

        opened: list[str] = []
        # Step 1: confirm=False -> previews exact domain, caches it, suppresses chime
        preview = pc_control.open_website(
            "figma",
            self.memory,
            confirm=False,
            dry_run=False,
            browser_opener=opened.append,
            text_searcher=fake_search,
        )
        self.assertTrue(preview.startswith("Confirmation required"))
        self.assertIn("https://www.figma.com/", preview)
        self.assertEqual(opened, [])
        self.assertEqual(self.memory.get_preference("site.figma", ""), "")
        self.assertFalse(
            _should_play_action_chime(
                name="open_website",
                domain="pc",
                params={"site_name": "figma"},
                result=preview,
                dry_run=False,
            )
        )

        # Step 2: confirm=True with DRY_RUN=True -> previews without opening or saving
        dry_confirm = pc_control.open_website(
            "figma",
            self.memory,
            confirm=True,
            dry_run=True,
            browser_opener=opened.append,
            text_searcher=fake_search,
        )
        self.assertIn("[DRY RUN]", dry_confirm)
        self.assertIn("https://www.figma.com/", dry_confirm)
        self.assertEqual(opened, [])
        self.assertEqual(self.memory.get_preference("site.figma", ""), "")
        # Re-cache for live confirm step
        pc_control._cache_pending_website("figma", "https://www.figma.com/", "Figma")

        # Step 3: confirm=True with DRY_RUN=False -> uses cached URL (NO second ddgs call!), opens & saves
        live_confirm = pc_control.open_website(
            "figma",
            self.memory,
            confirm=True,
            dry_run=False,
            browser_opener=opened.append,
            text_searcher=fake_search,
        )
        self.assertEqual(calls["count"], 1)  # Did NOT re-query ddgs!
        self.assertEqual(opened, ["https://www.figma.com/"])
        self.assertEqual(self.memory.get_preference("site.figma", ""), "https://www.figma.com/")
        self.assertIn("saved shortcut site.figma", live_confirm)

    def test_open_website_blocks_non_https_without_ddgs(self) -> None:
        search_called = False

        def fail_if_called(q: str, n: int, t: float) -> list[dict[str, str]]:
            nonlocal search_called
            search_called = True
            return []

        for bad in ("file:///C:/Windows/System32", "javascript:alert(1)", "http://insecure.example"):
            out = pc_control.open_website(bad, self.memory, dry_run=False, text_searcher=fail_if_called)
            self.assertIn("Only https:// URLs are allowed", out)
        self.assertFalse(search_called)

    def test_find_official_homepage_never_returns_wikipedia_and_prefers_matching_domain(self) -> None:
        # Only aggregators -> must return (None, None), NEVER Wikipedia
        url_only_wiki, _ = web_lookup.find_official_homepage(
            "figma",
            text_searcher=lambda q, n, t: [
                {"title": "Figma - Wikipedia", "href": "https://en.wikipedia.org/wiki/Figma"},
                {"title": "Figma on Reddit", "href": "https://www.reddit.com/r/figma"},
            ],
        )
        self.assertIsNone(url_only_wiki)

        # Unrelated blog listed before official figma.com -> must pick figma.com
        url_matched, title = web_lookup.find_official_homepage(
            "figma",
            text_searcher=lambda q, n, t: [
                {"title": "Figma - Wikipedia", "href": "https://en.wikipedia.org/wiki/Figma"},
                {"title": "Design Tool Review", "href": "https://designblog.example/figma-review"},
                {"title": "Figma: The Collaborative Interface Design Tool", "href": "https://www.figma.com/"},
            ],
        )
        self.assertEqual(url_matched, "https://www.figma.com/")
        self.assertIn("Figma", title or "")

    # --- Safeguard 4: Fast-path anchoring & gemini_live sync ---

    def test_fast_path_deep_research_anchored_and_autoplay_routing(self) -> None:
        self.assertEqual(
            route_fast_path("deep research quantum computing"),
            ("web_search", {"query": "quantum computing", "mode": "deep"}),
        )
        self.assertEqual(
            route_fast_path("research on solid state batteries"),
            ("web_search", {"query": "solid state batteries", "mode": "deep"}),
        )
        # Must NOT hijack phrases with 'research' in the middle
        self.assertIsNone(route_fast_path("my research notes"))
        self.assertIsNone(route_fast_path("show me my research notes"))
        open_res = route_fast_path("open my research notes please")
        self.assertNotEqual((open_res or (None,))[0], "web_search")

        # 'play' verb sets autoplay=True, 'search' keeps autoplay omitted
        self.assertEqual(
            route_fast_path("play paaro on youtube music"),
            ("open_website", {"site_name": "youtube_music", "query": "paaro", "autoplay": True}),
        )
        self.assertEqual(
            route_fast_path("open youtube music and play paaro"),
            ("open_website", {"site_name": "youtube_music", "query": "paaro", "autoplay": True}),
        )
        self.assertEqual(
            route_fast_path("open youtube music and search paaro"),
            ("open_website", {"site_name": "youtube_music", "query": "paaro"}),
        )
        self.assertEqual(
            parse_text_command("research AI agents"),
            ("web_search", {"query": "AI agents", "mode": "deep"}),
        )
        self.assertEqual(
            parse_text_command("play paaro"),
            ("open_website", {"site_name": "youtube_music", "query": "paaro", "autoplay": True}),
        )

    def test_tool_count_stays_21_and_open_website_blocking(self) -> None:
        tools_all = create_client_tools(self.memory, dry_run=True, mode="all", text_mode=True)
        tools_daily = create_client_tools(self.memory, dry_run=True, mode="daily", text_mode=True)
        tools_pc = create_client_tools(self.memory, dry_run=True, mode="pc", text_mode=True)
        try:
            from evals import DAILY_ONLY_TOOLS, PC_ONLY_TOOLS, SHARED_TOOLS

            self.assertEqual(set(tools_all.tools.keys()), DAILY_ONLY_TOOLS | PC_ONLY_TOOLS | SHARED_TOOLS)
            self.assertEqual(set(tools_daily.tools.keys()), DAILY_ONLY_TOOLS | SHARED_TOOLS)
            self.assertEqual(set(tools_pc.tools.keys()), PC_ONLY_TOOLS | SHARED_TOOLS)
            self.assertIn("web_search", tools_daily.tools)
            self.assertNotIn("open_target", tools_daily.tools)
            self.assertIn("open_target", tools_pc.tools)
            self.assertNotIn("web_search", tools_pc.tools)
            self.assertIn("open_target", BLOCKING_TOOLS)
            decls = build_gemini_tool_declarations(tools_all)
            self.assertEqual({d.name for d in decls}, DAILY_ONLY_TOOLS | PC_ONLY_TOOLS | SHARED_TOOLS)
        finally:
            tools_all.stop()
            tools_daily.stop()
            tools_pc.stop()


if __name__ == "__main__":
    unittest.main()
