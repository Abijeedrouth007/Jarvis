from __future__ import annotations

import json
import os
import re
from typing import Any

import requests


DEFAULT_N8N_TIMEOUT_SECS = 15.0

# Actions that are read-only or non-destructive drafts/notes skip the confirmation gate.
# Outbound sends (send_whatsapp, send_gmail) and any custom/unknown actions ALWAYS require confirm=True.
SAFE_WITHOUT_CONFIRM_ACTIONS = frozenset(
    {
        "draft_gmail",
        "search_gmail",
        "summarize_unread",
        "search_notion",
        "save_notion_page",
        "search_drive",
        "set_busy_mode",
        "get_busy_mode",
        "set_call_mode",
        "get_call_mode",
    }
)

_SELF_ALIASES = frozenset({"self", "me", "myself", "my number", "my phone", "my whatsapp"})
_PHONE_RE = re.compile(r"^\+?\d{8,15}$")


def resolve_n8n_webhook_url() -> str | None:
    """Return configured N8N_WEBHOOK_URL (trimmed), or None if unset."""
    raw = (os.getenv("N8N_WEBHOOK_URL") or "").strip()
    if not raw or raw.startswith("your_"):
        return None
    return raw


def resolve_n8n_webhook_secret() -> str | None:
    """Return configured N8N_WEBHOOK_SECRET (trimmed), or None if unset."""
    raw = (os.getenv("N8N_WEBHOOK_SECRET") or "").strip()
    if not raw or raw.startswith("your_"):
        return None
    return raw


def _parse_extra_payload(raw_payload: Any) -> dict[str, Any]:
    """Safely normalize an optional payload dict or JSON string."""
    if raw_payload is None or raw_payload == "":
        return {}
    if isinstance(raw_payload, dict):
        return dict(raw_payload)
    if isinstance(raw_payload, str):
        text = raw_payload.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Payload must be a JSON object.")
        return parsed
    raise ValueError("Payload must be a dictionary or JSON object string.")


def _truncate_preview(text: str, max_len: int = 120) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1] + "…"


def _resolve_default_country_code() -> str:
    raw = (os.getenv("N8N_WHATSAPP_DEFAULT_COUNTRY_CODE") or "+91").strip()
    digits = re.sub(r"\D+", "", raw)
    return f"+{digits}" if digits else "+91"


def _normalize_phone_number(raw: str) -> str | None:
    cleaned = re.sub(r"[\s\-()]+", "", str(raw or "").strip())
    if not cleaned:
        return None
    if cleaned.startswith("00") and cleaned[2:].isdigit():
        cleaned = "+" + cleaned[2:]
    if not cleaned.startswith("+"):
        if re.fullmatch(r"\d{10}", cleaned):
            cleaned = f"{_resolve_default_country_code()}{cleaned}"
        elif re.fullmatch(r"0\d{10}", cleaned):
            cleaned = f"{_resolve_default_country_code()}{cleaned[1:]}"
        elif re.fullmatch(r"\d{11,15}", cleaned):
            cleaned = f"+{cleaned}"
        else:
            return None
    if not _PHONE_RE.match(cleaned):
        return None
    # Guard against common voice-transcription typos on +91 numbers (must be +91 + 10 digits)
    if cleaned.startswith("+91") and len(cleaned) != 13:
        return None
    return cleaned


