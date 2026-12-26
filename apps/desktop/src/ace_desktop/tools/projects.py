"""The Auftrags-Agent as kernel tools — see ``ace_desktop.projects``.

``projects.plan`` (a plan, nothing runs) · ``projects.start`` (Noah's „Los“: exactly the plan Ace just
announced) · ``projects.cancel`` (a running order — or, for an idle daily order, its repetition) ·
``projects.show``. Planning and running happen in the background: the voice, „Ace stopp“ and the HUD never
wait for them. Only Noah himself (live, untainted) plans or starts an order. Spoken/toast messages stay
generic — what an order is about is shown in the window only (Codex review 2026-10-12)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ace_kernel.executor import RUNNING_CONTEXT

from ..agents import should_stop, traced
from ..projects import (
    ProjectDesk,
    ProjectError,
    clean_goal,
    pick_project,
    project_detail_window,
    projects_brief,
    projects_window,
    steps_text,
)
from ..routines import is_noah_himself
from . import Spoken

AGENT = "auftrag"


def register(kernel: Any, hud: Any, desk: ProjectDesk, notify: Callable[[str], None]) -> None:
    registry = kernel.registry
    kill = kernel.killswitch
    planning_slot = threading.Lock()  # one ``projects.plan`` thread at a time, decided before „Mach ich“

    def publish(window: dict[str, Any]) -> bool:
        """True only when the window went out over an open Ace-OS connection (``Hub.publish`` counts the
        HUDs it was sent to — Codex round 3: connected alone is not delivered)."""
        if hud is None or not hud.connected:
            return False
        return bool(hud.publish({"kind": "window", "payload": window}))

    def refresh() -> None:
        try:
            desk.store.expire_drafts()  # an old plan never shows a „Los“ button
            publish(projects_window(desk.store.all()))
        except Exception:  # noqa: BLE001 — the window is a courtesy
            pass

    def only_noah() -> None:
        if not is_noah_himself(RUNNING_CONTEXT.get()):
            raise ProjectError("Aufträge gibt nur Noah selbst.")

    def alive() -> bool:
        return not kill.is_set() and not should_stop()

    def background(label: str, fn: Callable[[], None]) -> None:
        threading.Thread(target=traced(AGENT, label, fn), name=f"auftrag-{label}", daemon=True).start()

    def say(text: str) -> None:
        try:
            notify(text)
        except Exception:  # noqa: BLE001 — voice/HUD may be gone; the window shows the state anyway
            pass

    def run_now(pid: str, token: str) -> None:
        def run() -> None:
            try:
                state = desk.run(pid, token, alive)
            finally:
                refresh()
            if state in ("failed", "cancelled"):
                say("Ein Auftrag wurde angehalten — Details im Fenster „Aufträge“.")

        try:
            background("Lauf", run)
        except Exception:  # the claim never stays 'running' without a run (Codex round 2)
            desk.abandon(pid, token, "Lauf ließ sich nicht starten")
            raise

    def offer(pid: str) -> bool:
        """Show the plan in Ace-OS; only a plan that ARRIVED there can be started (Codex round 2)."""
        row = desk.store.get(pid)
        if row is None or row["state"] != "draft":
            return False
        return desk.offer(pid, lambda: publish(project_detail_window(row)))

    @registry.tool(domain="projects", operation="plan", mutating=True, data_class_out="personal")
    def plan(goal: str, go: bool = False) -> str:
        """Großer, mehrstufiger Auftrag (recherchieren, erstellen, Verkauf vorbereiten, täglich wiederholen):
        ich mache zuerst einen Plan. goal = Noahs Auftrag an mich in seinen Worten („du“ = ich) — nie „Ace“ in
        der dritten Person. go=true, wenn Noah sagt „ich will/möchte, dass du …“: dann lege ich
        nach dem Plan sofort los, sonst erst nach Noahs „Los“."""
        clean = clean_goal(goal)
        only_noah()
        kill.ensure_allowed()
        if not planning_slot.acquire(blocking=False):
            raise ProjectError("Ich plane gerade schon einen Auftrag — den nächsten sag mir danach.")

        def go_now(pid: str) -> bool:
            """Noah 2026-11-11: his wish IS the „Los“ — through the shown plan's own button secret."""
            row = desk.store.get(pid)
            if row is None:
                return False
            try:
                token = desk.start(pid, row["plan_hash"], button=desk.button_secret(pid))
            except ProjectError:
                return False
            if token is None:
                return False
            run_now(pid, token)
            refresh()
            return True

        def announce(pid: str, made: Any) -> None:
            shown = offer(pid)
            refresh()
            noah = sum(1 for s in made.steps if s.kind == "noah")
            daily = " Er läuft danach jeden Tag." if made.repeat == "daily" else ""
            older = [r["title"] for r in desk.store.all()
                     if r["repeat"] == "daily" and r["id"] != pid
                     and r["state"] not in ("draft", "expired")]  # only a started one repeats  # fmt: skip
            if daily and older:
                daily += f" Auch „{older[0]}“ läuft noch täglich, Ende im Fenster „Aufträge“."
            if shown and go and go_now(pid):
                say(
                    f"Ich lege los: {len(made.steps)} Schritte, {noah} davon für dich.{daily} "
                    "Details im Fenster „Aufträge“."
                )
            elif shown:
                say(
                    f"Der Plan steht: {len(made.steps)} Schritte, {noah} davon für dich.{daily} "
                    "Er ist im Fenster „Aufträge“. Sag „Los“, dann lege ich los."
                )
            elif hud is not None and hud.connected:
                say("Der Plan steht. Sag „Zeig mir die Aufträge“ und dann „Los“.")
            else:
                say(
                    "Der Plan steht — aber Ace-OS ist nicht verbunden. Öffne Ace-OS und sag "
                    "„Zeig mir die Aufträge“; erst dann kann es losgehen."
                )

        def run() -> None:
            try:
                desk.plan(clean, alive, announce)
            except ProjectError as exc:
                say(f"Den Auftrag konnte ich nicht planen: {exc}")
            except Exception as exc:  # noqa: BLE001 — never a silent end
                say(f"Den Auftrag konnte ich nicht planen ({type(exc).__name__}).")
            finally:
                planning_slot.release()

        try:
            background("Plan", run)
        except Exception:  # the slot never stays taken without a planner thread
            planning_slot.release()
            raise
        if go:
            return Spoken("Mach ich — ich plane kurz und lege dann los.")
        return Spoken("Ich plane den Auftrag — das dauert etwa eine Minute.")

    @registry.tool(domain="projects", operation="start", mutating=True, data_class_out="personal")
    def start(project: str = "", button: str = "") -> str:
        """Startet den gerade angesagten Plan (Noahs „Los“): genau diesen, bis 10 Minuten nach der Ansage."""
        only_noah()
        kill.ensure_allowed()
        key = project.strip()
        if key and not button:  # naming an order is the button's privilege — it proves it with its secret
            raise ProjectError("Diesen Auftrag startet nur der Knopf am Plan.")
        if not key and desk.state() == "planning":
            raise ProjectError("Ich plane noch. Sobald der Plan steht, sage ich Bescheid — dann „Los“.")
        row = desk.store.get(key) if key else desk.store.latest("draft")
        if row is None or row["state"] != "draft":
            raise ProjectError("Kein Plan wartet auf dein „Los“.")
        token = desk.start(row["id"], row["plan_hash"], button=button or None)
        if token is None:
            raise ProjectError(
                "„Los“ gilt nur direkt nach dem angesagten Plan. Sag „Zeig mir die Aufträge“ "
                "und dann „Los“ — oder drück den Knopf am Plan."
            )
        run_now(row["id"], token)
        refresh()
        return Spoken("Los geht's. Ich melde mich, wenn der Auftrag fertig ist.")

    @registry.tool(domain="projects", operation="cancel", mutating=True, data_class_out="personal")
    def cancel(project: str = "") -> str:
        """Bricht den laufenden Auftrag ab; bei einem ruhenden täglichen Auftrag endet die Wiederholung."""
        only_noah()
        key = project.strip()
        row = desk.store.get(key) if key else (desk.store.latest("running"))
        if row is not None and desk.cancel(row["id"]):
            return Spoken("Ich breche den Auftrag ab.")
        if row is not None and key and desk.store.stop_repeating(row["id"]):
            refresh()
            return Spoken("Der Auftrag läuft nicht mehr täglich.")
        if not key and desk.abort_planning():  # Codex 21.09: still planning — never started afterwards
            return Spoken("Ich breche die Planung ab.")
        raise ProjectError("Es läuft gerade kein Auftrag.")

    @registry.tool(  # mutating: showing the waiting plan makes it startable (Codex round 4)
        domain="projects", operation="read", mutating=True, data_class_out="personal", name="projects.show"
    )
    def show_window() -> str:
        """Zeigt alle Aufträge mit Stand, Schritten und Ordner."""
        desk.store.expire_drafts()
        rows = desk.store.all()
        shown = publish(projects_window(rows))
        brief = projects_brief(rows) or "Du hast keine Aufträge."
        draft = desk.store.latest("draft")
        if (
            shown
            and draft is not None
            and is_noah_himself(RUNNING_CONTEXT.get())
            and offer(draft["id"])  # the waiting (still fresh) plan is shown in full again
        ):
            daily = " Er läuft danach jeden Tag." if draft["repeat"] == "daily" else ""
            return Spoken(f"Hier sind deine Aufträge. {brief} Der neue Plan wartet.{daily} Sag „Los“.")
        return Spoken(f"Hier sind deine Aufträge. {brief}" if shown else brief)

    @registry.tool(domain="projects", operation="read", mutating=False, data_class_out="personal")
    def steps(auftrag: str = "") -> str:
        """Liest die Schritte eines Auftrags (wer, was genau, erledigt oder offen), damit Ace sie Noah Schritt
        für Schritt erklären kann. ``auftrag``: Wörter aus dem Titel, leer = der aktuelle."""
        row = pick_project(desk.store.all(), auftrag)
        if row is None:
            raise ProjectError("Du hast keine Aufträge.")
        return steps_text(row)  # plain text: the brain reads it and explains (brain_tools.READS)


class DailyOrders:
    """Daily orders from ``DAILY_HOUR`` (BrainClock calls ``run_day``): same plan, new folder, once a day."""

    hour = 10

    def __init__(self, desk: ProjectDesk) -> None:
        self._desk = desk

    def run_day(self, go: Callable[[], bool]) -> list[str]:
        notes = []
        for row in self._desk.store.due_daily():
            if not go():
                break
            try:
                token = self._desk.start(row["id"], row["plan_hash"], daily=True)
            except ProjectError:
                break  # another order runs: the next round tries again
            if token is None:
                continue
            notes.append(f"täglicher Auftrag: {self._desk.run(row['id'], token, go)}")
        return notes
