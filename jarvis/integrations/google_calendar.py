from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path
import re
from typing import Any

from dateutil import parser as date_parser

from jarvis.integrations.google_auth import (
    DEFAULT_CREDENTIALS_PATH,
    DEFAULT_TOKEN_PATH,
    SCOPES,
    get_google_service,
)

CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar.events"]


def _local_tz():
    return datetime.now().astimezone().tzinfo


def parse_event_datetime(text: str, now: datetime | None = None) -> datetime:
    """Parse natural/ISO date-time strings into a timezone-aware local datetime.

    Supports inputs like:
      - "2026-12-09T17:00:00"
      - "today 5:00 PM" / "tomorrow at 9am" / "4:30 PM"
      - "in 30 minutes" / "in 2 hours"
    """
    raw = text.strip()
    if not raw:
        raise ValueError("Event start time cannot be empty.")

    base = now or datetime.now().astimezone()
    if base.tzinfo is None:
        base = base.replace(tzinfo=_local_tz())

    lower = raw.lower()
    lower_no_punct = re.sub(r"[.!?,;]+$", "", lower).strip()

    # Relative offsets: "in 15 minutes", "in 2 hours", "in an hour", "in 2 days"
    rel_match = re.match(
        r"^in\s+(\d+|a|an)\s*(minute|minutes|min|mins|hour|hours|hr|hrs|day|days)$",
        lower_no_punct,
    )
    if rel_match:
        raw_amt = rel_match.group(1)
        amount = 1 if raw_amt in {"a", "an"} else int(raw_amt)
        unit = rel_match.group(2)
        if unit.startswith("min"):
            delta = timedelta(minutes=amount)
        elif unit.startswith("day"):
            delta = timedelta(days=amount)
        else:
            delta = timedelta(hours=amount)
        return (base + delta).replace(second=0, microsecond=0)

    # Handle "day after tomorrow" / "today" / "tomorrow" prefixes cleanly
    day_offset = 0
    cleaned = raw
    if re.search(r"\bday\s+after\s+tomorrow\b", lower):
        day_offset = 2
        cleaned = re.sub(r"\bday\s+after\s+tomorrow\b", "", cleaned, flags=re.IGNORECASE).strip()
    elif re.search(r"\btomorrow\b", lower):
        day_offset = 1
        cleaned = re.sub(r"\btomorrow\b", "", cleaned, flags=re.IGNORECASE).strip()
    elif re.search(r"\btoday\b", lower):
        day_offset = 0
        cleaned = re.sub(r"\btoday\b", "", cleaned, flags=re.IGNORECASE).strip()

    cleaned = re.sub(r"^\s*at\s+", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return (base + timedelta(days=day_offset)).replace(second=0, microsecond=0)

    default_dt = (base + timedelta(days=day_offset)).replace(minute=0, second=0, microsecond=0)

    parsed = date_parser.parse(cleaned, default=default_dt, fuzzy=True)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=base.tzinfo)

    # If user gave only a time like "5:00 PM" without an explicit date and it already passed,
    # bump to tomorrow if >5 min in the past.
    has_explicit_date = bool(
        re.search(
            r"\d{4}-\d{2}-\d{2}|\b\d{1,2}/\d{1,2}\b|"
            r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
            r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
            r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|"
            r"sat(?:urday)?|sun(?:day)?|today|tomorrow)\b",
            lower,
        )
    )
    if not has_explicit_date and parsed < base - timedelta(minutes=5):
        parsed = parsed + timedelta(days=1)

    return parsed


def get_calendar_service(
    credentials_path: Path = DEFAULT_CREDENTIALS_PATH,
    token_path: Path = DEFAULT_TOKEN_PATH,
    interactive: bool = False,
):
    """Return an authenticated Google Calendar API service."""
    return get_google_service(
        "calendar",
        "v3",
        credentials_path=credentials_path,
        token_path=token_path,
        interactive=interactive,
        required_scopes=CALENDAR_SCOPES,
    )


def create_calendar_event(
    title: str,
    start_time: str,
    duration_minutes: int = 30,
    reminder_minutes: int = 10,
    description: str = "",
    service: Any | None = None,
) -> str:
    """Create a Google Calendar event with a popup push notification reminder."""
    cleaned_title = title.strip()
    if not cleaned_title:
        return "Could not create calendar event because title was empty."

    try:
        start_dt = parse_event_datetime(start_time)
    except Exception as exc:
        return f"I couldn't understand the event time '{start_time}': {exc}"

    duration = max(5, min(int(duration_minutes or 30), 480))
    reminder = max(0, min(int(reminder_minutes if reminder_minutes is not None else 10), 1440))
    end_dt = start_dt + timedelta(minutes=duration)

    event_body: dict[str, Any] = {
        "summary": cleaned_title,
        "description": description.strip(),
        "start": {"dateTime": start_dt.isoformat()},
        "end": {"dateTime": end_dt.isoformat()},
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": reminder},
            ],
        },
    }

    try:
        cal = service or get_calendar_service(interactive=False)
        created = cal.events().insert(calendarId="primary", body=event_body).execute()
    except Exception as exc:
        return f"Couldn't add event to Google Calendar: {exc}"

    formatted_time = start_dt.strftime("%A, %b %d at %I:%M %p")
    reminder_text = (
        "right at the event time"
        if reminder == 0
        else f"{reminder} minutes before"
    )
    event_link = created.get("htmlLink", "")
    if event_link:
        print(f"[Google Calendar] Event created: {event_link}")
    return (
        f"Scheduled '{cleaned_title}' on your Google Calendar for {formatted_time}, "
        f"with a phone push reminder {reminder_text}."
    )


