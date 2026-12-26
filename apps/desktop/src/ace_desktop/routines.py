"""Routines (PLAN §10: „erfolgreiche Abläufe werden gespeichert und beim nächsten Mal deterministisch
abgespielt“).

„Nimm eine Routine auf: Morgen“ → every following SUCCESSFUL command of Noah's own (untainted, live) that
uses one of the repeatable tools below is written down — „Routine fertig“ stores it. „Starte die Routine
Morgen“ plays the same calls again, one by one, each through the kernel executor (policy, approvals, kill
switch, audit — nothing is skipped because it ran before). Deliberately narrow: only tools that do the
same thing every time and change nothing outside Noah's screen and speakers. Never mail, shop, posts,
trading or files; never a step bound to one window handle (``hwnd:…`` is gone after a restart).

A finished click/typing task (``pc.do``) is kept as its goal, its program and the steps that worked. Playing
it asks Noah again for exactly these steps in the window found then (``pc.replay``), no model involved.
shortcut: such a task ends the routine (the card ends the play, nothing resumes after it), upgrade: resume
behind the approved run once Noah wants steps after a screen task."""

from __future__ import annotations

import contextvars
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ace_kernel.clock import to_wire
from ace_kernel.db import Database

RECORDABLE = frozenset(
    {
        "apps.open",
        "window.focus",
        "window.maximize",
        "window.minimize",
        "window.minimize_all",
        "window.place",
        "window.restore",
        "media.app_volume",
        "media.control",
        "media.mute",
        "media.volume_set",
        "media.volume_step",
        "focus.start",
        "focus.stop",
        "calendar.timer",
    }
)
#: a click/typing task — not repeatable on its own: kept as goal + program + steps, played as ``pc.replay``
SCREEN_TOOL = "pc.do"
#: smaller than plain steps: it must still fit a readable approval, together with window and title
MAX_SCREEN_BLOB = 1500
MAX_STEPS = 20
MAX_RECORDING_S = 15 * 60
MAX_NAME = 40
EMPTY_TEXT = "Noch keine Routine — „Nimm eine Routine auf: Morgen“, dann die Befehle, dann „Routine fertig“."
_NAME = re.compile(r"^[\wäöüÄÖÜß][\wäöüÄÖÜß \-]{0,39}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS routines (
    name       TEXT PRIMARY KEY,
    steps      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    played     INTEGER NOT NULL DEFAULT 0
);
"""


class RoutineError(RuntimeError):
    pass


def clean_name(name: str) -> str:
    text = " ".join((name or "").split()).strip(" .!?„“\"'")
    if not _NAME.match(text):
        raise RoutineError("Der Name der Routine ist zu lang oder enthält Sonderzeichen.")
    return text.lower()


def routine_key(name: str) -> str:
    """Window ids allow only [A-Za-z0-9_.:-] — a routine is named in a button by this digest of its name."""
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def recordable(tool: str, args: dict[str, Any]) -> bool:
    """A step that repeats exactly: an allowed tool with plain arguments, none bound to a window handle."""
    if tool not in RECORDABLE and tool != SCREEN_TOOL:
        return False
    try:
        blob = json.dumps(args, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return False
    if len(blob) > (MAX_SCREEN_BLOB if tool == SCREEN_TOOL else 2000) or "hwnd:" in blob:
        return False
    return tool != SCREEN_TOOL or screen_step_ok(args)


def screen_step_ok(args: dict[str, Any]) -> bool:
    from .operator import repeatable  # noqa: PLC0415 — Windows-only desktop code, loaded on demand

    goal, program = args.get("goal"), args.get("program")
    return (
        isinstance(goal, str)
        and isinstance(program, str)
        and bool(program)
        and set(args) == {"goal", "program", "steps"}
        and repeatable(goal, args.get("steps"))
    )


def screen_args(args: dict[str, Any], result: Any) -> dict[str, Any]:
    """What a recording keeps of a finished ``pc.do``; an unusable run fails ``recordable`` afterwards."""
    run = getattr(result, "run", None)
    if run is None or run.done is not True:  # a run that stopped half-way is no routine (Codex 34.01)
        return {}
    return {"goal": run.goal, "program": run.program, "steps": run.worked}


@dataclass
class Recording:
    name: str
    started: float
    #: (start number, step) — kept in the order the calls STARTED, not finished (Codex 34.02)
    entries: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    missed: int = 0
    #: start number of the first screen task, kept or not: nothing begun after it belongs in (34.03)
    screen_at: int | None = None
    started_calls: int = 0
    #: start numbers of calls still running — saving waits for them (r1 R1.01)
    pending: set[int] = field(default_factory=set)
    #: „Routine fertig“ was said: nothing more goes in while it is being stored (r1 R1.01)
    frozen: bool = False

    @property
    def steps(self) -> list[dict[str, Any]]:
        return [step for _, step in sorted(self.entries, key=lambda e: e[0])]


class RoutineStore:
    def __init__(self, db: Database, *, clock: Callable[[], datetime] | None = None) -> None:
        self._db = db
        self._db.script(_SCHEMA)
        self._clock = clock or (lambda: datetime.now(UTC))

    def save(self, name: str, steps: list[dict[str, Any]]) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO routines (name, steps, created_at) VALUES (?, ?, ?) ON CONFLICT(name) DO UPDATE "
                "SET steps=excluded.steps, created_at=excluded.created_at, played=0",
                (name, json.dumps(steps, ensure_ascii=False), to_wire(self._clock())),
            )

    def get(self, name: str) -> list[dict[str, Any]] | None:
        rows = self._db.query("SELECT steps FROM routines WHERE name=?", (name,))
        if not rows:
            return None
        steps = json.loads(rows[0]["steps"])
        # what was stored is checked again on the way out, as a WHOLE (Codex 34.04): one bad step, too many
        # steps or a screen task that is not last → nothing runs (a hand-edited database never widens it)
        valid = (
            isinstance(steps, list)
            and 0 < len(steps) <= MAX_STEPS
            and all(
                isinstance(s, dict)
                and isinstance(s.get("args"), dict)
                and recordable(str(s.get("tool")), s["args"])
                for s in steps
            )
            and all(s["tool"] != SCREEN_TOOL for s in steps[:-1])
        )
        if not valid:
            raise RoutineError(f"Die Routine „{name}“ ist beschädigt — ich spiele davon nichts ab.")
        return steps

    def exists(self, name: str) -> bool:
        return bool(self._db.query("SELECT 1 FROM routines WHERE name=?", (name,)))

    def played(self, name: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("UPDATE routines SET played = played + 1 WHERE name=?", (name,))

    def name_for(self, key: str) -> str | None:
        return next((r["name"] for r in self.all() if routine_key(r["name"]) == key), None)

    def delete(self, name: str) -> bool:
        with self._db.transaction() as conn:
            return conn.execute("DELETE FROM routines WHERE name=?", (name,)).rowcount > 0

    def all(self) -> list[dict[str, Any]]:
        rows = self._db.query("SELECT name, steps, created_at, played FROM routines ORDER BY name")
        return [
            {
                "name": r["name"],
                "steps": json.loads(r["steps"]),
                "created_at": r["created_at"],
                "played": r["played"],
            }
            for r in rows
        ]


REPLAYING: contextvars.ContextVar[bool] = contextvars.ContextVar("ace_routine_replay", default=False)


def is_noah_himself(ctx: Any) -> bool:
    """Noah's own live, untainted command — the only one that may start, save, drop or delete a routine."""
    from ace_kernel.taint import DEFAULT_TAINT_SOURCES

    return ctx is not None and ctx.actor == "noah" and ctx.live and not ctx.is_tainted(DEFAULT_TAINT_SOURCES)


