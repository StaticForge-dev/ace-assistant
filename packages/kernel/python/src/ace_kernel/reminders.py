"""Reminders and timers by voice or Telegram (M6a) — understood without the LLM, like notes.

In the kernel since 2026-10-19 (Telegram on the core, part 2): the PC's reflex and the core's Telegram use the
same parser, wording and reminder clock — a reminder typed on the phone lives on the core and comes on time
also while the PC is off.

``parse`` turns a sentence into a tool call with the *spoken* time (``{"day": "morgen", "time": "10:00"}``
or ``{"in_minutes": 20}``); ``resolve`` turns that into an exact moment for a given "now" in Noah's time
zone. The split keeps the reflex a pure function and makes every rule testable with a frozen clock.

Understood (Groq writes digits, local Whisper sometimes words — both work):
* "Erinner mich morgen um 10 an das Trading Review" · "Erinnere mich um 18:30 daran, dass ich trainiere"
* "Erinner mich in 20 Minuten an den Ofen" · "… in einer Stunde …" · "Erinner mich am Freitag um 9 an …"
* "Erinner mich an den Anruf morgen um 14 Uhr" (what first, then when)
* "Timer 5 Minuten" · "Stell einen Timer auf zehn Minuten"
* "Was steht heute an?" · "Was habe ich morgen im Kalender?"
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger

from .calendar import Calendar, Due, Entry

BERLIN = ZoneInfo("Europe/Berlin")
DEFAULT_HOUR = 9  # "Erinner mich morgen an …" without a time

_WORDS = {
    "einer": 1,
    "einem": 1,
    "eine": 1,
    "ein": 1,
    "eins": 1,
    "zwei": 2,
    "drei": 3,
    "vier": 4,
    "fünf": 5,
    "fuenf": 5,
    "sechs": 6,
    "sieben": 7,
    "acht": 8,
    "neun": 9,
    "zehn": 10,
    "elf": 11,
    "zwölf": 12,
    "zwoelf": 12,
    "fünfzehn": 15,
    "fuenfzehn": 15,
    "zwanzig": 20,
    "dreißig": 30,
    "dreissig": 30,
    "vierzig": 40,
    "fünfundvierzig": 45,
    "fuenfundvierzig": 45,
    "sechzig": 60,
    "neunzig": 90,
}
_NUM = r"(\d{1,3}|" + "|".join(sorted(_WORDS, key=len, reverse=True)) + r")"
_UNIT = r"(minuten|minute|min|stunden|stunde|std)"
_WEEKDAYS = ["montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag"]
_DAY = (
    r"(?P<day>heute|morgen|übermorgen|uebermorgen|am\s+(?:"
    + "|".join(_WEEKDAYS)
    + r")|am\s+\d{1,2}\.\d{1,2}\.?)"
)
#: "um 15", "um 15:30 Uhr" — or without "um" only when it is clearly a time: "15 Uhr", "15:30"
_AT = (
    r"(?:um\s+(?P<hour>\d{1,2})(?:[:.](?P<minute>\d{2}))?(?:\s*uhr)?"
    r"|(?P<hour2>\d{1,2})(?:[:.](?P<minute2>\d{2})(?:\s*uhr)?|\s*uhr))"
)
_LEAD = r"^(?:ace[,.]?\s+)?(?:bitte\s+)?"
_REMIND = r"erinner(?:e|t)?\s+mich\s+"
_ABOUT = r"(?:ans|an|daran,?(?:\s+dass)?|,\s*dass)\s+"  # „ans Gym“ = „an das Gym“ (PLAN §17)

_IN = re.compile(_LEAD + _REMIND + r"in\s+" + _NUM + r"\s+" + _UNIT + r"\s+" + _ABOUT + r"(?P<what>.+)$")
_WHEN_FIRST = re.compile(
    _LEAD + _REMIND + r"(?:" + _DAY + r"\s*)?(?:" + _AT + r"\s+)?" + _ABOUT + r"(?P<what>.+)$"
)
_WHAT_FIRST = re.compile(
    _LEAD + _REMIND + r"ans?\s+(?P<what>.+?)\s+(?:" + _DAY + r"\s*)?(?:" + _AT + r")?\s*[.!]?$"
)
_TIMER = re.compile(
    _LEAD
    + r"(?:stell(?:e)?\s+)?(?:(?:einen|nen|ein)\s+)?timer\s+(?:auf\s+|für\s+|fuer\s+|von\s+)?"
    + _NUM
    + r"\s*"
    + _UNIT
    + r"?\s*[.!]?$"
)
#: Codex audit 8.11 (PLAN §14 "Termine/Timer/Wecker"): „Weck mich morgen um 7“, „Stell einen Wecker auf
#: 6:30“ — a reminder „Wecker“ at that time. shortcut: Ace says it (voice; Telegram with the PC off), no
#: ringing sound until stopped; upgrade: a looping alarm sound in the voice server.
_WAKE = re.compile(
    _LEAD
    + r"(?:weck(?:e)?\s+mich|stell(?:e)?\s+(?:(?:einen|nen|den|meinen|mir\s+(?:einen|nen))\s+)?wecker"
    + r"|wecker)\s+"
    + r"(?:"
    + _DAY
    + r"\s*)?(?:auf\s+|für\s+|fuer\s+)?"
    + _AT
    + r"\s*[.!]?$"
)
_AGENDA = re.compile(
    _LEAD + r"was\s+(?:steht|habe\s+ich|hab\s+ich|ist)\s+(heute|morgen)\s*(?:so\s+)?"
    r"(?:an|auf\s+dem\s+plan|im\s+kalender|in\s+meinem\s+kalender|vor|geplant)\s*[?.!]?$"
)


@dataclass(frozen=True)
class ToolCall:
    """What a sentence asks for — the same shape as the reflex's ``ToolCall`` (``tool`` + ``args``)."""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)


