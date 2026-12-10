from __future__ import annotations

import ast
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from typing import Any, Callable
import urllib.parse
import urllib.request

from jarvis.core.planner import allowed_tools_for_mode
from jarvis.core.redactor import redact_secrets, redact_structure

ALLOWED_IMPORTS: frozenset[str] = frozenset(
    {
        "collections",
        "csv",
        "dataclasses",
        "datetime",
        "decimal",
        "fractions",
        "functools",
        "itertools",
        "json",
        "math",
        "random",
        "re",
        "statistics",
        "string",
        "textwrap",
        "time",
        "typing",
        "urllib.parse",
    }
)

BLOCKED_CALL_NAMES: frozenset[str] = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "delattr",
        "eval",
        "exec",
        "getattr",
        "globals",
        "input",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)

BLOCKED_DUNDER_ATTRS: frozenset[str] = frozenset(
    {
        "__bases__",
        "__builtins__",
        "__class__",
        "__closure__",
        "__code__",
        "__dict__",
        "__globals__",
        "__import__",
        "__loader__",
        "__mro__",
        "__spec__",
        "__subclasses__",
    }
)

MAX_SKILL_STATE_BYTES = 65536


@dataclass(frozen=True)
class AstValidationResult:
    ok: bool
    violations: tuple[str, ...] = ()
    has_run_entrypoint: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "violations": list(self.violations),
            "has_run_entrypoint": self.has_run_entrypoint,
        }


@dataclass(frozen=True)
class SandboxTestResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "returncode": self.returncode,
            "stdout": self.stdout[:1200],
            "stderr": self.stderr[:1200],
            "timed_out": self.timed_out,
        }


def _is_allowed_import(module_name: str) -> bool:
    cleaned = str(module_name or "").strip()
    if not cleaned:
        return False
    if cleaned in ALLOWED_IMPORTS:
        return True
    root = cleaned.split(".", 1)[0]
    if root == "urllib":
        return cleaned == "urllib.parse"
    return root in ALLOWED_IMPORTS


def validate_skill_ast(source: str) -> AstValidationResult:
    """Strictly validate Tier 2 skill Python source via AST allowlisting."""
    violations: list[str] = []
    if not str(source or "").strip():
        return AstValidationResult(ok=False, violations=("Skill source code is empty.",))

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return AstValidationResult(ok=False, violations=(f"Syntax error: {exc}",))

    has_run = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "run":
            if len(node.args.args) >= 2:
                has_run = True
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if not _is_allowed_import(alias.name):
                    violations.append(f"Disallowed import '{alias.name}'.")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level and node.level > 0:
                violations.append("Relative imports are disallowed in skills.")
            elif not _is_allowed_import(mod):
                violations.append(f"Disallowed from-import '{mod}'.")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BLOCKED_CALL_NAMES:
                violations.append(f"Disallowed builtin call '{node.func.id}()'.")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in BLOCKED_DUNDER_ATTRS:
                violations.append(f"Disallowed attribute call '.{node.func.attr}()'.")
        elif isinstance(node, ast.Attribute):
            if node.attr in BLOCKED_DUNDER_ATTRS:
                violations.append(f"Disallowed dunder attribute access '.{node.attr}'.")
        elif isinstance(node, ast.Name):
            if node.id in {"__builtins__", "__loader__", "__spec__"}:
                violations.append(f"Disallowed identifier '{node.id}'.")

    if not has_run:
        violations.append("Skill must define `def run(args, ctx):` entrypoint.")

    return AstValidationResult(
        ok=len(violations) == 0,
        violations=tuple(violations),
        has_run_entrypoint=has_run,
    )


