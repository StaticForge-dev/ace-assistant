"""Ace notices his own errors and offers to fix them (M9d, Noah 2026-11-06: „wenn es ein Problem gibt, soll
er es selber fixen können … ich will das nicht wieder über Claude Code regeln“).

The watch reads the action log (M9a): the same tool failing again and again, or a claim the honesty gate had
to replace, becomes ONE proposal — „Mir ist ein Fehler aufgefallen … Sag ‚Ja, reparier das‘“. Noah's yes
starts the Dev agent with exactly that finding (a clone, tests, Codex; merged only after his second yes on
the card, the security core stays locked — ``dev_agent.PROTECTED``). Nothing runs without Noah.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from .limits import logged_out

WINDOW = timedelta(minutes=30)
REPEATS = 2  # the same tool failing this often in the window is worth a fix
FRESH = timedelta(minutes=5)  # how long a rough yes still answers the proposal
_EXPECTED = ("freigabe", "abgelehnt", "not-aus", "abgebrochen", "gesperrt", "nicht verbunden", "fehlt der",
             "schlüssel", "limit", "abmeldung", "deckel", "guthaben", "needs_approval",
             "gerade schon", "auf welchen kanal", "kein fertiges", "mehrere fertige", "schon für",
             "noch kein fertiger", "schon geplant")  # fmt: skip
_NEVER = ("dev.", "honesty", "social.")


class RepairWatch:
    def __init__(self, log: Any, clock: Callable[[], datetime] = datetime.now) -> None:
        self._log = log
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: str | None = None
        self._offered: set[str] = set()  # one proposal per tool per session
        self._at = datetime.min  # when the pending proposal was said
        self._heard = 0
        self._heard_at = 0  # … when the proposal was said: the rough yes must be the very next one

    def check(self) -> str | None:
        """A new proposal for Noah (the sentence to say), or None."""
        now = self._clock()
        failed: Counter[str] = Counter()
        reasons: dict[str, list[str]] = {}
        gates = 0
        for entry in self._log.recent(self._log.KEEP):
            try:
                when = datetime.fromisoformat(str(entry.get("ts")))
            except ValueError:
                continue
            if now - when > WINDOW or entry.get("ok") or entry.get("status") == "pending":
                continue
            tool, text = str(entry.get("tool", "")), str(entry.get("text", ""))
            if entry.get("kind") == "gate":
                gates += 1
                continue
            if tool.startswith(_NEVER) or any(word in text.lower() for word in _EXPECTED) or logged_out(text):
                continue
            failed[tool] += 1
            reasons.setdefault(tool, []).append(text[:160])
        with self._lock:
            if self._pending is not None:
                return None
            for tool, count in failed.most_common():
                if count >= REPEATS and tool not in self._offered:
                    self._offered.add(tool)
                    self._at, self._heard_at = now, self._heard
                    why = " | ".join(dict.fromkeys(reasons[tool]))[:400]
                    self._pending = (
                        f"Selbstreparatur: Das Werkzeug {tool} ist in den letzten 30 Minuten {count}-mal "
                        f"fehlgeschlagen ({why}). Finde die Ursache im Code und behebe sie mit einem Test; "
                        "ändere nichts an Sicherheit, Freigaben, Geld oder Konfiguration."
                    )
                    return (
                        f"Mir ist ein Fehler aufgefallen: {tool} hat {count}-mal nicht geklappt. Soll ich "
                        "das selbst reparieren? Sag „Ja, reparier das“ — übernommen wird erst nach deinem Ja."
                    )
            if gates >= REPEATS and "honesty" not in self._offered:
                self._offered.add("honesty")
                self._at, self._heard_at = now, self._heard
                self._pending = (
                    "Selbstreparatur: Das Gehirn hat in den letzten 30 Minuten mehrfach Dinge behauptet, die "
                    "nicht passiert sind (Ehrlichkeits-Sperre griff). Prüfe, welches Werkzeug fehlte oder "
                    "falsch angeboten wurde (voice/brain_tools.py), und behebe es mit einem Test — die "
                    "Sperre selbst nie lockern."
                )
                return (
                    "Mir ist aufgefallen, dass ich mehrmals etwas behaupten wollte, das ich nicht belegen "
                    "kann. Soll ich nachsehen, woran das liegt? Sag „Ja, reparier das“."
                )
        return None

    def pending(self) -> bool:
        """A proposal waits AND was said just now — the rough yes („ja, behebe den Fehler“) belongs to it only
        right after the question (Codex r1: an old proposal must not catch a later talk about a mail)."""
        with self._lock:
            return (
                self._pending is not None
                and self._clock() - self._at <= FRESH
                and self._heard - self._heard_at <= 1
            )

    def heard(self, _text: str = "") -> None:
        """Voice hook: Noah said a sentence (counted before the reflexes read it)."""
        with self._lock:
            self._heard += 1

    def take(self) -> str | None:
        """Noah said yes: the finding as the Dev agent's order (once)."""
        with self._lock:
            goal, self._pending = self._pending, None
        return goal


_current: RepairWatch | None = None


def use(watch: RepairWatch | None) -> None:
    global _current
    _current = watch


def current() -> RepairWatch | None:
    return _current


#: the voice server's „restart when idle“ (True = it will restart itself); None outside the voice server
_restart: Callable[[], bool] | None = None


def use_restart(restart: Callable[[], bool] | None) -> None:
    global _restart
    _restart = restart


def restart_soon() -> bool:
    """After a merged fix: True = Ace restarts himself as soon as nothing runs; False = only after the next
    manual start (not started by start-ace.cmd, or no voice server in this process)."""
    return _restart() if _restart is not None else False