def _number(token: str) -> int:
    return int(token) if token.isdigit() else _WORDS[token]


def _minutes(amount: str, unit: str | None) -> int:
    n = _number(amount)
    return n * 60 if unit and unit.startswith(("stunde", "std")) else n


def _clean(what: str) -> str:
    return what.strip().rstrip(".!?").strip()


def parse(text: str) -> ToolCall | None:
    raw = " ".join((text or "").lower().split())
    if not raw:
        return None
    if m := _TIMER.match(raw):
        return ToolCall("calendar.timer", {"minutes": _minutes(m.group(1), m.group(2))})
    if m := _AGENDA.match(raw):
        return ToolCall("calendar.day", {"day": m.group(1)})
    if m := _WAKE.match(raw):
        hour, minute = m["hour"] or m["hour2"], m["minute"] or m["minute2"]
        wake: dict[str, object] = {"text": "Wecker", "time": f"{int(hour):02d}:{int(minute or 0):02d}"}
        if m["day"]:
            wake["day"] = " ".join(m["day"].split())
        return ToolCall("calendar.remind", wake)
    if m := _IN.match(raw):
        return ToolCall(
            "calendar.remind", {"text": _clean(m["what"]), "in_minutes": _minutes(m.group(1), m.group(2))}
        )
    for pattern in (_WHAT_FIRST, _WHEN_FIRST):
        if (m := pattern.match(raw)) and (m["day"] or m["hour"] or m["hour2"]):  # never guessed
            day, hour, minute = m["day"], m["hour"] or m["hour2"], m["minute"] or m["minute2"]
            args: dict[str, object] = {"text": _clean(m["what"])}
            if day:
                args["day"] = " ".join(day.split())
            if hour:
                args["time"] = f"{int(hour):02d}:{int(minute or 0):02d}"
            if args["text"]:
                return ToolCall("calendar.remind", args)
    return None


