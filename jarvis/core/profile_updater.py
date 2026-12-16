"""Weekly self-maintaining User Profile updater for Jarvis.

Reads only NEW conversation turns from `logs/trace.jsonl` since the last watermark,
strips transient/noisy/sensitive lines, distills durable preferences & habits into
a strict 10-key schema, enforces per-key (320 chars) and total (2800 chars) budgets,
backs up the previous profile, and updates `data/memory.db` safely.

Can be run automatically by the Jarvis launcher every 7 days or manually via:
    python -m jarvis.core.profile_updater [--force] [--dry-run]
"""

from __future__ import annotations

import argparse
import collections
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

from jarvis.core.memory import JarvisMemory, PROFILE_PREFIX

# Fixed canonical profile schema — prevents unbounded key proliferation
CANONICAL_PROFILE_KEYS: tuple[str, ...] = (
    "profile.identity",
    "profile.languages",
    "profile.speaking_style",
    "profile.reply_style",
    "profile.trust_rules",
    "profile.pc_workflow",
    "profile.work_and_projects",
    "profile.communication_tasks",
    "profile.music_and_media",
    "profile.lifestyle",
)

# Internal watermark keys (excluded from prompt injection by memory.build_profile_summary)
META_LAST_UPDATED_KEY = "profile._meta_last_updated"
META_LAST_TRACE_TS_KEY = "profile._meta_last_trace_ts"

# Strict size & cadence budgets so the profile never bloats or gets messy
MAX_CHARS_PER_KEY = 320
MAX_TOTAL_PROFILE_CHARS = 2800
UPDATE_INTERVAL_DAYS = 7
MIN_NEW_TURNS_TO_UPDATE = 10
MAX_DIGEST_TURNS = 150
MAX_BACKUPS_TO_KEEP = 4

# One-off / trivial commands that carry zero long-term profile signal
_TRIVIAL_TURN_RE = re.compile(
    r"^(?:"
    r"yes|no|ok|okay|sure|confirm|confirm it|yep|yeah|nope|cancel|stop|pause|play|mute|unmute|"
    r"click|click it|double click(?: it)?|minimize|minimise|close(?: the)? tab|new tab|"
    r"pc status|time|weather|notes|schedule|clip|debugclip|screen|q|hi|hello|yo|"
    r"jarvis|hey jarvis|jarvis[,\s]+(?:stand\s*by|wake up|activate|stop|end)|"
    r"volume\s+\d{1,3}|set\s+(?:my\s+)?volume\s+(?:to|at)\s+\d{1,3}%?|"
    r"\d{1,2}"
    r")[?.!]*$",
    re.IGNORECASE,
)

# Test/debug artifacts that must never pollute the user profile
_NOISE_SUBSTRINGS: tuple[str, ...] = (
    "should_be_blocked",
    "../windows",
    "fts5",
    "c:\\evil.exe",
    "call unknown_tool",
    "pref onlykey",
    "remind missingpipe",
    "test jarvis phone alert",
    "running sprint tests from telegram",
)

# Secret / credential redaction patterns
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-[0-9A-Za-z_-]{16,}\b"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"),  # Telegram bot token
    re.compile(r"\b(?:password|passcode|otp|pin)\s*[:=]?\s*\S+", re.IGNORECASE),
    re.compile(r"\b\d{12,}\b"),  # Long numeric IDs / card numbers
)

ProfileSynthesizer = Callable[[dict[str, str], dict[str, Any]], dict[str, str]]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def is_profile_update_due(
    memory: JarvisMemory,
    *,
    now: datetime | None = None,
    interval_days: int = UPDATE_INTERVAL_DAYS,
) -> bool:
    """Return True if the weekly profile update interval has elapsed (or never ran yet)."""
    last_raw = memory.get_preference(META_LAST_UPDATED_KEY, "").strip()
    if not last_raw:
        return True
    last_dt = _parse_iso(last_raw)
    if last_dt is None:
        return True
    ref = now or _utc_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return (ref - last_dt) >= timedelta(days=max(1, int(interval_days)))


def _is_signal_turn(text: str) -> bool:
    cleaned = " ".join(str(text or "").split()).strip()
    if len(cleaned) < 4 or cleaned == "...":
        return False
    lower = cleaned.lower()
    if _TRIVIAL_TURN_RE.match(cleaned):
        return False
    if any(tok in lower for tok in _NOISE_SUBSTRINGS):
        return False
    return True


