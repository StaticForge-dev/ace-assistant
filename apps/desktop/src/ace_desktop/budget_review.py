"""Onboarding-Frage nach Ace-Kosten (PLAN §15: „Ändert Noah selbst ein Abo, trägt er es in budget.yaml ein
(Onboarding fragt danach)“; §11 Onboarding-Assistent).

``budget.yaml`` is protected: Ace can never write it — so Ace ASKS. The „Einrichtung“ window lists every
monthly position of the file (subscriptions + caps of metered providers, in €), the sum against ``cap_eur``,
and planned costs that are not in the file yet (VPS, Domain + Postfach — PLAN §15). Noah answers with the
button „Kosten stimmen“; the answer is bound to exactly the file version he saw (SHA-256 of its bytes) and
goes through the kernel (``budget.confirm``: policy, audit). Ace asks again when the file changes or the
answer is older than ``REVIEW_DAYS`` (subscriptions change without Ace knowing).
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.connectors import budget_from_text
from ace_kernel.db import Database

REVIEW_DAYS = 30
MAX_BYTES = 200_000
#: every position must be SHOWN before it can be confirmed (Codex r1): more → no button, fix the file first
MAX_POSITIONS = 60
PLANNED = (
    (("hetzner", "vps", "server"), "Hetzner-VPS (~4–6 €/Monat, M5d)"),
    (("domain", "postfach", "mail", "imap"), "Domain + Postfach (~1–3 €/Monat, M6b)"),
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS budget_confirmations (
    sha256 TEXT PRIMARY KEY, confirmed_at TEXT NOT NULL);
"""


class BudgetError(RuntimeError):
    """German, for Noah."""


@dataclass
class Review:
    sha256: str  # of the bytes shown — the button names it
    valid: bool
    reason: str
    total_eur: float
    cap_eur: float
    positions: list[tuple[str, float, str]] = field(default_factory=list)  # (name, € per month, kind)
    missing: list[str] = field(default_factory=list)
    confirmed_at: str | None = None
    ask: bool = True


def _eur(item: dict[str, Any], keys: tuple[str, str], rate: float) -> float:
    eur, usd = item.get(keys[0]), item.get(keys[1])
    total = 0.0
    for value, factor in ((eur, 1.0), (usd, rate)):
        if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
            total += float(value) * factor
    return total


def read(path: Path) -> tuple[bytes, str]:
    """The file's bytes (at most ``MAX_BYTES``) and their SHA-256; missing/unreadable → empty."""
    try:
        with path.open("rb") as fh:
            data = fh.read(MAX_BYTES + 1)
    except OSError:
        data = b""
    return data, hashlib.sha256(data).hexdigest()


class BudgetReview:
    def __init__(self, db: Database, path: Path, clock: Clock = system_clock) -> None:
        self._db = db
        db.script(_SCHEMA)
        self._path = path
        self._clock = clock

    def review(self) -> Review:
        data, digest = read(self._path)
        try:  # strict, like the payment gate's read (Codex r1): what the gate refuses is never „valid“ here
            text = data.decode("utf-8") if len(data) <= MAX_BYTES else ""
        except UnicodeDecodeError:
            text = ""
        budget = budget_from_text(text) if text else None
        out = Review(digest, budget is not None and budget.valid,
                     budget.reason if budget is not None else "budget.yaml fehlt oder zu groß",
                     budget.total_eur if budget else 0.0, budget.cap_eur if budget else 0.0)  # fmt: skip
        if out.valid:
            raw = yaml.safe_load(text) or {}
            rate = raw.get("usd_to_eur", 1.0)
            rate = float(rate) if isinstance(rate, int | float) and not isinstance(rate, bool) else 1.0
            for name, item in (raw.get("subscriptions") or {}).items():
                out.positions.append(
                    (str(name)[:60], _eur(item, ("eur_per_month", "usd_per_month"), rate), "Abo")
                )
            for name, item in (raw.get("providers") or {}).items():
                out.positions.append(
                    (str(name)[:60], _eur(item, ("monthly_cap_eur", "monthly_cap_usd"), rate), "Höchstgrenze")
                )
            names = " ".join(name.lower() for name, _, _ in out.positions)
            out.missing = [label for words, label in PLANNED if not any(w in names for w in words)]
        row = self._db.query("SELECT confirmed_at FROM budget_confirmations WHERE sha256 = ?", (digest,))
        if row:
            out.confirmed_at = row[0]["confirmed_at"]
            when = datetime.fromisoformat(out.confirmed_at.replace("Z", "+00:00"))
            out.ask = self._clock() - when > timedelta(days=REVIEW_DAYS)
        out.ask = out.ask or not out.valid
        return out

    def confirm(self, shown: str) -> str:
        """Noah's „Kosten stimmen“ for the version he SAW — a file changed since then is not confirmed."""
        current = self.review()
        if not current.valid:
            raise BudgetError("budget.yaml ist ungültig — erst die Datei reparieren, dann bestätigen.")
        if len(shown) < 12 or not current.sha256.startswith(shown):
            raise BudgetError(
                "budget.yaml hat sich geändert, seit das Fenster offen ist — bitte neu ansehen."
            )
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO budget_confirmations (sha256, confirmed_at) VALUES (?, ?)"
                " ON CONFLICT(sha256) DO UPDATE SET confirmed_at = excluded.confirmed_at",
                (current.sha256, to_wire(self._clock())),
            )
        return "Danke — die Ace-Kosten sind bestätigt. Ich frage wieder, wenn sich budget.yaml ändert."


def _money(eur: float) -> str:
    return f"{eur:.2f} €".replace(".", ",")


def setup_items(review: Review) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Items for the top of „Einrichtung“ and the button (only while Ace asks)."""
    if not review.valid:
        head = {"title": "Ace-Kosten: budget.yaml ungültig → Spar-Modus", "detail": review.reason[:300],
                "chip": {"label": "Fehler", "tone": "error"}}  # fmt: skip
        return [head], []
    tone = "error" if review.total_eur > review.cap_eur else ("warn" if review.ask else "ok")
    label = "bitte prüfen" if review.ask else "bestätigt"
    head = {
        "title": f"Ace-Kosten: {_money(review.total_eur)} von {_money(review.cap_eur)} im Monat",
        "detail": (
            "Stimmt die Liste? Neue Abos (z. B. VPS, Domain) trägst du selbst in config/budget.yaml ein — "
            "Ace darf die Datei nie ändern. Dann „Kosten stimmen“."
            if review.ask
            else f"Von dir bestätigt am {review.confirmed_at[:10] if review.confirmed_at else '?'}."
        ),
        "chip": {"label": label, "tone": tone},
    }
    items = [head]
    if len(review.positions) > MAX_POSITIONS:
        head["detail"] = (
            f"{len(review.positions)} Posten — zu viele zum Anzeigen; budget.yaml bitte zusammenfassen."
        )
        head["chip"] = {"label": "zu viele", "tone": "warn"}
        return [head], []
    for name, eur, kind in review.positions:
        items.append({"title": f"  {name}", "detail": f"{kind}: {_money(eur)} pro Monat",
                      "chip": {"label": _money(eur), "tone": "neutral"}})  # fmt: skip
    for label_missing in review.missing:
        items.append({"title": f"  noch nicht eingetragen: {label_missing}",
                      "detail": "Wenn gebucht: in config/budget.yaml unter subscriptions eintragen.",
                      "chip": {"label": "fehlt", "tone": "warn"}})  # fmt: skip
    buttons = [{"id": f"budget_ok:{review.sha256[:16]}", "label_de": "Kosten stimmen"}] if review.ask else []
    return items, buttons
