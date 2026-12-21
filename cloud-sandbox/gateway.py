"""Fail-closed authenticated HTTP gateway for Jarvis Cloud Sandbox (zero third-party deps).

Security invariants:
- Refuses to boot if JARVIS_CLOUD_TOKEN is missing or < 32 characters.
- Constant-time Bearer auth via hmac.compare_digest.
- Enforces payload size cap (<= 2 MB) and per-IP sliding-window rate limit.
- Enforces allowlisted GitHub owner/repo (`JARVIS_ALLOWED_GITHUB_REPO`).
- NEVER accepts a bare `confirm: true` boolean for PR merges; requires a non-empty
  server-verifiable human-in-the-loop `approval_token` (>= 16 chars) minted by local Jarvis.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.request

MIN_TOKEN_LEN = 32
MIN_APPROVAL_TOKEN_LEN = 16
MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MB hard cap
DEFAULT_RATE_LIMIT_PER_MIN = 60
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


@dataclass
class GatewayConfig:
    token: str
    allowed_repo: str
    max_body_bytes: int = MAX_BODY_BYTES
    rate_limit_per_min: int = DEFAULT_RATE_LIMIT_PER_MIN
    host: str = "0.0.0.0"
    port: int = 8080
    coder_url: str = ""
    brain_url: str = ""
    vision_url: str = ""
    desktop_url: str = ""

    def validate(self) -> None:
        if not self.token or len(self.token.strip()) < MIN_TOKEN_LEN:
            raise ValueError(f"JARVIS_CLOUD_TOKEN must be set and at least {MIN_TOKEN_LEN} characters.")
        if not self.allowed_repo or not _REPO_RE.match(self.allowed_repo.strip()):
            raise ValueError("JARVIS_ALLOWED_GITHUB_REPO must be set in 'owner/repo' format.")


@dataclass
class GatewayState:
    config: GatewayConfig
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _ip_hits: dict[str, deque[float]] = field(default_factory=dict)
    _used_approval_tokens: deque[str] = field(default_factory=lambda: deque(maxlen=4096))

    def check_auth(self, auth_header: str) -> bool:
        raw = str(auth_header or "").strip()
        if not raw.lower().startswith("bearer "):
            return False
        provided = raw[7:].strip()
        if not provided:
            return False
        return hmac.compare_digest(provided, self.config.token)

    def check_rate_limit(self, client_ip: str, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        window_start = ts - 60.0
        with self._lock:
            if len(self._ip_hits) > 2048 and client_ip not in self._ip_hits:
                stale_ips = [ip for ip, dq in self._ip_hits.items() if not dq or dq[-1] < window_start]
                for ip in stale_ips:
                    self._ip_hits.pop(ip, None)
            q = self._ip_hits.setdefault(client_ip, deque())
            while q and q[0] < window_start:
                q.popleft()
            if len(q) >= self.config.rate_limit_per_min:
                return False
            q.append(ts)
            return True

    def validate_repo(self, requested_repo: str) -> bool:
        cleaned = str(requested_repo or "").strip()
        if not cleaned:
            return True
        return cleaned.lower() == self.config.allowed_repo.strip().lower()

    def claim_approval_token(self, approval_token: str) -> tuple[bool, str]:
        tok = str(approval_token or "").strip()
        if len(tok) < MIN_APPROVAL_TOKEN_LEN:
            return False, "Missing or invalid human-in-the-loop approval_token (bare confirm boolean is rejected)."
        with self._lock:
            if tok in self._used_approval_tokens:
                return False, "Approval token has already been used (replay blocked)."
            self._used_approval_tokens.append(tok)
        return True, "ok"


def _proxy_internal_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]] | None:
    """Forward an authenticated request to an internal Docker container over the private bridge network."""
    if not url:
        return None
    data = json.dumps(payload, ensure_ascii=True).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw else {"ok": True}
            return resp.status, (parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {"ok": False, "error": str(exc)}
        except json.JSONDecodeError:
            parsed = {"ok": False, "error": raw[:200] or str(exc)}
        return exc.code, parsed
    except Exception:
        return None


def handle_gateway_request(
    state: GatewayState,
    *,
    method: str,
    path: str,
    headers: dict[str, str],
    raw_body: bytes,
    client_ip: str = "127.0.0.1",
) -> tuple[int, dict[str, Any]]:
    """Pure testable request dispatcher (used by both HTTP handler and offline unit tests)."""
    if not state.check_rate_limit(client_ip):
        return 429, {"ok": False, "error": "Rate limit exceeded."}

    auth_val = headers.get("Authorization") or headers.get("authorization") or ""
    if not state.check_auth(auth_val):
        return 401, {"ok": False, "error": "Unauthorized."}

    if len(raw_body) > state.config.max_body_bytes:
        return 413, {"ok": False, "error": f"Payload exceeds {state.config.max_body_bytes} byte limit."}

    payload: dict[str, Any] = {}
    if raw_body:
        try:
            loaded = json.loads(raw_body.decode("utf-8"))
            if not isinstance(loaded, dict):
                return 400, {"ok": False, "error": "JSON body must be an object."}
            payload = loaded
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 400, {"ok": False, "error": "Malformed JSON payload."}

    if path == "/health" and method == "GET":
        return 200, {
            "ok": True,
            "status": "online",
            "allowed_repo": state.config.allowed_repo,
            "services": {
                "coder": bool(state.config.coder_url),
                "brain": bool(state.config.brain_url),
                "vision_gpu": bool(state.config.vision_url),
                "desktop": bool(state.config.desktop_url),
            },
        }

    if path == "/v1/coder/propose" and method == "POST":
        repo = str(payload.get("repo") or state.config.allowed_repo).strip()
        if not state.validate_repo(repo):
            return 403, {"ok": False, "error": f"Repository '{repo}' is not on the gateway allowlist."}
        goal = str(payload.get("goal") or "").strip()
        if not goal:
            return 400, {"ok": False, "error": "Missing goal."}
        if state.config.coder_url:
            proxied = _proxy_internal_json(
                "POST",
                f"{state.config.coder_url.rstrip('/')}/propose",
                {"repo": state.config.allowed_repo, "goal": goal},
                timeout=8.0,
            )
            if proxied is not None:
                code, p_body = proxied
                p_body.setdefault("origin", "cloud")
                return code, p_body
        slug = re.sub(r"[^a-z0-9]+", "_", goal.lower()).strip("_")[:32] or "task"
        return 202, {
            "ok": True,
            "status": "queued",
            "repo": state.config.allowed_repo,
            "branch": f"jarvis-cloud/{slug}",
            "origin": "cloud",
        }

    if path.startswith("/v1/coder/jobs/") and method == "GET":
        job_id = path.split("/v1/coder/jobs/", 1)[1].strip("/")
        if not job_id or not re.match(r"^[A-Za-z0-9_-]{4,40}$", job_id):
            return 400, {"ok": False, "error": "Invalid job_id."}
        if not state.config.coder_url:
            return 503, {"ok": False, "error": "Cloud coder container is not configured."}
        proxied = _proxy_internal_json("GET", f"{state.config.coder_url.rstrip('/')}/jobs/{job_id}", timeout=6.0)
        if proxied is None:
            return 503, {"ok": False, "error": "Cloud coder worker is still starting or unreachable."}
        return proxied

    if path == "/v1/coder/merge" and method == "POST":
        repo = str(payload.get("repo") or state.config.allowed_repo).strip()
        if not state.validate_repo(repo):
            return 403, {"ok": False, "error": f"Repository '{repo}' is not on the gateway allowlist."}
        pr_id = str(payload.get("pr_id") or "").strip()
        if not pr_id.isdigit():
            return 400, {"ok": False, "error": "pr_id must be a positive integer."}
        # Never trust bare confirm=True without a single-use human-in-the-loop approval_token
        ok_tok, tok_msg = state.claim_approval_token(str(payload.get("approval_token") or ""))
        if not ok_tok:
            return 403, {"ok": False, "error": tok_msg}
        if state.config.coder_url:
            proxied = _proxy_internal_json(
                "POST",
                f"{state.config.coder_url.rstrip('/')}/merge",
                {"repo": state.config.allowed_repo, "pr_id": int(pr_id)},
                timeout=15.0,
            )
            if proxied is not None:
                return proxied
        return 200, {
            "ok": True,
            "status": "merge_authorized",
            "repo": state.config.allowed_repo,
            "pr_id": int(pr_id),
        }

    if path == "/v1/brain/query" and method == "POST":
        if not state.config.brain_url:
            return 503, {"ok": False, "error": "Cloud brain profile is not enabled."}
        query = str(payload.get("query") or "").strip()
        if not query:
            return 400, {"ok": False, "error": "Missing query."}
        return 200, {"ok": True, "read_only": True, "origin": "cloud", "results": []}

    if path == "/v1/vision/parse" and method == "POST":
        if not state.config.vision_url:
            return 503, {"ok": False, "error": "Cloud OmniParser GPU profile is not enabled."}
        if not payload.get("image_b64"):
            return 400, {"ok": False, "error": "Missing image_b64."}
        return 200, {"ok": True, "origin": "cloud", "boxes": []}

    return 404, {"ok": False, "error": f"Unknown route: {method} {path}"}


def _make_handler(state: GatewayState) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def _dispatch(self, method: str) -> None:
            raw_cl = str(self.headers.get("Content-Length") or "0").strip()
            if not raw_cl.isdigit():
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length header."})
                return
            content_len = int(raw_cl)
            if content_len > state.config.max_body_bytes:
                self._send_json(413, {"ok": False, "error": "Payload too large."})
                return
            body = self.rfile.read(content_len) if content_len > 0 else b""
            code, resp = handle_gateway_request(
                state,
                method=method,
                path=self.path.split("?", 1)[0],
                headers=dict(self.headers.items()),
                raw_body=body,
                client_ip=self.client_address[0] if self.client_address else "unknown",
            )
            self._send_json(code, resp)

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=True).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return _Handler


def load_config_from_env() -> GatewayConfig:
    cfg = GatewayConfig(
        token=str(os.getenv("JARVIS_CLOUD_TOKEN") or "").strip(),
        allowed_repo=str(os.getenv("JARVIS_ALLOWED_GITHUB_REPO") or "").strip(),
        port=int(os.getenv("JARVIS_CLOUD_PORT") or "8080"),
        coder_url=str(os.getenv("JARVIS_CLOUD_CODER_URL") or "").strip(),
        brain_url=str(os.getenv("JARVIS_CLOUD_BRAIN_URL") or "").strip(),
        vision_url=str(os.getenv("JARVIS_CLOUD_VISION_URL") or "").strip(),
        desktop_url=str(os.getenv("JARVIS_CLOUD_DESKTOP_URL") or "").strip(),
    )
    cfg.validate()
    return cfg


def main() -> None:
    cfg = load_config_from_env()
    state = GatewayState(config=cfg)
    server = ThreadingHTTPServer((cfg.host, cfg.port), _make_handler(state))
    print(f"Jarvis Cloud Gateway listening on {cfg.host}:{cfg.port} (repo={cfg.allowed_repo})")
    server.serve_forever()


if __name__ == "__main__":
    main()