def _redact_secrets(text: str) -> str:
    cleaned = str(text or "")
    for pat in _SECRET_PATTERNS:
        cleaned = pat.sub("[redacted]", cleaned)
    return cleaned


def extract_weekly_digest(
    trace_path: Path,
    *,
    since_ts: str = "",
    max_turns: int = MAX_DIGEST_TURNS,
) -> dict[str, Any]:
    """Read only NEW trace events after `since_ts` and return a compact, noise-filtered digest."""
    if not trace_path.exists():
        return {
            "new_turns_count": 0,
            "latest_ts": since_ts,
            "sample_turns": [],
            "top_tools": [],
            "top_sites": [],
            "top_apps": [],
            "peak_hours": [],
        }

    turns: list[str] = []
    tools: collections.Counter[str] = collections.Counter()
    sites: collections.Counter[str] = collections.Counter()
    apps: collections.Counter[str] = collections.Counter()
    hours: collections.Counter[str] = collections.Counter()
    latest_ts = since_ts

    with trace_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except Exception:
                continue
            ts = str(ev.get("timestamp") or "").strip()
            if since_ts and ts and ts <= since_ts:
                continue
            if ts and ts > latest_ts:
                latest_ts = ts

            etype = ev.get("event")
            if etype == "transcript" and ev.get("speaker") in {
                "user",
                "telegram_user",
                "telegram_voice_user",
            }:
                raw_text = " ".join(str(ev.get("text") or "").split()).strip()
                if _is_signal_turn(raw_text):
                    safe_text = _redact_secrets(raw_text)[:180]
                    tag = "TG" if "telegram" in str(ev.get("speaker")) else "VO"
                    turns.append(f"[{tag}] {safe_text}")
                    if len(ts) >= 13:
                        hours[ts[11:13]] += 1
            elif etype == "tool_call":
                tool = str(ev.get("tool") or "").strip()
                args = ev.get("args") or {}
                if tool:
                    tools[tool] += 1
                if tool == "open_website":
                    site = str(args.get("site_name") or "").strip()
                    q = str(args.get("query") or "").strip()
                    if site:
                        sites[f"{site}:{q}" if q else site] += 1
                elif tool in {"open_app", "open_target"}:
                    target = str(args.get("app_name") or args.get("name") or "").strip()
                    if target and not target.startswith("http"):
                        apps[target] += 1

    # Deduplicate consecutive/repeated identical utterances while keeping recency
    deduped_turns: list[str] = []
    seen_lower: set[str] = set()
    for t in reversed(turns):
        key = t.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        deduped_turns.append(t)
        if len(deduped_turns) >= max_turns:
            break
    deduped_turns.reverse()

    return {
        "new_turns_count": len(turns),
        "latest_ts": latest_ts,
        "sample_turns": deduped_turns,
        "top_tools": tools.most_common(10),
        "top_sites": sites.most_common(10),
        "top_apps": apps.most_common(10),
        "peak_hours": hours.most_common(4),
    }


def _clean_value(text: str, max_chars: int = MAX_CHARS_PER_KEY) -> str:
    """Normalize whitespace, strip markdown bullets, redact secrets, and enforce char cap cleanly."""
    cleaned = _redact_secrets(str(text or ""))
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r"[*_`#]+", "", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" ;,-")
    if len(cleaned) <= max_chars:
        return cleaned
    # Prefer cutting at the last sentence boundary before max_chars
    cut = cleaned[: max_chars - 1]
    last_period = cut.rfind(". ")
    if last_period >= int(max_chars * 0.55):
        return cut[: last_period + 1].strip()
    last_space = cut.rfind(" ")
    if last_space >= int(max_chars * 0.65):
        return cut[:last_space].rstrip(" ,;:-") + "."
    return cut.rstrip(" ,;:-") + "."


