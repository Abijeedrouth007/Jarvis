"""Thin local HTTPS bridge to Jarvis Cloud Sandbox (<15 KB, zero heavy deps).

Design invariants:
- Opt-in & fail-closed: when JARVIS_CLOUD_URL / JARVIS_CLOUD_TOKEN is unset, returns
  status="disabled" cleanly without tripping the circuit breaker or making network calls.
- Never blocks live voice: short (2.5s connect, 8s read) timeouts, strict JSON Content-Type
  check (rejects GitHub Codespaces HTML login redirects), and a 60s circuit breaker after 2 failures.
- Deep outbound PII & secret scrubbing before JSON serialization (API keys, whatsapp:// URIs,
  phone numbers, OTP/2FA auth codes, Cookie/Authorization headers).
- Single-origin truth: cloud brain responses are read-only advisory (never mutate local memory.db);
  cloud PR merges require confirm=True + a server-verified single-use approval_token.
- Cloud OmniParser is strictly an opt-in offline/batch or external GPU adapter
  (JARVIS_CLOUD_VISION_GPU=true) and blocks sensitive windows before any image leaves the PC.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

import requests

from jarvis.core.redactor import redact_secrets
from jarvis.pc.vision_tools import _is_sensitive_screen_context, get_active_window_info

_WHATSAPP_URI_RE = re.compile(r"whatsapp://send\?[^\s'\"<>]+", re.IGNORECASE)
_PHONE_E164_RE = re.compile(r"(?<!\w)\+\d{1,3}[\s\-]?\d{3,5}[\s\-]?\d{4,6}(?!\w)")
_PHONE_10DIGIT_RE = re.compile(r"(?<!\d)[6-9]\d{9}(?!\d)")
_AUTH_CODE_RE = re.compile(
    r"(?i)\b((?:otp|verification\s+code|auth\s+code|passcode|2fa|security\s+code|pin)\s*(?:is|:|=|-)?\s*)(\d{4,8})\b"
)
_HEADER_SECRET_RE = re.compile(
    r"(?im)\b((?:set-cookie|cookie|authorization|x-api-key|x-jarvis-token)\s*:\s*)([^\r\n]+)"
)

_MIN_CLOUD_TOKEN_LEN = 16
_CIRCUIT_FAILURE_THRESHOLD = 2
_CIRCUIT_COOLDOWN_SECS = 60.0
_DOH_CACHE_TTL_SECS = 300.0
_DOH_LOCK = threading.Lock()
_DOH_CACHE: dict[str, tuple[str, float]] = {}

HttpRequester = Callable[..., Any]


def _resolve_host_via_doh(hostname: str, *, timeout: float = 3.0) -> str | None:
    """Resolve an IPv4 address via Cloudflare/Google DNS-over-HTTPS when ISP DNS fails on *.app.github.dev."""
    host = str(hostname or "").strip().lower()
    if not host:
        return None
    now = time.monotonic()
    with _DOH_LOCK:
        cached = _DOH_CACHE.get(host)
        if cached and cached[1] > now:
            return cached[0]

    for doh_url in (
        f"https://1.1.1.1/dns-query?name={host}&type=A",
        f"https://8.8.8.8/resolve?name={host}&type=A",
    ):
        try:
            r = requests.get(
                doh_url,
                headers={"Accept": "application/dns-json"},
                timeout=timeout,
            )
            if r.status_code == 200:
                answers = r.json().get("Answer") or []
                for ans in answers:
                    if int(ans.get("type", 0)) == 1 and ans.get("data"):
                        ip = str(ans["data"]).strip()
                        ip_obj = ipaddress.ip_address(ip)
                        if ip_obj.version != 4 or not ip_obj.is_global:
                            continue
                        with _DOH_LOCK:
                            _DOH_CACHE[host] = (ip, now + _DOH_CACHE_TTL_SECS)
                        return ip
        except Exception:
            continue
    return None


class _SimpleHttpResponse:
    def __init__(self, status_code: int, headers: dict[str, str], raw_body: bytes) -> None:
        self.status_code = status_code
        self.headers = headers
        self._raw_body = raw_body

    def json(self) -> Any:
        return json.loads(self._raw_body.decode("utf-8"))


class _SNIHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects to a DoH-resolved IP while verifying TLS & SNI against the real hostname."""

    def __init__(self, ip_address: str, real_hostname: str, port: int = 443, timeout: float = 8.0) -> None:
        ctx = ssl.create_default_context()
        super().__init__(ip_address, port=port, timeout=timeout, context=ctx)
        self._real_hostname = real_hostname
        self._connect_ip = ip_address

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._connect_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._real_hostname)