def _resolve_whatsapp_recipient(raw_to: str, memory: Any | None = None) -> tuple[str | None, str | None]:
    """Resolve 'self'/saved contact aliases and validate an E.164-style WhatsApp phone number."""
    cleaned = str(raw_to or "").strip()
    if not cleaned:
        return None, "Please provide the recipient phone number with country code in 'to' for WhatsApp."

    direct = _normalize_phone_number(cleaned)
    if direct is not None:
        return direct, None

    lowered = " ".join(cleaned.lower().split())
    candidate = ""
    if lowered in _SELF_ALIASES:
        if memory is not None:
            for key in ("whatsapp.self", "user_phone", "phone_number", "phone"):
                val = str(memory.get_preference(key, "") or "").strip()
                if val:
                    candidate = val
                    break
        if not candidate:
            candidate = (os.getenv("N8N_WHATSAPP_DEFAULT_TO") or "").strip()
        if not candidate:
            return None, (
                "I don't have your WhatsApp phone number saved yet. "
                "Please give me your phone number with country code (for example +91...), "
                "or ask me to save it under preference 'whatsapp.self'."
            )
    elif memory is not None:
        alias = re.sub(r"[^a-z0-9_]+", "_", lowered).strip("_")
        if alias:
            candidate = str(memory.get_preference(f"whatsapp.{alias}", "") or "").strip()

    if candidate:
        resolved = _normalize_phone_number(candidate)
        if resolved is not None:
            return resolved, None

    return None, (
        f"'{cleaned}' is not a valid WhatsApp phone number. "
        "Please provide a phone number with country code (for example +919876543210), "
        "or save a contact shortcut via set_preference (e.g. key='whatsapp.self')."
    )


