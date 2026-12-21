"""Pluggable 'Own PC' Sandbox Driver & Isolated Sidecar Bridge (trycua / Windows Sandbox / Aider slot).

Works immediately on constrained disks (27.5 GB free, docker=False, wsb=False) via
`LocalIsolatedDriver` (stripped-env `python -I` + redirected temp USERPROFILE/TEMP),
while providing clean opt-in slots for Windows Sandbox (`.wsb`) and external sidecars
installed in their own separate venvs (zero packages added to Jarvis's `.venv`).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from jarvis.core.redactor import redact_secrets

_ALLOWED_SAFE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "LANG",
)

_ALLOWED_SIDECAR_BINS: frozenset[str] = frozenset({"aider", "aider.exe", "uvx", "uvx.exe"})


@dataclass
class SandboxCheckResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    driver: str
    duration_ms: float


def build_stripped_env(isolated_home: Path) -> dict[str, str]:
    """Build a minimal subprocess environment with zero API keys or user secrets."""
    env: dict[str, str] = {}
    for key in _ALLOWED_SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val:
            env[key] = val
    temp_dir = isolated_home / "tmp"
    temp_dir.mkdir(parents=True, exist_ok=True)
    env["USERPROFILE"] = str(isolated_home)
    env["HOME"] = str(isolated_home)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["DRY_RUN"] = "true"
    env["JARVIS_AUDIO_CUES"] = "false"
    return env


class LocalIsolatedDriver:
    """Zero-overhead local sandbox driver: stripped env + redirected home + python -I."""

    name = "local_isolated"

    def run_python(
        self,
        args: list[str],
        *,
        cwd: Path,
        timeout_secs: float = 45.0,
        python_executable: str | None = None,
    ) -> SandboxCheckResult:
        exe = python_executable or sys.executable
        start = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="jarvis_sb_") as tmp_home:
            env = build_stripped_env(Path(tmp_home))
            # -s (no user site-packages) + -E (ignore PYTHON* env) + stripped env keeps worktree cwd importable safely
            argv = [exe, "-s", "-E", *args]
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(cwd),
                    env=env,
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=max(1.0, float(timeout_secs)),
                )
                elapsed = round((time.perf_counter() - start) * 1000.0, 2)
                return SandboxCheckResult(
                    ok=(proc.returncode == 0),
                    returncode=int(proc.returncode),
                    stdout=redact_secrets(proc.stdout or "")[-4000:],
                    stderr=redact_secrets(proc.stderr or "")[-2000:],
                    driver=self.name,
                    duration_ms=elapsed,
                )
            except subprocess.TimeoutExpired as exc:
                elapsed = round((time.perf_counter() - start) * 1000.0, 2)
                return SandboxCheckResult(
                    ok=False,
                    returncode=-1,
                    stdout=redact_secrets(str(exc.stdout or ""))[-1000:],
                    stderr=f"Sandbox command timed out after {timeout_secs:.1f}s.",
                    driver=self.name,
                    duration_ms=elapsed,
                )
            except OSError as exc:
                elapsed = round((time.perf_counter() - start) * 1000.0, 2)
                return SandboxCheckResult(
                    ok=False,
                    returncode=-1,
                    stdout="",
                    stderr=f"Sandbox launch error: {exc}",
                    driver=self.name,
                    duration_ms=elapsed,
                )


class WindowsSandboxDriver:
    """Opt-in Windows Sandbox (.wsb) generator for disposable Windows 11 desktop testing."""

    name = "windows_sandbox"

    @staticmethod
    def is_available() -> bool:
        if sys.platform != "win32":
            return False
        sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
        return (Path(sys_root) / "System32" / "WindowsSandbox.exe").is_file()

    @staticmethod
    def generate_wsb_xml(
        worktree_path: Path,
        *,
        enable_networking: bool = False,
        read_only: bool = True,
        memory_mb: int = 4096,
    ) -> str:
        host_folder = xml_escape(str(Path(worktree_path).resolve()))
        net_val = "Enable" if enable_networking else "Disable"
        ro_val = "true" if read_only else "false"
        mem = max(2048, min(16384, int(memory_mb)))
        return (
            "<Configuration>\n"
            f"  <Networking>{net_val}</Networking>\n"
            f"  <MemoryInMB>{mem}</MemoryInMB>\n"
            "  <ClipboardRedirection>Disable</ClipboardRedirection>\n"
            "  <AudioInput>Disable</AudioInput>\n"
            "  <VideoInput>Disable</VideoInput>\n"
            "  <MappedFolders>\n"
            "    <MappedFolder>\n"
            f"      <HostFolder>{host_folder}</HostFolder>\n"
            "      <SandboxFolder>C:\\Users\\WDAGUtilityAccount\\Desktop\\JarvisSandbox</SandboxFolder>\n"
            f"      <ReadOnly>{ro_val}</ReadOnly>\n"
            "    </MappedFolder>\n"
            "  </MappedFolders>\n"
            "</Configuration>\n"
        )


class IsolatedSidecarBridge:
    """Opt-in subprocess boundary for external tools installed in their OWN venv (never Jarvis .venv)."""

    @staticmethod
    def find_sidecar(binary_name: str) -> str | None:
        cleaned = str(binary_name or "").strip().lower()
        if cleaned not in _ALLOWED_SIDECAR_BINS:
            return None
        return shutil.which(cleaned)

    @staticmethod
    def status_summary() -> dict[str, Any]:
        return {
            "local_isolated": True,
            "windows_sandbox": WindowsSandboxDriver.is_available(),
            "docker": bool(shutil.which("docker")),
            "aider_sidecar": bool(IsolatedSidecarBridge.find_sidecar("aider")),
        }
