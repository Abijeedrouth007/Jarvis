from __future__ import annotations

import re
from typing import Any

# Deterministic tinyredact-style secret & credential scrubbing patterns.
# Designed to prevent API keys, OAuth tokens, and private credentials from leaking
# into outbound LLM prompts, SQLite task plans, or trace.jsonl logs.

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # OpenAI / ElevenLabs / Anthropic / generic sk_ or sk- keys
    (re.compile(r"\bsk[-_](?:live|test|proj|ant|api)?[-_]?[A-Za-z0-9_-]{16,}\b"), "[REDACTED:API_KEY]"),
    # Google API keys (AIza...)
    (re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"), "[REDACTED:GOOGLE_KEY]"),
    # Groq keys (gsk_...)
    (re.compile(r"\bgsk_[A-Za-z0-9_-]{20,}\b"), "[REDACTED:GROQ_KEY]"),
    # NVIDIA NIM keys (nvapi-...)
    (re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}\b"), "[REDACTED:NVIDIA_KEY]"),
    # OpenRouter keys (sk-or-v1-...)
    (re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{20,}\b"), "[REDACTED:OPENROUTER_KEY]"),
    # GitHub personal access tokens / fine-grained tokens
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED:GITHUB_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED:GITHUB_TOKEN]"),
    # Telegram bot tokens (e.g., 123456789:AAH...)
    (re.compile(r"\b\d{7,12}:AA[A-Za-z0-9_-]{25,}\b"), "[REDACTED:TELEGRAM_TOKEN]"),
    # Google OAuth tokens (ya29.... access tokens & 1//... refresh tokens)
    (re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}\b"), "[REDACTED:OAUTH_TOKEN]"),
    (re.compile(r"\b1//[A-Za-z0-9._-]{20,}\b"), "[REDACTED:OAUTH_REFRESH_TOKEN]"),
    # AWS access key IDs
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:AWS_KEY]"),
    # Slack tokens
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED:SLACK_TOKEN]"),
    # Stripe restricted/publishable live/test keys
    (re.compile(r"\b(?:rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b"), "[REDACTED:STRIPE_KEY]"),
    # Hugging Face tokens
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"), "[REDACTED:HF_TOKEN]"),
    # JWTs (three base64url segments starting with eyJ)
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED:JWT]"),
    # Bearer / Basic Authorization header values
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1[REDACTED:BEARER]"),
    (re.compile(r"(?i)(Basic\s+)[A-Za-z0-9+/=]{12,}"), r"\1[REDACTED:BASIC_AUTH]"),
    # Credentials embedded in URLs (https://user:pass@host)
    (re.compile(r"(?i)(https?://)([^:@/\s]+):([^@/\s]+)@"), r"\1[REDACTED:URL_CRED]@"),
    # PEM private key blocks
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED:PRIVATE_KEY]",
    ),
    # Key=value env-style secret assignments (e.g., ZAI_API_KEY=..., password=..., api_key: ...)
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|PASSWORD|PASSWD|ACCESS_TOKEN|REFRESH_TOKEN|BOT_TOKEN|PRIVATE_KEY)[A-Z0-9_]*)\s*([:=])\s*(['\"]?)([^\s'\",;}{]{8,})\3"
        ),
        r"\1\2\3[REDACTED:SECRET]\3",
    ),
)

_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "bot_token",
        "private_key",
        "x-goog-api-key",
        "x-jarvis-token",
    }
)


_SENSITIVE_KEY_SUBSTRINGS = (
    "api_key",
    "apikey",
    "authorization",
    "password",
    "passwd",
    "secret",
    "token",
    "private_key",
)

_PII_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # SSN (XXX-XX-XXXX)
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED:SSN]"),
    # Credit/debit card numbers (13-19 digits with optional spaces/dashes)
    (re.compile(r"\b(?:\d[ -]*?){13,19}\b"), "[REDACTED:CARD]"),
    # Email addresses
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED:EMAIL]"),
)


def _is_sensitive_field_name(key: Any) -> bool:
    key_lower = str(key).strip().lower()
    if key_lower in _SENSITIVE_FIELD_NAMES:
        return True
    return any(sub in key_lower for sub in _SENSITIVE_KEY_SUBSTRINGS)


def redact_secrets(text: str) -> str:
    """Scrub known API keys, OAuth tokens, JWTs, private keys, and secret assignments from text."""
    if not text:
        return text
    cleaned = str(text)
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def redact_pii(text: str) -> str:
    """Scrub secrets plus common PII (SSNs, payment cards, email addresses) from text."""
    if not text:
        return text
    cleaned = redact_secrets(text)
    for pattern, replacement in _PII_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def redact_structure(value: Any, *, _depth: int = 0) -> Any:
    """Recursively redact secrets inside dicts, lists, tuples, and strings."""
    if _depth > 12:
        return "[REDACTED:DEPTH_LIMIT]"
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for k, v in value.items():
            if _is_sensitive_field_name(k) and v not in (None, "", [], {}):
                redacted[k] = "[REDACTED:FIELD]"
            else:
                redacted[k] = redact_structure(v, _depth=_depth + 1)
        return redacted
    if isinstance(value, list):
        return [redact_structure(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_structure(item, _depth=_depth + 1) for item in value)
    return value


def contains_secret(text: str) -> bool:
    """Return True if text matches any known secret/credential pattern."""
    if not text:
        return False
    return redact_secrets(text) != str(text)