def _stripped_subprocess_env() -> dict[str, str]:
    """Build a minimal, secret-free environment for isolated python -I subprocesses."""
    env: dict[str, str] = {"PYTHONIOENCODING": "utf-8"}
    for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def run_skill_tests_sandboxed(
    skill_dir: str | Path,
    *,
    timeout_secs: float = 10.0,
) -> SandboxTestResult:
    """Execute test_skill.py in an isolated `python -I` subprocess with stripped env and timeout."""
    sdir = Path(skill_dir).resolve()
    skill_py = sdir / "skill.py"
    test_py = sdir / "test_skill.py"
    if not skill_py.exists():
        return SandboxTestResult(ok=False, returncode=1, stdout="", stderr="skill.py not found.")
    if not test_py.exists():
        return SandboxTestResult(ok=False, returncode=1, stdout="", stderr="test_skill.py not found.")

    ast_check = validate_skill_ast(skill_py.read_text(encoding="utf-8"))
    if not ast_check.ok:
        return SandboxTestResult(
            ok=False,
            returncode=1,
            stdout="",
            stderr="AST validation failed: " + "; ".join(ast_check.violations),
        )

    runner_code = (
        "import sys, unittest; "
        f"sys.path.insert(0, {str(sdir)!r}); "
        "suite = unittest.defaultTestLoader.discover("
        f"{str(sdir)!r}, pattern='test_skill.py'); "
        "res = unittest.TextTestRunner(verbosity=2).run(suite); "
        "sys.exit(0 if res.wasSuccessful() and res.testsRun > 0 else 1)"
    )

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", runner_code],
            cwd=str(sdir),
            env=_stripped_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout_secs)),
            check=False,
        )
        return SandboxTestResult(
            ok=proc.returncode == 0,
            returncode=proc.returncode,
            stdout=redact_secrets(proc.stdout or ""),
            stderr=redact_secrets(proc.stderr or ""),
            timed_out=False,
        )
    except subprocess.TimeoutExpired as exc:
        return SandboxTestResult(
            ok=False,
            returncode=-1,
            stdout=redact_secrets(str(exc.stdout or "")),
            stderr=f"Skill test timed out after {timeout_secs}s.",
            timed_out=True,
        )
    except OSError as exc:
        return SandboxTestResult(
            ok=False,
            returncode=-1,
            stdout="",
            stderr=f"Subprocess error: {redact_secrets(str(exc))}",
            timed_out=False,
        )


def _validate_public_https_url(url: str) -> str:
    """Enforce https:// and block localhost/private/link-local/reserved IPs (SSRF protection)."""
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme.lower() != "https":
        raise PermissionError("Only https:// URLs are permitted in skill http_get.")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        raise PermissionError(f"Blocked loopback/local host '{host}'.")

    # Resolve host IPs and reject private/loopback/link-local/reserved addresses
    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise RuntimeError(f"Could not resolve host '{host}': {exc}") from exc

    for info in infos:
        ip_str = info[4][0]
        ip_obj = ipaddress.ip_address(ip_str)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
        ):
            raise PermissionError(f"Blocked non-public IP '{ip_str}' for host '{host}'.")
    return parsed.geturl()