def _day(spoken: str, today: date) -> date:
    if spoken == "heute":
        return today
    if spoken == "morgen":
        return today + timedelta(days=1)
    if spoken in ("übermorgen", "uebermorgen"):
        return today + timedelta(days=2)
    word = spoken.removeprefix("am ").strip()
    if word in _WEEKDAYS:
        ahead = (_WEEKDAYS.index(word) - today.weekday()) % 7
        return today + timedelta(days=ahead)
    day_s, month_s = word.rstrip(".").split(".")[:2]
    target = date(today.year, int(month_s), int(day_s))
    return target if target >= today else date(today.year + 1, int(month_s), int(day_s))


def resolve(args: dict[str, object], now: datetime) -> datetime:
    """The exact moment (Berlin time) of a parsed reminder. Raises ValueError when it lies in the past."""
    local = now.astimezone(BERLIN)
    current = now.astimezone(UTC)  # every „already past?“ in UTC: same-zone datetimes compare wall times

    def past(moment: datetime) -> bool:  # the autumn hour comes twice (Codex round 7)
        return moment.astimezone(UTC) <= current

    if "in_minutes" in args:  # elapsed time: added in UTC (a DST switch never stretches „in 20 Minuten“)
        later = now.astimezone(UTC) + timedelta(minutes=int(args["in_minutes"]))  # type: ignore[arg-type]
        return later.astimezone(BERLIN)
    spoken_time = args.get("time")
    hour, minute = (int(x) for x in str(spoken_time).split(":")) if spoken_time else (DEFAULT_HOUR, 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Diese Uhrzeit gibt es nicht")
    if "day" in args:
        moment = datetime.combine(_day(str(args["day"]), local.date()), time(hour, minute), BERLIN)
        if past(moment) and str(args["day"]).startswith("am ") and not str(args["day"])[3:4].isdigit():
            moment += timedelta(days=7)  # "am Montag" said on Monday after that hour → next Monday
    else:
        moment = datetime.combine(local.date(), time(hour, minute), BERLIN)
        if past(moment):
            moment = datetime.combine(local.date() + timedelta(days=1), time(hour, minute), BERLIN)
            # "um 8" at 20:00 → tomorrow 8:00 (a new wall time, not +24 h across a DST switch)
    if moment.astimezone(UTC).astimezone(BERLIN).replace(tzinfo=None) != moment.replace(tzinfo=None):
        raise ValueError("Diese Uhrzeit gibt es an dem Tag nicht (Zeitumstellung)")  # 02:30 in the spring gap
    # a time that comes twice (autumn, 02:00–02:59) means the first one, still summer time (fold=0)
    if past(moment):
        raise ValueError("Der Zeitpunkt ist schon vorbei")
    return moment


_WEEKDAY_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def spoken_moment(moment: datetime, now: datetime) -> str:
    """ "heute um 18:30" / "morgen um 10:00" / "am Freitag um 9:00" / "am 3.10. um 9:00" — for the voice."""
    local, today = moment.astimezone(BERLIN), now.astimezone(BERLIN).date()
    clock = f"{local.hour}:{local.minute:02d}"
    days = (local.date() - today).days
    if days == 0:
        return f"heute um {clock}"
    if days == 1:
        return f"morgen um {clock}"
    if days < 7:
        return f"am {_WEEKDAY_DE[local.weekday()]} um {clock}"
    return f"am {local.day}.{local.month}. um {clock}"


def day_bounds(day: str, now: datetime) -> tuple[datetime, datetime]:
    """Start and end (Berlin) of "heute" or "morgen"."""
    start = datetime.combine(now.astimezone(BERLIN).date(), time.min, BERLIN)
    if day == "morgen":
        start += timedelta(days=1)
    return start, start + timedelta(days=1)


def date_bounds(day: date) -> tuple[datetime, datetime]:
    """Start and end (Berlin) of one calendar date — an agenda question that waited keeps ITS day."""
    start = datetime.combine(day, time.min, BERLIN)
    return start, start + timedelta(days=1)


def day_label(day: date, now: datetime) -> str:
    """ "heute" / "morgen" / "am 19.10." — relative to now."""
    days = (day - now.astimezone(BERLIN).date()).days
    return "heute" if days == 0 else "morgen" if days == 1 else f"am {day.day}.{day.month}."


def day_text(day: str, entries: Iterable[Entry]) -> str:
    """ "Heute: 15:00 Gym, 18:30 Trading Review." — at most five, in time order."""
    items = sorted(entries, key=lambda e: e.starts_at)
    if not items:
        return f"{day.capitalize()} steht nichts an."
    listed = ", ".join(f"{e.starts_at.astimezone(BERLIN):%H:%M} {e.title}" for e in items[:5])
    return f"{day.capitalize()}: {listed}."


def entries_from(items: Iterable[Any], start: datetime, end: datetime) -> list[Entry]:
    """Entries another Ace sent along (``{"at": ISO-UTC, "title": …}``, e.g. the core's for the agenda) —
    only well-formed ones inside [start, end); everything else is left out."""
    out: list[Entry] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("title"), str):
            continue
        try:
            at = datetime.fromisoformat(str(item.get("at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        title = " ".join(item["title"].split())[:300]
        if at.tzinfo is not None and start <= at < end and title:
            out.append(Entry(id="core", kind="reminder", title=title, starts_at=at, remind_at=at))
    return out


def announcement(due: Due) -> str:
    title = due.entry.title
    if due.entry.kind == "timer":
        return "Dein Timer ist abgelaufen."
    prefix = "Verspätete Erinnerung" if due.late else "Erinnerung"
    return f"{prefix}: {title}."


MAX_SLEEP_S = 30.0
#: one channel's delivery ends after this — a hanging channel never blocks the others or later reminders
#: (Codex 25.04); not reached → the reminder comes again after the claim's lease
DELIVERY_TIMEOUT_S = 180.0


async def run_unless(call: Awaitable[Any], stop: Callable[[], bool], poll_s: float = 0.1) -> tuple[bool, Any]:
    """Await ``call`` unless ``stop()`` turns true while it is pending — then it is cancelled. Returns
    (finished, result); the call's own error is raised; a call cancelled from outside (e.g. by a /stop)
    counts as not finished. The child never outlives this: cancelling the caller cancels it too (Codex
    round 10). This is the second line — the deliveries check right before they send, too. Something
    already sent stays sent."""
    if stop():
        if asyncio.iscoroutine(call):
            call.close()
        elif isinstance(call, asyncio.Future):
            call.cancel()  # an already running child: cancelled AND finished before we return
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await call
        return False, None
    task = asyncio.ensure_future(call)
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=poll_s)
            if not task.done() and stop():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                return False, None
    except BaseException:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        raise
    if task.cancelled():
        return False, None
    return True, task.result()


class ReminderClock:
    """Wakes when the next reminder is due (at least every 30 s), claims due entries exactly once and
    announces them on every channel at once (PC: voice, HUD, Telegram — core: Telegram). A channel that raises
    did not reach Noah; one that returns normally did. ``also`` (core: the connected PC's voice/HUD) is told
    only AFTER a real channel reached Noah and never counts as delivery — it can only queue (Codex 19.10.).

    PC enrolled at a core (M5d): ``permit`` asks the core first, for all due entries at once, whether the PC
    may announce them (entry id → bool; a missing id counts as yes) — False means the core already sent it by
    Telegram while the PC was away (written down as done here, never said again); an entry cancelled during
    the wait is not said. ``on_delivered`` tells the core afterwards. Neither raises into the clock."""

    def __init__(
        self,
        calendar: Calendar,
        channels: list[Callable[[str], Awaitable[Any]]],
        *,
        clock: Callable[[], datetime],
        killswitch: Any,
        also: list[Callable[[str], Awaitable[Any]]] | None = None,
        permit: Callable[[list[Due]], Awaitable[dict[str, bool]]] | None = None,
        on_delivered: Callable[[Due], Any] | None = None,
    ) -> None:
        self._calendar = calendar
        self._channels = channels
        self._also = also or []
        self._clock = clock
        self._kill = killswitch
        self._permit = permit
        self._on_delivered = on_delivered
        self._stop = asyncio.Event()

    async def tick(self) -> int:
        """Announce everything that is due now; a broken channel never blocks the others.

        After "Ace stopp" nothing is claimed and nothing is said: the reminders stay pending and come once
        Noah lifts the stop (Codex review 2026-09-24 — the clock ignored the kill switch)."""
        if self._kill.is_set():
            return 0
        due = self._calendar.claim_due()
        delivered = 0
        allowed: dict[str, bool] = {}
        if self._permit is not None and due:
            try:  # all due entries asked about at once: a backlog waits once, not once per entry
                allowed = await self._permit(due)
            except Exception as exc:  # noqa: BLE001 — asking failed: the PC delivers (never lost)
                logger.warning(f"Erinnerung: Server nicht gefragt ({type(exc).__name__}) — kommt vom PC")
        for item in due:
            if self._kill.is_set():
                break  # a Not-Aus (also while asking): nothing is said; the claims run out, they come later
            if self._permit is not None and not allowed.get(item.entry.id, True):
                self._calendar.confirm(item.entry.id)  # the core sent it while the PC was away: never twice
                continue
            if not self._calendar.still_open(item.entry.id):
                continue  # cancelled meanwhile: while asking the core or an earlier one went out (25.03)
            text = announcement(item)
            reached = False
            for channel in self._channels:
                if self._kill.is_set() or not self._calendar.still_open(item.entry.id):
                    break
                try:
                    reached = await self._until_stopped(channel(text)) or reached
                except Exception as exc:  # noqa: BLE001 — voice off or Telegram down: the rest still hears it
                    logger.warning(f"Erinnerung nicht über {getattr(channel, '__name__', channel)}: {exc}")
            if reached:
                # only now it is done — else it comes back after the lease
                self._calendar.confirm(item.entry.id)
                delivered += 1
                if self._on_delivered is not None and not self._kill.is_set():
                    try:
                        self._on_delivered(item)
                    except Exception as exc:
                        logger.warning(
                            f"Erinnerung: Erledigt-Meldung an den Server fehlt ({type(exc).__name__})"
                        )
                for extra in self._also:
                    if self._kill.is_set():
                        break
                    try:
                        await asyncio.wait_for(extra(text), DELIVERY_TIMEOUT_S)
                    except Exception as exc:
                        name = getattr(extra, "__name__", extra)
                        logger.info(f"Erinnerung nicht zusätzlich über {name}: {exc}")
            else:
                logger.warning("Erinnerung auf keinem Kanal angekommen — nächster Versuch nach der Frist")
        return delivered

    async def _until_stopped(self, call: Awaitable[Any]) -> bool:
        """Run one delivery; a Not-Aus that comes while it waits (e.g. for Telegram) cancels it — then it
        did NOT reach Noah and the reminder comes again after the stop is lifted (Codex round 8). One that
        already went out cannot be taken back."""
        done, _ = await asyncio.wait_for(run_unless(call, self._kill.is_set), DELIVERY_TIMEOUT_S)
        return done

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
                nxt = self._calendar.next_due_at()
            except Exception as exc:  # noqa: BLE001 — a broken round never ends the clock (25.05)
                logger.error(
                    f"Erinnerungs-Uhr: Runde fehlgeschlagen ({type(exc).__name__}) — nächster Versuch"
                )
                nxt = None
            wait = MAX_SLEEP_S if nxt is None else (nxt - self._clock()).total_seconds()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), max(0.2, min(wait, MAX_SLEEP_S)))

    def stop(self) -> None:
        self._stop.set()
