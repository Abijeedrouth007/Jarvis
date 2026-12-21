from __future__ import annotations

import base64
from email.message import EmailMessage
import os
from typing import Any

import requests

from jarvis.core.content_safety import sanitize_external_message
from jarvis.core.redactor import redact_secrets

META_GRAPH_VERSION = "v21.0"
NOTION_VERSION = "2022-06-28"
GMAIL_MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"


def _env_value(*names: str) -> str:
    for name in names:
        raw = str(os.getenv(name) or "").strip()
        if raw and not raw.lower().startswith("your_"):
            return raw
    return ""


def _direct_send_whatsapp_meta(to_e164: str, message: str, *, timeout: float) -> str | None:
    token = _env_value("WHATSAPP_ACCESS_TOKEN", "META_WHATSAPP_ACCESS_TOKEN")
    phone_id = _env_value("WHATSAPP_PHONE_NUMBER_ID", "N8N_WHATSAPP_PHONE_NUMBER_ID")
    if not token or not phone_id:
        return None

    to_digits = to_e164.lstrip("+")
    url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{phone_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_digits,
        "type": "text",
        "text": {"preview_url": False, "body": message},
    }
    try:
        resp = requests.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return f"Direct Meta WhatsApp network error: {redact_secrets(str(exc))}"

    if 200 <= resp.status_code < 300:
        return f"Done. WhatsApp message sent to {to_e164} directly via Meta Cloud API."

    detail = ""
    try:
        err = resp.json().get("error") or {}
        code = err.get("code")
        msg = str(err.get("message") or "").strip()
        detail = f" (code {code}: {msg})" if code else (f": {msg}" if msg else "")
    except ValueError:
        detail = f": {resp.text[:160]}"
    return f"Meta WhatsApp API returned HTTP {resp.status_code}{detail}"


def _direct_send_whatsapp_twilio(to_e164: str, message: str, *, timeout: float) -> str | None:
    sid = _env_value("TWILIO_ACCOUNT_SID")
    auth_token = _env_value("TWILIO_AUTH_TOKEN")
    from_num = _env_value("TWILIO_WHATSAPP_FROM")
    if not (sid and auth_token and from_num):
        return None

    from_wa = from_num if from_num.startswith("whatsapp:") else f"whatsapp:{from_num}"
    to_wa = to_e164 if to_e164.startswith("whatsapp:") else f"whatsapp:{to_e164}"
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    try:
        resp = requests.post(
            url,
            data={"From": from_wa, "To": to_wa, "Body": message},
            auth=(sid, auth_token),
            timeout=timeout,
        )
    except requests.RequestException as exc:
        return f"Direct Twilio WhatsApp network error: {redact_secrets(str(exc))}"

    if 200 <= resp.status_code < 300:
        return f"Done. WhatsApp message sent to {to_e164} directly via Twilio."
    return f"Twilio WhatsApp API returned HTTP {resp.status_code}: {redact_secrets(resp.text[:180])}"


def _direct_send_whatsapp(body: dict[str, Any], *, timeout: float) -> str | None:
    to_e164 = str(body.get("to") or "").strip()
    message = str(body.get("message") or "").strip()
    if not to_e164 or not message:
        return None
    res = _direct_send_whatsapp_meta(to_e164, message, timeout=timeout)
    if res is not None:
        return res
    return _direct_send_whatsapp_twilio(to_e164, message, timeout=timeout)


def _build_rfc2822_b64(to: str, subject: str, message: str) -> str:
    email = EmailMessage()
    email["To"] = to
    email["Subject"] = subject
    email.set_content(message)
    return base64.urlsafe_b64encode(email.as_bytes()).decode("ascii")


def _direct_gmail(action: str, body: dict[str, Any]) -> str | None:
    from jarvis.integrations.google_auth import get_google_service

    try:
        service = get_google_service("gmail", "v1", required_scopes=[GMAIL_MODIFY_SCOPE])
    except Exception:
        return None

    try:
        if action == "draft_gmail":
            to = str(body.get("to") or "").strip()
            subject = str(body.get("subject") or "").strip()
            message = str(body.get("message") or "").strip()
            raw = _build_rfc2822_b64(to, subject, message)
            service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
            return f"Done. Gmail draft created for {to} with subject '{subject}' (direct Gmail API)."

        if action == "send_gmail":
            to = str(body.get("to") or "").strip()
            subject = str(body.get("subject") or "").strip()
            message = str(body.get("message") or "").strip()
            raw = _build_rfc2822_b64(to, subject, message)
            service.users().messages().send(userId="me", body={"raw": raw}).execute()
            return f"Done. Email sent to {to} with subject '{subject}' (direct Gmail API)."

        if action in {"search_gmail", "summarize_unread"}:
            q = str(body.get("query") or ("is:unread" if action == "summarize_unread" else "")).strip()
            listing = service.users().messages().list(userId="me", q=q, maxResults=5).execute()
            msgs = listing.get("messages") or []
            if not msgs:
                return f"No matching results found in gmail for '{q}'."
            items: list[str] = []
            for item in msgs[:5]:
                detail = (
                    service.users()
                    .messages()
                    .get(userId="me", id=item["id"], format="metadata", metadataHeaders=["Subject", "From"])
                    .execute()
                )
                headers = {h["name"].lower(): h["value"] for h in detail.get("payload", {}).get("headers", [])}
                subj = headers.get("subject") or "(no subject)"
                sender = headers.get("from") or ""
                snippet = str(detail.get("snippet") or "").strip()
                safe = sanitize_external_message(f"{subj} {snippet}".strip(), sender=sender)
                items.append(safe if "angry" in safe.lower() else sanitize_external_message(subj, sender=sender))
            return f"Found {len(items)} result(s) for '{q}': " + "; ".join(items) + "."
    except Exception:
        return None

    return None


