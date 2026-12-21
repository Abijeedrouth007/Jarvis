from __future__ import annotations

import re

from jarvis.pc.shortcut_registry import resolve_shortcut

# Built-in website aliases (mirrors pc_control.BUILTIN_WEBSITES, zero runtime imports)
KNOWN_WEBSITES: frozenset[str] = frozenset(
    {
        "google",
        "github",
        "youtube",
        "youtube_music",
        "whatsapp",
        "gmail",
        "calendar",
        "chatgpt",
        "gemini",
        "linkedin",
        "elevenlabs",
        "wikipedia",
    }
)

# Built-in folder aliases that unambiguously refer to local folders even without "folder"
KNOWN_FOLDERS: frozenset[str] = frozenset(
    {
        "desktop",
        "documents",
        "downloads",
        "pictures",
    }
)

# Common spoken aliases -> canonical pc_control allowlist keys
_APP_ALIASES: dict[str, str] = {
    "vs code": "vscode",
    "visual studio code": "vscode",
    "file explorer": "file_explorer",
    "snipping tool": "snipping_tool",
}

_SITE_ALIASES: dict[str, str] = {
    "google calendar": "calendar",
    "you tube": "youtube",
    "youtube music": "youtube_music",
    "yt music": "youtube_music",
    "whats app": "whatsapp",
    "whatsapp web": "whatsapp",
    "chat gpt": "chatgpt",
    "eleven labs": "elevenlabs",
}

# Tokens that indicate a compound/conversational sentence rather than a simple target name
_DISALLOWED_ENTITY_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "about",
        "and",
        "because",
        "but",
        "for",
        "from",
        "how",
        "if",
        "in",
        "into",
        "or",
        "that",
        "then",
        "this",
        "to",
        "what",
        "when",
        "where",
        "while",
        "who",
        "why",
        "with",
    }
)

_DISALLOWED_WEATHER_CITY_WORDS: frozenset[str] = frozenset(
    {
        "and",
        "because",
        "for",
        "next",
        "or",
        "then",
        "tomorrow",
        "week",
        "weekend",
        "with",
        "yesterday",
    }
)

# --- Preprocessing patterns ---
_WAKE_PREFIX_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+)?jarvis(?:\s*[,:;!\-]+\s*|\s+)",
    re.IGNORECASE,
)
_LEADING_PLEASE_RE = re.compile(r"^please(?:\s*,\s*|\s+)", re.IGNORECASE)
_TRAILING_PLEASE_RE = re.compile(r"(?:\s*,\s*|\s+)please$", re.IGNORECASE)
_TRAILING_PUNCT_RE = re.compile(r"[?.!]+$")

# --- Route patterns (all anchored full-string, case-insensitive) ---

# 1. Time
_TIME_RE = re.compile(
    r"^(?:"
    r"what\s+time\s+is\s+it(?:\s+(?:right\s+now|now))?"
    r"|what(?:'s|\s+is)\s+the(?:\s+current)?\s+time(?:\s+(?:right\s+now|now))?"
    r"|tell\s+me\s+the(?:\s+current)?\s+time"
    r"|(?:(?:check|get|show)\s+)?(?:the\s+)?current\s+time"
    r")$",
    re.IGNORECASE,
)

# 2. Weather
_WEATHER_NO_CITY_RE = re.compile(
    r"^(?:"
    r"(?:what(?:'s|\s+is)\s+)?(?:the\s+)?(?:current\s+)?weather(?:\s+like)?(?:\s+(?:today|right\s+now|now|outside))?"
    r"|(?:check|get|show)\s+(?:me\s+)?(?:the\s+)?(?:current\s+)?weather(?:\s+(?:today|right\s+now|now|outside))?"
    r")$",
    re.IGNORECASE,
)
_WEATHER_WITH_CITY_RE = re.compile(
    r"^(?:"
    r"(?:what(?:'s|\s+is)\s+)?(?:the\s+)?(?:current\s+)?weather(?:\s+like)?"
    r"|(?:check|get|show)\s+(?:me\s+)?(?:the\s+)?(?:current\s+)?weather"
    r")\s+(?:in|for)\s+(?P<city>[A-Za-z][A-Za-z\s.'-]{0,48}?)(?:\s+(?:today|right\s+now|now))?$",
    re.IGNORECASE,
)

