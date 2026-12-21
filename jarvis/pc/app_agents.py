"""microsoft/UFO-inspired lightweight per-app AppAgent strategy router.

Maps natural UI intents inside common Windows apps (Chrome/Edge, WhatsApp, VS Code,
File Explorer) to fast, reliable native keyboard/UIA strategies BEFORE falling back
to generic visual clicking. Zero external packages or extra COM threads.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AppAgentSuggestion:
    app_hint: str
    strategy: str  # "shortcut" | "uia_hint"
    value: str
    reason: str


_BROWSER_INTENTS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("new tab", "open tab"), "new_tab", "Use browser Ctrl+T shortcut"),
    (("close tab",), "close_tab", "Use browser Ctrl+W shortcut"),
    (("address bar", "url bar", "search bar", "omnibox"), "address_bar", "Use browser Ctrl+L shortcut"),
    (("refresh", "reload"), "refresh", "Use browser Ctrl+R shortcut"),
    (("find", "search page"), "find", "Use browser Ctrl+F shortcut"),
)

_WHATSAPP_INTENTS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("send button", "send message", "send icon"), "WhatsApp Send message button", "Target WhatsApp Send UIA control"),
    (("message box", "type a message", "chat input", "reply box"), "Type a message", "Target WhatsApp message composer"),
    (("search chat", "search contact", "search bar"), "Search or start new chat", "Target WhatsApp chat search box"),
)

_VSCODE_INTENTS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("find", "search"), "find", "Use VS Code Ctrl+F shortcut"),
    (("select all",), "select_all", "Use VS Code Ctrl+A shortcut"),
    (("save",), "save", "Use VS Code Ctrl+S shortcut"),
    (("undo",), "undo", "Use VS Code Ctrl+Z shortcut"),
)

_EXPLORER_INTENTS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("address bar", "path bar"), "address_bar", "Use Explorer Ctrl+L shortcut"),
    (("select all",), "select_all", "Use Explorer Ctrl+A shortcut"),
    (("refresh",), "refresh", "Use Explorer refresh shortcut"),
)


def resolve_app_agent_hint(app_hint: str, intent: str) -> AppAgentSuggestion | None:
    """Return a fast app-specific shortcut or refined UIA target hint when applicable."""
    norm_app = str(app_hint or "").strip().lower()
    norm_intent = " ".join(str(intent or "").strip().lower().split())
    if not norm_app or not norm_intent:
        return None

    if norm_app in {"chrome", "edge", "browser", "brave", "firefox"}:
        for phrases, shortcut_action, reason in _BROWSER_INTENTS:
            if any(p in norm_intent for p in phrases):
                return AppAgentSuggestion(app_hint=norm_app, strategy="shortcut", value=shortcut_action, reason=reason)

    if norm_app == "whatsapp":
        for phrases, uia_hint, reason in _WHATSAPP_INTENTS:
            if any(p in norm_intent for p in phrases):
                return AppAgentSuggestion(app_hint=norm_app, strategy="uia_hint", value=uia_hint, reason=reason)

    if norm_app in {"vscode", "code", "editor", "antigravity"}:
        for phrases, shortcut_action, reason in _VSCODE_INTENTS:
            if any(p in norm_intent for p in phrases):
                return AppAgentSuggestion(app_hint=norm_app, strategy="shortcut", value=shortcut_action, reason=reason)

    if norm_app in {"explorer", "file_explorer"}:
        for phrases, shortcut_action, reason in _EXPLORER_INTENTS:
            if any(p in norm_intent for p in phrases):
                return AppAgentSuggestion(app_hint=norm_app, strategy="shortcut", value=shortcut_action, reason=reason)

    return None
