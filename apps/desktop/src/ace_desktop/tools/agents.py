"""The HUD app „Agenten“ and pausing an agent as kernel tools (PLAN §8: Abbruch per Klick/Stimme).

* ``agents.show`` — the window: profiles + live measurement of every clock.
* ``agents.pause`` / ``agents.resume`` — the agent's clocks skip their rounds until resumed (kept across a
  restart). Nothing outside Ace changes; a round that is already running ends normally.
"""

from __future__ import annotations

from typing import Any

from ..agents import AgentBoard, BrokenProfile, Profile, agents_window
from . import Spoken


class AgentError(RuntimeError):
    pass


def register_reports(kernel: Any, hud: Any, apps: Any) -> None:
    """„Was hast du gerade gemacht?“ → Live-Aktivität · „Wochenrückblick“ → Rückblick (audit log)."""
    registry = kernel.registry

    def show(app: str) -> bool:
        if hud is None or not hud.connected:
            return False
        hud.publish({"kind": "window", "payload": apps.build(app)})
        return True

    @registry.tool(
        domain="ui", operation="activity", mutating=False, data_class_out="personal", name="ui.activity"
    )
    def activity() -> str:
        """Zeigt die Live-Aktivität: was Ace gerade getan hat, in Worten, aus dem Audit-Log."""
        return Spoken(
            "Hier ist, was ich zuletzt getan habe." if show("activity") else "Ace-OS ist nicht verbunden."
        )

    @registry.tool(
        domain="ui", operation="review", mutating=False, data_class_out="personal", name="ui.review"
    )
    def review() -> str:
        """Zeigt den Wochenrückblick: was Ace diese Woche getan hat, im Vergleich zur Vorwoche."""
        return Spoken("Hier ist der Wochenrückblick." if show("review") else "Ace-OS ist nicht verbunden.")


def register(
    kernel: Any, hud: Any, board: AgentBoard, profiles: list[Profile], broken: list[BrokenProfile]
) -> None:
    registry = kernel.registry
    by_name = {p.name: p for p in profiles}

    def show() -> bool:
        if hud is None or not hud.connected:
            return False
        hud.publish({"kind": "window", "payload": agents_window(profiles, broken, board)})
        return True

    def known(agent: str) -> Profile:
        profile = by_name.get(agent)
        if profile is None:
            raise AgentError("Diesen Agenten kenne ich nicht.")
        if profile.status == "geplant":
            raise AgentError(f"Der {profile.title} ist noch nicht gebaut.")
        return profile

    def pick(agent: str) -> Profile:
        profile = known(agent)
        if not board.has_clock(agent):
            raise AgentError(f"Der {profile.title} arbeitet nur auf Zuruf — da gibt es nichts anzuhalten.")
        return profile

    def refresh() -> None:
        try:
            show()
        except Exception:  # noqa: BLE001 — the window is a courtesy; the change is done
            pass

    @registry.tool(
        domain="agents", operation="read", mutating=False, data_class_out="personal", name="agents.show"
    )
    def show_window() -> str:
        """Zeigt die Agenten: wer was tut, was gerade läuft, was pausiert ist."""
        return Spoken("Hier sind die Agenten." if show() else "Ace-OS ist nicht verbunden.")

    @registry.tool(domain="agents", operation="pause", mutating=True, data_class_out="personal")
    def pause(agent: str) -> str:
        """Pausiert einen Agenten (seine Zeitgeber setzen aus, bis Noah ihn fortsetzt)."""
        profile = pick(agent)
        kernel.killswitch.ensure_allowed()
        fresh = board.pause(profile.name)
        refresh()
        if not fresh:
            return Spoken(f"Der {profile.title} ist schon pausiert.")
        running = [t.label for t in board.tracks(profile.name) if t.running_since is not None]
        tail = f" {', '.join(running)} läuft noch zu Ende." if running else ""
        return Spoken(f"Der {profile.title} ist pausiert.{tail}")

    @registry.tool(domain="agents", operation="cancel", mutating=True, data_class_out="personal")
    def cancel(agent: str) -> str:
        """Bricht ab, was ein Agent gerade tut (Zeitgeber laufen danach normal weiter)."""
        profile = known(agent)
        kernel.killswitch.ensure_allowed()
        running = board.cancel(profile.name)
        refresh()
        # measured, never claimed: the abort is REQUESTED — work stops at its next check (38.07)
        rest = [
            t.label for t in board.tracks(profile.name) if t.running_since is not None and not t.cancellable
        ]
        tail = f" {', '.join(rest)} lässt sich nicht abbrechen und läuft kurz zu Ende." if rest else ""
        if not running:
            if rest:
                return Spoken(f"Beim {profile.title} gibt es nichts abzubrechen.{tail}")
            return Spoken(f"Beim {profile.title} läuft gerade nichts.")
        return Spoken(
            f"Abbruch angefordert: {', '.join(running)} — stoppt an der nächsten Prüfstelle. "
            f"Was halb fertig war, wird geprüft.{tail}"
        )

    @registry.tool(domain="agents", operation="resume", mutating=True, data_class_out="personal")
    def resume(agent: str) -> str:
        """Setzt einen pausierten Agenten fort."""
        profile = pick(agent)
        kernel.killswitch.ensure_allowed()
        fresh = board.resume(profile.name)
        refresh()
        return Spoken(f"Der {profile.title} läuft wieder." if fresh else f"Der {profile.title} lief schon.")