# 3. PC status
_PC_STATUS_RE = re.compile(
    r"^(?:"
    r"(?:(?:check|show|get)\s+)?(?:my\s+|the\s+)?(?:pc|computer|system)\s+status"
    r"|(?:(?:check|show|get)\s+)?(?:my\s+|the\s+)?(?:cpu|ram|memory)(?:\s*(?:/|and|&)\s*(?:cpu|ram|memory))*\s+(?:status|usage)"
    r"|how(?:'s|\s+is)\s+(?:my\s+|the\s+)?(?:pc|computer|laptop|system)\s+doing"
    r")$",
    re.IGNORECASE,
)

# 4. Volume & Mute
_SET_VOLUME_RE = re.compile(
    r"^(?:(?:set|turn)\s+)?(?:the\s+|my\s+)?volume(?:\s+level)?(?:\s+to)?\s+(?P<level>\d{1,3})\s*(?:%|percent)?$",
    re.IGNORECASE,
)
_MUTE_RE = re.compile(
    r"^mute(?:\s+(?:my|the))?(?:\s+(?:pc|computer|system|audio|sound|volume))?$",
    re.IGNORECASE,
)
_UNMUTE_RE = re.compile(
    r"^unmute(?:\s+(?:my|the))?(?:\s+(?:pc|computer|system|audio|sound|volume))?$",
    re.IGNORECASE,
)

# 5. Media
_MEDIA_PLAY_PAUSE_RE = re.compile(
    r"^(?:"
    r"(?:pause|play|resume|toggle)(?:\s+(?:the|my))?\s+(?:music|media|song|track|audio|playback)"
    r"|play\s*/\s*pause(?:\s+(?:the\s+|my\s+)?(?:music|media))?"
    r")$",
    re.IGNORECASE,
)
_MEDIA_NEXT_RE = re.compile(
    r"^(?:"
    r"(?:(?:play|skip(?:\s+to)?|go\s+to)\s+)?(?:the\s+)?next\s+(?:track|song)"
    r"|skip(?:\s+(?:this|the))?\s+(?:track|song)"
    r")$",
    re.IGNORECASE,
)
_MEDIA_PREV_RE = re.compile(
    r"^(?:(?:play|go\s+(?:back\s+)?to)\s+)?(?:the\s+)?(?:previous|prev|last)\s+(?:track|song)$",
    re.IGNORECASE,
)

