"""Briefings 10:00 and 18:30 (PLAN §1 Planner, §14, M6a).

Ace tells Noah twice a day where he stands: the day, his appointments, open reminders and the top
news. The same code runs on the PC today and on the VPS later (like the calendar).

Rules that matter and are therefore in code, not in a prompt:

* **Once per day and slot — and never lost.** ``claim`` marks (slot, day) as *pending*; only ``confirm``
  after a real delivery makes it *delivered*. A pending claim nobody confirmed (crash, every channel down)
  may be claimed again after ``CLAIM_LEASE`` while it is still within the catch-up window (Codex review
  2026-09-24: a claim used to count as delivered, so a crash lost the briefing for the day).
* **Late instead of wrong.** Was the PC off at 10:00? Ace catches up within ``catch_up_minutes`` and
  says so ("Verspätetes Morgen-Briefing"). Later than that it is no longer news — it is skipped and
  logged, never silently dropped and never delivered as if it were fresh.
* **No invented content.** No appointments → Ace says so. No news → Ace says which source is down.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from ace_kernel.calendar import Entry
from ace_kernel.clock import from_wire, to_wire
from ace_kernel.db import Database
from loguru import logger

from .news import Digest, Story

BERLIN = ZoneInfo("Europe/Berlin")
_WEEKDAY_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
_MONTH_DE = [
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS briefing_runs (
    slot         TEXT NOT NULL,
    day          TEXT NOT NULL,
    status       TEXT NOT NULL,
    claimed_at   TEXT NOT NULL,
    delivered_at TEXT,
    PRIMARY KEY (slot, day)
);
"""
#: A claim without ``confirm`` for this long is taken to have failed and may be retried.
CLAIM_LEASE = timedelta(minutes=2)


# --- configuration ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    name: str
    at: time

    @property
    def greeting(self) -> str:
        """Noah gets the greeting that fits the clock — "Guten Abend" at noon would be wrong."""
        if self.at.hour < 12:
            return "Guten Morgen, Noah."
        return "Guten Tag, Noah." if self.at.hour < 17 else "Guten Abend, Noah."

    @property
    def label(self) -> str:
        return f"{self.name.capitalize()}-Briefing"


@dataclass(frozen=True)
class ScheduleConfig:
    slots: tuple[Slot, ...] = ()
    catch_up: timedelta = timedelta(minutes=120)
    tz: ZoneInfo = BERLIN
    week: dict[int, tuple[str, ...]] | None = None
    work_hours: tuple[time, time] | None = None


AREAS_DE = {"trading": "Trading", "content": "Content", "business": "Business", "review": "Rückblick"}
_DAYS = ("mo", "di", "mi", "do", "fr", "sa", "so")


_HOURS = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*-\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")


def _week(data: dict) -> tuple[dict[int, tuple[str, ...]] | None, tuple[time, time] | None]:
    """The week plan — anything malformed means NO plan (never a guessed free day; Codex round 1): every day
    must be a list of known area names (a missing day counts as free), hours exactly "HH:MM-HH:MM"."""
    raw = data.get("week")
    if not isinstance(raw, dict) or not set(raw) <= set(_DAYS):
        return None, None
    week: dict[int, tuple[str, ...]] = {}
    for index, day in enumerate(_DAYS):
        areas = raw.get(day, [])
        if areas is None:
            areas = []
        if not isinstance(areas, list) or not all(isinstance(a, str) and a in AREAS_DE for a in areas):
            return None, None
        week[index] = tuple(dict.fromkeys(areas))
    hours = None
    text = data.get("work_hours")
    if text is not None:
        match = _HOURS.match(text) if isinstance(text, str) else None
        if match is None:
            return None, None
        start, end = time(int(match[1]), int(match[2])), time(int(match[3]), int(match[4]))
        if not start < end:
            return None, None
        hours = (start, end)
    return week, hours


