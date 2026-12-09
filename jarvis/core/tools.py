from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from elevenlabs.conversational_ai.conversation import ClientTools

from jarvis.core.audio_cues import play_action_chime
from jarvis.pc.cursor_control import screen_cursor as run_screen_cursor
from jarvis.integrations.google_calendar import (
    create_calendar_event,
    delete_calendar_event as cal_delete_event,
    list_calendar_events,
    reschedule_calendar_event as cal_reschedule_event,
)
from jarvis.integrations.google_tasks import (
    add_google_task,
    complete_google_task,
    list_google_tasks,
)
from jarvis.integrations.live_info import fetch_weather, gemini_web_search
from jarvis.core.memory import JarvisMemory
from jarvis.pc.pc_control import (
    list_folder_files as pc_list_folder_files,
    open_app as pc_open_app,
    open_folder as pc_open_folder,
    open_website as pc_open_website,
    pc_control as run_pc_control,
)
from jarvis.core.trace import TraceLogger, is_dry_run_enabled
from jarvis.pc.vision_tools import (
    ask_screen as vision_ask_screen,
    debug_clipboard as vision_debug_clipboard,
    read_clipboard as vision_read_clipboard,
)

VALID_MODES = frozenset({"daily", "pc", "all"})
PC_PREF_PREFIXES = ("app.", "folder.", "site.", "coding_")
_CHIME_SKIP_PREFIXES = (
    "sorry, i ran into an error",
    "[dry run]",
    "confirmation required",
    "blocked",
    "i couldn't",
    "could not",
    "please",
    "unknown",
    "invalid",
    "aborted",
    "unsupported",
)


def _should_play_action_chime(
    *,
    name: str,
    domain: str,
    params: dict[str, Any],
    result: str,
    dry_run: bool,
) -> bool:
    """Return True only when a live PC-domain tool executes an action without error or gate block."""
    if domain != "pc" or dry_run:
        return False
    if name == "pc_control":
        action = str(params.get("action", "")).strip().lower()
        if action in {"status", "system_status", "get_system_status"}:
            return False
    if name == "open_folder" and _safe_bool(params.get("list_only"), default=False):
        return False
    stripped = (result or "").strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    if lowered.startswith(_CHIME_SKIP_PREFIXES):
        return False
    if "confirm=true" in lowered or "is not on the allowlist" in lowered:
        return False
    return True


def _safe_int(value: Any, default: int | None) -> int | None:
    """Safely coerce an LLM-supplied numeric parameter, returning `default` on blank/invalid input."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(float(text))
    except ValueError:
        return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    """Safely coerce an LLM-supplied boolean confirmation flag."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in {"1", "true", "yes", "confirm"}:
            return True
        if cleaned in {"0", "false", "no", ""}:
            return False
        return default
    return bool(value)