# 6. Coding mode & Busy mode
_CODING_MODE_RE = re.compile(
    r"^(?:(?:start|enter|launch|enable|activate|open|turn\s+on)\s+)?coding\s+mode$",
    re.IGNORECASE,
)
_BUSY_ON_RE = re.compile(
    r"^(?:"
    r"(?:turn\s+on|enable|activate|start|set)\s+(?:my\s+)?busy\s+mode(?:\s+(?:on|for|because)\s*(?P<reason1>.+))?"
    r"|busy\s+mode\s+on(?:\s+(?:for|because|-)\s*(?P<reason2>.+))?"
    r"|i(?:'m|\s+am)\s+busy(?:\s+(?:right\s+now|now))?(?:\s+(?:in|with|for)\s+(?P<reason3>.+))?"
    r")$",
    re.IGNORECASE,
)
_BUSY_OFF_RE = re.compile(
    r"^(?:"
    r"(?:turn\s+off|disable|deactivate|stop|exit|end)\s+(?:my\s+)?busy\s+mode"
    r"|busy\s+mode\s+off"
    r"|i(?:'m|\s+am)\s+(?:not\s+busy|free|available)(?:\s+(?:right\s+now|now))?"
    r")$",
    re.IGNORECASE,
)
_BUSY_STATUS_RE = re.compile(
    r"^(?:"
    r"(?:check|show|get)\s+(?:my\s+)?busy\s+(?:mode|status)"
    r"|busy\s+(?:mode\s+)?status"
    r"|(?:is|am)\s+(?:my\s+|i\s+in\s+)?busy\s+mode(?:\s+on)?"
    r")$",
    re.IGNORECASE,
)
_CALL_MODE_VOICEMAIL_RE = re.compile(
    r"^(?:"
    r"(?:switch|set|change)\s+(?:call\s+mode|calls?)\s+(?:to\s+)?(?:voicemail|record(?:ing)?|fallback|twilio)"
    r"|(?:use|enable|turn\s+on)\s+(?:voicemail|record(?:ing)?|fallback)\s+(?:call\s+)?mode"
    r")$",
    re.IGNORECASE,
)
_CALL_MODE_ELEVENLABS_RE = re.compile(
    r"^(?:"
    r"(?:switch|set|change)\s+(?:call\s+mode|calls?)\s+(?:to\s+)?(?:eleven\s*labs|ai\s+receptionist|ai)"
    r"|(?:use|enable|turn\s+on)\s+(?:eleven\s*labs|ai\s+receptionist)\s+(?:call\s+)?mode"
    r")$",
    re.IGNORECASE,
)
_CALL_MODE_STATUS_RE = re.compile(
    r"^(?:(?:check|show|get)\s+)?(?:my\s+)?call\s+mode(?:\s+status)?$",
    re.IGNORECASE,
)

# 7. Lock screen
_LOCK_SCREEN_RE = re.compile(
    r"^lock(?:\s+(?:my|the))?\s+(?:pc|screen|computer|workstation|windows|desktop)$",
    re.IGNORECASE,
)

# 8. Schedule / Calendar
_SCHEDULE_RE = re.compile(
    r"^(?:"
    r"what(?:'s|\s+is)\s+(?:on\s+)?my\s+schedule"
    r"|(?:show(?:\s+me)?|check|get)\s+my\s+schedule"
    r"|my\s+schedule"
    r"|what(?:'s|\s+is)\s+my\s+to[\s-]?do\s+list"
    r"|(?:show(?:\s+me)?|check|get)\s+my\s+tasks"
    r")$",
    re.IGNORECASE,
)
_CALENDAR_RE = re.compile(
    r"^(?:"
    r"(?:(?:show(?:\s+me)?|check|get)\s+|what(?:'s|\s+is)\s+(?:on\s+)?)?my\s+calendar(?:\s+events)?"
    r"|(?:(?:show(?:\s+me)?|check|get)\s+|what(?:'s|\s+is)\s+(?:on\s+)?)?(?:my\s+)?upcoming\s+(?:calendar\s+)?events"
    r")$",
    re.IGNORECASE,
)

# 9. Clipboard & Screen vision
_READ_CLIPBOARD_RE = re.compile(
    r"^(?:"
    r"(?:read|show(?:\s+me)?|check|get)\s+(?:my\s+|the\s+)?clipboard"
    r"|what(?:'s|\s+is)\s+(?:on|in)\s+my\s+clipboard"
    r")$",
    re.IGNORECASE,
)
_DEBUG_CLIPBOARD_RE = re.compile(
    r"^(?:"
    r"(?:debug|explain|fix|analyze)\s+(?:my\s+|the\s+)?clipboard"
    r"|debug\s+what(?:'s|\s+is)\s+(?:on|in)\s+my\s+clipboard"
    r")$",
    re.IGNORECASE,
)
_ASK_SCREEN_RE = re.compile(
    r"^(?:"
    r"what(?:'s|\s+is)\s+on\s+my\s+screen"
    r"|(?:look\s+at|check|describe|read|analyze)\s+my\s+screen"
    r")$",
    re.IGNORECASE,
)