class Recorder:
    """Watches the kernel executor while a recording runs; at most one recording at a time."""

    def __init__(self, *, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._lock = threading.Lock()
        self._current: Recording | None = None

    def start(self, name: str) -> None:
        with self._lock:
            self._expire()
            if self._current is not None:  # never thrown away unasked (Codex 34.05)
                raise RoutineError(
                    f"Ich nehme schon „{self._current.name}“ auf — "
                    "erst „Routine fertig“ oder „Aufnahme verwerfen“."
                )
            self._current = Recording(name, self._now())

    def freeze(self) -> Recording | None:
        """„Routine fertig“: the running recording, closed for new steps but left running until it is safely
        stored (Codex 34.07). Refused while one of its commands still runs (r1 R1.01)."""
        with self._lock:
            self._expire()
            current = self._current
            if current is not None and current.frozen:  # one save at a time owns it (r2 R2.02)
                raise RoutineError("Ich speichere die Routine gerade schon.")
            if current is not None and current.pending:
                raise RoutineError("Ein Befehl läuft noch — sag gleich noch einmal „Routine fertig“.")
            if current is not None:
                current.frozen = True
            return current

    def thaw(self, recording: Recording) -> None:
        """Storing failed: the recording goes on as before."""
        with self._lock:
            recording.frozen = False

    def finish(self, recording: Recording) -> None:
        with self._lock:
            if self._current is recording:
                self._current = None

    @property
    def recording(self) -> str | None:
        with self._lock:
            self._expire()
            return self._current.name if self._current else None

    def stop(self) -> Recording | None:
        with self._lock:
            self._expire()
            current, self._current = self._current, None
            return current

    def _expire(self) -> None:
        if self._current is not None and self._now() - self._current.started > MAX_RECORDING_S:
            self._current = None  # forgotten recordings end by themselves

    def target(self, tool: str | None = None) -> tuple[Recording, int] | None:
        """The recording a call belongs to and its start number — decided when the call STARTS (Codex): a
        call begun before the recording, after „Routine fertig“, or one a routine replays, never lands in it.
        Only calls of a recordable tool are counted (``tool`` None: any)."""
        if REPLAYING.get() or (tool is not None and tool not in RECORDABLE and tool != SCREEN_TOOL):
            return None
        with self._lock:
            self._expire()
            if self._current is None or self._current.frozen:
                return None
            self._current.started_calls += 1
            self._current.pending.add(self._current.started_calls)
            return self._current, self._current.started_calls

    def settle(self, into: tuple[Recording, int] | None) -> None:
        """The call has ended (in any way) — saving no longer waits for it."""
        if into is not None:
            with self._lock:
                into[0].pending.discard(into[1])

    def observe(
        self,
        into: tuple[Recording, int] | None,
        tool: str,
        args: dict[str, Any],
        ctx: Any,
        ok: bool,
        result: Any = None,
    ) -> None:
        """After the call: only Noah's own, live, untainted, successful, repeatable steps — and only into the
        recording that was running when it started (if that one is still running). The call counts as
        running until its step is written down — „Routine fertig“ never stores before that (r2 R2.01)."""
        try:
            self._commit(into, tool, args, ctx, ok, result)
        finally:
            self.settle(into)

    def _commit(
        self,
        into: tuple[Recording, int] | None,
        tool: str,
        args: dict[str, Any],
        ctx: Any,
        ok: bool,
        result: Any,
    ) -> None:
        if into is None or not is_noah_himself(ctx):
            return
        if not ok and tool != SCREEN_TOOL:
            return
        recording, seq = into
        # a failed screen task did things on screen too: kept nowhere, still the border (r1 R1.03)
        kept = (screen_args(args, result) if ok else {}) if tool == SCREEN_TOOL else args
        fits = recordable(tool, kept)
        if not fits and tool != SCREEN_TOOL:
            return
        snapshot = json.loads(json.dumps(kept, ensure_ascii=False))  # a frozen copy, nested values included
        with self._lock:
            if self._current is not recording or recording.frozen:
                return
            if tool == SCREEN_TOOL and (recording.screen_at is None or seq < recording.screen_at):
                # a screen task ends the routine, kept or not: what began after it is dropped (34.02/34.03)
                recording.screen_at = seq
                later = [e for e in recording.entries if e[0] > seq]
                recording.entries = [e for e in recording.entries if e[0] < seq]
                recording.missed += len(later)
            elif recording.screen_at is not None and seq > recording.screen_at:
                recording.missed += 1
                return
            if not fits:
                recording.missed += 1
                return
            recording.entries.append((seq, {"tool": tool, "args": snapshot}))
            if len(recording.entries) > MAX_STEPS:  # the EARLIEST started ones stay (r1 R1.02)
                recording.entries.remove(max(recording.entries, key=lambda e: e[0]))
                recording.missed += 1

    def wrap(self, executor: Any) -> None:
        """Every executor call is seen once it is done — the call itself is untouched (same checks, log)."""
        original = executor.execute

        def execute(name: str, args: dict[str, Any], ctx: Any) -> Any:
            into = self.target(name)
            try:
                outcome = original(name, args, ctx)
            except BaseException:
                self.settle(into)
                raise
            try:
                if getattr(outcome, "status", None) == "needs_approval":
                    self.settle(into)  # nothing happened yet: the approved call comes as its own call
                    return outcome
                ok = bool(getattr(outcome, "ok", False))
                self.observe(into, name, args, ctx, ok, getattr(outcome, "result", None))
            except Exception:  # noqa: BLE001 — recording is a courtesy, never a reason for a tool to fail
                self.settle(into)
            return outcome

        executor.execute = execute


def routines_window(
    items: list[dict[str, Any]], recording: str | None, describe: Callable[[str], str | None]
) -> dict[str, Any]:
    rows = []
    for item in items[:60]:
        steps = item["steps"]
        names = [describe(s["tool"]) or s["tool"] for s in steps[:6]]
        rows.append(
            {
                "id": f"routine-{routine_key(item['name'])}",
                "title": item["name"].capitalize()[:200],
                "detail": (f"{len(steps)} Schritte: " + " · ".join(names) + (" …" if len(steps) > 6 else ""))[
                    :500
                ],
                "chip": {"label": f"{item['played']}× gespielt"[:40], "tone": "neutral"},
            }
        )
    actions = [{"id": "refresh", "label_de": "Aktualisieren"}]
    for item in items[:9]:
        actions.append(
            {"id": f"routine_play:{routine_key(item['name'])}", "label_de": f"Abspielen: {item['name']}"[:80]}
        )
        actions.append(
            {"id": f"routine_delete:{routine_key(item['name'])}", "label_de": f"Löschen: {item['name']}"[:80]}
        )
    title = f"Routinen — nimmt gerade „{recording}“ auf" if recording else "Routinen"
    return {
        "id": "app-routines",
        "type": "list",
        "title": title[:200],
        "workspace": "system",
        "monitor": "os",
        "data": {
            "items": rows,
            "empty_text": EMPTY_TEXT,
        },
        "actions": actions[:20],
    }