def sanitize_profile_dict(
    proposed: dict[str, Any],
    existing: dict[str, str] | None = None,
    *,
    max_per_key: int = MAX_CHARS_PER_KEY,
    max_total: int = MAX_TOTAL_PROFILE_CHARS,
) -> dict[str, str]:
    """Enforce canonical keys, secret redaction, per-key caps, and total prompt budget."""
    base = dict(existing or {})
    merged: dict[str, str] = {}

    for key in CANONICAL_PROFILE_KEYS:
        short_key = key[len(PROFILE_PREFIX) :]
        raw_val = proposed.get(key)
        if raw_val is None:
            raw_val = proposed.get(short_key)
        if raw_val is None:
            raw_val = base.get(key, "")
        cleaned = _clean_value(str(raw_val or ""), max_chars=max_per_key)
        if cleaned:
            merged[key] = cleaned

    # Enforce strict total character budget across all keys combined
    total_len = sum(len(v) for v in merged.values())
    if total_len > max_total and merged:
        ratio = max_total / max(1, total_len)
        for key in list(merged.keys()):
            target_len = max(80, int(len(merged[key]) * ratio) - 4)
            merged[key] = _clean_value(merged[key], max_chars=target_len)

    return merged


def _synthesize_with_gemini(
    existing_profile: dict[str, str],
    digest: dict[str, Any],
    *,
    api_key: str,
    model: str,
) -> dict[str, str]:
    """Ask Gemini to merge only durable new habits/facts and prune outdated or messy details."""
    from google import genai
    from google.genai import types

    schema_keys = [k[len(PROFILE_PREFIX) :] for k in CANONICAL_PROFILE_KEYS]
    prompt = (
        "You maintain a compact, high-signal weekly USER PROFILE for a personal AI assistant named Jarvis.\n"
        "RULES:\n"
        "1. Return ONLY valid JSON mapping these exact keys to plain-text strings (no markdown, no bullets): "
        f"{json.dumps(schema_keys)}\n"
        f"2. Each value MUST be <= {MAX_CHARS_PER_KEY - 20} characters (1-2 crisp sentences).\n"
        "3. Keep durable facts: identity, languages, communication/reply dislikes, recurring workflows, ongoing projects, "
        "favourite tools/music/hobbies, and schedule rhythms.\n"
        "4. IGNORE and DROP one-off errands, temporary bugs already fixed, random test commands, background chatter, "
        "and sensitive secrets/passwords/OTPs.\n"
        "5. If nothing durable changed for a key, preserve the existing value concisely (or tighten it if wordy).\n\n"
        f"EXISTING PROFILE:\n{json.dumps({k[len(PROFILE_PREFIX):]: v for k, v in existing_profile.items()}, ensure_ascii=False)}\n\n"
        f"NEW WEEKLY DIGEST ({digest.get('new_turns_count', 0)} turns):\n"
        f"Top tools: {digest.get('top_tools')}\n"
        f"Top sites: {digest.get('top_sites')}\n"
        f"Top apps: {digest.get('top_apps')}\n"
        f"Peak hours: {digest.get('peak_hours')}\n"
        f"Filtered user turns:\n" + "\n".join(digest.get("sample_turns") or [])
    )

    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0.1,
            max_output_tokens=1400,
            response_mime_type="application/json",
        ),
    )
    raw_text = str(getattr(resp, "text", "") or "").strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError("Gemini profile synthesizer did not return a JSON object.")
    return {str(k): str(v) for k, v in parsed.items() if v is not None}


def _save_profile_backup(existing_profile: dict[str, str], backup_dir: Path, now: datetime) -> None:
    if not existing_profile:
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"profile_{stamp}.json"
    dest.write_text(json.dumps(existing_profile, indent=2, ensure_ascii=False), encoding="utf-8")
    # Rotate backups so the folder never grows unbounded
    backups = sorted(backup_dir.glob("profile_*.json"))
    for stale in backups[:-MAX_BACKUPS_TO_KEEP]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass


def _prune_non_canonical_profile_keys(memory: JarvisMemory) -> int:
    """Remove any stray profile.* keys outside CANONICAL_PROFILE_KEYS and _meta_*."""
    allowed = set(CANONICAL_PROFILE_KEYS) | {META_LAST_UPDATED_KEY, META_LAST_TRACE_TS_KEY}
    all_prefs = memory.get_all_preferences()
    stray = [k for k in all_prefs if k.startswith(PROFILE_PREFIX) and k not in allowed]
    if not stray:
        return 0
    with memory._write_tx() as conn:  # noqa: SLF001
        for k in stray:
            conn.execute("DELETE FROM preferences WHERE key = ?;", (k,))
    return len(stray)