# 10. Open folder / website / app
_OPEN_FOLDER_SUFFIX_RE = re.compile(
    r"^(?:open|show)\s+(?:the\s+|my\s+)?(?P<folder>[A-Za-z0-9][A-Za-z0-9 _.-]{0,40}?)\s+folder$",
    re.IGNORECASE,
)
_OPEN_FOLDER_PREFIX_RE = re.compile(
    r"^(?:open|show)\s+(?:the\s+|my\s+)?folder\s+(?P<folder>[A-Za-z0-9][A-Za-z0-9 _.-]{0,40})$",
    re.IGNORECASE,
)
_OPEN_WEBSITE_EXPLICIT_RE = re.compile(
    r"^(?:"
    r"(?:open|launch|go\s+to)\s+(?:the\s+)?(?:website|site)\s+(?P<site1>[A-Za-z0-9][A-Za-z0-9._-]{0,60})"
    r"|(?:open|launch)\s+(?:the\s+)?(?P<site2>[A-Za-z0-9][A-Za-z0-9._-]{0,60})\s+(?:website|site)"
    r")$",
    re.IGNORECASE,
)
_OPEN_GENERIC_RE = re.compile(
    r"^(?:open|launch)\s+(?:the\s+|my\s+)?(?P<target>[A-Za-z0-9][A-Za-z0-9 ._-]{0,40})$",
    re.IGNORECASE,
)


_LIST_FOLDER_RE = re.compile(
    r"^(?:list|show|what(?:\s+are\s+the)?)\s+files\s+(?:in|inside|from)\s+(?:my\s+|the\s+)?"
    r"(?P<folder>.+?)(?:\s+folder|\s+directory)?$",
    re.IGNORECASE,
)
_DEEP_WORK_RE = re.compile(
    r"^(?:(?:start|activate|run|enable|enter)\s+)?(?:deep\s+work(?:\s+protocol)?|focus\s+mode)"
    r"(?:\s+(?:for\s+)?(?P<mins>\d{1,3})\s*(?:min|mins|minutes?))?$",
    re.IGNORECASE,
)
_WRAP_UP_RE = re.compile(
    r"^(?:(?:start|activate|run)\s+)?(?:wrap\s+up(?:\s+protocol)?|end\s+of\s+day(?:\s+protocol)?)$",
    re.IGNORECASE,
)


