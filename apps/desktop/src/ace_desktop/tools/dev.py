"""The Dev agent as kernel tools (PLAN §8 „Dev … Merge nach Freigabe“).

* ``dev.start`` — „Dev-Auftrag: …“: only Noah himself (live, untainted); runs in the background, the window
  „Dev-Aufträge“ shows the result (tests, Codex, files).
* ``dev.merge`` — „Übernehmen“: the policy ASKS (approval card bound to run + commit); approved, the branch is
  merged into Noah's repository (or waits there).
* ``dev.discard`` / ``dev.show_window``.

None is offered to the voice brain; the order text never reaches a free model.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from ace_kernel.executor import RUNNING_CONTEXT
from ace_kernel.tools import ToolRegistry
from loguru import logger

from ..agents import should_stop, traced
from ..routines import is_noah_himself
from . import Spoken, ToolEnv


def restart_after_merge(repo: Path, row: dict[str, Any]) -> str | None:
    """M9d: a merged fix becomes live by Ace restarting himself — the sentence for Noah; None = he cannot
    (not started by start-ace.cmd), the merge's own „nach dem nächsten Neustart“ stays true."""
    from .. import self_repair
    from ..dev_agent import Git

    if not self_repair.restart_soon():
        return None
    said = "Getestet und übernommen — ich starte mich gleich selbst neu, damit der Fix wirkt."
    try:
        files = Git(repo, clone=False)("diff", "--name-only", row["base"], row["commit_sha"])
    except Exception:  # noqa: BLE001 — files unknown: never claim the restart covers everything
        files = "apps/hud/"
    if "apps/hud/" in files:  # the restart reloads Python only; Ace-OS is built by start-ace.cmd
        said += " Die Änderung an Ace-OS wirkt erst, wenn du Ace ganz neu startest."
    return said


