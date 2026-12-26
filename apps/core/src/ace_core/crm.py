"""The small CRM for Noah's website sales (PLAN §8 Business, §14 „Website-Deals (kleines CRM im Core)“).

One row per lead: name, contact, stage, value, next step, note — plus a history of every stage change. Stages
follow the sale: neu → kontaktiert → demo → angebot → gewonnen | verloren. A won lead with a value is a
website deal: the revenue window counts it on the day it was won (``won_since``).

Lead data is business content (``sensitive``): the tools never offer it to the free voice brain, voice and
Telegram only say generic words, the HUD window shows the details. Nothing is ever deleted — a lead that came
to nothing is „verloren“. Lives on the PC until the VPS core runs (M5d); the store is host-independent.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.db import Database

BERLIN = ZoneInfo("Europe/Berlin")
STAGES = ("neu", "kontaktiert", "demo", "angebot", "gewonnen", "verloren")
STAGE_DE = {
    "neu": "Neu",
    "kontaktiert": "Kontaktiert",
    "demo": "Demo",
    "angebot": "Angebot",
    "gewonnen": "Gewonnen",
    "verloren": "Verloren",
}
OPEN = STAGES[:4]
MAX_NAME = 120
MAX_TEXT = 500
MAX_VALUE = Decimal(1_000_000)
MAX_LEADS = 2000  # a small CRM; beyond that something is wrong (a loop), not a business

_SCHEMA = """
CREATE TABLE IF NOT EXISTS crm_leads (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, contact TEXT NOT NULL, stage TEXT NOT NULL, value TEXT NOT NULL,
    next_step TEXT NOT NULL, next_day TEXT NOT NULL, note TEXT NOT NULL, source TEXT NOT NULL,
    won_day TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, rev INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS crm_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id TEXT NOT NULL, at TEXT NOT NULL, stage TEXT NOT NULL);
