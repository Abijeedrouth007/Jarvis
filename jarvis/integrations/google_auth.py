from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]

DEFAULT_CREDENTIALS_PATH = Path(__file__).resolve().parents[2] / "credentials.json"
DEFAULT_TOKEN_PATH = Path(__file__).resolve().parents[2] / "token.json"


def has_required_scopes(creds: Any, required_scopes: list[str] | None = None) -> bool:
    """Return True if the credentials object includes all required OAuth scopes."""
    needed = set(required_scopes or SCOPES)
    granted = set(getattr(creds, "scopes", None) or [])
    return needed.issubset(granted)


def get_google_credentials(
    credentials_path: Path = DEFAULT_CREDENTIALS_PATH,
    token_path: Path = DEFAULT_TOKEN_PATH,
    interactive: bool = False,
    force_reauth: bool = False,
    required_scopes: list[str] | None = None,
):
    """Load, refresh, or interactively authorize Google OAuth credentials."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    scopes = required_scopes or SCOPES
    creds = None
    if not force_reauth and token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), scopes)
        if creds and not has_required_scopes(creds, scopes):
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token and not force_reauth:
            try:
                creds.refresh(Request())
                token_path.write_text(creds.to_json(), encoding="utf-8")
            except Exception as exc:
                if not interactive:
                    raise RuntimeError(
                        "Google OAuth token expired (Testing mode expires every 7 days). "
                        "Run `python google_auth.py --auth --force` to refresh authorization."
                    ) from exc
                creds = None
        if not creds or not creds.valid:
            if not interactive:
                raise RuntimeError(
                    "Google Calendar/Tasks is not authorized with all required scopes yet. "
                    "Run `python google_auth.py --auth --force` once to authorize."
                )
            if not credentials_path.exists():
                raise FileNotFoundError(
                    f"Missing OAuth credentials file at {credentials_path}."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            creds = flow.run_local_server(port=0)
            token_path.write_text(creds.to_json(), encoding="utf-8")

    return creds


def get_google_service(
    api_name: str,
    api_version: str,
    *,
    credentials_path: Path = DEFAULT_CREDENTIALS_PATH,
    token_path: Path = DEFAULT_TOKEN_PATH,
    interactive: bool = False,
    force_reauth: bool = False,
    required_scopes: list[str] | None = None,
):
    """Build an authenticated Google API service client with a bounded HTTP timeout."""
    from googleapiclient.discovery import build

    creds = get_google_credentials(
        credentials_path=credentials_path,
        token_path=token_path,
        interactive=interactive,
        force_reauth=force_reauth,
        required_scopes=required_scopes,
    )
    try:
        import google_auth_httplib2
        import httplib2

        authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=10))
        return build(api_name, api_version, http=authed_http)
    except Exception:
        return build(api_name, api_version, credentials=creds)


def main() -> None:
    parser = argparse.ArgumentParser(description="Jarvis Unified Google OAuth (Calendar + Tasks + Drive Read-Only)")
    parser.add_argument(
        "--auth",
        action="store_true",
        help="Run the one-time browser OAuth sign-in and save token.json.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force a fresh OAuth sign-in (use when adding new scopes like Google Tasks).",
    )
    args = parser.parse_args()

    if args.auth or args.force:
        print("Opening browser for Google Calendar + Google Tasks authorization...")
        get_google_credentials(interactive=True, force_reauth=args.force)
        print(f"Authorized Google Calendar + Tasks! Saved {DEFAULT_TOKEN_PATH.name}.")
    else:
        creds = get_google_credentials(interactive=False)
        print("Google OAuth token is valid. Scopes:", getattr(creds, "scopes", []))


if __name__ == "__main__":
    main()
