"""Routines as kernel tools (PLAN §10) — see ``ace_desktop.routines`` for what may be recorded.

``routines.record`` / ``.save`` / ``.discard`` / ``.play`` / ``.delete`` / ``.show``. Playing runs every
stored step through the kernel executor again, under the caller's provenance (a tainted job stays
tainted); it stops at the first step that fails or needs an approval, at „Ace stopp“ and at „Brich den
Operator ab“. A stored screen task is the exception: it needs an approval every time, so its card becomes
the answer of the play (``NeedsApproval``) and Noah's yes runs it as ``pc.replay``."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from ace_kernel.executor import RUNNING_CONTEXT, NeedsApproval
from ace_kernel.taint import ExecContext

from ..agents import activity, should_stop
from ..routines import (
    MAX_STEPS,
    REPLAYING,
    SCREEN_TOOL,
    Recorder,
    RoutineError,
    RoutineStore,
    clean_name,
    is_noah_himself,
    routines_window,
)
from . import Spoken


def _bind_program(program: str) -> tuple[str, str]:
    from ..operator import bind_program  # noqa: PLC0415 — Windows-only desktop code, loaded on demand

    return bind_program(program)


def register(
    kernel: Any,
    hud: Any,
    store: RoutineStore,
    recorder: Recorder,
    describe: Any,
    bind: Callable[[str], tuple[str, str]] = _bind_program,
) -> None:
    registry = kernel.registry

    def show() -> bool:
        if hud is None or not hud.connected:
            return False
        hud.publish({"kind": "window", "payload": routines_window(store.all(), recorder.recording, describe)})
        return True

    def only_noah() -> None:
        """Starting, saving, dropping or deleting a routine: Noah's own live word only (Codex) — never a
        background job, never something derived from foreign content."""
        if not is_noah_himself(RUNNING_CONTEXT.get()):
            raise RoutineError("Routinen nimmt nur Noah selbst auf.")

    def refresh() -> None:
        try:
            show()
        except Exception:  # noqa: BLE001 — the window is a courtesy
            pass

    @registry.tool(domain="routines", operation="record", mutating=True, data_class_out="personal")
    def record(name: str) -> str:
        """Beginnt eine Routine aufzunehmen: Noahs folgende wiederholbare Befehle werden mitgeschrieben."""
        clean = clean_name(name)
        only_noah()
        kernel.killswitch.ensure_allowed()
        if store.exists(clean):  # never overwritten by accident (Codex 34.06)
            raise RoutineError(
                f"Eine Routine „{clean}“ gibt es schon — lösch sie erst oder nimm einen anderen Namen."
            )
        recorder.start(clean)
        refresh()
        return Spoken(f"Ich nehme „{clean}“ auf. Sag danach „Routine fertig“.")

    @registry.tool(domain="routines", operation="save", mutating=True, data_class_out="personal")
    def save() -> str:
        """Beendet die Aufnahme und speichert die Routine."""
        only_noah()
        kernel.killswitch.ensure_allowed()
        done = recorder.freeze()
        if done is None:
            raise RoutineError("Es läuft keine Aufnahme.")
        if not done.steps:
            recorder.finish(done)
            raise RoutineError("Ich habe nichts Wiederholbares aufgenommen — nichts gespeichert.")
        try:
            store.save(done.name, done.steps)
        except BaseException:
            recorder.thaw(done)  # a failing save leaves the recording running: „Routine fertig“ again (34.07)
            raise
        recorder.finish(done)
        refresh()
        left_out = f" {done.missed} davon konnte ich nicht übernehmen." if done.missed else ""
        return Spoken(f"Routine „{done.name}“ gespeichert: {len(done.steps)} Schritte.{left_out}")

    @registry.tool(domain="routines", operation="discard", mutating=True, data_class_out="personal")
    def discard() -> str:
        """Bricht die laufende Aufnahme ab, ohne etwas zu speichern."""
        only_noah()
        done = recorder.stop()
        refresh()
        return Spoken("Aufnahme verworfen." if done else "Es lief keine Aufnahme.")

    @registry.tool(domain="routines", operation="play", mutating=True, data_class_out="personal")
    def play(name: str) -> str:
        """Spielt eine gespeicherte Routine ab — jeder Schritt läuft wieder durch alle Prüfungen."""
        clean = clean_name(name)
        steps = store.get(clean)
        if steps is None:
            raise RoutineError(f"Eine Routine „{clean}“ kenne ich nicht.")
        outer = RUNNING_CONTEXT.get()
        ctx = ExecContext(
            actor=outer.actor if outer else "noah",
            host="desktop",
            live=outer.live if outer else True,
            correlation_id=outer.correlation_id if outer and outer.correlation_id else uuid.uuid4().hex,
            provenance=[dict(p) for p in outer.provenance] if outer else [],
        )
        if outer is not None:
            ctx._cleared_upto = outer._cleared_upto
        if not ctx.provenance:
            ctx.add_provenance("noah")
        done = 0
        known = len(ctx.provenance)
        replay = REPLAYING.set(True)  # its own steps are never recorded into a running recording
        try:
            with activity("operator", f"Routine {clean}"):
                for step in steps[:MAX_STEPS]:
                    if kernel.killswitch.is_set() or should_stop():
                        raise RoutineError(
                            f"Routine „{clean}“ angehalten nach {done} von {len(steps)} Schritten."
                        )
                    if step["tool"] == SCREEN_TOOL:
                        task = step["args"]
                        window, title = bind(task["program"])
                        outcome = kernel.executor.execute(
                            "pc.replay",
                            {**task, "window": window, "title": title},
                            ctx,
                        )
                        if outcome.status == "needs_approval":
                            raise NeedsApproval(outcome)
                    else:
                        outcome = kernel.executor.execute(step["tool"], dict(step.get("args") or {}), ctx)
                    if not outcome.ok:
                        why = (
                            "braucht deine Freigabe"
                            if outcome.status == "needs_approval"
                            else (outcome.error or {}).get("message_de", "ging nicht")
                        )
                        raise RoutineError(
                            f"Routine „{clean}“: Schritt {done + 1} {why} — danach angehalten."
                        )
                    done += 1
        finally:
            REPLAYING.reset(replay)
            if outer is not None:  # whatever the steps read taints the calling job too (Codex)
                outer.provenance.extend(ctx.provenance[known:])
        store.played(clean)
        refresh()
        return Spoken(f"Routine „{clean}“ erledigt.")

    @registry.tool(domain="routines", operation="delete", mutating=True, data_class_out="personal")
    def delete(name: str) -> str:
        """Löscht eine gespeicherte Routine."""
        clean = clean_name(name)
        only_noah()
        kernel.killswitch.ensure_allowed()
        if not store.delete(clean):
            raise RoutineError(f"Eine Routine „{clean}“ gibt es nicht.")
        refresh()
        return Spoken(f"Routine „{clean}“ gelöscht.")

    @registry.tool(
        domain="routines", operation="read", mutating=False, data_class_out="personal", name="routines.show"
    )
    def show_window() -> str:
        """Zeigt die gespeicherten Routinen."""
        return Spoken("Hier sind deine Routinen." if show() else "Ace-OS ist nicht verbunden.")