def focus_line(config: ScheduleConfig, now: datetime) -> str | None:
    """„Heute (Mittwoch): Trading + Content, 10–19 Uhr.“ — None without a week plan."""
    if config.week is None:
        return None
    local = now.astimezone(config.tz)
    areas = config.week.get(local.weekday(), ())
    day = _WEEKDAY_DE[local.weekday()]
    if not areas:
        return f"Heute ({day}) ist laut Wochenplan frei."
    hours = ""
    if config.work_hours is not None:
        start, end = config.work_hours
        hours = (
            f", {start.hour}–{end.hour} Uhr"
            if not start.minute and not end.minute
            else (f", {start:%H:%M}–{end:%H:%M} Uhr")
        )
    return f"Heute ({day}): {' + '.join(AREAS_DE[a] for a in areas)}{hours}."


def load_schedule(path: Path) -> ScheduleConfig:
    """Missing or broken file → no briefings (fail-closed: better none than at a guessed time)."""
    try:
        data = yaml.safe_load(Path(path).read_text("utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.error(
            f"Briefing-Plan {path} unlesbar ({type(exc).__name__}) — keine Briefings"
        )  # never silent
        return ScheduleConfig()
    if not isinstance(data, dict):
        logger.error(f"Briefing-Plan {path} ist kein Abschnitt — keine Briefings")
        return ScheduleConfig()
    slots: list[Slot] = []
    entries = data.get("briefings", [])
    if not isinstance(entries, list):
        logger.error(f"Briefing-Plan {path}: „briefings“ ist keine Liste — keine Briefings")
        entries = []
    for raw in entries:
        try:
            hour, minute = (int(part) for part in str(raw["at"]).split(":")[:2])
            slots.append(Slot(name=str(raw["name"]), at=time(hour, minute)))
        except (KeyError, TypeError, ValueError):
            logger.error(f"Briefing-Plan: Eintrag {str(raw)[:80]!r} unlesbar — übersprungen")
            continue
    try:
        tz = ZoneInfo(str(data.get("timezone", "Europe/Berlin")))
    except Exception:
        tz = BERLIN
    week, hours = _week(data)
    return ScheduleConfig(
        slots=tuple(sorted(slots, key=lambda s: s.at)),
        catch_up=timedelta(minutes=float(data.get("catch_up_minutes", 120))),
        tz=tz,
        week=week,
        work_hours=hours,
    )


# --- exactly-once scheduling ---------------------------------------------------------------------


@dataclass(frozen=True)
class DueBriefing:
    slot: Slot
    scheduled_for: datetime
    late: bool
    #: True = too old to be news: claimed and marked skipped, the caller logs it and says nothing.
    skipped: bool = False

    @property
    def day(self) -> str:
        return self.scheduled_for.date().isoformat()


class BriefingLog:
    """Which briefing went out, is going out, or was skipped — the reason a restart neither repeats nor
    loses one."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._migrate()
        db.script(_SCHEMA)

    def _migrate(self) -> None:
        """The first version (2026-09-23) had only delivered_at: those rows were deliveries."""
        with self._db.transaction() as conn:
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(briefing_runs)").fetchall()}
            if columns and "status" not in columns:
                conn.execute("ALTER TABLE briefing_runs RENAME TO briefing_runs_v1")
                conn.execute(_SCHEMA)  # one statement; executescript would end the transaction
                conn.execute(
                    "INSERT INTO briefing_runs (slot, day, status, claimed_at, delivered_at)"
                    " SELECT slot, day, 'delivered', delivered_at, delivered_at FROM briefing_runs_v1"
                )
                conn.execute("DROP TABLE briefing_runs_v1")

    def claim(self, slot: str, day: str, *, now: datetime) -> bool:
        """True when this scheduler may deliver (slot, day) now: nobody has, nobody is, or a pending claim
        ran out without a confirmation. Atomic, even with two schedulers running."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO briefing_runs (slot, day, status, claimed_at)"
                " VALUES (?,?,'pending',?)",
                (slot, day, to_wire(now)),
            )
            if cursor.rowcount > 0:
                return True
            cursor = conn.execute(
                "UPDATE briefing_runs SET claimed_at=? WHERE slot=? AND day=? AND status='pending'"
                " AND claimed_at <= ?",
                (to_wire(now), slot, day, to_wire(now - CLAIM_LEASE)),
            )
            return cursor.rowcount > 0

    def confirm(self, slot: str, day: str, *, now: datetime) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE briefing_runs SET status='delivered', delivered_at=? WHERE slot=? AND day=?",
                (to_wire(now), slot, day),
            )

    def delivered_elsewhere(self, slot: str, day: str, *, now: datetime) -> None:
        """The other side (core or PC, M5d ``duty.done``) delivered it: this side never repeats it."""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO briefing_runs (slot, day, status, claimed_at, delivered_at)"
                " VALUES (?,?,'delivered',?,?)"
                " ON CONFLICT(slot, day) DO UPDATE SET status='delivered',"
                " delivered_at=COALESCE(briefing_runs.delivered_at, excluded.delivered_at)",
                (slot, day, to_wire(now), to_wire(now)),
            )

    def release(self, slot: str, day: str) -> None:
        """Give a pending claim back at once (the scheduler waits for an answer and asks again)."""
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM briefing_runs WHERE slot=? AND day=? AND status='pending'", (slot, day))

    def skip(self, slot: str, day: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("UPDATE briefing_runs SET status='skipped' WHERE slot=? AND day=?", (slot, day))

    def status(self, slot: str, day: str) -> str | None:
        rows = self._db.query("SELECT status FROM briefing_runs WHERE slot=? AND day=?", (slot, day))
        return rows[0]["status"] if rows else None

    def last(self, slot: str) -> datetime | None:
        rows = self._db.query(
            "SELECT delivered_at FROM briefing_runs WHERE slot=? AND status='delivered'"
            " ORDER BY day DESC LIMIT 1",
            (slot,),
        )
        return from_wire(rows[0]["delivered_at"]) if rows else None


def due_slots(config: ScheduleConfig, log: BriefingLog, now: datetime) -> list[DueBriefing]:
    """Every slot whose time has come today and which nobody has delivered yet.

    A slot missed by more than ``catch_up`` is claimed and marked skipped — so it stays quiet today instead
    of firing at midnight — and returned with ``skipped=True`` so the caller can log it (never silent).
    """
    local = now.astimezone(config.tz)
    due: list[DueBriefing] = []
    for slot in config.slots:
        scheduled = datetime.combine(local.date(), slot.at, config.tz)
        if scheduled > local:
            continue
        if not log.claim(slot.name, local.date().isoformat(), now=now):
            continue
        overdue = local - scheduled
        if overdue > config.catch_up:
            log.skip(slot.name, local.date().isoformat())  # too old to be news — quiet, but written down
            due.append(DueBriefing(slot, scheduled, late=True, skipped=True))
            continue
        due.append(DueBriefing(slot, scheduled, late=overdue > timedelta(minutes=5)))
    return due


# --- composing ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Briefing:
    """One briefing in the three shapes it is delivered in."""

    spoken: str
    markdown: str
    telegram: str
    title: str


def german_date(moment: datetime) -> str:
    return f"{_WEEKDAY_DE[moment.weekday()]}, {moment.day}. {_MONTH_DE[moment.month - 1]}"


def _agenda_line(entry: Entry, tz: ZoneInfo) -> str:
    return f"{entry.starts_at.astimezone(tz):%H:%M} {entry.title}"


def _md_label(text: str) -> str:
    """Feed text as a link label: brackets cannot open or close a link of their own (Codex 25.09)."""
    return text.replace("[", "(").replace("]", ")")


def _md_link(url: str) -> str:
    """A link target that ends where it should: no space, no closing parenthesis inside."""
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def compose(
    *,
    slot: Slot,
    now: datetime,
    today: list[Entry],
    tomorrow: list[Entry],
    digest: Digest | None,
    late: bool = False,
    tz: ZoneInfo = BERLIN,
    economy: tuple[str, list[str]] | None = None,
    focus: str | None = None,
    shop: str | None = None,
) -> Briefing:
    """Build the briefing from real data only — every missing piece is named, never filled in."""
    local = now.astimezone(tz)
    title = f"{slot.label}{' (verspätet)' if late else ''} · {german_date(local)}"
    opening = slot.greeting if not late else f"{slot.greeting} Das {slot.label} kommt verspätet."
    spoken: list[str] = [opening, f"Es ist {local:%H:%M} Uhr am {german_date(local)}."]
    lines: list[str] = [f"**{local:%H:%M} Uhr · {german_date(local)}**", ""]
    if focus and slot.at.hour < 12:  # the week plan belongs to the morning, not to the evening review
        spoken.append(focus)
        lines += ["## Wochenplan", f"- {focus}", ""]
    if shop and slot.at.hour < 12:
        spoken.append(shop)
        lines += ["## Shop — noch zu tun", f"- {shop}", ""]

    rest = [e for e in today if e.starts_at >= now]
    if rest:
        spoken.append(f"Heute steht an: {', '.join(_agenda_line(e, tz) for e in rest[:4])}.")
        lines += ["## Heute", *(f"- {_agenda_line(e, tz)}" for e in rest), ""]
    else:
        spoken.append("Heute steht nichts mehr an.")
        lines += ["## Heute", "- nichts mehr im Kalender", ""]
    if tomorrow:
        spoken.append(f"Morgen: {', '.join(_agenda_line(e, tz) for e in tomorrow[:3])}.")
        lines += ["## Morgen", *(f"- {_agenda_line(e, tz)}" for e in tomorrow), ""]

    if economy is not None:
        spoken.append(economy[0])
        lines += ["## Wirtschaftsdaten", *economy[1], ""]

    news_md: list[str] = []  # the news lines: markdown for the HUD, plain for Telegram — from the data itself
    news_tg: list[str] = []
    if digest is not None:
        news_md.append("## Nachrichten")
        news_tg.append("Nachrichten")
        if digest.stories:
            spoken.append(
                "Die Nachrichten: " + " ".join(f"{s.title} — {s.item.feed}." for s in digest.stories)
            )
            for s in digest.stories:
                sources = ", ".join(dict.fromkeys(s.sources))
                news_md.append(f"- [{_md_label(s.title)}]({_md_link(s.link)}) — {sources}")
                # Telegram gets plain text (no parse mode): the title, the bare address below (it links it)
                news_tg += [f"- {s.title} — {sources}", f"  {s.link}"]
            if digest.sources_down:
                down = f"Keine Verbindung zu: {', '.join(digest.sources_down)}."
                news_md.append(f"- _{down}_")
                news_tg.append(f"- {down}")
        else:
            spoken.append(news_gap(digest))
            news_md.append(f"- {news_gap(digest)}")
            news_tg.append(f"- {news_gap(digest)}")
    markdown = "\n".join(lines + news_md).strip()
    plain = "\n".join(lines).replace("**", "").replace("## ", "")
    telegram = f"{title}\n\n" + "\n".join([plain, *news_tg]).strip()
    return Briefing(spoken=" ".join(spoken), markdown=markdown, telegram=telegram, title=title)


def news_gap(digest: Digest) -> str:
    """Why there is no news — never silence, never an invented headline."""
    if digest.sources_down:
        return f"An die Quellen komme ich gerade nicht heran ({', '.join(digest.sources_down)})."
    if digest.topic:
        return f"Zu „{digest.topic}“ finde ich gerade nichts."
    return "Neue Meldungen habe ich gerade keine."


def spoken_digest(digest: Digest, *, count: int = 3) -> str:
    """What Ace says when Noah asks for the news (PLAN §17: "Top 3 gesprochen")."""
    stories: list[Story] = list(digest.stories[:count])
    if not stories:
        return news_gap(digest)
    order = ["Erstens", "Zweitens", "Drittens", "Viertens", "Fünftens"]
    head = f"Zu „{digest.topic}“:" if digest.topic else "Die wichtigsten Meldungen:"
    body = " ".join(f"{order[i]}: {s.title} — {s.item.feed}." for i, s in enumerate(stories))
    tail = (
        f" An {', '.join(digest.sources_down)} komme ich gerade nicht heran." if digest.sources_down else ""
    )
    return f"{head} {body}{tail}"
