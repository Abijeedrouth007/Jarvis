"""Seed Jarvis's long-term USER PROFILE (profile.* preferences) from analysis of all past conversations.

Source: logs/trace.jsonl (2026-12-08 -> 2026-12-11; 631 user turns, 470 tool calls).
Re-run safely any time: values are upserted (INSERT OR REPLACE).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(r"C:\Users\rauth\Jarvis")
sys.path.insert(0, str(ROOT))

from jarvis.core.memory import JarvisMemory  # noqa: E402

PROFILE: dict[str, str] = {
    "profile.identity": (
        "Abhijith Rauth (spelled A-B-H-I-J-I-T-H R-A-U-T-H), student and hands-on AI builder based in Hyderabad. "
        "Primary email: rauthabhijith@gmail.com (use this email address every time; secondary/older email: abhijithrauth5@gmail.com). "
        "He built and keeps upgrading Jarvis himself, so he tests features deliberately and reports bugs precisely."
    ),
    "profile.languages": (
        "Mainly English with Indian phrasing; native Marathi, also Hindi. Reply in the language he speaks to you; "
        "switch fully to Marathi or Hindi when he asks. Japanese/Spanish-looking fragments are usually mis-transcriptions, not a language switch."
    ),
    "profile.speaking_style": (
        "Casual, short, step-by-step voice commands with fillers ('uh', 'okay, do one thing'). Calls you 'bro'/'buddy'. "
        "Speech-to-text often mangles words - infer intent: 'Javis/Drives/Cabins/Lento' = Jarvis, 'memeize' = minimize, "
        "'Paro/Paaro' = Paaro by Aditya Rikhari, 'Naal Nachna/Natchadam' = Naal Nachna, 'depo' = deep work. "
        "Family members talk in the background in Marathi/Hindi; ignore chatter not addressed to Jarvis."
    ),
    "profile.reply_style": (
        "Keep replies very short and action-first (2-6 words). NEVER say 'Hi, I'm Jarvis', 'What's next?', "
        "'Still here', or repeat 'Standing by'. Stay silent in standby until 'Hey Jarvis, wake up' or 'Jarvis, activate'. "
        "NEVER repeat vulgar or bad words from any incoming email/message; say 'It seems he is angry.' instead."
    ),
    "profile.trust_rules": (
        "He verifies everything on screen and calls out false claims. Only report success after the tool confirms it; "
        "if unsure, check the screen (ask_screen) before saying done. If a step fails, say so plainly and suggest one fix."
    ),
    "profile.pc_workflow": (
        "Typical hands-free flow: minimize all -> open Chrome -> select profile 'Abhijith' (first on the left) -> "
        "YouTube / YouTube Music / Gemini / Google AI Studio -> click/scroll/play -> pause -> close tab. "
        "Wants Jarvis to be his 'Windows awareness': know the active window, taskbar apps and what is on screen. "
        "Use keyboard shortcuts (close_tab, Ctrl+A, Win+Tab) instead of hunting for buttons. Also uses the Telegram bot remotely from his phone."
    ),
    "profile.work_and_projects": (
        "Builds AI apps: Jarvis (now a TV version), RAG/LLM visualization apps with clean UI/UX and 3D animation, a major college project. "
        "Tools: Antigravity IDE, Google AI Studio, Gemini (Task mode), Figma, GitHub, Notion, Google Drive. "
        "Likes to discuss and refine a prompt first, then paste it into Gemini/AI Studio. Fills online forms/quizzes via screen + clipboard."
    ),
    "profile.communication_tasks": (
        "Sends WhatsApp and drafts/sends Gmail via n8n (always preview, then confirm). "
        "Known contacts: Abhijith (rauthabhijith@gmail.com), Tejas (tejas.rauth29@gmail.com - exact spelling with 'h'). "
        "Persistently monitors emails from tejas.rauth29@gmail.com. Wants a 5 PM bullet email summary and weekend wrap-up."
    ),
    "profile.music_and_media": (
        "Favourite song: 'Paaro' by Aditya Rikhari (most played). Also 'Naal Nachna'. Prefers YouTube Music. "
        "Often plays a song briefly to test, then pauses. Usual volume 30-60%; occasionally 90%."
    ),
    "profile.lifestyle": (
        "Hobbies: football (matches at Abbotts), gym, reading books, writing poetry, movies, gaming. Lunch around 2:00 PM. "
        "Most active with Jarvis 3-6 PM and late night 11 PM-1 AM."
    ),
}


def main() -> None:
    from datetime import datetime, timezone
    from jarvis.core.profile_updater import (
        META_LAST_TRACE_TS_KEY,
        META_LAST_UPDATED_KEY,
        extract_weekly_digest,
        sanitize_profile_dict,
    )

    mem = JarvisMemory(ROOT / "data" / "memory.db", default_user_name="Abhijith")
    try:
        mem.set_preference("user_name", "Abhijith")
        mem.set_preference("user_email", "rauthabhijith@gmail.com")
        mem.set_preference("skip_intro_greeting", "true")
        cleaned = sanitize_profile_dict(PROFILE)
        for key, value in cleaned.items():
            mem.set_preference(key, value)
        digest = extract_weekly_digest(ROOT / "logs" / "trace.jsonl")
        mem.set_preference(META_LAST_UPDATED_KEY, datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if digest["latest_ts"]:
            mem.set_preference(META_LAST_TRACE_TS_KEY, digest["latest_ts"])
        summary = mem.build_profile_summary()
        print(f"Saved {len(cleaned)} profile entries ({len(summary)} chars in prompt, watermark={digest['latest_ts']}).")
    finally:
        mem.close()


if __name__ == "__main__":
    main()