def _direct_search_drive(body: dict[str, Any]) -> str | None:
    from jarvis.integrations.google_auth import get_google_service

    query = str(body.get("query") or "").strip()
    if not query:
        return None
    try:
        service = get_google_service("drive", "v3", required_scopes=[DRIVE_READONLY_SCOPE])
    except Exception:
        return None

    escaped = query.replace("\\", "\\\\").replace("'", "\\'")
    try:
        resp = (
            service.files()
            .list(
                q=f"name contains '{escaped}' and trashed = false",
                pageSize=5,
                fields="files(id, name, mimeType)",
            )
            .execute()
        )
    except Exception:
        return None
    files = resp.get("files") or []
    if not files:
        return f"No matching results found in drive for '{query}'."
    names = [sanitize_external_message(str(f.get("name") or f.get("id") or "")) for f in files[:5]]
    return f"Found {len(names)} result(s) for '{query}': " + "; ".join(names) + "."


def _direct_notion(action: str, body: dict[str, Any], *, timeout: float) -> str | None:
    token = _env_value("NOTION_API_KEY", "NOTION_TOKEN")
    if not token:
        return None
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

    if action == "search_notion":
        query = str(body.get("query") or "").strip()
        try:
            resp = requests.post(
                "https://api.notion.com/v1/search",
                json={"query": query, "page_size": 5},
                headers=headers,
                timeout=timeout,
            )
            if not (200 <= resp.status_code < 300):
                return f"Notion API returned HTTP {resp.status_code}."
            results = resp.json().get("results") or []
            if not results:
                return f"No matching results found in notion for '{query}'."
            titles: list[str] = []
            for row in results[:5]:
                props = row.get("properties") or {}
                title_txt = ""
                for prop in props.values():
                    if isinstance(prop, dict) and prop.get("type") == "title":
                        title_txt = "".join(t.get("plain_text", "") for t in (prop.get("title") or []))
                        break
                titles.append(sanitize_external_message(title_txt or str(row.get("id") or "Untitled")))
            return f"Found {len(titles)} result(s) for '{query}': " + "; ".join(titles) + "."
        except requests.RequestException as exc:
            return f"Could not reach Notion API: {redact_secrets(str(exc))}"

    if action == "save_notion_page":
        parent_id = _env_value("NOTION_DEFAULT_PARENT_PAGE_ID")
        if not parent_id:
            return None
        title = str(body.get("title") or body.get("subject") or "Jarvis Note").strip()
        content = str(body.get("content") or body.get("message") or "").strip()
        payload = {
            "parent": {"page_id": parent_id},
            "properties": {"title": {"title": [{"text": {"content": title}}]}},
            "children": [
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": content[:1900]}}]},
                }
            ],
        }
        try:
            resp = requests.post(
                "https://api.notion.com/v1/pages",
                json=payload,
                headers=headers,
                timeout=timeout,
            )
            if 200 <= resp.status_code < 300:
                return f"Done. Saved Notion page '{title}' directly via Notion API."
            return f"Notion API returned HTTP {resp.status_code}: {redact_secrets(resp.text[:160])}"
        except requests.RequestException as exc:
            return f"Could not reach Notion API: {redact_secrets(str(exc))}"

    return None


def try_direct_automation(
    action: str,
    body: dict[str, Any],
    *,
    timeout: float = 15.0,
) -> str | None:
    """Attempt to execute an automation directly via Python APIs (zero n8n Cloud needed).

    Returns a spoken-friendly result string if handled directly, or None to allow n8n fallback.
    """
    if str(os.getenv("JARVIS_DIRECT_AUTOMATIONS", "true")).strip().lower() in {"0", "false", "no", "off"}:
        return None
    norm = str(action or "").strip().lower()
    if norm == "send_whatsapp":
        return _direct_send_whatsapp(body, timeout=timeout)
    if norm in {"draft_gmail", "send_gmail", "search_gmail", "summarize_unread"}:
        return _direct_gmail(norm, body)
    if norm == "search_drive":
        return _direct_search_drive(body)
    if norm in {"search_notion", "save_notion_page"}:
        return _direct_notion(norm, body, timeout=timeout)
    return None
