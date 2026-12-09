"""Shared internal DuckDuckGo (ddgs) lookup helpers for Jarvis web_search and open_website.

Provides zero-key text and video search, strict YouTube video ID extraction,
YouTube Music auto-play URL resolution, and safe official HTTPS homepage
discovery. Not registered as a standalone client tool (Pattern A isolation).
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

TextSearcher = Callable[[str, int, float], list[dict[str, str]]]
VideoSearcher = Callable[[str, int, float], list[dict[str, str]]]

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }
)

# Domains that are typically aggregators/directories rather than an official web app homepage
_AGGREGATOR_HOSTS = frozenset(
    {
        "duckduckgo.com",
        "www.duckduckgo.com",
        "google.com",
        "www.google.com",
        "bing.com",
        "www.bing.com",
        "wikipedia.org",
        "en.wikipedia.org",
        "reddit.com",
        "www.reddit.com",
        "facebook.com",
        "www.facebook.com",
        "instagram.com",
        "www.instagram.com",
        "twitter.com",
        "x.com",
        "linkedin.com",
        "www.linkedin.com",
        "play.google.com",
        "apps.apple.com",
        "softonic.com",
        "cnet.com",
        "alternativeto.net",
        "g2.com",
        "capterra.com",
        "trustpilot.com",
    }
)


def ddgs_text_search(
    query: str,
    *,
    max_results: int = 6,
    timeout: float = 10.0,
) -> list[dict[str, str]]:
    """Run a free DuckDuckGo text search via ddgs (timeout passed to DDGS constructor)."""
    cleaned = " ".join(str(query or "").split())
    if not cleaned:
        return []
    limit = max(1, min(12, int(max_results)))
    eff_timeout = max(2, int(round(float(timeout))))
    try:
        from ddgs import DDGS

        with DDGS(timeout=eff_timeout) as ddgs:
            raw_results = list(ddgs.text(cleaned, max_results=limit))
    except Exception:
        return []

    out: list[dict[str, str]] = []
    for item in raw_results or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        body = str(item.get("body") or item.get("snippet") or "").strip()
        href = str(item.get("href") or item.get("url") or "").strip()
        if title or body or href:
            out.append({"title": title, "body": body, "href": href})
    return out[:limit]


def ddgs_video_search(
    query: str,
    *,
    max_results: int = 5,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Run a free DuckDuckGo video search via ddgs (timeout passed to DDGS constructor)."""
    cleaned = " ".join(str(query or "").split())
    if not cleaned:
        return []
    limit = max(1, min(10, int(max_results)))
    eff_timeout = max(2, int(round(float(timeout))))
    try:
        from ddgs import DDGS

        with DDGS(timeout=eff_timeout) as ddgs:
            raw_results = list(ddgs.videos(cleaned, max_results=limit))
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    for item in raw_results or []:
        if isinstance(item, dict):
            out.append(dict(item))
    return out[:limit]


def extract_youtube_video_id(url: str) -> str | None:
    """Extract and strictly validate an 11-char YouTube video ID from a URL."""
    raw = str(url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"https", "http"}:
        return None
    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        return None

    candidate = ""
    path_parts = [p for p in parsed.path.split("/") if p]
    if host in {"youtu.be", "www.youtu.be"}:
        if path_parts:
            candidate = path_parts[0]
    else:
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            candidate = qs["v"][0]
        elif len(path_parts) >= 2 and path_parts[0] in {"embed", "shorts", "live", "v"}:
            candidate = path_parts[1]

    candidate = candidate.strip()
    if _YOUTUBE_ID_RE.fullmatch(candidate):
        return candidate
    return None


def find_youtube_music_watch_url(
    query: str,
    *,
    site_key: str = "youtube_music",
    video_searcher: VideoSearcher | None = None,
    timeout: float = 8.0,
) -> tuple[str | None, str | None]:
    """Resolve top YouTube video ID via ddgs video search -> watch URL + title.

    Inspects `content`, `embed_url`, `url`, and `href` because `DDGS().videos()`
    returns the video URL in `"content"`.
    """
    cleaned = " ".join(str(query or "").split())
    if not cleaned:
        return None, None

    search_query = f"{cleaned} official audio" if site_key == "youtube_music" else cleaned
    searcher = video_searcher or (lambda q, n, t: ddgs_video_search(q, max_results=n, timeout=t))
    try:
        results = searcher(search_query, 5, timeout)
    except Exception:
        return None, None

    base = (
        "https://music.youtube.com/watch?v="
        if site_key == "youtube_music"
        else "https://www.youtube.com/watch?v="
    )
    for item in results or []:
        if not isinstance(item, dict):
            continue
        candidate_url = (
            item.get("content")
            or item.get("embed_url")
            or item.get("url")
            or item.get("href")
            or ""
        )
        vid = extract_youtube_video_id(str(candidate_url))
        if vid:
            title = str(item.get("title") or cleaned).strip() or cleaned
            return f"{base}{vid}", title
    return None, None


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _canonical_https_homepage(raw_url: str) -> str | None:
    """Validate an HTTPS URL and normalize it to its root homepage `https://<host>/`."""
    cleaned = str(raw_url or "").strip()
    if not cleaned or any(ch.isspace() or ch in "\x00\n\r" for ch in cleaned):
        return None
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return None
    host = parsed.hostname.lower().rstrip(".")
    if "." not in host or _is_ip_literal(host):
        return None
    if host in {"localhost", "127.0.0.1"} or host.endswith(".local"):
        return None
    return f"https://{host}/"


def find_official_homepage(
    site_name: str,
    *,
    text_searcher: TextSearcher | None = None,
    timeout: float = 8.0,
) -> tuple[str | None, str | None]:
    """Find the official HTTPS homepage URL for a web application name via ddgs.

    Never falls back to aggregator/wiki domains (Wikipedia, Reddit, app stores, etc.)
    and strongly prefers hostnames containing the requested app's core token(s).
    """
    cleaned = " ".join(str(site_name or "").split())
    if not cleaned:
        return None, None

    searcher = text_searcher or (lambda q, n, t: ddgs_text_search(q, max_results=n, timeout=t))
    try:
        results = searcher(f"{cleaned} official website", 6, timeout)
    except Exception:
        return None, None

    tokens = [t for t in re.split(r"[^a-z0-9]+", cleaned.lower()) if len(t) >= 2]
    joined_token = "".join(tokens)

    non_aggregator_fallback: tuple[str, str] | None = None
    for item in results or []:
        if not isinstance(item, dict):
            continue
        href = str(item.get("href") or item.get("url") or "").strip()
        homepage = _canonical_https_homepage(href)
        if not homepage:
            continue
        host = (urlparse(homepage).hostname or "").lower()
        if host in _AGGREGATOR_HOSTS or any(host.endswith(f".{agg}") for agg in _AGGREGATOR_HOSTS):
            continue
        title = str(item.get("title") or host).strip() or host
        bare_host = host[4:] if host.startswith("www.") else host
        host_label = bare_host.split(".", 1)[0]
        if (joined_token and joined_token in bare_host) or (
            tokens and all(tok in bare_host for tok in tokens)
        ) or (joined_token and host_label == joined_token):
            return homepage, title
        if non_aggregator_fallback is None:
            non_aggregator_fallback = (homepage, title)

    if non_aggregator_fallback is not None:
        return non_aggregator_fallback
    return None, None


__all__ = [
    "ddgs_text_search",
    "ddgs_video_search",
    "extract_youtube_video_id",
    "find_youtube_music_watch_url",
    "find_official_homepage",
]
