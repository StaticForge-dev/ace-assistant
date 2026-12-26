"""``shell.run`` (M2, PLAN §10/§12): one PowerShell command with a timeout and an output cap.

This tool does not judge the command — the policy kernel classifies it (known → auto, unknown → ask,
destructive / download-and-execute → blocked) from ``config/policy.yaml`` before it ever runs. The
shell is the universal detour around every other tool lock (Ace-1 lesson), which is exactly why the
decision lives in deterministic policy code and not here.

What this module guarantees: no interactive input (stdin closed, ``-NonInteractive``), no console
window, a hard timeout that kills the whole process tree it started (and nothing else), output capped
at 8 KB, and the kill switch checked before the start and while the command runs.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from typing import IO, Any

from ace_kernel.tools import ToolRegistry

from . import ToolEnv

TIMEOUT_S = 30.0
OUTPUT_CAP_BYTES = 8 * 1024
_POLL_S = 0.05
# UTF-8 so German umlauts survive the pipe; no progress bars (they arrive as CLIXML noise on stderr).
_PRELUDE = "[Console]::OutputEncoding=[Text.Encoding]::UTF8;$ProgressPreference='SilentlyContinue';"


class ShellError(RuntimeError):
    """Message is German and goes to Noah as is."""


class _CappedReader(threading.Thread):
    """Drain a pipe completely (so the child never blocks on a full pipe) but keep only the first bytes."""

    def __init__(self, stream: IO[bytes], cap: int) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._cap = cap
        self.data = bytearray()
        self.total = 0

    def run(self) -> None:
        for chunk in iter(lambda: self._stream.read(4096), b""):
            self.total += len(chunk)
            room = self._cap - len(self.data)
            if room > 0:
                self.data += chunk[:room]


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill the process we started and its children — by our own PID, never by name (one shared helper:
    taskkill with a time limit, else psutil ends the descendants, then the process itself)."""
    from ..brain_keeper import _kill_tree as kill_tree

    kill_tree(proc)


def run_powershell(
    command: str,
    *,
    timeout_s: float = TIMEOUT_S,
    cap: int = OUTPUT_CAP_BYTES,
    should_stop: threading.Event | None = None,
) -> dict[str, Any]:
    if sys.platform == "win32":
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PRELUDE + command]
        flags = subprocess.CREATE_NO_WINDOW
    else:  # the core host has no PowerShell; tests on Linux use sh so the plumbing stays covered
        argv, flags = ["sh", "-c", command], 0
    from ..brain_keeper import popen_run

    started = time.perf_counter()
    proc = popen_run(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=flags
    )
    assert proc.stdout is not None
    reader = _CappedReader(proc.stdout, cap)
    reader.start()
    stopped = timed_out = False
    while proc.poll() is None:
        if should_stop is not None and should_stop.is_set():
            stopped = True
        elif time.perf_counter() - started > timeout_s:
            timed_out = True
        if stopped or timed_out:
            _kill_tree(proc)
            break
        time.sleep(_POLL_S)
    proc.wait()
    reader.join(timeout=2.0)
    output = bytes(reader.data).decode("utf-8", errors="replace").strip()
    if reader.total > cap:
        output += f"\n[… gekürzt: {reader.total} Bytes Ausgabe, gezeigt werden {cap}]"
    return {
        "exit_code": proc.returncode,
        "output": output,
        "truncated": reader.total > cap,
        "timed_out": timed_out,
        "stopped": stopped,
        "duration_ms": round((time.perf_counter() - started) * 1000),
    }


def register(registry: ToolRegistry, env: ToolEnv, *, timeout_s: float = TIMEOUT_S) -> None:
    @registry.tool(domain="shell", operation="run", mutating=True, name="shell.run")
    def run(command: str) -> dict[str, Any]:
        """Führt einen PowerShell-Befehl aus (30 s Zeitlimit, Ausgabe höchstens 8 KB).

        Nur benutzen, wenn kein spezielles Werkzeug die Aufgabe erledigt.
        """
        if not command.strip():
            raise ShellError("Kein Befehl angegeben.")
        env.killswitch.ensure_allowed()
        result = run_powershell(command, timeout_s=timeout_s, should_stop=env.killswitch.event)
        if result["stopped"]:
            raise ShellError("Not-Aus — der Befehl wurde abgebrochen.")
        if result["timed_out"]:
            raise ShellError(
                f"Befehl lief länger als {timeout_s:g} Sekunden und wurde abgebrochen. "
                f"Bisherige Ausgabe: {result['output'][:500]}"
            )
        return result
