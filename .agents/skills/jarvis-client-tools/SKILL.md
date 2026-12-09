---
name: jarvis-client-tools
description: >-
  Use this skill when adding, updating, testing, or registering new ElevenLabs
  Conversational AI Client Tools in the Jarvis voice assistant project
  (memory, live info, Google Calendar/Tasks, PC control, or other local Python capabilities).
---

# Jarvis ElevenLabs Client Tools Workflow

Follow this procedure whenever adding or modifying local capabilities for Jarvis.

## 1. Local Modules, State & Safety
- Keep business logic in focused modules (`memory.py`, `live_info.py`, `google_auth.py`, `google_calendar.py`, `google_tasks.py`, `trace.py`, or dedicated PC-control modules).
- Keep secrets and runtime files gitignored (`credentials.json`, `token.json`, `.env`, `memory.json`, `trace.jsonl`). Write persistent state atomically under a `threading.Lock`.
- Separate durable preferences/notes from ephemeral or live facts (`durability: "durable" | "ephemeral"` with 24h TTL cleanup); never persist live weather or web search results into permanent memory.
- **Safety guardrails:**
  - Never expose raw shell execution (`os.system`, `eval`, `subprocess(..., shell=True)`). Use strict allowlists and clamped parameters for PC control.
  - Enforce a **hard Python-level confirmation gate** (`confirm=False` previews; `confirm=True` executes) for destructive or external actions (e.g., deleting calendar events/tasks or sensitive PC actions).
  - Default new PC-control actions to `DRY_RUN=true` until verified in `trace.jsonl`.

## 2. Google OAuth Conventions (`google_auth.py`)
- Centralize all Google API scopes in `google_auth.py` (sharing `credentials.json` + `token.json`).
- Handle OAuth `RefreshError` gracefully (Google Testing-mode refresh tokens expire every 7 days) with a clear prompt to re-run `python google_auth.py --auth --force`.
- Always provide graceful local fallback or clear spoken error messages if an external API/quota (e.g., Gemini 429) or OAuth token is unavailable.

## 3. Register Tool Handlers (`tools.py`)
- Register every tool in `create_client_tools(...)` via the `_register(name, fn)` wrapper so every call is logged to `trace.jsonl` (`timestamp`, `tool`, `args`, `dry_run`, `output`).
- Handler contract:
  - Signature: `def handler(parameters: dict[str, Any]) -> str:`
  - Log invocation to stdout (`print(f"[Tool] <tool_name>(...)")`), handle blank/invalid args safely (never raise unhandled exceptions), and return a concise spoken-friendly string.
  - Keep total tool count disciplined (~15–20 max); prefer upgrading/consolidating existing tools over adding overlapping ones.

## 4. Wire Into `voice_assistant.py`
- Update `build_conversation_config()` so Jarvis knows when to call new tools, and preserve the **anti-hallucination rule** (never claim a task/note/event was modified unless the tool was invoked and succeeded in that turn).
- Add matching shortcuts to `parse_text_command()` so new tools can be tested for $0 via `--text` mode.

## 5. Verify Locally Before Voice Testing ($0)
Run from `c:\Users\rauth\Jarvis`:
1. Add/update `unittest` tests in `tests/` invoking every new tool through `await client_tools.handle("<tool_name>", {...})`. **Mock all external HTTP / Google API calls** so unit tests run 100% offline in <1s.
2. Run unit tests + syntax check:
   ```powershell
   .\.venv\Scripts\python.exe -m unittest discover -s tests -v
   .\.venv\Scripts\python.exe -m py_compile voice_assistant.py
   ```
3. Smoke-test in $0 CLI mode and inspect `trace.jsonl`:
   ```powershell
   .\.venv\Scripts\python.exe voice_assistant.py --text
   ```

## 6. Register & Publish on ElevenLabs
- ElevenLabs only invokes Python Client Tools that are registered on the `jarvis` agent (`https://elevenlabs.io/app/agents/agents/agent_5501m9a9qp13ewfa5r7asvjhjdkm`).
- **CRITICAL — Timeout Rule:** Always enable **Wait for response** (`expects_response: true`) AND set **Response timeout** (`response_timeout_secs`) to **`20` seconds** (never leave at the `1`-second default, which causes silent timeouts and duplicate retries on any HTTP/API/PC tool).
- If an existing local tool is upgraded to call a network API, also bump its ElevenLabs **Response timeout** to `20` seconds.
- Click **Publish** if agent-branch changes are pending.