def update_user_profile_if_due(
    memory: JarvisMemory,
    trace_path: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
    api_key: str | None = None,
    model: str | None = None,
    synthesizer: ProfileSynthesizer | None = None,
    backup_dir: Path | None = None,
    now: datetime | None = None,
    interval_days: int = UPDATE_INTERVAL_DAYS,
    min_new_turns: int = MIN_NEW_TURNS_TO_UPDATE,
) -> dict[str, Any]:
    """Run the weekly profile distillation if due (or forced). Never corrupts memory on failure."""
    ref_now = now or _utc_now()
    if not force and not is_profile_update_due(memory, now=ref_now, interval_days=interval_days):
        return {
            "status": "skipped_not_due",
            "message": "Weekly profile update not due yet.",
            "last_updated": memory.get_preference(META_LAST_UPDATED_KEY, ""),
        }

    since_ts = memory.get_preference(META_LAST_TRACE_TS_KEY, "")
    digest = extract_weekly_digest(trace_path, since_ts=since_ts)
    if not force and digest["new_turns_count"] < min_new_turns:
        return {
            "status": "skipped_low_activity",
            "message": f"Only {digest['new_turns_count']} new turns since last update (min {min_new_turns}).",
            "new_turns": digest["new_turns_count"],
        }

    existing_profile = {
        k: v
        for k, v in memory.get_all_preferences().items()
        if k in CANONICAL_PROFILE_KEYS
    }

    if synthesizer is not None:
        proposed = synthesizer(existing_profile, digest)
    else:
        eff_key = (api_key if api_key is not None else (os.getenv("GEMINI_API_KEY") or "")).strip()
        if not eff_key:
            return {
                "status": "skipped_no_api_key",
                "message": "GEMINI_API_KEY not configured; keeping existing user profile intact.",
            }
        eff_model = (
            model
            or os.getenv("GEMINI_TELEGRAM_MODEL")
            or os.getenv("GEMINI_MODEL")
            or "gemini-3.5-flash-lite"
        ).strip()
        try:
            proposed = _synthesize_with_gemini(
                existing_profile,
                digest,
                api_key=eff_key,
                model=eff_model,
            )
        except Exception as exc:
            return {
                "status": "error",
                "message": f"Weekly profile synthesis failed (existing profile preserved): {exc}",
            }

    sanitized = sanitize_profile_dict(proposed, existing_profile)
    total_chars = sum(len(v) for v in sanitized.values())

    if dry_run:
        return {
            "status": "dry_run",
            "message": f"[DRY RUN] Would update {len(sanitized)} profile keys ({total_chars} chars).",
            "profile": sanitized,
            "new_turns": digest["new_turns_count"],
        }

    eff_backup_dir = backup_dir or (Path(memory.path).parent / "profile_backups")
    _save_profile_backup(existing_profile, eff_backup_dir, ref_now)

    for key, val in sanitized.items():
        memory.set_preference(key, val)
    pruned = _prune_non_canonical_profile_keys(memory)
    memory.set_preference(META_LAST_UPDATED_KEY, ref_now.isoformat(timespec="seconds"))
    if digest["latest_ts"]:
        memory.set_preference(META_LAST_TRACE_TS_KEY, digest["latest_ts"])

    return {
        "status": "updated",
        "message": (
            f"Updated weekly user profile ({len(sanitized)} keys, {total_chars} chars, "
            f"{digest['new_turns_count']} new turns processed, {pruned} stray keys pruned)."
        ),
        "keys": len(sanitized),
        "total_chars": total_chars,
        "new_turns": digest["new_turns_count"],
        "pruned": pruned,
    }


def main(argv: list[str] | None = None) -> None:
    from dotenv import load_dotenv

    project_root = Path(__file__).resolve().parent.parent.parent
    load_dotenv(project_root / ".env")

    parser = argparse.ArgumentParser(description="Weekly Jarvis User Profile Updater")
    parser.add_argument("--force", action="store_true", help="Run even if 7 days have not elapsed.")
    parser.add_argument("--dry-run", action="store_true", help="Preview distilled profile without saving.")
    args = parser.parse_args(argv)

    memory = JarvisMemory(project_root / "data" / "memory.db", default_user_name="Abhijith")
    try:
        res = update_user_profile_if_due(
            memory,
            project_root / "logs" / "trace.jsonl",
            force=args.force,
            dry_run=args.dry_run,
        )
        print(res["message"])
    finally:
        memory.close()


if __name__ == "__main__":
    main()
