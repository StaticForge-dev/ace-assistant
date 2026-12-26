"""PreToolUse hook for the studio's ONE paid call (M6i, Codex: enforce at the dispatch boundary).

The Claude CLI runs this before every ``generate_video`` call (``--settings`` hook, matcher = the full tool
name). ``generate_video`` is NOT in ``--allowedTools`` and the run uses ``--permission-mode dontAsk``: the
call can only happen when this guard answers with an explicit ``permissionDecision: "allow"``. A guard
that cannot start, crashes or times out decides nothing → dontAsk refuses (fail-closed, Codex M6i).
It allows only when the ``params`` are EXACTLY the ones the Core reserved (``expected``) and only once:
the first allowed call creates ``state`` atomically and it is never deleted; every later call, every
deviation and anything unreadable is blocked (exit code 2). ``state`` is Ace's proof of dispatch for the
ledger — not what the model says.

    python -m ace_desktop.studio_guard <expected.json> <state-file> [<tool>]

With ``<tool>`` it guards that one connector call (``ConnectorDesk.call``): its whole input must match.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

VIDEO_TOOL = "mcp__claude_ai_Higgsfield__generate_video"


def check(event: object, expected: object, state: Path, tool: str = VIDEO_TOOL) -> tuple[int, str]:
    """(exit code, reason). 0 = allowed (and recorded), 2 = blocked."""
    if not isinstance(event, dict):
        return 2, "Ace: unlesbarer Aufruf — blockiert."
    if event.get("tool_name") != tool:
        return 0, ""  # other tools are governed by --allowedTools / dontAsk
    tool_input = event.get("tool_input")
    params = tool_input
    if tool == VIDEO_TOOL:
        params = tool_input.get("params") if isinstance(tool_input, dict) else None
    if not isinstance(params, dict) or params != expected:
        return 2, "Ace: Argumente weichen von der Reservierung ab — blockiert."
    try:
        fd = os.open(state, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return 2, "Ace: nur EIN bezahlter Aufruf pro Reservierung — blockiert."
    except OSError:
        return 2, "Ace: Aufruf nicht protokollierbar — blockiert."
    try:
        os.write(fd, b"dispatched")
    finally:
        os.close(fd)
    return 0, ""


def main(argv: list[str] | None = None) -> int:
    args = sys.argv if argv is None else argv
    if len(args) not in (3, 4):
        print("Ace: Wächter falsch aufgerufen — blockiert.", file=sys.stderr)
        return 2
    tool = args[3] if len(args) == 4 else VIDEO_TOOL
    try:
        event = json.loads(sys.stdin.read() or "null")
        expected = json.loads(Path(args[1]).read_text("utf-8"))
    except (OSError, ValueError):
        print("Ace: unlesbarer Aufruf — blockiert.", file=sys.stderr)
        return 2
    code, reason = check(event, expected, Path(args[2]), tool)
    if reason:
        print(reason, file=sys.stderr)
    elif code == 0 and isinstance(event, dict) and event.get("tool_name") == tool:
        reason = "Ace: genau die reservierten Argumente, erster Aufruf"
        decision = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                           "permissionDecisionReason": reason}}  # fmt: skip
        print(json.dumps(decision))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
