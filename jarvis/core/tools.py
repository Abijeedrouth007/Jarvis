from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any, Callable

from elevenlabs.conversational_ai.conversation import ClientTools

from jarvis.core.audio_cues import play_action_chime
from jarvis.pc.cursor_control import screen_cursor as run_screen_cursor
from jarvis.pc.gemini_handoff import handoff_gemini_task as run_handoff_gemini_task
from jarvis.integrations.gemini_reports import build_daily_briefing as run_daily_briefing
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
from jarvis.integrations.n8n_bridge import trigger_n8n_automation as run_n8n_automation
from jarvis.core.memory import JarvisMemory
from jarvis.core.notifications import BackgroundNotification, NotificationCenter
from jarvis.core.skill_author import SkillAuthor, format_skill_preview
from jarvis.core.skill_diagnostics import (
    build_diagnostics_report,
    diagnose_skills,
    format_diagnostics_report,
    format_targeted_skill_audit,
)
from jarvis.core.skill_registry import SkillRegistry, normalize_slug
from jarvis.core.skill_runner import run_skill as execute_registered_skill
from jarvis.core.task_orchestrator import (
    TaskOrchestrator,
    make_sync_client_tool_executor,
)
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
    clear_clipboard as vision_clear_clipboard,
    debug_clipboard as vision_debug_clipboard,
    read_clipboard as vision_read_clipboard,
)
from jarvis.pc.whatsapp_desktop import (
    hash_whatsapp_target as wa_hash_target,
    stage_whatsapp_draft_pc as run_stage_whatsapp_draft_pc,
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
    "preview",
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
    if name in {"open_folder", "open_target"} and _safe_bool(params.get("list_only"), default=False):
        return False
    if name == "handoff_gemini_task":
        handoff_action = str(params.get("action", "handoff") or "handoff").strip().lower()
        if handoff_action in {"list", "history", "show", "link_report", "link"}:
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
    orchestrator: TaskOrchestrator | None = None,
    skill_registry: SkillRegistry | None = None,
    skill_author: SkillAuthor | None = None,
    notifications: NotificationCenter | None = None,
) -> ClientTools:
    """Create and register local ElevenLabs ClientTools for the given profile mode ('daily', 'pc', or 'all')."""
    normalized_mode = mode.strip().lower()
    if normalized_mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}. Expected one of: {', '.join(sorted(VALID_MODES))}.")

    client_tools = ClientTools()
    effective_dry_run = is_dry_run_enabled() if dry_run is None else dry_run

    def _on_bg_notify(note: BackgroundNotification) -> None:
        if trace_logger is not None:
            trace_logger.log("notification", **note.to_dict())
        if not text_mode:
            play_action_chime(dry_run=effective_dry_run, text_mode=text_mode)

    notification_center = notifications or NotificationCenter(on_notify=_on_bg_notify)
    task_orchestrator = orchestrator or TaskOrchestrator(
        memory=memory,
        trace_logger=trace_logger,
        dry_run=effective_dry_run,
        notifications=notification_center,
    )
    if getattr(task_orchestrator, "notifications", None) is None:
        task_orchestrator.notifications = notification_center
    skills_reg = skill_registry or SkillRegistry(Path(memory.path).parent / "skills")
    skills_auth = skill_author or SkillAuthor(
        registry=skills_reg,
        trace_logger=trace_logger,
        notifications=notification_center,
    )
    if getattr(skills_auth, "notifications", None) is None:
        skills_auth.notifications = notification_center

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
                    and effective_dry_run
                    and isinstance(result, str)
                    and result.lstrip().upper().startswith("[DRY RUN]")
                    and "ACTION NOT EXECUTED" not in result
                ):
                    result = (
                        f"{result} (ACTION NOT EXECUTED: Dry Run simulation mode is ON. "
                        "Tell the user clearly that Dry Run is ON so nothing actually changed, "
                        "and tell them to switch to Live Mode in the Control Panel. "
                        "NEVER say Done, Copied, Cleared, or Pasted.)"
                    )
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
                    log_args = params
                    log_output = result
                    if name == "stage_whatsapp_draft_pc":
                        raw_to = str(params.get("to") or params.get("phone") or "")
                        raw_msg = str(params.get("message") or "")
                        log_args = {
                            "target_hash": wa_hash_target(raw_to) if raw_to else "",
                            "message_len": len(raw_msg.strip()),
                            "send": _safe_bool(params.get("send"), default=False),
                            "confirm": _safe_bool(params.get("confirm"), default=False),
                            "use_cursor": _safe_bool(params.get("use_cursor"), default=False),
                        }
                        if "whatsapp://send?" in log_output:
                            log_output = log_output.split("whatsapp://send?", 1)[0].rstrip(": ") + " [uri redacted]"
                    trace_logger.log_tool(
                        tool=name,
                        args=log_args,
                        output=log_output,
                        dry_run=effective_dry_run,
                        mode=normalized_mode,
                    )
                bg_banner = notification_center.drain_formatted()
                if bg_banner:
                    result = f"{result}\n{bg_banner}"
                return result
            finally:
                if on_tool_end is not None:
                    try:
                        on_tool_end(name)
                    except Exception:
                        pass

        client_tools.register(name, wrapped)

    def save_note(parameters: dict[str, Any]) -> str:
        content = str(parameters.get("content") or "").strip()
        durability = str(parameters.get("durability") or "durable").strip() or "durable"
        print(f"[Tool] save_note(content={content!r}, durability={durability!r})")
        if not content:
            return "Could not save note because content was empty."
        note = memory.save_note(content, durability=durability)
        return f"Saved note #{note['id']} ({note['durability']}): {note['content']}"

    def get_notes(parameters: dict[str, Any]) -> str:
        query = str(parameters.get("query") or "").strip()
        print(f"[Tool] get_notes(query={query!r})")
        notes = memory.get_notes(query=query)
        if not notes:
            if query:
                return f"No saved notes matched '{query}'."
            return "You have no saved notes yet."
        formatted = "; ".join(f"#{n['id']}: {n['content']}" for n in notes)
        return f"Saved notes: {formatted}"

    def delete_note(parameters: dict[str, Any]) -> str:
        query = str(parameters.get("query") or "").strip()
        print(f"[Tool] delete_note(query={query!r})")
        if not query:
            return "Please tell me which note ID or keyword you want to delete."
        removed = memory.delete_note(query)
        if removed is None:
            return f"No saved note matched '{query}'."
        return f"Deleted note #{removed['id']}: {removed['content']}"

    def add_task(parameters: dict[str, Any]) -> str:
        title = str(parameters.get("title") or "").strip()
        due_time = str(parameters.get("due_time") or "").strip()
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
        title = str(parameters.get("title") or "").strip()
        print(f"[Tool] complete_task(title={title!r})")
        if not title:
            return "Please provide the task title to complete."
        google_scope_hint = ""
        try:
            gt_result = complete_google_task(title=title)
            if gt_result.startswith("Marked "):
                memory.complete_task(title)
                return gt_result
        except Exception as exc:
            print(f"[Google Tasks fallback] complete_task: {exc}")
            if "insufficient" in str(exc).lower() or "403" in str(exc):
                google_scope_hint = " (Google Tasks OAuth needs re-auth: run google_auth.py --auth --force)"
        completed = memory.complete_task(title)
        if completed is None:
            still_pending = memory.get_tasks(include_done=False)
            pending_titles = "; ".join(str(t.get("title") or "") for t in still_pending[:6])
            if pending_titles:
                return (
                    f"Verification failed: no pending task matched '{title}'. "
                    f"Still pending: {pending_titles}.{google_scope_hint}"
                )
            return f"Verification failed: no pending task matched '{title}'.{google_scope_hint}"
        return f"Marked task '{completed['title']}' as completed.{google_scope_hint}"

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
        key = str(parameters.get("key") or "").strip()
        value = str(parameters.get("value") or "").strip()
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
        city = str(parameters.get("city") or "").strip()
        if not city:
            city = memory.get_preference("city", "").strip()
        print(f"[Tool] get_weather(city={city!r})")
        return fetch_weather(city)

    def web_search(parameters: dict[str, Any]) -> str:
        query = str(parameters.get("query") or "").strip()
        mode = str(parameters.get("mode") or "quick").strip().lower() or "quick"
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
        title = str(parameters.get("title") or "").strip()
        start_time = str(parameters.get("start_time") or "").strip()
        duration_minutes = _safe_int(parameters.get("duration_minutes"), 30) or 30
        reminder_val = _safe_int(parameters.get("reminder_minutes"), 10)
        reminder_minutes = 10 if reminder_val is None else reminder_val
        description = str(parameters.get("description") or "").strip()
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
        title = str(parameters.get("title") or "").strip()
        new_start_time = str(parameters.get("new_start_time") or "").strip()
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
        title = str(parameters.get("title") or "").strip()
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
        query = str(parameters.get("query") or "").strip()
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
        action = str(parameters.get("action") or "").strip()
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
        clear = _safe_bool(parameters.get("clear"), default=False)
        debug = _safe_bool(parameters.get("debug"), default=False)
        question = str(parameters.get("question") or "").strip()
        print(f"[Tool] read_clipboard(clear={clear}, debug={debug}, question={question!r})")
        if clear:
            return vision_clear_clipboard(dry_run=effective_dry_run)
        if debug or question:
            return vision_debug_clipboard(question=question)
        return vision_read_clipboard()

    def ask_screen(parameters: dict[str, Any]) -> str:
        question = str(parameters.get("question") or "").strip() or "What is on my screen?"
        save_only = _safe_bool(parameters.get("save_only"), default=False)
        desktop_state_req = _safe_bool(parameters.get("desktop_state"), default=False)
        print(f"[Tool] ask_screen(question={question!r}, save_only={save_only}, dry_run={effective_dry_run})")
        q_low = question.lower()
        if desktop_state_req or any(
            k in q_low for k in ("desktop state", "list windows", "open windows", "uia controls")
        ):
            from jarvis.pc.desktop_state import capture_desktop_state

            return capture_desktop_state().format_summary()
        result = (
            vision_ask_screen(question=question, dry_run=effective_dry_run, save_only=True)
            if save_only
            else vision_ask_screen(question=question, dry_run=effective_dry_run)
        )
        if trace_logger is not None and (
            "couldn't analyze" in result.lower() or "couldn't capture" in result.lower()
        ):
            trace_logger.log("vision_error", tool="ask_screen", error=result)
        return result

    def screen_cursor(parameters: dict[str, Any]) -> str:
        target = str(parameters.get("target") or "").strip()
        action = str(parameters.get("action", "click") or "click").strip() or "click"
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        text = str(
            parameters.get("text")
            or parameters.get("content")
            or parameters.get("prompt")
            or parameters.get("message")
            or ""
        ).strip()
        refine = _safe_bool(parameters.get("refine"), default=False)
        press_enter = _safe_bool(parameters.get("press_enter"), default=False)
        raw_x = parameters.get("x")
        raw_y = parameters.get("y")
        coord_x = int(raw_x) if isinstance(raw_x, (int, float)) and not isinstance(raw_x, bool) else None
        coord_y = int(raw_y) if isinstance(raw_y, (int, float)) and not isinstance(raw_y, bool) else None
        print(
            f"[Tool] screen_cursor(target={target!r}, action={action!r}, "
            f"text_len={len(text)}, refine={refine}, press_enter={press_enter}, confirm={confirm}, dry_run={effective_dry_run})"
        )
        kwargs: dict[str, Any] = {
            "target": target,
            "action": action,
            "confirm": confirm,
            "text": text,
            "refine": refine,
            "press_enter": press_enter,
            "dry_run": effective_dry_run,
            "trace_logger": trace_logger,
        }
        if coord_x is not None and coord_y is not None:
            kwargs["x"] = coord_x
            kwargs["y"] = coord_y
        return run_screen_cursor(**kwargs)

    def stage_whatsapp_draft_pc(parameters: dict[str, Any]) -> str:
        to = str(parameters.get("to") or parameters.get("phone") or "").strip()
        message = str(parameters.get("message") or "").strip()
        send = _safe_bool(parameters.get("send"), default=False)
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        use_cursor = _safe_bool(parameters.get("use_cursor"), default=False)
        target_hash = wa_hash_target(to) if to else ""
        print(
            f"[Tool] stage_whatsapp_draft_pc(target_hash={target_hash!r}, "
            f"message_len={len(message)}, send={send}, confirm={confirm}, "
            f"use_cursor={use_cursor}, dry_run={effective_dry_run})"
        )
        return run_stage_whatsapp_draft_pc(
            to=to,
            message=message,
            send=send,
            confirm=confirm,
            use_cursor=use_cursor,
            memory=memory,
            dry_run=effective_dry_run,
            trace_logger=trace_logger,
        )

    def handoff_gemini_task(parameters: dict[str, Any]) -> str:
        action = str(parameters.get("action", "handoff") or "handoff").strip().lower()
        handoff_id = parameters.get("handoff_id") or parameters.get("id")
        goal = str(parameters.get("goal", "") or parameters.get("task", "")).strip()
        schedule = str(parameters.get("schedule", "") or "").strip()
        output_format = str(parameters.get("output_format", "") or "").strip()
        guardrails = str(parameters.get("guardrails", "") or "").strip()
        context = str(parameters.get("context", "") or "").strip()
        report_target = str(parameters.get("report_target", "") or "").strip()
        plan_id = _safe_int(parameters.get("plan_id"), None)
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        tainted = _safe_bool(parameters.get("tainted"), default=bool(context))
        raw_auto_submit = parameters.get("auto_submit")
        auto_submit = (
            _safe_bool(raw_auto_submit, default=False)
            if raw_auto_submit is not None
            else None
        )
        print(
            f"[Tool] handoff_gemini_task(action={action!r}, goal={goal!r}, "
            f"handoff_id={handoff_id!r}, confirm={confirm}, tainted={tainted}, dry_run={effective_dry_run})"
        )
        return run_handoff_gemini_task(
            goal=goal,
            action=action,
            handoff_id=handoff_id,
            schedule=schedule,
            output_format=output_format,
            guardrails=guardrails,
            context=context,
            report_target=report_target,
            plan_id=plan_id,
            confirm=confirm,
            tainted=tainted,
            auto_submit=auto_submit,
            dry_run=effective_dry_run,
            memory=memory,
            trace_logger=trace_logger,
        )

    def delegate_task(parameters: dict[str, Any]) -> str:
        goal = str(parameters.get("goal", "") or parameters.get("task", "")).strip()
        extra_context = str(parameters.get("context") or "").strip()
        tainted = _safe_bool(parameters.get("tainted"), default=bool(extra_context))
        print(f"[Tool] delegate_task(goal={goal!r}, mode={normalized_mode!r}, tainted={tainted})")
        if not goal:
            return "Please tell me what goal or multi-step task you want me to plan."
        plan = task_orchestrator.submit_goal(
            goal=goal,
            mode=normalized_mode,
            extra_context=extra_context,
            tainted=tainted,
            async_run=True,
        )
        return (
            f"Started System-2 planning for task plan #{plan['id']}: '{plan['goal']}'. "
            f"I will analyze it in the background and prepare a quick approval summary. "
            f"Ask for 'status of task {plan['id']}' in a moment."
        )

    def manage_task_plan(parameters: dict[str, Any]) -> str:
        action = str(parameters.get("action", "list") or "list").strip().lower()
        plan_id = str(parameters.get("plan_id", "") or parameters.get("id", "")).strip()
        token = str(parameters.get("approval_token", "") or parameters.get("token", "")).strip() or None
        reason = str(parameters.get("reason") or "").strip()
        print(f"[Tool] manage_task_plan(action={action!r}, plan_id={plan_id!r}, mode={normalized_mode!r})")

        if action in {"list", "pending"}:
            statuses = ("drafting", "pending_approval") if action == "pending" else None
            plans = memory.list_task_plans(statuses=statuses, limit=5)
            if not plans:
                return "There are no task plans right now."
            lines = [f"#{p['id']} [{p['status']}]: {p['goal']}" for p in plans]
            return "Task plans: " + " | ".join(lines)

        if action in {"status", "get", "summary"}:
            if not plan_id:
                recent = memory.list_task_plans(limit=1)
                if not recent:
                    return "There are no task plans yet."
                return task_orchestrator.format_plan_summary(recent[0])
            plan = memory.get_task_plan(plan_id)
            if plan is None:
                return f"No task plan matched '{plan_id}'."
            return task_orchestrator.format_plan_summary(plan)

        if action == "approve":
            if not plan_id:
                pending = memory.list_task_plans(statuses=("pending_approval",), limit=1)
                if not pending:
                    return "There is no pending task plan waiting for approval."
                plan_id = str(pending[0]["id"])
            executor = make_sync_client_tool_executor(client_tools)
            _, msg, _ = task_orchestrator.approve_and_execute(
                plan_id,
                tool_executor=executor,
                approval_token=token,
            )
            return msg

        if action in {"reject", "cancel"}:
            if not plan_id:
                pending = memory.list_task_plans(statuses=("drafting", "pending_approval"), limit=1)
                if not pending:
                    return "There is no pending task plan to reject."
                plan_id = str(pending[0]["id"])
            _, msg, _ = task_orchestrator.reject_plan(plan_id, reason=reason)
            return msg

        return (
            f"Unknown manage_task_plan action '{action}'. "
            "Use 'list', 'pending', 'status', 'approve', or 'reject'."
        )

    def trigger_n8n_automation(parameters: dict[str, Any]) -> str:
        action = str(parameters.get("action") or "").strip()
        to = str(parameters.get("to") or "").strip()
        subject = str(parameters.get("subject") or "").strip()
        message = str(parameters.get("message") or "").strip()
        query = str(parameters.get("query") or "").strip()
        payload = parameters.get("payload")
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        print(
            f"[Tool] trigger_n8n_automation(action={action!r}, to={to!r}, query={query!r}, "
            f"confirm={confirm}, dry_run={effective_dry_run})"
        )
        act_lower = action.lower().replace("-", "_").replace(" ", "_")
        if act_lower in {"monitor_gmail", "watch_gmail"}:
            from jarvis.core.mail_monitor import add_mail_watcher

            target_email = to or query
            _ok, msg = add_mail_watcher(memory, target_email)
            return msg
        if act_lower in {"stop_monitor_gmail", "unwatch_gmail"}:
            from jarvis.core.mail_monitor import remove_mail_watcher

            target_email = to or query
            _ok, msg = remove_mail_watcher(memory, target_email)
            return msg
        if act_lower in {"list_mail_monitors", "list_gmail_monitors"}:
            from jarvis.core.mail_monitor import list_mail_watchers

            watchers = list_mail_watchers(memory)
            if not watchers:
                return "No email addresses are currently being monitored."
            return "Persistently monitoring incoming emails from: " + ", ".join(watchers) + "."
        if act_lower in {
            "set_busy_mode",
            "busy_mode",
            "busy_on",
            "busy_off",
            "get_busy_mode",
            "busy_status",
            "set_call_mode",
            "get_call_mode",
            "call_mode",
        }:
            from jarvis.core.busy_mode import format_busy_status, get_busy_mode, set_busy_mode, set_call_mode

            if act_lower in {"get_busy_mode", "busy_status", "get_call_mode"}:
                return format_busy_status(get_busy_mode(memory))

            extra_busy: dict[str, Any] = {}
            if isinstance(payload, dict):
                extra_busy = dict(payload)
            elif isinstance(payload, str) and payload.strip():
                try:
                    loaded = json.loads(payload)
                    if isinstance(loaded, dict):
                        extra_busy = loaded
                except json.JSONDecodeError:
                    pass

            if act_lower in {"set_call_mode", "call_mode"}:
                raw_mode = str(
                    extra_busy.get("mode")
                    or extra_busy.get("call_mode")
                    or parameters.get("mode")
                    or message
                    or query
                    or to
                    or ""
                ).strip()
                if not raw_mode:
                    return format_busy_status(get_busy_mode(memory))
                _state, msg = set_call_mode(
                    memory,
                    mode=raw_mode,
                    sync_n8n=True,
                    dry_run=effective_dry_run,
                )
                return msg

            if act_lower == "busy_on":
                busy_flag = True
            elif act_lower == "busy_off":
                busy_flag = False
            else:
                raw_busy = (
                    extra_busy.get("busy")
                    if "busy" in extra_busy
                    else parameters.get("busy")
                )
                if raw_busy is None:
                    hint = (message or query or to).strip().lower()
                    if hint in {"off", "false", "0", "free", "available", "disable", "disabled"}:
                        busy_flag = False
                    elif hint in {"on", "true", "1", "busy", "enable", "enabled"}:
                        busy_flag = True
                    else:
                        busy_flag = True
                else:
                    busy_flag = _safe_bool(raw_busy, default=True)

            busy_reason = str(
                extra_busy.get("reason")
                or parameters.get("reason")
                or (message if message.lower() not in {"on", "off", "true", "false"} else "")
                or (subject if subject.lower() not in {"on", "off", "true", "false"} else "")
                or ""
            ).strip()
            ring_secs = _safe_int(extra_busy.get("ring_seconds", parameters.get("ring_seconds")), None)
            call_mode_opt = extra_busy.get("call_mode") or parameters.get("call_mode")
            _state, msg = set_busy_mode(
                memory,
                busy=busy_flag,
                reason=busy_reason,
                ring_seconds=ring_secs,
                call_mode=str(call_mode_opt).strip() if call_mode_opt else None,
                sync_n8n=True,
                dry_run=effective_dry_run,
            )
            return msg
        return run_n8n_automation(
            action=action,
            to=to,
            subject=subject,
            message=message,
            query=query,
            payload=payload,
            confirm=confirm,
            dry_run=effective_dry_run,
            memory=memory,
        )

    def manage_notes(parameters: dict[str, Any]) -> str:
        action = str(parameters.get("action", "get") or "get").strip().lower()
        if action in {"save", "add", "create"}:
            return save_note(parameters)
        if action in {"get", "search", "list", "find"}:
            return get_notes(parameters)
        if action in {"delete", "remove"}:
            return delete_note(parameters)
        if action in {"history", "chat_history", "recent_chat", "prev_convo", "conversations"}:
            query = str(parameters.get("query", "") or parameters.get("content", "") or "").strip()
            limit = max(1, min(12, _safe_int(parameters.get("limit"), 6) or 6))
            print(f"[Tool] manage_notes(action='history', query={query!r}, limit={limit})")
            active_trace = trace_logger
            if active_trace is None:
                fallback_trace_path = Path(memory.path).parent.parent / "logs" / "trace.jsonl"
                if fallback_trace_path.exists():
                    active_trace = TraceLogger(fallback_trace_path)
            if active_trace is None:
                return "No previous conversation history is available yet."
            turns = active_trace.search_recent_chat(query=query, limit=limit)
            if not turns:
                if query:
                    return f"No previous conversation turns matched '{query}'."
                return "No previous conversation history found yet."
            formatted = "; ".join(
                f"[{t['day_label']}] {'You' if t['speaker'] == 'user' else 'Jarvis'}: {t['text'][:140]}"
                for t in turns
            )
            return f"Recent conversation history: {formatted}."
        return f"Unknown manage_notes action '{action}'. Use 'save', 'get', 'delete', or 'history'."

    def manage_tasks(parameters: dict[str, Any]) -> str:
        action = str(parameters.get("action", "list") or "list").strip().lower()
        if action in {"add", "create"}:
            return add_task(parameters)
        if action in {"complete", "done", "finish"}:
            return complete_task(parameters)
        if action in {"briefing", "brief", "daily_briefing", "today"}:
            include_report = _safe_bool(parameters.get("include_gemini_report"), default=True)
            days_ahead = _safe_int(parameters.get("days_ahead"), 1) or 1
            print(
                f"[Tool] manage_tasks(action={action!r}, include_gemini_report={include_report}, "
                f"days_ahead={days_ahead})"
            )
            return run_daily_briefing(
                memory,
                include_gemini_report=include_report,
                days_ahead=days_ahead,
                calendar_fetcher=lambda d: list_calendar_events(days_ahead=d),
                tasks_fetcher=lambda: list_google_tasks(include_completed=False),
            )
        if action in {"list", "get", "schedule", "show"}:
            if _safe_bool(parameters.get("include_gemini_report"), default=False):
                days_ahead = _safe_int(parameters.get("days_ahead"), 1) or 1
                print(
                    f"[Tool] manage_tasks(action={action!r}, include_gemini_report=True, "
                    f"days_ahead={days_ahead})"
                )
                return run_daily_briefing(
                    memory,
                    include_gemini_report=True,
                    days_ahead=days_ahead,
                    calendar_fetcher=lambda d: list_calendar_events(days_ahead=d),
                    tasks_fetcher=lambda: list_google_tasks(include_completed=False),
                )
            return get_schedule(parameters)
        return f"Unknown manage_tasks action '{action}'. Use 'add', 'complete', 'list', or 'briefing'."

    def manage_calendar(parameters: dict[str, Any]) -> str:
        action = str(parameters.get("action", "get") or "get").strip().lower()
        if action in {"add", "create", "schedule"}:
            return add_calendar_event(parameters)
        if action in {"get", "list", "show"}:
            return get_calendar_events(parameters)
        if action in {"reschedule", "move", "update"}:
            return reschedule_calendar_event(parameters)
        if action in {"delete", "cancel", "remove"}:
            return delete_calendar_event(parameters)
        return f"Unknown manage_calendar action '{action}'. Use 'add', 'get', 'reschedule', or 'delete'."

    def open_target(parameters: dict[str, Any]) -> str:
        kind = str(parameters.get("kind", "") or parameters.get("type", "")).strip().lower()
        name = str(parameters.get("name") or "").strip()
        if not kind:
            if parameters.get("app_name"):
                kind = "app"
            elif parameters.get("folder_name"):
                kind = "folder"
            elif parameters.get("site_name"):
                kind = "website"
        if kind == "app":
            mapped = dict(parameters)
            if name and not mapped.get("app_name"):
                mapped["app_name"] = name
            return open_app(mapped)
        if kind == "folder":
            mapped = dict(parameters)
            if name and not mapped.get("folder_name"):
                mapped["folder_name"] = name
            return open_folder(mapped)
        if kind in {"website", "site", "web", "url"}:
            mapped = dict(parameters)
            if name and not mapped.get("site_name"):
                mapped["site_name"] = name
            return open_website(mapped)
        return f"Unknown open_target kind '{kind}'. Use 'app', 'folder', or 'website'."

    def manage_skills(parameters: dict[str, Any]) -> str:
        action = str(parameters.get("action", "list") or "list").strip().lower()
        name = str(parameters.get("name", "") or "").strip()
        goal = str(parameters.get("goal", "") or "").strip()
        tier = str(parameters.get("tier", "auto") or "auto").strip().lower()
        confirm = _safe_bool(parameters.get("confirm"), default=False)
        allow_network = _safe_bool(parameters.get("allow_network"), default=False)
        raw_args = parameters.get("args")
        parsed_args: dict[str, Any] = {}
        if isinstance(raw_args, dict):
            parsed_args = dict(raw_args)
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                loaded = json.loads(raw_args)
                if isinstance(loaded, dict):
                    parsed_args = loaded
                else:
                    return "Invalid args: expected a JSON object."
            except json.JSONDecodeError as exc:
                return f"Invalid args JSON: {exc}"

        print(f"[Tool] manage_skills(action={action!r}, name={name!r}, confirm={confirm!r})")

        if action in {"diagnose", "diagnostics", "errors", "health"}:
            trace_path = trace_logger.path if trace_logger is not None else Path("logs") / "trace.jsonl"
            report = diagnose_skills(
                registry=skills_reg,
                trace_path=trace_path,
                project_root=Path(__file__).resolve().parent.parent.parent,
                target_slug=name or goal or None,
            )
            if report.get("mode") == "targeted":
                return format_targeted_skill_audit(report)
            return format_diagnostics_report(report)

        if action in {"list", "show"}:
            listing = skills_reg.list_skills(mode=normalized_mode, include_pending=True)
            active = listing["active"]
            pending = listing["pending"]
            if not active and not pending:
                return "No learned skills yet. Say 'add a new skill' or use manage_skills(action='propose', goal=...)."
            parts: list[str] = []
            if active:
                parts.append(
                    "Active skills: "
                    + "; ".join(f"{s.slug} v{s.version} (T{s.tier}, {s.mode})" for s in active)
                )
            if pending:
                parts.append(
                    "Pending/draft skills: "
                    + "; ".join(f"{s.slug} v{s.version} [{s.status}]" for s in pending)
                )
            return "\n".join(parts)

        if action in {"propose", "draft", "create", "upgrade", "iterate", "fix"}:
            effective_goal = goal or (f"Create or upgrade skill '{name}' based on our recent conversation." if name else "")
            if not effective_goal:
                return "Please describe what skill you want me to create or upgrade."
            return skills_auth.propose_skill(
                goal=effective_goal,
                name=name,
                tier=tier,
                allow_network=allow_network,
                mode=normalized_mode,
            )

        if action in {"inspect", "preview", "status"}:
            if not name:
                return "Please provide the skill name to inspect."
            try:
                manifest = skills_reg.get_latest(name)
            except ValueError as exc:
                return str(exc)
            if manifest is None:
                return f"Skill '{name}' was not found."
            return format_skill_preview(manifest)

        if action in {"approve", "activate"}:
            if not name:
                return "Please provide the skill name to approve."
            try:
                pending = skills_reg.get_pending(name)
            except ValueError as exc:
                return str(exc)
            if pending is None:
                _, msg, _ = skills_reg.approve(name)
                return msg
            if not confirm:
                return (
                    f"Confirmation required before activating skill '{pending.slug}' v{pending.version}.\n"
                    f"{format_skill_preview(pending)}"
                )
            # Local CLI --force only (never exposed to voice/LLM schemas unless text_mode=True)
            force_approve = bool(text_mode and _safe_bool(parameters.get("force"), default=False))
            if force_approve and trace_logger is not None:
                trace_logger.log("skill_force_approve", slug=pending.slug, version=pending.version)
            _, msg, _ = skills_reg.approve(name, force=force_approve)
            return msg

        if action in {"reject", "discard"}:
            if not name:
                return "Please provide the skill name to reject."
            try:
                _, msg = skills_reg.reject(name)
                return msg
            except ValueError as exc:
                return str(exc)

        if action in {"run", "execute"}:
            if not name:
                return "Please provide the skill name to run."
            executor = make_sync_client_tool_executor(client_tools)
            return execute_registered_skill(
                skills_reg,
                name,
                parsed_args,
                mode=normalized_mode,
                dry_run=effective_dry_run,
                confirm=confirm,
                tool_executor=executor,
                llm_router=skills_auth.router,
            )

        if action in {"rollback", "revert"}:
            if not name:
                return "Please provide the skill name to roll back."
            if not confirm:
                return (
                    f"Confirmation required before rolling back skill '{name}' to its previous version. "
                    f"Call again with confirm=True after user confirmation."
                )
            try:
                _, msg, _ = skills_reg.rollback(name)
                return msg
            except ValueError as exc:
                return str(exc)

        if action in {"delete", "remove"}:
            if not name:
                return "Please provide the skill name to delete."
            if not confirm:
                return (
                    f"Confirmation required before deleting skill '{name}'. "
                    f"Call again with confirm=True after user confirmation."
                )
            try:
                _, msg = skills_reg.delete(name)
                return msg
            except ValueError as exc:
                return str(exc)

        if action in {"reflect", "brain_reflect", "sleep_reflect"}:
            from jarvis.core.reflection import reflect_on_traces

            trace_path = trace_logger.path if trace_logger is not None else Path("logs") / "trace.jsonl"
            rep = reflect_on_traces(memory, trace_path)
            return rep.summary

        if action in {"episodes", "brain_episodes", "recall_episodes"}:
            query_txt = goal or name
            eps = memory.search_episodes(query_txt, limit=5)
            if not eps:
                return "No learned episodes recorded yet. Run manage_skills(action='reflect') to mine recent traces."
            return "Learned episodes: " + " | ".join(
                f"#{e['id']} [{e['outcome']}, x{e['use_count']}] {e['goal']}"
                + (f" — {e['lesson']}" if e.get("lesson") else "")
                for e in eps
            )

        if action in {"sandbox_status", "sandbox"}:
            from jarvis.core.sandbox_pc import IsolatedSidecarBridge

            st = IsolatedSidecarBridge.status_summary()
            return (
                f"Sandbox drivers: local_isolated={st['local_isolated']}, "
                f"windows_sandbox={st['windows_sandbox']}, docker={st['docker']}, "
                f"aider_sidecar={st['aider_sidecar']}."
            )

        if action in {"evolve", "evolve_propose", "evolve_list", "evolve_approve", "evolve_reject"}:
            if normalized_mode == "daily":
                return (
                    "Blocked: Code evolution (Git worktrees) is disabled in daily mode (Pattern A). "
                    "Switch to --mode pc or --mode all."
                )
            from jarvis.core.code_evolver import (
                approve_and_merge_proposal,
                propose_code_evolution,
                reject_proposal,
            )

            repo_root = Path(__file__).resolve().parent.parent.parent
            if action == "evolve_list":
                props = memory.list_code_proposals(limit=8)
                if not props:
                    return "No code evolution proposals yet."
                return "Code proposals: " + " | ".join(
                    f"#{p['id']} [{p['status']}] {p['branch_name']} (evals={'PASS' if p['evals_passed'] else 'FAIL'}): {p['goal'][:60]}"
                    for p in props
                )
            if action in {"evolve", "evolve_propose"}:
                eff_goal = goal or name
                if not eff_goal:
                    return "Please provide a goal describing what code change or algorithm to draft."
                if effective_dry_run:
                    return (
                        f"[DRY RUN] Would create an isolated Git worktree (jarvis-auto/*) and verify "
                        f"code evolution proposal for: {eff_goal}"
                    )
                prop = propose_code_evolution(eff_goal, repo_root=repo_root, memory=memory)
                return (
                    f"Code proposal #{prop['id']} [{prop['status']}] on branch '{prop['branch_name']}' "
                    f"(evals_passed={prop['evals_passed']}). "
                    + (f"Error: {prop['error']}" if prop.get("error") else f"Summary: {prop['diff_summary'][:240]}")
                )
            if action == "evolve_approve":
                pid = name or goal
                if not pid:
                    return "Please provide the numeric proposal ID to approve."
                if effective_dry_run:
                    return f"[DRY RUN] Would merge verified code proposal #{pid} into the current branch."
                _, msg = approve_and_merge_proposal(pid, repo_root=repo_root, memory=memory, confirm=confirm)
                return msg
            if action == "evolve_reject":
                pid = name or goal
                if not pid:
                    return "Please provide the numeric proposal ID to reject."
                _, msg = reject_proposal(pid, repo_root=repo_root, memory=memory)
                return msg

        if action in {"cloud_status", "cloud_brain", "cloud_evolve", "cloud_job", "cloud_merge"}:
            from jarvis.integrations.cloud_bridge import CloudBridgeClient

            bridge = CloudBridgeClient()
            if action == "cloud_status":
                st = bridge.cloud_health()
                if st.get("status") == "disabled":
                    return "Cloud sandbox is disabled (JARVIS_CLOUD_URL not configured); running 100% locally."
                if not st.get("ok"):
                    return f"Cloud sandbox unavailable ({st.get('status', 'error')}): {st.get('error', '')}"
                return f"Cloud sandbox online (repo={st.get('allowed_repo')}, services={st.get('services')})."

            if action == "cloud_job":
                jid = name or goal
                res = bridge.cloud_coder_job(jid)
                if not res.get("ok"):
                    return f"Cloud job ({res.get('status', 'error')}): {res.get('error', 'unavailable')}"
                pr_info = f" PR #{res['pr_number']} ({res['pr_url']})" if res.get("pr_number") else ""
                checks = f" [{res['checks_summary']}]" if res.get("checks_summary") else ""
                err = f" Error: {res['error']}" if res.get("error") else ""
                return f"Cloud job {res.get('job_id')}: status={res.get('status')}, branch={res.get('branch')}{pr_info}{checks}{err}"

            if action == "cloud_brain":
                q = goal or name
                res = bridge.cloud_brain_query(q)
                if not res.get("ok"):
                    return f"Cloud brain ({res.get('status', 'error')}): {res.get('error', 'unavailable')} (local memory.db remains active)."
                return f"Cloud brain (read-only advisory): {res.get('results', [])}"

            if normalized_mode == "daily":
                return (
                    "Blocked: Cloud code evolution & PR merges are disabled in daily mode (Pattern A). "
                    "Switch to --mode pc or --mode all."
                )

            if action == "cloud_evolve":
                eff_goal = goal or name
                if not eff_goal:
                    return "Please provide a goal for the cloud coding proposal."
                if effective_dry_run:
                    return f"[DRY RUN] Would queue cloud PR proposal on jarvis-cloud/* for: {eff_goal}"
                res = bridge.cloud_coder_propose(eff_goal)
                if not res.get("ok"):
                    return f"Cloud coder ({res.get('status', 'error')}): {res.get('error', 'unavailable')}"
                # Record as read/audit-only cloud proposal (never mutates local memory_blocks/episodes)
                prop = memory.create_code_proposal(
                    slug=f"cloud_{str(res.get('branch') or 'task').split('/')[-1]}",
                    branch_name=str(res.get("branch") or "jarvis-cloud/task"),
                    worktree_path="cloud:github_pr",
                    goal=eff_goal,
                    status="cloud_audit",
                    evals_passed=False,
                )
                return (
                    f"Queued cloud PR proposal #{prop['id']} on branch '{prop['branch_name']}' "
                    f"(origin=cloud, status=cloud_audit). Promote & confirm with approval_token before merge."
                )

            if action == "cloud_merge":
                pr_id = name or goal
                tok = str(parsed_args.get("approval_token") or parameters.get("approval_token") or "").strip()
                if not confirm or len(tok) < 16:
                    return (
                        f"CONFIRMATION REQUIRED: Merging cloud PR #{pr_id} requires explicit confirm=True "
                        "and a valid single-use approval_token tied to your local approval record."
                    )
                if effective_dry_run:
                    return f"[DRY RUN] Would authorize cloud PR #{pr_id} merge with single-use approval token."
                res = bridge.cloud_coder_merge(pr_id, confirm=True, approval_token=tok)
                if not res.get("ok"):
                    return f"Cloud merge blocked ({res.get('status', 'error')}): {res.get('error', 'failed')}"
                return f"Authorized cloud merge for PR #{pr_id} on {res.get('repo')}."

        return (
            f"Unknown manage_skills action '{action}'. "
            "Use 'diagnose', 'list', 'propose', 'inspect', 'approve', 'reject', 'run', 'rollback', 'delete', "
            "'reflect', 'episodes', 'sandbox_status', 'evolve', 'evolve_list', 'evolve_approve', 'evolve_reject', "
            "'cloud_status', 'cloud_brain', 'cloud_evolve', or 'cloud_merge'."
        )

    # Consolidated 17-tool surface (11 daily, 11 pc, 17 all)
    _register("manage_notes", manage_notes, domain="daily")
    _register("manage_tasks", manage_tasks, domain="daily")
    _register("manage_calendar", manage_calendar, domain="daily")
    _register("set_preference", set_preference, domain="shared")
    _register("get_current_time", get_current_time, domain="shared")
    _register("delegate_task", delegate_task, domain="shared")
    _register("manage_task_plan", manage_task_plan, domain="shared")
    _register("manage_skills", manage_skills, domain="shared")
    _register("get_weather", get_weather, domain="daily")
    _register("web_search", web_search, domain="daily")
    _register("trigger_n8n_automation", trigger_n8n_automation, domain="daily")
    _register("open_target", open_target, domain="pc")
    _register("pc_control", pc_control, domain="pc")
    _register("read_clipboard", read_clipboard, domain="pc")
    _register("ask_screen", ask_screen, domain="pc")
    _register("screen_cursor", screen_cursor, domain="pc")
    _register("handoff_gemini_task", handoff_gemini_task, domain="pc")
    _register("stage_whatsapp_draft_pc", stage_whatsapp_draft_pc, domain="pc")

    # Backwards-compatible legacy alias dispatcher (preserves mode isolation, --text, fast_path, and ElevenLabs)
    _legacy_aliases: dict[str, tuple[str, dict[str, Any]]] = {
        "save_note": ("manage_notes", {"action": "save"}),
        "get_notes": ("manage_notes", {"action": "get"}),
        "delete_note": ("manage_notes", {"action": "delete"}),
        "add_task": ("manage_tasks", {"action": "add"}),
        "complete_task": ("manage_tasks", {"action": "complete"}),
        "get_schedule": ("manage_tasks", {"action": "list"}),
        "add_calendar_event": ("manage_calendar", {"action": "add"}),
        "get_calendar_events": ("manage_calendar", {"action": "get"}),
        "reschedule_calendar_event": ("manage_calendar", {"action": "reschedule"}),
        "delete_calendar_event": ("manage_calendar", {"action": "delete"}),
        "open_app": ("open_target", {"kind": "app"}),
        "open_folder": ("open_target", {"kind": "folder"}),
        "open_website": ("open_target", {"kind": "website"}),
    }

    _orig_handle = client_tools.handle
    _orig_is_registered = client_tools.is_registered

    def _is_registered_with_aliases(tool_name: str) -> bool:
        if _orig_is_registered(tool_name):
            return True
        if tool_name in _legacy_aliases:
            target_tool, _ = _legacy_aliases[tool_name]
            return _orig_is_registered(target_tool)
        return False

    async def _handle_with_aliases(tool_name: str, parameters: dict[str, Any]) -> Any:
        if tool_name not in client_tools.tools and tool_name in _legacy_aliases:
            target_tool, extra = _legacy_aliases[tool_name]
            if target_tool in client_tools.tools:
                merged = dict(parameters or {})
                merged.update(extra)
                return await _orig_handle(target_tool, merged)
        return await _orig_handle(tool_name, parameters)

    client_tools.is_registered = _is_registered_with_aliases  # type: ignore[method-assign]
    client_tools.handle = _handle_with_aliases  # type: ignore[method-assign]

    return client_tools