def list_calendar_events(
    max_results: int = 8,
    days_ahead: int = 7,
    service: Any | None = None,
) -> str:
    """List upcoming Google Calendar events."""
    now = datetime.now().astimezone()
    time_max = now + timedelta(days=max(1, min(int(days_ahead or 7), 30)))

    try:
        cal = service or get_calendar_service(interactive=False)
        resp = (
            cal.events()
            .list(
                calendarId="primary",
                timeMin=now.isoformat(),
                timeMax=time_max.isoformat(),
                maxResults=max(1, min(int(max_results or 8), 20)),
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )
    except Exception as exc:
        return f"Couldn't read Google Calendar: {exc}"

    items = resp.get("items") or []
    if not items:
        return f"You have no upcoming Google Calendar events in the next {days_ahead} days."

    formatted: list[str] = []
    for item in items:
        summary = item.get("summary", "Untitled event")
        start_raw = (item.get("start") or {}).get("dateTime") or (item.get("start") or {}).get("date") or ""
        try:
            dt = date_parser.parse(start_raw)
            when = dt.strftime("%a %b %d %I:%M %p") if "T" in start_raw else dt.strftime("%a %b %d (all day)")
        except Exception:
            when = start_raw
        formatted.append(f"{summary} ({when})")

    return "Upcoming Google Calendar events: " + "; ".join(formatted)


def _find_matching_upcoming_event(
    title: str,
    cal: Any,
    days_ahead: int = 30,
) -> dict[str, Any] | None:
    """Find the soonest upcoming Google Calendar event matching `title`."""
    needle = title.strip().lower()
    if not needle:
        return None
    now = datetime.now().astimezone()
    time_max = now + timedelta(days=days_ahead)
    resp = (
        cal.events()
        .list(
            calendarId="primary",
            timeMin=(now - timedelta(hours=1)).isoformat(),
            timeMax=time_max.isoformat(),
            maxResults=25,
            singleEvents=True,
            orderBy="startTime",
        )
        .execute()
    )
    for item in resp.get("items") or []:
        if needle in str(item.get("summary", "")).lower():
            return item
    return None


def reschedule_calendar_event(
    title: str,
    new_start_time: str,
    duration_minutes: int | None = None,
    service: Any | None = None,
) -> str:
    """Move a matching upcoming Google Calendar event to a new start time."""
    if not title.strip():
        return "Please tell me which calendar event you want to reschedule."
    try:
        new_start = parse_event_datetime(new_start_time)
    except Exception as exc:
        return f"I couldn't understand the new time '{new_start_time}': {exc}"

    try:
        cal = service or get_calendar_service(interactive=False)
        event = _find_matching_upcoming_event(title, cal)
        if event is None:
            return f"No upcoming Google Calendar event matched '{title}'."

        if duration_minutes is not None:
            duration = timedelta(minutes=max(5, min(int(duration_minutes), 480)))
        else:
            orig_start = (event.get("start") or {}).get("dateTime")
            orig_end = (event.get("end") or {}).get("dateTime")
            if orig_start and orig_end:
                duration = date_parser.parse(orig_end) - date_parser.parse(orig_start)
                if duration.total_seconds() < 300:
                    duration = timedelta(minutes=30)
            else:
                duration = timedelta(minutes=30)

        new_end = new_start + duration
        start_body: dict[str, Any] = {"dateTime": new_start.isoformat()}
        end_body: dict[str, Any] = {"dateTime": new_end.isoformat()}
        if "date" in (event.get("start") or {}):
            start_body["date"] = None
        if "date" in (event.get("end") or {}):
            end_body["date"] = None

        cal.events().patch(
            calendarId="primary",
            eventId=event["id"],
            body={
                "start": start_body,
                "end": end_body,
            },
        ).execute()
    except Exception as exc:
        return f"Couldn't reschedule Google Calendar event: {exc}"

    summary = event.get("summary", title)
    formatted = new_start.strftime("%A, %b %d at %I:%M %p")
    return f"Rescheduled '{summary}' on your Google Calendar to {formatted}."


def delete_calendar_event(
    title: str,
    confirm: bool = False,
    service: Any | None = None,
) -> str:
    """Delete a matching upcoming Google Calendar event with a hard Python confirmation gate."""
    if not title.strip():
        return "Please tell me which calendar event you want to cancel."

    try:
        cal = service or get_calendar_service(interactive=False)
        event = _find_matching_upcoming_event(title, cal)
        if event is None:
            return f"No upcoming Google Calendar event matched '{title}'."

        summary = event.get("summary", title)
        start_raw = (event.get("start") or {}).get("dateTime") or (event.get("start") or {}).get("date") or ""
        try:
            when = date_parser.parse(start_raw).strftime("%A, %b %d at %I:%M %p")
        except Exception:
            when = start_raw

        if not confirm:
            return (
                f"Found calendar event '{summary}' on {when}. "
                "Please ask the user to confirm before calling delete_calendar_event again with confirm=true."
            )

        cal.events().delete(calendarId="primary", eventId=event["id"]).execute()
    except Exception as exc:
        return f"Couldn't delete Google Calendar event: {exc}"

    return f"Deleted '{summary}' from your Google Calendar."


def main() -> None:
    parser = argparse.ArgumentParser(description="Jarvis Google Calendar OAuth Helper")
    parser.add_argument(
        "--auth",
        action="store_true",
        help="Run the one-time browser OAuth sign-in and save token.json.",
    )
    args = parser.parse_args()

    if args.auth:
        print("Opening browser for one-time Google Calendar sign-in...")
        service = get_calendar_service(interactive=True)
        print("Google Calendar authorized! Saved token.json.")
        print(list_calendar_events(max_results=5, service=service))
    else:
        print(list_calendar_events(max_results=5))


if __name__ == "__main__":
    main()