def remember_solution(env: ToolEnv, row: dict[str, Any]) -> str | None:
    """Noah 17.11.: a solved error goes into the Brain at once (a page „Lösung-…“, a new star in the HUD).
    Never fails the merge: a vault that cannot be written only leaves a log line."""
    from ..brain_ingest import write_solution

    vault = getattr(env.brain, "_vault", None)
    if vault is None:
        return None
    try:
        env.killswitch.ensure_allowed()
        day = env.brain.today().isoformat()
        name = write_solution(vault, row["goal"], row["commit_sha"], day)
        if name and env.hud is not None and env.hud.connected:  # Codex high r1: a HUD error never escapes
            env.hud.post({"kind": "brain.changed", "payload": {}})
    except Exception as exc:  # noqa: BLE001 — the fix is merged; the page is a bonus
        logger.warning(f"Lösung nicht ins Brain geschrieben: {type(exc).__name__}")
        return None
    return name


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    desk: Any = env.dev
    if desk is None:
        return

    def show() -> bool:
        hub = env.hud
        if hub is None or not hub.connected:
            return False
        env.killswitch.ensure_allowed()
        hub.publish({"kind": "window", "payload": desk.window()})
        return True

    def refresh() -> None:
        try:
            show()
        except Exception:  # noqa: BLE001 — the state is stored; a window that did not update is no failure
            pass

    @registry.tool(domain="dev", operation="start", mutating=True, data_class_out="sensitive")
    def start(goal: str) -> str:
        """Ace ändert seinen eigenen Code in einem Klon (Branch, Tests, Codex-Prüfung) — übernommen erst mit
        Noahs Freigabe."""
        from ..dev_agent import MAX_GOAL, DevError

        if not is_noah_himself(RUNNING_CONTEXT.get()):
            raise DevError("Dev-Aufträge gibt nur Noah selbst.")
        text = " ".join((goal or "").split())
        if len(text) < 12 or len(text) > MAX_GOAL:
            raise DevError("Bitte den Dev-Auftrag in einem Satz oder zwei.")
        return begin(text)

    @registry.tool(domain="dev", operation="repair", mutating=True, data_class_out="sensitive")
    def repair() -> str:
        """Noah sagt Ja zu Aces eigenem Reparatur-Vorschlag (M9d): der Befund wird ein Dev-Auftrag."""
        from .. import self_repair
        from ..dev_agent import MAX_GOAL, DevError

        if not is_noah_himself(RUNNING_CONTEXT.get()):
            raise DevError("Eine Reparatur startet nur Noah selbst.")
        watch = self_repair.current()
        goal = watch.take() if watch is not None else None
        if not goal:
            return "Mir ist gerade kein Fehler aufgefallen, den ich reparieren könnte."
        return begin(" ".join(goal.split())[:MAX_GOAL])

    def begin(text: str) -> str:
        from ..projects import without_secrets

        text = without_secrets(text)  # Codex 21.05: also stored, prompted and in the commit message
        env.killswitch.ensure_allowed()
        run_id = desk.store.start(text, desk._today())  # noqa: SLF001 — the desk's own Berlin day

        def run() -> None:
            try:
                state = desk.run(run_id, lambda: not env.killswitch.is_set() and not should_stop())
            except Exception as exc:  # noqa: BLE001 — the run's end state is stored by desk.run
                logger.warning(f"Dev-Auftrag: {type(exc).__name__}")
                state = "failed"
            logger.info(f"Dev-Auftrag {run_id}: {state}")
            refresh()

        try:
            threading.Thread(target=traced("dev", "Dev-Auftrag", run), name="dev", daemon=True).start()
        except Exception:  # no worker: the reserved run must not block every later one (Codex 21.13)
            desk.store.update(run_id, expect="running", state="failed", note="nicht gestartet")
            raise
        refresh()
        return Spoken(
            "Ich arbeite daran — in einer Kopie. Tests und Codex-Prüfung laufen danach; übernommen wird "
            "nur mit deiner Freigabe."
        )

    @registry.tool(domain="dev", operation="merge", mutating=True, data_class_out="sensitive")
    def merge(run: str, commit: str) -> str:
        """Testet einen von Codex geprüften Dev-Auftrag (genau diesen Commit) und übernimmt ihn, wenn grün."""
        from ..dev_agent import DevError

        row = desk.store.get(run)
        if row is None or row["state"] != "ready" or row["commit_sha"] != commit:
            raise DevError("Dieser Dev-Auftrag ist nicht (mehr) zum Übernehmen bereit.")
        env.killswitch.ensure_allowed()
        notify = env.hud

        def work() -> None:
            said = desk.merge(run, commit, lambda: not env.killswitch.is_set() and not should_stop())
            done = desk.store.get(run)
            if done is not None and done["state"] == "merged":
                remember_solution(env, done)  # before the restart: the lesson must not wait for it
                if (
                    env.killswitch.is_set() or should_stop()
                ):  # stopped after the merge: no self-restart (21.10)
                    said += " Neustart nicht ausgelöst (gestoppt) — der Fix wirkt nach dem nächsten Neustart."
                else:
                    said = restart_after_merge(desk._repo, done) or said  # noqa: SLF001 — the desk's own repo
            logger.info(f"Dev-Auftrag {run}: {said}")
            refresh()
            if notify is not None and notify.connected:
                notify.publish({"kind": "toast", "payload": {"tone": "live", "text": said[:300]}})

        threading.Thread(
            target=traced("dev", "Testen + Übernehmen", work), name="dev-merge", daemon=True
        ).start()
        return Spoken("Freigegeben — ich teste jetzt und übernehme nur, wenn alles grün ist.")

    @registry.tool(domain="dev", operation="discard", mutating=True, data_class_out="sensitive")
    def discard(run: str) -> str:
        """Verwirft einen Dev-Auftrag (der Branch bleibt im Klon, wird aber nie übernommen)."""
        desk.discard(run)
        refresh()
        return Spoken("Verworfen.")

    @registry.tool(domain="dev", operation="read", mutating=False, data_class_out="sensitive")
    def show_window() -> str:
        """Zeigt das Fenster „Dev-Aufträge“ und sagt, was die neuesten bedeuten."""
        from ..dev_agent import dev_brief

        brief = dev_brief(desk.store.all(5))
        return Spoken(f"Die Dev-Aufträge sind offen. {brief}" if show() else brief)
