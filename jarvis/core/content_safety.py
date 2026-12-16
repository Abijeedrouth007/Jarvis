"""External message content-safety filter for Jarvis.

Ensures Jarvis NEVER repeats vulgar, profane, or abusive language from incoming
emails, messages, or notifications (English, Hindi, Marathi). Instead, it replaces
vulgar content with a calm tone summary (e.g. 'It seems he is angry.').
"""

from __future__ import annotations

import re

# Word-boundary patterns for vulgar / profane / abusive terms (English, Hindi, Marathi).
# Deliberately anchored with word boundaries to avoid false positives on normal words.
_PROFANITY_PATTERNS: tuple[re.Pattern[str], ...] = (
    # English profanity & severe insults
    re.compile(
        r"\b(?:"
        r"f+u+c+k+(?:ing|ed|er|ers|s|off)?|"
        r"f\*+k(?:ing|ed|er)?|"
        r"s+h+i+t+(?:ty|ting|s)?|"
        r"b+i+t+c+h+(?:es|ing|y)?|"
        r"a+s+s+h+o+l+e+s?|"
        r"b+a+s+t+a+r+d+s?|"
        r"d+i+c+k+(?:head|s)?|"
        r"c+u+n+t+s?|"
        r"m+o+t+h+e+r+f+u+c+k+(?:er|ers|ing)?|"
        r"m+f+e+r+s?|"
        r"w+h+o+r+e+s?|"
        r"s+l+u+t+s?|"
        r"b+u+l+l+s+h+i+t+|"
        r"d+u+m+b+a+s+s+|"
        r"p+i+s+s+\s+off|"
        r"stfu|gtfo|wtf"
        r")\b",
        re.IGNORECASE,
    ),
    # Hindi / Marathi transliterated profanity
    re.compile(
        r"\b(?:"
        r"b+h+e+n+c+h+o+d+|b+e+h+e+n+c+h+o+d+|b+c+|"
        r"m+a+d+a+r+c+h+o+d+|m+c+|"
        r"c+h+u+t+i+y+a+|c+h+u+t+i+y+e+|c+h+u+t+|"
        r"b+h+o+s+d+i+k+e+|b+h+o+s+a+d+i+k+e+|b+h+o+s+d+a+|"
        r"g+a+a+n+d+u+|g+a+n+d+u+|g+a+a+n+d+|"
        r"h+a+r+a+m+i+|h+a+r+a+m+z+a+d+a+|h+a+r+a+m+k+h+o+r+|"
        r"k+a+m+i+n+a+|k+a+m+i+n+e+|k+u+t+t+a+|k+u+t+t+e+|"
        r"l+a+u+d+a+|l+a+v+d+a+|l+a+v+d+y+a+|l+o+d+a+|"
        r"r+a+n+d+i+|z+a+v+a+d+y+a+|z+a+v+a+|"
        r"a+a+i+z+a+v+a+d+y+a+|y+e+d+z+a+v+a+|m+a+d+a+r+j+a+a+t+|"
        r"s+a+a+l+a+|s+a+l+e+|u+l+l+u+\s+k+a+\s+p+a+t+h+a+"
        r")\b",
        re.IGNORECASE,
    ),
    # Devanagari Hindi / Marathi vulgar terms
    re.compile(
        r"(?:बहनचोद|भेनचोद|मादरचोद|चूतिया|चुटिया|भोसडीके|गांडू|हरामी|हरामखोर|लवडा|लवड्या|झवाड्या|आईझवाड्या|रांडी)",
    ),
)


def contains_profanity(text: str) -> bool:
    """Return True if text contains vulgar, profane, or abusive language."""
    raw = str(text or "").strip()
    if not raw:
        return False
    return any(pat.search(raw) for pat in _PROFANITY_PATTERNS)


def sanitize_external_message(text: str, *, sender: str = "") -> str:
    """Return clean text if safe; replace vulgar/abusive messages with a calm tone summary."""
    raw = " ".join(str(text or "").split()).strip()
    if not raw:
        return ""
    if contains_profanity(raw):
        who = sender.strip()
        if who:
            return f"Message from {who}: it seems he is angry (strong language omitted)."
        return "It seems he is angry (strong language omitted)."
    return raw


__all__ = ["contains_profanity", "sanitize_external_message"]