def trigger_n8n_automation(
    *,
    action: str,
    to: str = "",
    subject: str = "",
    message: str = "",
    query: str = "",
    payload: Any = None,
    confirm: bool = False,
    dry_run: bool = False,
    memory: Any | None = None,
    webhook_url: str | None = None,
    webhook_secret: str | None = None,
    timeout: float | None = None,
) -> str:
    """Trigger an extensible n8n Automation Hub action (WhatsApp, Gmail, Notion, Drive, or future workflows)."""
    normalized_action = str(action or "").strip().lower()
    if not normalized_action:
        return (
            "Please specify an n8n action, such as 'send_whatsapp', 'draft_gmail', "
            "'send_gmail', 'search_gmail', 'search_notion', 'save_notion_page', or 'search_drive'."
        )

    try:
        body = _parse_extra_payload(payload)
    except ValueError as exc:
        return f"Invalid n8n payload: {exc}"

    body["action"] = normalized_action
    clean_to = str(to or "").strip()
    clean_subject = str(subject or "").strip()
    clean_message = str(message or "").strip()
    clean_query = str(query or "").strip()
    if clean_to:
        body["to"] = clean_to
    if clean_subject:
        body["subject"] = clean_subject
    if clean_message:
        body["message"] = clean_message
    if clean_query:
        body["query"] = clean_query

    # Validate required fields for built-in actions
    if normalized_action == "send_whatsapp":
        resolved_to, to_err = _resolve_whatsapp_recipient(str(body.get("to", "")), memory=memory)
        if to_err is not None or resolved_to is None:
            return to_err or "Please provide the recipient phone number in 'to' for WhatsApp."
        body["to"] = resolved_to
        if not str(body.get("message", "")).strip():
            return "Please provide the WhatsApp message text."
        default_phone_id = (os.getenv("N8N_WHATSAPP_PHONE_NUMBER_ID") or "").strip()
        if default_phone_id and not str(body.get("phone_number_id", "")).strip():
            body["phone_number_id"] = default_phone_id
    elif normalized_action in {"draft_gmail", "send_gmail"}:
        email_to = str(body.get("to", "")).strip()
        if not email_to or "@" not in email_to or "." not in email_to.split("@", 1)[-1]:
            return "Please provide a valid recipient email address in 'to'."
        if not str(body.get("subject", "")).strip():
            return "Please provide an email subject."
        if not str(body.get("message", "")).strip():
            return "Please provide the email message body."
    elif normalized_action in {"search_gmail", "summarize_unread"}:
        if not str(body.get("query", "")).strip():
            body["query"] = "is:unread"
        body["action"] = "search_gmail"
        normalized_action = "search_gmail"
    elif normalized_action == "search_notion":
        if not str(body.get("query", "")).strip():
            return "Please provide a search query for Notion."
    elif normalized_action == "save_notion_page":
        title = str(body.get("title") or body.get("subject") or "").strip()
        content = str(body.get("content") or body.get("message") or "").strip()
        if not title:
            return "Please provide a title (in 'subject') for the Notion page."
        body["title"] = title
        if content:
            body["content"] = content
    elif normalized_action == "search_drive":
        if not str(body.get("query", "")).strip():
            return "Please provide a file name or query to search in Google Drive."

    # Hard Python-level confirmation gate for outbound sends & custom future actions
    requires_confirm = normalized_action not in SAFE_WITHOUT_CONFIRM_ACTIONS
    if requires_confirm and not confirm:
        recipient = str(body.get("to", "")).strip()
        preview_msg = _truncate_preview(str(body.get("message", "")))
        if recipient and preview_msg:
            return (
                f"Confirmation required before running n8n '{normalized_action}' "
                f"to '{recipient}': \"{preview_msg}\". "
                "Ask the user to confirm, then call again with confirm=true."
            )
        return (
            f"Confirmation required before running n8n action '{normalized_action}'. "
            "Ask the user to confirm, then call again with confirm=true."
        )

    if dry_run:
        recipient = str(body.get("to", "")).strip()
        target_part = f" to '{recipient}'" if recipient else ""
        return (
            f"[DRY RUN] Would trigger n8n action '{normalized_action}'{target_part} "
            f"with payload keys: {', '.join(sorted(body.keys()))}."
        )

    req_timeout = timeout
    if req_timeout is None:
        try:
            req_timeout = float(os.getenv("N8N_TIMEOUT_SECONDS", str(DEFAULT_N8N_TIMEOUT_SECS)))
        except ValueError:
            req_timeout = DEFAULT_N8N_TIMEOUT_SECS
    req_timeout = max(1.0, float(req_timeout))

    # Prefer direct Python integrations (zero n8n Cloud trial dependency) unless an explicit webhook_url was passed
    if webhook_url is None:
        from jarvis.integrations.direct_automations import try_direct_automation

        direct_result = try_direct_automation(normalized_action, body, timeout=req_timeout)
        if direct_result is not None:
            return direct_result

    url = (webhook_url or resolve_n8n_webhook_url() or "").strip()
    if not url:
        if normalized_action == "send_whatsapp":
            return (
                "WhatsApp direct sending is not configured yet. Set WHATSAPP_ACCESS_TOKEN (with "
                "WHATSAPP_PHONE_NUMBER_ID) or TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN + TWILIO_WHATSAPP_FROM in .env."
            )
        return (
            "No direct integration or n8n webhook is configured for this action yet. "
            "Configure direct credentials (Google OAuth / WHATSAPP_ACCESS_TOKEN / NOTION_API_KEY) or N8N_WEBHOOK_URL in .env."
        )

    secret = webhook_secret if webhook_secret is not None else resolve_n8n_webhook_secret()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Jarvis-Secret"] = secret

    try:
        resp = requests.post(url, json=body, headers=headers, timeout=req_timeout)
    except requests.Timeout:
        return f"n8n timed out while running '{normalized_action}'. Please check your n8n workflow."
    except requests.RequestException as exc:
        from jarvis.core.redactor import redact_secrets

        return f"Could not reach n8n for '{normalized_action}': {redact_secrets(str(exc))}"

    if resp.status_code == 401:
        return (
            "n8n rejected the request with 401 Unauthorized. "
            "Check that N8N_WEBHOOK_SECRET matches the Header Auth credential in n8n."
        )

    data: dict[str, Any] = {}
    parsed_json: Any = None
    try:
        parsed_json = resp.json()
        if isinstance(parsed_json, dict):
            data = parsed_json
        elif isinstance(parsed_json, list):
            data = {"result": parsed_json}
    except ValueError:
        pass

    if resp.status_code >= 400:
        raw_err = str(data.get("message") or data.get("error") or "").strip()
        if not raw_err:
            raw_text = str(getattr(resp, "text", "") or "").strip()
            lower_text = raw_text.lower()
            if "<!doctype html" in lower_text or "<html" in lower_text:
                return (
                    f"n8n returned HTTP {resp.status_code} (upstream/gateway error) for '{normalized_action}'. "
                    "Check the n8n workflow execution log and WhatsApp credentials or recipient number."
                )
            raw_err = raw_text[:160]
        return f"n8n returned HTTP {resp.status_code} for '{normalized_action}': {raw_err}"

    # Verify HTTP 2xx payload didn't return an application-level error or HTML auth page
    raw_2xx_text = str(getattr(resp, "text", "") or "").strip()
    if parsed_json is None and ("<!doctype html" in raw_2xx_text.lower() or "<html" in raw_2xx_text.lower()):
        return (
            f"n8n returned an unexpected HTML page for '{normalized_action}'. "
            "Check that the webhook URL is reachable without a proxy login screen."
        )
    if (
        data.get("ok") is False
        or bool(data.get("error"))
        or str(data.get("status", "")).strip().lower() in {"error", "failed"}
    ):
        err_detail = str(data.get("error") or data.get("message") or "workflow reported failure").strip()
        return f"n8n reported an error for '{normalized_action}': {err_detail}"

    if normalized_action == "send_whatsapp":
        return f"Done. WhatsApp message sent to {body['to']} via n8n."
    if normalized_action == "draft_gmail":
        return f"Done. Gmail draft created for {body['to']} with subject '{body['subject']}'."
    if normalized_action == "send_gmail":
        return f"Done. Email sent to {body['to']} with subject '{body['subject']}'."
    if normalized_action == "save_notion_page":
        return f"Done. Saved Notion page '{body['title']}' via n8n."
    if normalized_action == "set_busy_mode":
        is_busy = bool(data.get("busy", body.get("busy")))
        ring_secs = data.get("ring_seconds", body.get("ring_seconds", 0 if is_busy else 15))
        return f"Done. Busy Mode synced to n8n ({'ON' if is_busy else 'OFF'}, ring={ring_secs}s)."
    if normalized_action == "get_busy_mode":
        is_busy = bool(data.get("busy"))
        ring_secs = data.get("ring_seconds", 0 if is_busy else 15)
        reason = str(data.get("reason") or "").strip()
        suffix = f" ({reason})" if is_busy and reason else ""
        return f"n8n Busy Mode is {'ON' if is_busy else 'OFF'}{suffix} (ring={ring_secs}s)."
    if normalized_action in {"search_gmail", "search_notion", "search_drive"}:
        from jarvis.core.content_safety import sanitize_external_message

        result_obj = data.get("result")
        if isinstance(result_obj, list):
            items: list[str] = []
            for row in result_obj[:5]:
                if isinstance(row, dict):
                    label = (
                        row.get("subject")
                        or row.get("Subject")
                        or row.get("name")
                        or row.get("title")
                        or row.get("snippet")
                        or row.get("id")
                    )
                    snippet = str(row.get("snippet") or row.get("body") or "").strip()
                    sender = str(row.get("from") or row.get("sender") or "").strip()
                    if label:
                        combined = f"{label} {snippet}".strip()
                        safe_text = sanitize_external_message(combined, sender=sender)
                        items.append(safe_text if "angry" in safe_text.lower() else sanitize_external_message(str(label).strip(), sender=sender))
            if items:
                return f"Found {len(items)} result(s) for '{body.get('query', '')}': " + "; ".join(items) + "."
            return f"No matching results found in {normalized_action.replace('search_', '')} for '{body.get('query', '')}'."
        if isinstance(result_obj, dict):
            label = (
                result_obj.get("subject")
                or result_obj.get("Subject")
                or result_obj.get("name")
                or result_obj.get("title")
                or result_obj.get("snippet")
            )
            snippet = str(result_obj.get("snippet") or result_obj.get("body") or "").strip()
            sender = str(result_obj.get("from") or result_obj.get("sender") or "").strip()
            if label:
                combined = f"{label} {snippet}".strip()
                safe_text = sanitize_external_message(combined, sender=sender)
                display = safe_text if "angry" in safe_text.lower() else sanitize_external_message(str(label).strip(), sender=sender)
                return f"Top match for '{body.get('query', '')}': {display}."
            return f"No matching results found in {normalized_action.replace('search_', '')} for '{body.get('query', '')}'."
        return f"No matching results found in {normalized_action.replace('search_', '')} for '{body.get('query', '')}'."

    summary = str(data.get("message") or data.get("status") or "completed").strip()
    return f"Done. n8n action '{normalized_action}' {summary}."