class SkillContext:
    """Controlled runtime capability surface exposed to Tier 2 skills."""

    def __init__(
        self,
        *,
        slug: str,
        state_path: Path,
        mode: str,
        dry_run: bool,
        allow_network: bool = False,
        tool_executor: Callable[[str, dict[str, Any]], str] | None = None,
        llm_completer: Callable[[str], str] | None = None,
        http_getter: Callable[[str, float], str] | None = None,
    ) -> None:
        self.slug = slug
        self._state_path = Path(state_path)
        self.mode = str(mode or "all").strip().lower()
        self.dry_run = bool(dry_run)
        self.allow_network = bool(allow_network)
        self._tool_executor = tool_executor
        self._llm_completer = llm_completer
        self._http_getter = http_getter
        self._state_lock = threading.Lock()
        self._allowed_tools = allowed_tools_for_mode(self.mode)

    def call_tool(self, tool_name: str, params: dict[str, Any] | None = None) -> str:
        name = str(tool_name or "").strip()
        if not name or name == "manage_skills":
            raise PermissionError("Recursive or empty tool calls are disallowed inside skills.")
        if name not in self._allowed_tools:
            raise PermissionError(f"Tool '{name}' is not allowed in '{self.mode}' mode.")
        if self._tool_executor is None:
            raise RuntimeError("No tool executor is configured for this skill context.")
        return redact_secrets(str(self._tool_executor(name, dict(params or {}))))

    def _read_state_unlocked(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return {}
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def get_state(self, key: str, default: Any = None) -> Any:
        with self._state_lock:
            return self._read_state_unlocked().get(str(key), default)

    def set_state(self, key: str, value: Any) -> None:
        with self._state_lock:
            data = self._read_state_unlocked()
            data[str(key)] = redact_structure(value)
            encoded = json.dumps(data, indent=2, ensure_ascii=False)
            if len(encoded.encode("utf-8")) > MAX_SKILL_STATE_BYTES:
                raise ValueError(f"Skill state exceeds {MAX_SKILL_STATE_BYTES} bytes limit.")
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(encoded, encoding="utf-8")

    def llm_complete(self, prompt: str) -> str:
        if self._llm_completer is None:
            raise RuntimeError("LLM completion is not available in this context.")
        return redact_secrets(str(self._llm_completer(redact_secrets(str(prompt or "")))))

    def http_get(self, url: str, timeout: float = 8.0) -> str:
        if not self.allow_network:
            raise PermissionError(
                f"Network access is disabled for skill '{self.slug}'. Re-propose with allow_network=True to approve."
            )
        safe_url = _validate_public_https_url(url)
        bounded_timeout = max(1.0, min(10.0, float(timeout)))
        if self._http_getter is not None:
            return redact_secrets(str(self._http_getter(safe_url, bounded_timeout)))
        req = urllib.request.Request(safe_url, headers={"User-Agent": "Jarvis-Skill/1.0"})
        with urllib.request.urlopen(req, timeout=bounded_timeout) as resp:
            body = resp.read(65536).decode("utf-8", errors="replace")
        return redact_secrets(body)


def _safe_builtins() -> dict[str, Any]:
    """Minimal safe builtins dict for executing AST-validated Tier 2 skill code."""
    import builtins as _b

    allowed_names = (
        "abs",
        "all",
        "any",
        "bool",
        "dict",
        "divmod",
        "enumerate",
        "filter",
        "float",
        "frozenset",
        "int",
        "isinstance",
        "issubclass",
        "len",
        "list",
        "map",
        "max",
        "min",
        "pow",
        "range",
        "reversed",
        "round",
        "set",
        "slice",
        "sorted",
        "str",
        "sum",
        "tuple",
        "zip",
        "Exception",
        "ValueError",
        "TypeError",
        "KeyError",
        "IndexError",
        "RuntimeError",
        "ZeroDivisionError",
        "PermissionError",
    )
    safe = {name: getattr(_b, name) for name in allowed_names}

    def _restricted_import(name: str, globals_dict=None, locals_dict=None, fromlist=(), level=0):
        if level != 0 or not _is_allowed_import(name):
            raise ImportError(f"Import '{name}' is blocked by skill sandbox.")
        return __import__(name, globals_dict, locals_dict, fromlist, level)

    safe["__import__"] = _restricted_import
    return safe


def execute_tier2_skill(
    *,
    skill_dir: str | Path,
    args: dict[str, Any],
    ctx: SkillContext,
    timeout_secs: float = 15.0,
) -> str:
    """Re-validate AST and execute a Tier 2 skill's `run(args, ctx)` with bounded timeout."""
    skill_py = Path(skill_dir) / "skill.py"
    if not skill_py.exists():
        raise FileNotFoundError(f"Skill code not found at {skill_py}.")

    source = skill_py.read_text(encoding="utf-8")
    ast_check = validate_skill_ast(source)
    if not ast_check.ok:
        raise PermissionError("Skill blocked by AST safety gate: " + "; ".join(ast_check.violations))

    result_box: list[str] = []
    err_box: list[BaseException] = []

    def _worker() -> None:
        try:
            namespace: dict[str, Any] = {"__builtins__": _safe_builtins(), "__name__": f"jarvis_skill_{ctx.slug}"}
            compiled = compile(source, str(skill_py), "exec")
            exec(compiled, namespace, namespace)  # noqa: S102 - AST-validated & restricted builtins
            run_fn = namespace.get("run")
            if not callable(run_fn):
                raise RuntimeError("Skill does not export a callable `run(args, ctx)` function.")
            out = run_fn(dict(args or {}), ctx)
            result_box.append(redact_secrets(str(out if out is not None else "Done.")))
        except BaseException as exc:
            err_box.append(exc)

    thread = threading.Thread(target=_worker, name=f"jarvis-skill-{ctx.slug}", daemon=True)
    thread.start()
    thread.join(timeout=max(1.0, float(timeout_secs)))

    if thread.is_alive():
        raise TimeoutError(f"Skill '{ctx.slug}' timed out after {timeout_secs}s.")
    if err_box:
        raise err_box[0]
    return result_box[0] if result_box else "Done."
