"""Noah's vault scripts in the daily Brain run (M10): ``regenerate_ace_docs.py`` (Ace's docs as vault
pages) and ``regenerate_claude_knowledge.py`` („Noah laut Claude“). They live in the vault, a data folder —
so Ace runs one only when its SHA-256 is pinned in ``config/brain.yaml`` (protected: Ace can never change the
pin). The verified bytes go to Python through stdin (``__file__`` = the original path, so the script's own
paths hold): nothing is written and nothing is read back from the vault, a swap after the check changes
nothing (Codex r1). Ace's own Python without site (Codex r2), own job (``popen_run``), time limit, the kill
switch ends the whole process tree.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

TIMEOUT_S = 180.0
#: runs the source from stdin as ``__main__`` with ``__file__`` set to the script's real path
BOOT = (
    "import sys; f = sys.argv[1]; src = sys.stdin.buffer.read(); "
    "exec(compile(src, f, 'exec'), {'__name__': '__main__', '__file__': f, '__builtins__': __builtins__})"
)
Runner = Callable[[list[str], Path, bytes, Callable[[], bool]], int]


def run_pinned(
    root: Path, pins: tuple[tuple[str, str], ...], go: Callable[[], bool], *, runner: Runner | None = None
) -> list[str]:
    """Each pinned script once; short German notes (never the script's output)."""
    notes: list[str] = []
    for rel, digest in pins:
        if not go():
            break
        name = Path(rel).name
        script = root / rel
        try:
            data = script.read_bytes()
        except OSError:
            notes.append(f"Vault-Skript {name}: fehlt")
            continue
        if hashlib.sha256(data).hexdigest() != digest:
            notes.append(
                f"Vault-Skript {name}: geändert — nicht gestartet (neuen Hash in brain.yaml eintragen)"
            )
            continue
        try:
            code = (runner or _run)(_argv(script), script.parent, data, go)
        except (OSError, subprocess.SubprocessError) as exc:
            notes.append(f"Vault-Skript {name}: nicht gelaufen ({type(exc).__name__})")
            continue
        notes.append(f"Vault-Skript {name}: " + ("aktualisiert" if code == 0 else f"Fehler (Code {code})"))
    return notes


def _argv(script: Path) -> list[str]:
    # Ace's own interpreter, isolated (-I), without site (-S): no .venv, sitecustomize or .pth from the vault
    # or its parents can run before the verified source (Codex r2); the scripts need only the stdlib
    return [sys.executable, "-I", "-S", "-c", BOOT, str(script)]


def _run(argv: list[str], cwd: Path, source: bytes, go: Callable[[], bool]) -> int:
    from .brain_keeper import _kill_tree, popen_run

    if not go():  # the kill switch may have flipped while the script was checked (Codex r1)
        raise subprocess.SubprocessError("abgebrochen")
    proc = popen_run(
        argv,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if not go():  # … or during the launch: nothing of it survives
        _kill_tree(proc)
        raise subprocess.SubprocessError("abgebrochen")
    waiter = threading.Thread(target=proc.communicate, args=(source,), daemon=True)
    waiter.start()
    deadline = time.monotonic() + TIMEOUT_S
    while waiter.is_alive():
        if not go() or time.monotonic() > deadline:
            _kill_tree(proc)
            waiter.join(5)
            raise subprocess.SubprocessError("abgebrochen" if not go() else "zu lange")
        waiter.join(0.5)
    return int(proc.returncode or 0)