"""


class CrmError(RuntimeError):
    """Message is German and goes to Noah as is."""


def _clean(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _key(name: str) -> str:
    return re.sub(r"[^0-9a-zäöüß]+", " ", name.lower()).strip()


def parse_value(raw: Any) -> str:
    """'' (no value) or a euro amount with two decimals; anything else is refused, never guessed."""
    text = str(raw or "").replace("€", "").replace("euro", "").replace("Euro", "").strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", text):  # 1.200,50 (German thousands)
        text = text.replace(".", "").replace(",", ".")
    else:
        text = text.replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", text):
        raise CrmError("Betrag nicht verstanden.")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise CrmError("Betrag nicht verstanden.") from None
    if value <= 0 or value > MAX_VALUE:
        raise CrmError("Betrag nicht verstanden.")
    return str(value.quantize(Decimal("0.01")))


class CrmStore:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)

    def today(self) -> date:
        return self._clock().astimezone(BERLIN).date()

    # --- reading -------------------------------------------------------------------------------------------
    def get(self, lead_id: str) -> dict[str, Any] | None:
        rows = self._db.query("SELECT * FROM crm_leads WHERE id=?", (lead_id,))
        return dict(rows[0]) if rows else None

    def all(self) -> list[dict[str, Any]]:
        """Open leads first (by stage, then the next step's day), closed ones after, newest first."""
        rows = [dict(r) for r in self._db.query("SELECT * FROM crm_leads ORDER BY updated_at DESC")]
        open_rows = sorted(
            (r for r in rows if r["stage"] in OPEN),
            key=lambda r: (OPEN.index(r["stage"]), r["next_day"] or "9999"),
        )
        return open_rows + [r for r in rows if r["stage"] not in OPEN]

    def history(self, lead_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._db.query(
                "SELECT at, stage FROM crm_events WHERE lead_id=? ORDER BY id", (lead_id,)
            )
        ]

    def find(self, ref: str) -> dict[str, Any]:
        """A lead by its id or by name — exact name first, then ONE lead whose name contains the words.
        Several fit → ask instead of picking one."""
        ref = _clean(ref, MAX_NAME)
        if not ref:
            raise CrmError("Welcher Lead?")
        if (row := self.get(ref)) is not None:
            return row
        wanted = _key(ref)
        rows = self.all()
        exact = [r for r in rows if _key(r["name"]) == wanted]
        if len(exact) == 1:
            return exact[0]
        words = wanted.split()
        partial = exact or [r for r in rows if words and all(w in _key(r["name"]).split() for w in words)]
        if len(partial) == 1:
            return partial[0]
        if not partial:
            raise CrmError("Diesen Lead kenne ich nicht — „Zeig mir die Leads“.")
        raise CrmError("Das passt auf mehrere Leads — bitte genauer oder im Fenster „Leads“.")

    def won_since(self, start: date) -> list[tuple[str, Decimal]]:
        """(day, value) of every won lead with a value, won on or after ``start`` — website deals."""
        return [
            (r["won_day"], Decimal(r["value"]))
            for r in self._db.query(
                "SELECT won_day, value FROM crm_leads"
                " WHERE stage='gewonnen' AND value != '' AND won_day >= ?",
                (start.isoformat(),),
            )
        ]

    # --- writing -------------------------------------------------------------------------------------------
    def add(
        self, name: str, *, contact: str = "", note: str = "", source: str = "noah", **more: Any
    ) -> dict[str, Any]:
        """A new lead in ONE write; ``more`` = further form fields (stage, value, next_step, next_day)."""
        fields = _validated({"name": name, "contact": contact, "note": note, **more})
        fields.setdefault("stage", "neu")
        now = to_wire(self._clock())
        lead_id = uuid.uuid4().hex[:10]
        won = self.today().isoformat() if fields["stage"] == "gewonnen" else ""
        with self._db.transaction() as conn:
            if conn.execute("SELECT COUNT(*) FROM crm_leads").fetchone()[0] >= MAX_LEADS:
                raise CrmError("Das CRM ist voll — bitte alte Leads prüfen.")
            _no_twin(conn, fields["name"], None)
            conn.execute(
                "INSERT INTO crm_leads (id, name, contact, stage, value, next_step, next_day, note, source,"
                " won_day, created_at, updated_at, rev) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (lead_id, fields["name"], fields.get("contact", ""), fields["stage"], fields.get("value", ""),
                 fields.get("next_step", ""), fields.get("next_day", ""), fields.get("note", ""),
                 "fremd" if source == "fremd" else "noah", won, now, now),
            )  # fmt: skip
            conn.execute(
                "INSERT INTO crm_events (lead_id, at, stage) VALUES (?,?,?)", (lead_id, now, fields["stage"])
            )
        return self.get(lead_id) or {}

    def move(self, ref: str, stage: str, value: str = "", *, source: str = "noah") -> dict[str, Any]:
        changes: dict[str, Any] = {"stage": stage}
        if value:
            changes["value"] = value
        clean = _validated(changes)
        lead = self.find(ref)
        return self._write(lead["id"], int(lead["rev"]), clean, source=source)

    def edit(
        self, lead_id: str, revision: int | str, fields: dict[str, Any], *, source: str = "noah"
    ) -> dict[str, Any]:
        """Noah's form: only the shown revision may be changed (an older form never overwrites newer)."""
        try:
            rev = int(revision)
        except (TypeError, ValueError):
            raise CrmError("Der Lead wurde inzwischen geändert — bitte neu öffnen.") from None
        return self._write(lead_id, rev, _validated(fields), source=source)

    def _write(
        self, lead_id: str, revision: int, changes: dict[str, str], *, source: str = "noah"
    ) -> dict[str, Any]:
        now = to_wire(self._clock())
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM crm_leads WHERE id=?", (lead_id,)).fetchone()
            if row is None:
                raise CrmError("Diesen Lead gibt es nicht mehr.")
            current = dict(row)
            if int(current["rev"]) != revision:
                raise CrmError("Der Lead wurde inzwischen geändert — bitte neu öffnen.")
            stage = changes.get("stage", current["stage"])
            if stage in OPEN:  # also when a closed lead is reopened under a name now in use (Codex)
                _no_twin(conn, changes.get("name", current["name"]), lead_id)
            won_day = current["won_day"]
            if stage == "gewonnen" and current["stage"] != "gewonnen":
                won_day = self.today().isoformat()
            elif stage != "gewonnen":
                won_day = ""
            values = {**changes, "won_day": won_day, "updated_at": now}
            if source == "fremd":  # sticky: a lead with foreign content stays marked (Codex 27.10)
                values["source"] = "fremd"
            columns = ", ".join(f"{k}=?" for k in values)  # keys come from the fixed field list (_validated)
            conn.execute(
                f"UPDATE crm_leads SET {columns}, rev=rev+1 WHERE id=?",  # noqa: S608
                (*values.values(), lead_id),
            )
            if stage != current["stage"]:
                conn.execute(
                    "INSERT INTO crm_events (lead_id, at, stage) VALUES (?,?,?)", (lead_id, now, stage)
                )
        return self.get(lead_id) or {}


FIELDS = ("name", "contact", "stage", "value", "next_step", "next_day", "note")


def _validated(fields: dict[str, Any]) -> dict[str, str]:
    """Every field Noah (or a tool) may set, checked and cleaned — nothing else gets through."""
    clean: dict[str, str] = {}
    for key, raw in fields.items():
        if key not in FIELDS:
            raise CrmError("Unbekanntes Feld.")
        if key == "name":
            clean[key] = _clean(raw, MAX_NAME).strip(" .,:;")
            if len(clean[key]) < 2:
                raise CrmError("Wie heißt der Lead?")
        elif key == "stage":
            stage = str(raw or "").strip().lower()
            if stage not in STAGES:
                raise CrmError(f"Phase bitte eine von: {', '.join(STAGES)}.")
            clean[key] = stage
        elif key == "value":
            clean[key] = parse_value(raw)
        elif key == "next_day":
            text = _clean(raw, 10)
            if text:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                    raise CrmError("Datum bitte als JJJJ-MM-TT.")
                try:
                    text = date.fromisoformat(text).isoformat()
                except ValueError:
                    raise CrmError("Datum bitte als JJJJ-MM-TT.") from None
            clean[key] = text
        else:
            clean[key] = _clean(raw, 200 if key == "contact" else MAX_TEXT)
    return clean


def _no_twin(conn: Any, name: str, lead_id: str | None) -> None:
    """Two OPEN leads with the same name would make „Lead Müller ist gewonnen“ ambiguous."""
    for other in conn.execute("SELECT id, name, stage FROM crm_leads").fetchall():
        if other[0] != lead_id and _key(other[1]) == _key(name) and other[2] in OPEN:
            raise CrmError("Diesen Lead gibt es schon.")