def _https_request_via_doh_ip(
    method: str,
    full_url: str,
    *,
    headers: dict[str, str],
    json_payload: dict[str, Any] | None,
    timeout: float = 8.0,
) -> _SimpleHttpResponse | None:
    parsed = urlparse(full_url)
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    ip = _resolve_host_via_doh(parsed.hostname, timeout=min(3.0, timeout))
    if not ip:
        return None

    req_path = parsed.path or "/"
    if parsed.query:
        req_path = f"{req_path}?{parsed.query}"
    req_headers = dict(headers)
    req_headers["Host"] = parsed.netloc
    body_bytes = json.dumps(json_payload, ensure_ascii=True).encode("utf-8") if json_payload is not None else None
    if body_bytes is not None:
        req_headers["Content-Length"] = str(len(body_bytes))

    conn = _SNIHTTPSConnection(ip, parsed.hostname, port=parsed.port or 443, timeout=timeout)
    try:
        conn.request(method, req_path, body=body_bytes, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read(2 * 1024 * 1024 + 1)
        resp_headers = {k: v for k, v in resp.getheaders()}
        return _SimpleHttpResponse(resp.status, resp_headers, raw)
    finally:
        conn.close()


def scrub_cloud_text(text: str) -> str:
    """Scrub secrets, WhatsApp URIs, phone numbers, OTP/auth codes, and Cookie/Auth headers."""
    out = redact_secrets(str(text or ""))
    out = _WHATSAPP_URI_RE.sub("[REDACTED:WHATSAPP_URI]", out)
    out = _HEADER_SECRET_RE.sub(r"\1[REDACTED:HEADER]", out)
    out = _AUTH_CODE_RE.sub(r"\1[REDACTED:AUTH_CODE]", out)
    out = _PHONE_E164_RE.sub("[REDACTED:PHONE]", out)
    out = _PHONE_10DIGIT_RE.sub("[REDACTED:PHONE]", out)
    return out


def scrub_cloud_payload(obj: Any) -> Any:
    """Recursively scrub strings inside any outbound JSON payload."""
    if isinstance(obj, str):
        return scrub_cloud_text(obj)
    if isinstance(obj, dict):
        return {str(k): scrub_cloud_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub_cloud_payload(v) for v in obj]
    return obj


class CloudBridgeClient:
    """Authenticated, circuit-broken HTTPS client for Jarvis Cloud Gateway."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        allowed_repo: str | None = None,
        requester: HttpRequester | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._base_url_override = base_url
        self._token_override = token
        self._repo_override = allowed_repo
        self._requester = requester or requests.request
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._cooldown_until = 0.0

    def _resolve_config(self) -> tuple[str, str, str]:
        raw_url = (
            self._base_url_override
            if self._base_url_override is not None
            else os.getenv("JARVIS_CLOUD_URL", "")
        )
        raw_tok = (
            self._token_override
            if self._token_override is not None
            else os.getenv("JARVIS_CLOUD_TOKEN", "")
        )
        raw_repo = (
            self._repo_override
            if self._repo_override is not None
            else os.getenv("JARVIS_ALLOWED_GITHUB_REPO", "")
        )
        return str(raw_url or "").strip().rstrip("/"), str(raw_tok or "").strip(), str(raw_repo or "").strip()

    def is_configured(self) -> bool:
        url, tok, _ = self._resolve_config()
        if not url or len(tok) < _MIN_CLOUD_TOKEN_LEN:
            return False
        parsed = urlparse(url)
        return parsed.scheme in {"https", "http"} and bool(parsed.netloc)

    def _is_circuit_open(self) -> bool:
        with self._lock:
            return self._clock() < self._cooldown_until

    def _record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._cooldown_until = 0.0

    def _record_failure(self) -> None:
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= _CIRCUIT_FAILURE_THRESHOLD:
                self._cooldown_until = self._clock() + _CIRCUIT_COOLDOWN_SECS

    def _call_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        read_timeout: float = 8.0,
        skip_scrub_keys: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        url, tok, _ = self._resolve_config()
        if not self.is_configured():
            return {
                "ok": False,
                "status": "disabled",
                "error": "Cloud bridge is disabled (JARVIS_CLOUD_URL / JARVIS_CLOUD_TOKEN not configured).",
            }

        parsed = urlparse(url)
        if parsed.scheme != "https" and parsed.hostname not in {"127.0.0.1", "localhost"}:
            return {
                "ok": False,
                "status": "blocked",
                "error": "Refusing non-HTTPS remote JARVIS_CLOUD_URL.",
            }

        if self._is_circuit_open():
            return {
                "ok": False,
                "status": "circuit_open",
                "error": "Cloud gateway circuit breaker is open (cooldown active); using local fallback.",
            }

        safe_payload: dict[str, Any] | None = None
        if payload is not None:
            safe_payload = {}
            for k, v in payload.items():
                if k in skip_scrub_keys:
                    safe_payload[str(k)] = v
                else:
                    safe_payload[str(k)] = scrub_cloud_payload(v)

        headers = {
            "Authorization": f"Bearer {tok}",
            "Accept": "application/json",
        }
        if safe_payload is not None:
            headers["Content-Type"] = "application/json"

        try:
            resp = self._requester(
                method,
                f"{url}{path}",
                headers=headers,
                json=safe_payload,
                timeout=(2.5, float(read_timeout)),
                allow_redirects=False,
            )
        except Exception as exc:
            err_str = str(exc)
            # If local ISP DNS fails to resolve *.app.github.dev, retry once via TLS-verified DoH
            if (
                self._requester is requests.request
                and ("NameResolutionError" in err_str or "getaddrinfo failed" in err_str)
            ):
                try:
                    doh_resp = _https_request_via_doh_ip(
                        method,
                        f"{url}{path}",
                        headers=headers,
                        json_payload=safe_payload,
                        timeout=float(read_timeout),
                    )
                    if doh_resp is not None:
                        resp = doh_resp
                    else:
                        raise exc
                except Exception as doh_exc:
                    self._record_failure()
                    return {
                        "ok": False,
                        "status": "unreachable",
                        "error": f"Cloud gateway unreachable: {scrub_cloud_text(str(doh_exc))[:160]}",
                    }
            else:
                self._record_failure()
                return {
                    "ok": False,
                    "status": "unreachable",
                    "error": f"Cloud gateway unreachable: {scrub_cloud_text(str(exc))[:160]}",
                }

        status_code = int(getattr(resp, "status_code", 0) or 0)
        ctype = str((getattr(resp, "headers", {}) or {}).get("Content-Type") or "").lower()
        if status_code in {301, 302, 303, 307, 308} or "text/html" in ctype:
            self._record_failure()
            return {
                "ok": False,
                "status": "redirect_blocked",
                "error": "Cloud gateway returned an HTML/login redirect (Codespace may be asleep or private).",
            }

        if status_code >= 500:
            self._record_failure()
            return {"ok": False, "status": "server_error", "error": f"Cloud gateway HTTP {status_code}."}

        if "application/json" not in ctype:
            self._record_failure()
            return {"ok": False, "status": "invalid_content_type", "error": "Cloud gateway returned non-JSON response."}

        try:
            data = resp.json()
        except ValueError:
            self._record_failure()
            return {"ok": False, "status": "invalid_json", "error": "Cloud gateway returned malformed JSON."}

        if not isinstance(data, dict):
            self._record_failure()
            return {"ok": False, "status": "invalid_json", "error": "Cloud gateway JSON must be an object."}

        self._record_success()
        if status_code >= 400:
            data.setdefault("ok", False)
            data.setdefault("http_status", status_code)
        return data

    def cloud_health(self) -> dict[str, Any]:
        return self._call_json("GET", "/health", read_timeout=4.0)

    def cloud_brain_query(self, query: str) -> dict[str, Any]:
        """Read-only advisory query to optional Cloud Letta (never mutates local memory.db)."""
        cleaned = str(query or "").strip()
        if not cleaned:
            return {"ok": False, "status": "invalid", "error": "Query cannot be empty."}
        res = self._call_json("POST", "/v1/brain/query", {"query": cleaned}, read_timeout=6.0)
        if res.get("ok"):
            res["read_only"] = True
            res["origin"] = "cloud"
        return res

    def cloud_coder_propose(self, goal: str, *, context: str = "") -> dict[str, Any]:
        """Queue a GitHub PR proposal on a jarvis-cloud/* branch (never pushes main)."""
        cleaned = str(goal or "").strip()
        if not cleaned:
            return {"ok": False, "status": "invalid", "error": "Goal cannot be empty."}
        _, _, repo = self._resolve_config()
        body: dict[str, Any] = {"goal": cleaned, "context": context}
        if repo:
            body["repo"] = repo
        return self._call_json("POST", "/v1/coder/propose", body, read_timeout=10.0)

    def cloud_coder_job(self, job_id: str) -> dict[str, Any]:
        """Poll status of an asynchronous cloud Aider coding job (PR URL + test scorecard)."""
        jid = str(job_id or "").strip()
        if not jid or not re.match(r"^[A-Za-z0-9_-]{4,40}$", jid):
            return {"ok": False, "status": "invalid", "error": "Invalid cloud job ID."}
        return self._call_json("GET", f"/v1/coder/jobs/{jid}", read_timeout=6.0)

    def cloud_coder_merge(
        self,
        pr_id: int | str,
        *,
        confirm: bool = False,
        approval_token: str = "",
    ) -> dict[str, Any]:
        """Authorize a cloud GitHub PR merge ONLY with confirm=True + single-use approval_token."""
        raw_pr = str(pr_id or "").strip()
        if not raw_pr.isdigit():
            return {"ok": False, "status": "invalid", "error": "PR ID must be a positive integer."}
        if not confirm or len(str(approval_token or "").strip()) < 16:
            return {
                "ok": False,
                "status": "confirmation_required",
                "error": (
                    f"CONFIRMATION REQUIRED: Merging cloud PR #{raw_pr} requires explicit confirm=True "
                    "and a server-verified single-use approval_token."
                ),
            }
        _, _, repo = self._resolve_config()
        body: dict[str, Any] = {"pr_id": int(raw_pr), "approval_token": approval_token.strip()}
        if repo:
            body["repo"] = repo
        return self._call_json(
            "POST",
            "/v1/coder/merge",
            body,
            read_timeout=10.0,
            skip_scrub_keys=frozenset({"approval_token"}),
        )

    def cloud_omniparser_locate(
        self,
        target: str,
        screenshot_bytes: bytes,
        *,
        active_window: dict[str, str] | None = None,
        window_reader: Callable[[], dict[str, str]] | None = None,
        gpu_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Opt-in offline/batch or external GPU OmniParser adapter (never used in live voice turns)."""
        use_gpu = (
            bool(gpu_enabled)
            if gpu_enabled is not None
            else str(os.getenv("JARVIS_CLOUD_VISION_GPU", "false")).strip().lower() in {"1", "true", "yes", "on"}
        )
        if not use_gpu:
            return {
                "ok": False,
                "status": "disabled",
                "error": "Cloud OmniParser requires an external GPU host (set JARVIS_CLOUD_VISION_GPU=true).",
            }

        win_info = active_window if active_window is not None else (window_reader or get_active_window_info)()
        if _is_sensitive_screen_context(win_info or {}):
            return {
                "ok": False,
                "status": "blocked_sensitive_window",
                "error": "Blocked screenshot upload: active window appears sensitive (password/banking/private/.env).",
            }

        if not screenshot_bytes:
            return {"ok": False, "status": "invalid", "error": "Screenshot bytes cannot be empty."}

        b64_img = base64.b64encode(screenshot_bytes).decode("ascii")
        return self._call_json(
            "POST",
            "/v1/vision/parse",
            {"target": str(target or "").strip(), "image_b64": b64_img},
            read_timeout=12.0,
            skip_scrub_keys=frozenset({"image_b64"}),
        )
