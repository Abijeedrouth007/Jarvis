"""Persistent Gmail sender monitor for Jarvis.

Stores watched email addresses in `data/memory.db` (`mail_monitor.watchers`) so
monitoring automatically resumes whenever Jarvis restarts. Polls via the existing
n8n Gmail bridge, sanitizes any vulgar/abusive replies so Jarvis never repeats
bad words, and pushes clean alerts to Telegram & launcher logs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Callable
import urllib.request

from jarvis.core.content_safety import contains_profanity, sanitize_external_message
from jarvis.core.memory import JarvisMemory

WATCHERS_PREF_KEY = "mail_monitor.watchers"
SEEN_KEYS_PREF_KEY = "mail_monitor.seen_keys"
MAX_SEEN_KEYS = 100
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

GmailFetcher = Callable[[str], list[dict[str, Any]]]
AlertNotifier = Callable[[str], bool]


def normalize_email(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    cleaned = re.sub(r"^from:\s*", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned if _EMAIL_RE.fullmatch(cleaned) else ""


def _load_json_list(memory: JarvisMemory, key: str) -> list[str]:
    raw = memory.get_preference(key, "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return []


def _save_json_list(memory: JarvisMemory, key: str, items: list[str]) -> None:
    memory.set_preference(key, json.dumps(items, ensure_ascii=False))


def list_mail_watchers(memory: JarvisMemory) -> list[str]:
    """Return all persistently monitored email addresses."""
    return _load_json_list(memory, WATCHERS_PREF_KEY)


def add_mail_watcher(memory: JarvisMemory, email: str) -> tuple[bool, str]:
    """Add an email address to persistent monitoring (survives restarts)."""
    addr = normalize_email(email)
    if not addr:
        return False, f"Invalid email address: '{email}'."
    watchers = list_mail_watchers(memory)
    if addr not in watchers:
        watchers.append(addr)
        _save_json_list(memory, WATCHERS_PREF_KEY, watchers)
        return True, f"Now persistently monitoring incoming emails from {addr} (will resume automatically on restart)."
    return True, f"Already monitoring incoming emails from {addr}."


def remove_mail_watcher(memory: JarvisMemory, email: str = "") -> tuple[bool, str]:
    """Remove a specific watched email (or clear all if email is empty/'all')."""
    cleaned = str(email or "").strip().lower()
    if not cleaned or cleaned == "all":
        _save_json_list(memory, WATCHERS_PREF_KEY, [])
        return True, "Stopped monitoring all email addresses."
    addr = normalize_email(cleaned) or cleaned
    watchers = list_mail_watchers(memory)
    remaining = [w for w in watchers if w != addr]
    if len(remaining) == len(watchers):
        return False, f"'{addr}' is not currently being monitored."
    _save_json_list(memory, WATCHERS_PREF_KEY, remaining)
    return True, f"Stopped monitoring emails from {addr}."


def _fetch_unread_from_n8n(sender_email: str, *, timeout: float = 12.0) -> list[dict[str, Any]]:
    """Query n8n search_gmail webhook directly for unread emails from sender_email."""
    import requests

    url = (os.getenv("N8N_WEBHOOK_URL") or "").strip()
    if not url:
        return []
    secret = (os.getenv("N8N_WEBHOOK_SECRET") or "").strip()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Jarvis-Secret"] = secret
    payload = {
        "action": "search_gmail",
        "query": f"from:{sender_email} is:unread",
    }
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        return []
    parsed = resp.json()
    if isinstance(parsed, list):
        return [row for row in parsed if isinstance(row, dict)]
    if isinstance(parsed, dict):
        res = parsed.get("result")
        if isinstance(res, list):
            return [row for row in res if isinstance(row, dict)]
        if isinstance(res, dict):
            return [res]
    return []


def send_telegram_alert(text: str, *, timeout: float = 8.0) -> bool:
    """Send a push notification directly to TELEGRAM_ALLOWED_USER_IDS via Telegram Bot API."""
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    raw_ids = (os.getenv("TELEGRAM_ALLOWED_USER_IDS") or "").strip()
    if not token or not raw_ids:
        return False
    sent_any = False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for part in raw_ids.split(","):
        uid = part.strip()
        if not uid.isdigit():
            continue
        endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
        body = json.dumps({"chat_id": int(uid), "text": text[:3900]}).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                if resp.status == 200:
                    sent_any = True
        except Exception:
            continue
    return sent_any


def _message_fingerprint(sender: str, row: dict[str, Any]) -> str:
    msg_id = str(row.get("id") or row.get("messageId") or "").strip()
    if msg_id:
        return f"{sender}:{msg_id}"
    subject = str(row.get("subject") or row.get("Subject") or "").strip()
    snippet = str(row.get("snippet") or row.get("body") or row.get("text") or "").strip()
    digest = hashlib.sha1(f"{sender}|{subject}|{snippet[:120]}".encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"{sender}:{digest}"


def _format_safe_mail_alert(sender: str, row: dict[str, Any]) -> str:
    subject = str(row.get("subject") or row.get("Subject") or "").strip()
    snippet = str(row.get("snippet") or row.get("body") or row.get("text") or "").strip()
    combined = f"{subject} {snippet}".strip()
    if contains_profanity(combined):
        return f"New email from {sender}: it seems he is angry (strong language omitted)."
    safe_subj = sanitize_external_message(subject) if subject else "(no subject)"
    safe_snip = sanitize_external_message(snippet)[:160] if snippet else ""
    if safe_snip:
        return f"New email from {sender} — Subject: {safe_subj}. Preview: {safe_snip}"
    return f"New email from {sender} — Subject: {safe_subj}."


def poll_watched_emails(
    memory: JarvisMemory,
    *,
    fetcher: GmailFetcher | None = None,
    notifier: AlertNotifier | None = None,
) -> list[str]:
    """Check all persistently watched senders once and notify on any unseen unread mail."""
    watchers = list_mail_watchers(memory)
    if not watchers:
        return []

    seen = _load_json_list(memory, SEEN_KEYS_PREF_KEY)
    seen_set = set(seen)
    effective_fetcher = fetcher or _fetch_unread_from_n8n
    effective_notifier = notifier or send_telegram_alert

    new_alerts: list[str] = []
    seen_changed = False

    for sender in watchers:
        try:
            rows = effective_fetcher(sender) or []
        except Exception:
            continue
        for row in rows[:5]:
            if not isinstance(row, dict):
                continue
            fp = _message_fingerprint(sender, row)
            if fp in seen_set:
                continue
            seen_set.add(fp)
            seen.append(fp)
            seen_changed = True
            alert = _format_safe_mail_alert(sender, row)
            new_alerts.append(alert)
            try:
                effective_notifier(alert)
            except Exception:
                pass

    if seen_changed:
        _save_json_list(memory, SEEN_KEYS_PREF_KEY, seen[-MAX_SEEN_KEYS:])

    return new_alerts


__all__ = [
    "WATCHERS_PREF_KEY",
    "SEEN_KEYS_PREF_KEY",
    "add_mail_watcher",
    "remove_mail_watcher",
    "list_mail_watchers",
    "poll_watched_emails",
    "send_telegram_alert",
]
