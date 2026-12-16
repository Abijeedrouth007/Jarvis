"""Read-only Google OAuth health check + Calendar/Tasks snapshot for Jarvis weekly briefing.

Never prints raw tokens or client secrets. Gracefully degrades per-section if any scope,
token, or network call is unavailable.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from jarvis.integrations.google_auth import DEFAULT_TOKEN_PATH, get_google_credentials
from jarvis.integrations.google_calendar import list_calendar_events
from jarvis.integrations.google_tasks import list_google_tasks


def check_token_health(token_path: Path = DEFAULT_TOKEN_PATH) -> dict[str, Any]:
    """Inspect token.json metadata without exposing any secret values."""
    result: dict[str, Any] = {
        "exists": token_path.exists(),
        "status": "missing",
        "needs_reauth": False,
        "alert": "",
        "scopes": [],
        "has_refresh_token": False,
        "access_expiry_utc": None,
        "hours_until_access_expiry": None,
        "token_file_age_days": None,
    }
    if not token_path.exists():
        result["needs_reauth"] = True
        result["alert"] = (
            "token.json is missing. Run `python -m jarvis.integrations.google_auth --auth --force`."
        )
        return result

    try:
        raw = json.loads(token_path.read_text(encoding="utf-8"))
    except Exception as exc:
        result["status"] = "invalid_json"
        result["needs_reauth"] = True
        result["alert"] = (
            f"token.json could not be parsed ({type(exc).__name__}). "
            "Run `python -m jarvis.integrations.google_auth --auth --force`."
        )
        return result

    scopes = raw.get("scopes") or []
    result["scopes"] = [str(s) for s in scopes]
    has_refresh = bool(raw.get("refresh_token"))
    result["has_refresh_token"] = has_refresh

    now_utc = datetime.now(timezone.utc)
    mtime_utc = datetime.fromtimestamp(token_path.stat().st_mtime, tz=timezone.utc)
    age_days = (now_utc - mtime_utc).total_seconds() / 86400.0
    result["token_file_age_days"] = round(age_days, 2)

    expiry_str = str(raw.get("expiry") or "").strip()
    hours_left: float | None = None
    if expiry_str:
        try:
            exp_dt = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            result["access_expiry_utc"] = exp_dt.isoformat()
            hours_left = (exp_dt - now_utc).total_seconds() / 3600.0
            result["hours_until_access_expiry"] = round(hours_left, 2)
        except Exception:
            pass

    if not has_refresh and (hours_left is None or hours_left <= 48.0):
        result["status"] = "expired" if (hours_left is not None and hours_left <= 0) else "expiring_soon"
        result["needs_reauth"] = True
        result["alert"] = (
            "token.json has no refresh token and is expired or within 48 hours of expiring. "
            "Run `python -m jarvis.integrations.google_auth --auth --force`."
        )
        return result

    # Google OAuth Testing-mode refresh tokens expire after 7 days (168h); warn within 48h (>= 5 days old)
    if age_days >= 5.0:
        result["status"] = "testing_token_expiring_soon"
        result["needs_reauth"] = True
        result["alert"] = (
            f"token.json is {age_days:.1f} days old (within 48h of Google Testing-mode 7-day expiry). "
            "Run `python -m jarvis.integrations.google_auth --auth --force`."
        )
        return result

    result["status"] = "valid"
    return result


def main() -> None:
    health = check_token_health()
    output: dict[str, Any] = {
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "token_health": health,
        "calendar": {"ok": False, "data": "", "note": ""},
        "tasks": {"ok": False, "items": [], "note": ""},
    }

    # Verify live credential validity / refreshability if token exists
    if health["exists"] and health["status"] != "invalid_json":
        try:
            get_google_credentials(interactive=False)
        except Exception as exc:
            err_msg = str(exc)
            if "expired" in err_msg.lower() or "not authorized" in err_msg.lower() or "refresh" in err_msg.lower():
                health["status"] = "expired_or_revoked"
                health["needs_reauth"] = True
                health["alert"] = (
                    "token.json failed live validation/refresh. "
                    "Run `python -m jarvis.integrations.google_auth --auth --force`."
                )
            else:
                health["live_check_note"] = f"Live refresh check skipped ({type(exc).__name__})."

    # Google Calendar (next 7 days)
    cal_scope = "https://www.googleapis.com/auth/calendar.events"
    if cal_scope not in health.get("scopes", []) and "https://www.googleapis.com/auth/calendar" not in health.get("scopes", []):
        output["calendar"]["note"] = "Skipped Calendar: calendar scope not authorized in token.json."
    else:
        try:
            cal_text = list_calendar_events(max_results=20, days_ahead=7)
            output["calendar"]["ok"] = True
            output["calendar"]["data"] = cal_text
        except Exception as exc:
            output["calendar"]["note"] = f"Skipped Calendar: {type(exc).__name__}: {exc}"

    # Google Tasks (pending & overdue)
    tasks_scope = "https://www.googleapis.com/auth/tasks"
    if tasks_scope not in health.get("scopes", []):
        output["tasks"]["note"] = "Skipped Tasks: tasks scope not authorized in token.json."
    else:
        try:
            tasks = list_google_tasks(include_completed=False, max_results=25)
            output["tasks"]["ok"] = True
            output["tasks"]["items"] = [
                {
                    "title": str(t.get("title") or "").strip(),
                    "due": str(t.get("due") or "").strip(),
                    "status": str(t.get("status") or "").strip(),
                }
                for t in tasks
                if str(t.get("title") or "").strip()
            ]
        except Exception as exc:
            output["tasks"]["note"] = f"Skipped Tasks: {type(exc).__name__}: {exc}"

    print(json.dumps(output, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