def create_client_tools(
    memory: JarvisMemory,
    trace_logger: TraceLogger | None = None,
    dry_run: bool | None = None,
    mode: str = "all",
    text_mode: bool = False,
    on_tool_start: Callable[[str], None] | None = None,
    on_tool_end: Callable[[str], None] | None = None,
) -> ClientTools:
    """Create and register local ElevenLabs ClientTools for the given profile mode ('daily', 'pc', or 'all')."""
    normalized_mode = mode.strip().lower()
    if normalized_mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}. Expected one of: {', '.join(sorted(VALID_MODES))}.")

    client_tools = ClientTools()
    effective_dry_run = is_dry_run_enabled() if dry_run is None else dry_run

    def _register(
        name: str,
        fn: Callable[[dict[str, Any]], str],
        *,
        domain: str = "daily",
    ) -> None:
        if normalized_mode != "all" and domain not in {normalized_mode, "shared"}:
            return

        def wrapped(parameters: dict[str, Any]) -> str:
            params = dict(parameters or {})
            if on_tool_start is not None:
                try:
                    on_tool_start(name)
                except Exception:
                    pass
            succeeded = True
            try:
                try:
                    result = fn(params)
                except Exception as exc:
                    succeeded = False
                    result = f"Sorry, I ran into an error while running {name}: {exc}"
                    print(f"[Tool error] {name}: {exc}")
                if (
                    succeeded
                    and not text_mode
                    and _should_play_action_chime(
                        name=name,
                        domain=domain,
                        params=params,
                        result=result,
                        dry_run=effective_dry_run,
                    )
                ):
                    play_action_chime(dry_run=effective_dry_run, text_mode=text_mode)
                if trace_logger is not None:
                    trace_logger.log_tool(
                        tool=name,
                        args=params,
                        output=result,
                        dry_run=effective_dry_run,
                        mode=normalized_mode,
                    )
                return result
            finally:
                if on_tool_end is not None:
                    try:
                        on_tool_end(name)
                    except Exception:
                        pass

        client_tools.register(name, wrapped)

    def save_note(parameters: dict[str, Any]) -> str:
        content = str(parameters.get("content", "")).strip()
        durability = str(parameters.get("durability", "durable")).strip() or "durable"
        print(f"[Tool] save_note(content={content!r}, durability={durability!r})")
        if not content:
            return "Could not save note because content was empty."
        note = memory.save_note(content, durability=durability)
        return f"Saved note #{note['id']} ({note['durability']}): {note['content']}"

    def get_notes(parameters: dict[str, Any]) -> str:
        query = str(parameters.get("query", "")).strip()
        print(f"[Tool] get_notes(query={query!r})")
        notes = memory.get_notes(query=query)
        if not notes:
            if query:
                return f"No saved notes matched '{query}'."
            return "You have no saved notes yet."
        formatted = "; ".join(f"#{n['id']}: {n['content']}" for n in notes)
        return f"Saved notes: {formatted}"

    def delete_note(parameters: dict[str, Any]) -> str:
        query = str(parameters.get("query", "")).strip()
        print(f"[Tool] delete_note(query={query!r})")
        if not query:
            return "Please tell me which note ID or keyword you want to delete."
        removed = memory.delete_note(query)
        if removed is None:
            return f"No saved note matched '{query}'."
        return f"Deleted note #{removed['id']}: {removed['content']}"

    def add_task(parameters: dict[str, Any]) -> str:
        title = str(parameters.get("title", "")).strip()
        due_time = str(parameters.get("due_time", "")).strip()
        print(f"[Tool] add_task(title={title!r}, due_time={due_time!r})")
        if not title:
            return "Could not add task because title was empty."
        try:
            return add_google_task(title=title, due_time=due_time)
        except Exception as exc:
            print(f"[Google Tasks fallback] add_task: {exc}")
            task = memory.add_task(title=title, due_time=due_time)
            if task["due_time"]:
                return f"Added task '{task['title']}' scheduled for {task['due_time']} (saved locally)."
            return f"Added task '{task['title']}' (saved locally)."

    def complete_task(parameters: dict[str, Any]) -> str:
        title = str(parameters.get("title", "")).strip()
        print(f"[Tool] complete_task(title={title!r})")
        if not title:
            return "Please provide the task title to complete."
        try:
            gt_result = complete_google_task(title=title)
            if gt_result.startswith("Marked "):
                memory.complete_task(title)
                return gt_result
        except Exception as exc:
            print(f"[Google Tasks fallback] complete_task: {exc}")
        completed = memory.complete_task(title)
        if completed is None:
            return f"No pending task matched '{title}'."
        return f"Marked task '{completed['title']}' as completed."

    def get_schedule(parameters: dict[str, Any]) -> str:
        print("[Tool] get_schedule()")
        parts: list[str] = []
        try:
            g_tasks = list_google_tasks(include_completed=False)
            if g_tasks:
                formatted_gt = "; ".join(str(t.get("title", "")) for t in g_tasks if t.get("title"))
                parts.append(f"Google Tasks: {formatted_gt}")
        except Exception as exc:
            print(f"[Google Tasks fallback] get_schedule: {exc}")

        local_tasks = memory.get_tasks(include_done=False)
        if local_tasks:
            formatted_local = "; ".join(
                f"{t['title']} at {t['due_time']}" if t.get("due_time") else t["title"]
                for t in local_tasks
            )
            parts.append(f"Pending tasks: {formatted_local}")

        if not parts:
            return "Your schedule is clear. No pending tasks."
        return " | ".join(parts)

    def set_preference(parameters: dict[str, Any]) -> str:
        key = str(parameters.get("key", "")).strip()
        value = str(parameters.get("value", "")).strip()
        print(f"[Tool] set_preference(key={key!r}, value={value!r}, mode={normalized_mode!r})")
        if not key:
            return "Could not save preference because key was empty."
        if normalized_mode == "daily" and key.lower().startswith(PC_PREF_PREFIXES):
            return (
                f"Modifying PC shortcut preference '{key}' is blocked in daily mode for security. "
                "Switch to --mode pc to update PC shortcuts."
            )
        memory.set_preference(key, value)
        return f"Saved preference {key} = {value}."

    def get_current_time(parameters: dict[str, Any]) -> str:
        print("[Tool] get_current_time()")
        now = datetime.now()
        return now.strftime("It is %A, %B %d, %Y at %I:%M %p.")

    def get_weather(parameters: dict[str, Any]) -> str:
        city = str(parameters.get("city", "")).strip()
        if not city:
            city = memory.get_preference("city", "").strip()
        print(f"[Tool] get_weather(city={city!r})")
        return fetch_weather(city)

    def web_search(parameters: dict[str, Any]) -> str:
        query = str(parameters.get("query", "")).strip()
        mode = str(parameters.get("mode", "quick")).strip().lower() or "quick"
        print(f"[Tool] web_search(query={query!r}, mode={mode!r})")
        answer, sources = (
            gemini_web_search(query, mode=mode) if mode != "quick" else gemini_web_search(query)
        )
        print("\n--- Web Search Result ---")
        print(answer)
        if sources:
            print("Sources:")
            for title, url in sources[:5]:
                print(f"  - {title}: {url}")
        print("-------------------------\n")
        return answer

    def add_calendar_event(parameters: dict[str, Any]) -> str:
        title = str(parameters.get("title", "")).strip()
        start_time = str(parameters.get("start_time", "")).strip()
        duration_minutes = _safe_int(parameters.get("duration_minutes"), 30) or 30
        reminder_val = _safe_int(parameters.get("reminder_minutes"), 10)
        reminder_minutes = 10 if reminder_val is None else reminder_val
        description = str(parameters.get("description", "")).strip()
        print(
            f"[Tool] add_calendar_event(title={title!r}, start_time={start_time!r}, "
            f"reminder_minutes={reminder_minutes})"
        )
        return create_calendar_event(
            title=title,
            start_time=start_time,
            duration_minutes=duration_minutes,
            reminder_minutes=reminder_minutes,
            description=description,
        )

    def get_calendar_events(parameters: dict[str, Any]) -> str:
        days_ahead = _safe_int(parameters.get("days_ahead"), 7) or 7
        print(f"[Tool] get_calendar_events(days_ahead={days_ahead})")
        return list_calendar_events(days_ahead=days_ahead)

    def reschedule_calendar_event(parameters: dict[str, Any]) -> str:
        title = str(parameters.get("title", "")).strip()
        new_start_time = str(parameters.get("new_start_time", "")).strip()
        duration_minutes = _safe_int(parameters.get("duration_minutes"), None)
        print(
            f"[Tool] reschedule_calendar_event(title={title!r}, "
            f"new_start_time={new_start_time!r}, duration_minutes={duration_minutes})"
        )
        return cal_reschedule_event(
            title=title,
            new_start_time=new_start_time,
            duration_minutes=duration_minutes,
        )

    def delete_calendar_event(parameters: dict[str, Any]) -> str:
        title = str(parameters.get("title", "")).strip()
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        print(f"[Tool] delete_calendar_event(title={title!r}, confirm={confirm})")
        return cal_delete_event(title=title, confirm=confirm)

    def open_app(parameters: dict[str, Any]) -> str:
        app_name = str(parameters.get("app_name", "") or parameters.get("name", "")).strip()
        print(f"[Tool] open_app(app_name={app_name!r}, dry_run={effective_dry_run})")
        return pc_open_app(app_name=app_name, memory=memory, dry_run=effective_dry_run)

    def open_folder(parameters: dict[str, Any]) -> str:
        folder_name = str(parameters.get("folder_name", "") or parameters.get("name", "")).strip()
        list_only = _safe_bool(parameters.get("list_only"), default=False)
        print(f"[Tool] open_folder(folder_name={folder_name!r}, list_only={list_only}, dry_run={effective_dry_run})")
        if list_only:
            return pc_list_folder_files(folder_name=folder_name, memory=memory)
        return pc_open_folder(folder_name=folder_name, memory=memory, dry_run=effective_dry_run)

    def open_website(parameters: dict[str, Any]) -> str:
        site_name = str(parameters.get("site_name", "") or parameters.get("name", "")).strip()
        query = str(parameters.get("query", "")).strip()
        autoplay = _safe_bool(parameters.get("autoplay"), default=False)
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        print(
            f"[Tool] open_website(site_name={site_name!r}, query={query!r}, "
            f"autoplay={autoplay}, confirm={confirm}, dry_run={effective_dry_run})"
        )
        return pc_open_website(
            site_name=site_name,
            memory=memory,
            query=query,
            autoplay=autoplay,
            confirm=confirm,
            dry_run=effective_dry_run,
        )

    def pc_control(parameters: dict[str, Any]) -> str:
        action = str(parameters.get("action", "")).strip()
        level = _safe_int(parameters.get("level"), None)
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        print(
            f"[Tool] pc_control(action={action!r}, level={level}, "
            f"confirm={confirm}, dry_run={effective_dry_run})"
        )
        return run_pc_control(
            action=action,
            level=level,
            confirm=confirm,
            memory=memory,
            dry_run=effective_dry_run,
        )

    def read_clipboard(parameters: dict[str, Any]) -> str:
        debug = _safe_bool(parameters.get("debug"), default=False)
        question = str(parameters.get("question", "")).strip()
        print(f"[Tool] read_clipboard(debug={debug}, question={question!r})")
        if debug or question:
            return vision_debug_clipboard(question=question)
        return vision_read_clipboard()

    def ask_screen(parameters: dict[str, Any]) -> str:
        question = str(parameters.get("question", "")).strip() or "What is on my screen?"
        print(f"[Tool] ask_screen(question={question!r}, dry_run={effective_dry_run})")
        result = vision_ask_screen(question=question, dry_run=effective_dry_run)
        if trace_logger is not None and (
            "couldn't analyze" in result.lower() or "couldn't capture" in result.lower()
        ):
            trace_logger.log("vision_error", tool="ask_screen", error=result)
        return result

    def screen_cursor(parameters: dict[str, Any]) -> str:
        target = str(parameters.get("target", "")).strip()
        action = str(parameters.get("action", "click") or "click").strip() or "click"
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        print(
            f"[Tool] screen_cursor(target={target!r}, action={action!r}, "
            f"confirm={confirm}, dry_run={effective_dry_run})"
        )
        return run_screen_cursor(
            target=target,
            action=action,
            confirm=confirm,
            dry_run=effective_dry_run,
            trace_logger=trace_logger,
        )

    _register("save_note", save_note, domain="daily")
    _register("get_notes", get_notes, domain="daily")
    _register("delete_note", delete_note, domain="daily")
    _register("add_task", add_task, domain="daily")
    _register("complete_task", complete_task, domain="daily")
    _register("get_schedule", get_schedule, domain="daily")
    _register("set_preference", set_preference, domain="shared")
    _register("get_current_time", get_current_time, domain="shared")
    _register("get_weather", get_weather, domain="daily")
    _register("web_search", web_search, domain="daily")
    _register("add_calendar_event", add_calendar_event, domain="daily")
    _register("get_calendar_events", get_calendar_events, domain="daily")
    _register("reschedule_calendar_event", reschedule_calendar_event, domain="daily")
    _register("delete_calendar_event", delete_calendar_event, domain="daily")
    _register("open_app", open_app, domain="pc")
    _register("open_folder", open_folder, domain="pc")
    _register("open_website", open_website, domain="pc")
    _register("pc_control", pc_control, domain="pc")
    _register("read_clipboard", read_clipboard, domain="pc")
    _register("ask_screen", ask_screen, domain="pc")
    _register("screen_cursor", screen_cursor, domain="pc")

    return client_tools
