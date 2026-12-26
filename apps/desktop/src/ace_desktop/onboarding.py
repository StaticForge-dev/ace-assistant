"""Geführte Einrichtung (PLAN §11 „Onboarding-Assistent (Checkliste, ‚verbunden/fehlt‘ je Dienst)“).

The „Einrichtung“ window used to be one long checklist. Now its top says ONE thing: the next open step with
exactly what to do (from ``ace doctor``'s hint) and how many are left — errors before gaps, optional or
not-checkable items never count as a step. „Später“ puts a step aside for ``SKIP_DAYS``; „Aktualisieren“
checks everything again (a step Noah did simply disappears). The full checklist stays below.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from typing import Any

from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database

from . import doctor

SKIP_DAYS = 7
_SCHEMA = """
CREATE TABLE IF NOT EXISTS onboarding_skips (key TEXT PRIMARY KEY, skipped_at TEXT NOT NULL);
"""


def step_key(finding: doctor.Finding) -> str:
    """Stable per step: area + what is missing (the part before any detail that changes from run to run)."""
    basis = f"{finding.area}|{finding.text.split('(')[0].strip()}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def open_steps(findings: list[doctor.Finding]) -> list[doctor.Finding]:
    """What Noah still has to do, most important first: errors, then gaps — never optional or uncheckable."""
    steps = [
        f
        for f in findings
        if f.status in (doctor.BAD, doctor.WARN)
        and "optional" not in f.text
        and "nicht prüfbar" not in f.text
    ]
    return sorted(steps, key=lambda f: 0 if f.status == doctor.BAD else 1)  # stable: doctor's order within


class Onboarding:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        db.script(_SCHEMA)
        self._clock = clock

    def skipped(self) -> set[str]:
        since = self._clock() - timedelta(days=SKIP_DAYS)
        rows = self._db.query("SELECT key, skipped_at FROM onboarding_skips")
        return {r["key"] for r in rows if from_wire(r["skipped_at"]) > since}

    def skip(self, key: str, findings: list[doctor.Finding]) -> bool:
        """Only a step that is open right now can be put aside (the button names it by its key)."""
        if key not in {step_key(f) for f in open_steps(findings)}:
            return False
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO onboarding_skips (key, skipped_at) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET skipped_at = excluded.skipped_at",
                (key, to_wire(self._clock())),
            )
        return True

    def guide(self, findings: list[doctor.Finding]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """(items for the top of „Einrichtung“, buttons) — the next step, or „alles eingerichtet“."""
        steps = open_steps(findings)
        aside = self.skipped()
        waiting = [f for f in steps if step_key(f) not in aside]
        if not steps:
            done = {"id": "guide-done", "title": "Alles eingerichtet", "detail": "Nichts offen.",
                    "chip": {"label": "fertig", "tone": "ok"}}  # fmt: skip
            return [done], []
        if not waiting:
            later = len(steps)
            aside_item = {"id": "guide-later", "title": f"{later} Schritt(e) auf später gelegt",
                          "detail": f"Ace fragt nach {SKIP_DAYS} Tagen wieder (Liste unten).",
                          "chip": {"label": "später", "tone": "neutral"}}  # fmt: skip
            return [aside_item], []
        step = waiting[0]
        what = f"{step.area}: {step.text}"
        detail = step.hint or "Erledigen, dann „Aktualisieren“."
        detail += " — Erledigt? „Aktualisieren“ prüft neu."
        items = [
            {
                "id": "guide-next",
                "title": f"Nächster Schritt ({len(waiting)} offen): {what}"[:200],
                "detail": detail[:500],
                "chip": {"label": "jetzt", "tone": "error" if step.status == doctor.BAD else "warn"},
            }
        ]
        return items, [{"id": f"skip:{step_key(step)}", "label_de": "Später"}]