_SEARCH_SITE_RE = re.compile(
    r"^(?P<verb>search|play|find|look\s+up)\s+(?:for\s+)?(?P<query>.+?)\s+(?:on|in)\s+"
    r"(?P<site>youtube\s+music|yt\s+music|youtube_music|youtube|you\s+tube|google|wikipedia|github)$",
    re.IGNORECASE,
)
_OPEN_AND_SEARCH_SITE_RE = re.compile(
    r"^(?:open|launch|go\s+to)\s+(?:the\s+)?"
    r"(?P<site>youtube\s+music|yt\s+music|youtube_music|youtube|you\s+tube|google|wikipedia|github)"
    r"\s+(?:and|to)\s+(?P<verb>search(?:\s+for)?|play|find|look\s+up)\s+(?P<query>.+?)$",
    re.IGNORECASE,
)
_DEEP_RESEARCH_RE = re.compile(
    r"^(?:deep\s+research|research\s+(?:on|about))\s+(?P<topic>.+)$",
    re.IGNORECASE,
)
_MINIMIZE_ALL_RE = re.compile(
    r"^(?:"
    r"minimi[sz]e\s+(?:all\s+)?(?:the\s+|my\s+)?(?:windows|screens|tabs|apps)"
    r"|minimi[sz]e\s+all"
    r"|show\s+(?:the\s+|my\s+)?desktop"
    r")$",
    re.IGNORECASE,
)
_MINIMIZE_WINDOW_RE = re.compile(
    r"^minimi[sz]e\s+(?:the\s+|this\s+|my\s+|current\s+|active\s+)?(?:window|screen|app)$",
    re.IGNORECASE,
)
_CHROME_NEW_TAB_RE = re.compile(
    r"^(?:"
    r"(?:open|launch)\s+chrome\s+and\s+(?:open|create|start)\s+(?:a\s+)?new\s+tab"
    r"|(?:(?:open|create|start)\s+)?(?:a\s+)?new\s+tab\s+(?:in|on)\s+chrome"
    r")$",
    re.IGNORECASE,
)
_EDGE_NEW_TAB_RE = re.compile(
    r"^(?:"
    r"(?:open|launch)\s+edge\s+and\s+(?:open|create|start)\s+(?:a\s+)?new\s+tab"
    r"|(?:(?:open|create|start)\s+)?(?:a\s+)?new\s+tab\s+(?:in|on)\s+edge"
    r")$",
    re.IGNORECASE,
)
_NEW_TAB_RE = re.compile(
    r"^(?:(?:open|create|start)\s+)?(?:a\s+)?new\s+tab(?:\s+(?:in|on)\s+(?:browser|the\s+browser))?$",
    re.IGNORECASE,
)
_LIST_SHORTCUTS_RE = re.compile(
    r"^(?:(?:list|show(?:\s+me)?|what(?:\s+are)?)\s+(?:my\s+|the\s+|available\s+)?shortcuts|what\s+shortcuts\s+do\s+you\s+know)$",
    re.IGNORECASE,
)
_CLOSE_TAB_RE = re.compile(
    r"^close\s+(?:this\s+|the\s+|current\s+)?(?:current\s+)?tab(?:\s+and\s+(?:leave|exit))?$",
    re.IGNORECASE,
)
_HOVER_CURSOR_RE = re.compile(
    r"^(?:hover(?:\s+(?:over|on|at|onto))?|move\s+(?:the\s+)?(?:cursor|mouse)\s+(?:to|over|onto)|point\s+(?:the\s+)?(?:cursor|mouse)\s+(?:at|to))\s+(?:the\s+)?(?P<target>.+)$",
    re.IGNORECASE,
)


def _normalize_input(raw: str) -> str:
    """Collapse whitespace, strip optional Jarvis wake prefix, polite wrappers, and trailing punctuation."""
    text = " ".join(raw.split())
    if not text:
        return ""

    text = _WAKE_PREFIX_RE.sub("", text, count=1).strip()
    text = _TRAILING_PUNCT_RE.sub("", text).strip()
    text = _LEADING_PLEASE_RE.sub("", text, count=1).strip()
    text = _TRAILING_PLEASE_RE.sub("", text, count=1).strip()
    text = _TRAILING_PUNCT_RE.sub("", text).strip()
    return text


def _is_clean_entity(value: str, *, max_words: int = 3) -> bool:
    """Ensure a captured app/folder/site name is short and free of multi-clause connectors."""
    words = value.lower().split()
    if not words or len(words) > max_words:
        return False
    return not any(w in _DISALLOWED_ENTITY_WORDS for w in words)


def _is_clean_city(value: str) -> bool:
    """Ensure a captured weather city name is short and not a multi-clause sentence."""
    words = value.lower().split()
    if not words or len(words) > 4:
        return False
    return not any(w in _DISALLOWED_WEATHER_CITY_WORDS for w in words)


