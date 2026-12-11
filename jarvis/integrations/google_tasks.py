from __future__ import annotations

from typing import Any

from jarvis.integrations.google_auth import get_google_service
from jarvis.integrations.google_calendar import parse_event_datetime

TASKS_SCOPES = ["https://www.googleapis.com/auth/tasks"]


def get_tasks_service(interactive: bool = False):
    return get_google_service(
        "tasks",
        "v1",
        interactive=interactive,
        required_scopes=TASKS_SCOPES,
    )


def add_google_task(
    title: str,
    due_time: str = "",
    notes: str = "",
    service: Any | None = None,
) -> str:
    """Create a task in the user's primary Google Tasks list (@default)."""
    cleaned_title = title.strip()
    if not cleaned_title:
        return "Could not add task because title was empty."

    body: dict[str, Any] = {"title": cleaned_title}
    if notes.strip():
        body["notes"] = notes.strip()
    if due_time.strip():
        try:
            dt = parse_event_datetime(due_time)
            # Google Tasks API expects RFC 3339 date-time (UTC 'Z')
            body["due"] = dt.strftime("%Y-%m-%dT00:00:00.000Z")
            if not body.get("notes"):
                body["notes"] = f"Scheduled for: {due_time.strip()}"
        except Exception:
            if body.get("notes"):
                body["notes"] = f"{body['notes']}\nDue: {due_time.strip()}"
            else:
                body["notes"] = f"Due: {due_time.strip()}"

    tasks_svc = service or get_tasks_service(interactive=False)
    tasks_svc.tasks().insert(tasklist="@default", body=body).execute()

    if due_time.strip():
        return f"Added '{cleaned_title}' ({due_time.strip()}) to your Google Tasks."
    return f"Added '{cleaned_title}' to your Google Tasks."


def list_google_tasks(
    include_completed: bool = False,
    max_results: int = 15,
    service: Any | None = None,
) -> list[dict[str, Any]]:
    """Return raw Google Task dicts from the user's @default task list."""
    tasks_svc = service or get_tasks_service(interactive=False)
    resp = (
        tasks_svc.tasks()
        .list(
            tasklist="@default",
            showCompleted=include_completed,
            showHidden=include_completed,
            maxResults=max(1, min(int(max_results or 15), 50)),
        )
        .execute()
    )
    items = resp.get("items") or []
    if include_completed:
        return items
    return [t for t in items if t.get("status") != "completed"]


def complete_google_task(
    title: str,
    service: Any | None = None,
) -> str:
    """Mark the first matching open Google Task as completed."""
    needle = title.strip().lower()
    if not needle:
        return "Please provide the task title to complete."

    tasks_svc = service or get_tasks_service(interactive=False)
    open_tasks = list_google_tasks(include_completed=False, max_results=50, service=tasks_svc)
    for task in open_tasks:
        task_title = str(task.get("title", ""))
        if needle in task_title.lower():
            task["status"] = "completed"
            tasks_svc.tasks().patch(
                tasklist="@default",
                task=task["id"],
                body={"status": "completed"},
            ).execute()
            return f"Marked '{task_title}' as completed in Google Tasks."
    return f"No open Google Task matched '{title}'."


def delete_google_task(
    title: str,
    confirm: bool = False,
    service: Any | None = None,
) -> str:
    """Delete a matching Google Task with a hard Python-level confirmation gate."""
    needle = title.strip().lower()
    if not needle:
        return "Please provide the task title to delete."

    tasks_svc = service or get_tasks_service(interactive=False)
    tasks = list_google_tasks(include_completed=True, max_results=50, service=tasks_svc)
    match = next((t for t in tasks if needle in str(t.get("title", "")).lower()), None)
    if match is None:
        return f"No Google Task matched '{title}'."

    task_title = str(match.get("title", title))
    if not confirm:
        return (
            f"Found Google Task '{task_title}'. Please ask the user to confirm "
            "before calling delete again with confirm=true."
        )

    tasks_svc.tasks().delete(tasklist="@default", task=match["id"]).execute()
    return f"Deleted Google Task '{task_title}'."