def route_fast_path(raw: str) -> tuple[str, dict[str, object]] | None:
    """Deterministically route common natural-English phrases to (tool_name, parameters).

    Returns ``None`` for ambiguous, compound, or conversational inputs so the caller
    can fall through cleanly to the LLM or other handlers.
    """
    if not isinstance(raw, str):
        return None

    text = _normalize_input(raw)
    if not text:
        return None

    # 1. Time
    if _TIME_RE.match(text):
        return "get_current_time", {}

    # 2. Weather
    if _WEATHER_NO_CITY_RE.match(text):
        return "get_weather", {}
    m_weather = _WEATHER_WITH_CITY_RE.match(text)
    if m_weather:
        city = m_weather.group("city").strip(" .")
        if city and _is_clean_city(city):
            return "get_weather", {"city": city}
        return None

    # 3. PC status
    if _PC_STATUS_RE.match(text):
        return "pc_control", {"action": "status"}

    # 4. Volume & Mute (safety: confirm is ALWAYS False)
    m_vol = _SET_VOLUME_RE.match(text)
    if m_vol:
        level = int(m_vol.group("level"))
        if 0 <= level <= 100:
            return "pc_control", {"action": "set_volume", "level": level, "confirm": False}
        return None
    if _MUTE_RE.match(text):
        return "pc_control", {"action": "mute"}
    if _UNMUTE_RE.match(text):
        return "pc_control", {"action": "unmute"}

    # 5. Media
    if _MEDIA_PLAY_PAUSE_RE.match(text):
        return "pc_control", {"action": "media_play_pause"}
    if _MEDIA_NEXT_RE.match(text):
        return "pc_control", {"action": "media_next"}
    if _MEDIA_PREV_RE.match(text):
        return "pc_control", {"action": "media_prev"}

    # 6. Coding mode, Busy mode & Named Protocols (deep_work, wrap_up)
    if _CODING_MODE_RE.match(text):
        return "pc_control", {"action": "coding_mode"}
    m_busy_on = _BUSY_ON_RE.match(text)
    if m_busy_on:
        reason = (
            m_busy_on.group("reason1")
            or m_busy_on.group("reason2")
            or m_busy_on.group("reason3")
            or ""
        ).strip()
        if reason.lower() in {"on", "now", "right now"}:
            reason = ""
        payload_busy: dict[str, object] = {"busy": True}
        if reason:
            payload_busy["reason"] = reason
        return "trigger_n8n_automation", {"action": "set_busy_mode", "payload": payload_busy}
    if _BUSY_OFF_RE.match(text):
        return "trigger_n8n_automation", {"action": "set_busy_mode", "payload": {"busy": False}}
    if _BUSY_STATUS_RE.match(text):
        return "trigger_n8n_automation", {"action": "get_busy_mode"}
    if _CALL_MODE_VOICEMAIL_RE.match(text):
        return "trigger_n8n_automation", {"action": "set_call_mode", "payload": {"mode": "voicemail"}}
    if _CALL_MODE_ELEVENLABS_RE.match(text):
        return "trigger_n8n_automation", {"action": "set_call_mode", "payload": {"mode": "elevenlabs"}}
    if _CALL_MODE_STATUS_RE.match(text):
        return "trigger_n8n_automation", {"action": "get_call_mode"}
    m_deep = _DEEP_WORK_RE.match(text)
    if m_deep:
        params: dict[str, object] = {"action": "deep_work"}
        if m_deep.group("mins"):
            params["level"] = int(m_deep.group("mins"))
        return "pc_control", params
    if _WRAP_UP_RE.match(text):
        return "pc_control", {"action": "wrap_up"}

    # 7. Browser tab shortcuts, cursor hover, Minimize all & Lock screen (safety: confirm is ALWAYS False for lock)
    if _CHROME_NEW_TAB_RE.match(text):
        return "pc_control", {"action": "chrome_new_tab"}
    if _EDGE_NEW_TAB_RE.match(text):
        return "pc_control", {"action": "edge_new_tab"}
    if _NEW_TAB_RE.match(text):
        return "pc_control", {"action": "new_tab"}
    if _CLOSE_TAB_RE.match(text):
        return "pc_control", {"action": "close_tab"}
    if _LIST_SHORTCUTS_RE.match(text):
        return "pc_control", {"action": "list_shortcuts"}
    m_hover = _HOVER_CURSOR_RE.match(text)
    if m_hover:
        hover_target = m_hover.group("target").strip()
        if hover_target:
            return "screen_cursor", {"target": hover_target, "action": "move"}
    if _MINIMIZE_ALL_RE.match(text):
        return "pc_control", {"action": "minimize_all"}
    if _MINIMIZE_WINDOW_RE.match(text):
        return "pc_control", {"action": "minimize_window"}
    if _LOCK_SCREEN_RE.match(text):
        return "pc_control", {"action": "lock_screen", "confirm": False}

    # 8. Schedule / Calendar
    if _SCHEDULE_RE.match(text):
        return "get_schedule", {}
    if _CALENDAR_RE.match(text):
        return "get_calendar_events", {"days_ahead": 7}

    # 9. Clipboard & Screen vision
    if _DEBUG_CLIPBOARD_RE.match(text):
        return "read_clipboard", {"debug": True}
    if _READ_CLIPBOARD_RE.match(text):
        return "read_clipboard", {}
    if _ASK_SCREEN_RE.match(text):
        return "ask_screen", {"question": "What is on my screen?"}

    # 10. Deep research / Search on allowlisted site / List folder files / Open folder / website / app
    m_deep_research = _DEEP_RESEARCH_RE.match(text)
    if m_deep_research:
        topic = m_deep_research.group("topic").strip()
        if topic:
            return "web_search", {"query": topic, "mode": "deep"}
        return None

    m_search_site = _SEARCH_SITE_RE.match(text) or _OPEN_AND_SEARCH_SITE_RE.match(text)
    if m_search_site:
        q = m_search_site.group("query").strip()
        verb = m_search_site.group("verb").strip().lower()
        raw_site = " ".join(m_search_site.group("site").lower().split())
        canonical_site = _SITE_ALIASES.get(raw_site, raw_site)
        if q and canonical_site in KNOWN_WEBSITES:
            params_site: dict[str, object] = {"site_name": canonical_site, "query": q}
            if verb == "play" and canonical_site in {"youtube_music", "youtube"}:
                params_site["autoplay"] = True
            return "open_website", params_site
        return None

    m_list_folder = _LIST_FOLDER_RE.match(text)
    if m_list_folder:
        folder = m_list_folder.group("folder").strip()
        if _is_clean_entity(folder):
            return "open_folder", {"folder_name": folder.lower(), "list_only": True}
        return None

    m_folder = _OPEN_FOLDER_SUFFIX_RE.match(text) or _OPEN_FOLDER_PREFIX_RE.match(text)
    if m_folder:
        folder = m_folder.group("folder").strip()
        if _is_clean_entity(folder):
            return "open_folder", {"folder_name": folder.lower()}
        return None

    m_site = _OPEN_WEBSITE_EXPLICIT_RE.match(text)
    if m_site:
        site = (m_site.group("site1") or m_site.group("site2") or "").strip().lower()
        if site:
            return "open_website", {"site_name": site}
        return None

    # Local allowlisted Shortcut Registry (checked before generic open_app so 'open command palette' / 'open terminal' resolve cleanly)
    shortcut = resolve_shortcut(text)
    if shortcut is not None:
        return "pc_control", {"action": shortcut.shortcut_id, "confirm": False}

    m_open = _OPEN_GENERIC_RE.match(text)
    if m_open:
        target = m_open.group("target").strip()
        lower_target = target.lower()

        if lower_target in _SITE_ALIASES:
            return "open_website", {"site_name": _SITE_ALIASES[lower_target]}
        if lower_target in KNOWN_WEBSITES:
            return "open_website", {"site_name": lower_target}
        if lower_target in KNOWN_FOLDERS:
            return "open_folder", {"folder_name": lower_target}
        if lower_target in _APP_ALIASES:
            return "open_app", {"app_name": _APP_ALIASES[lower_target]}

        if _is_clean_entity(target):
            return "open_app", {"app_name": lower_target}
        return None

    return None
