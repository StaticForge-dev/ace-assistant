"""Zeitaufwand.

* **Automatic:** once a minute ``TimeClock`` asks Windows which program is in front and whether Noah used
  mouse/keyboard in the last ``idle_minutes``. A program listed in ``config/time_tracking.yaml`` adds that
  minute to its area (trading/content/business). During a focus session with a topic („Fokus 30 Minuten
  Content“) every active minute counts for the topic. Nothing else is counted.
* **Said:** „Trag 2 Stunden Trading ein“ / „Ich habe 90 Minuten Content gemacht“ → ``analytics.add_time``
  (time away from the PC: trading on the phone, filming outside).
* **Stored:** only ``day · area · source · minutes`` — never a program name, a window title or any content;
  everything stays on the PC (``desktop.db``). Data class ``personal``.
* **Shown:** ``analytics.time`` → chart „Zeitaufwand“ in hours per day and area, or an honest „noch nichts
  erfasst“ with what is being watched.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from ace_kernel.clock import Clock, system_clock
from ace_kernel.db import Database

BERLIN = ZoneInfo("Europe/Berlin")
AREAS = ("trading", "content", "business")
AREA_DE = {"trading": "Trading", "content": "Content", "business": "Business"}
SOURCES = ("auto", "noah")
TICK_S = 60.0
#: after sleep/hibernate the next tick may come hours later — a longer gap is not counted at all (Codex 27.05)
MAX_TICK_MINUTES = 2.0
MAX_MANUAL_MINUTES = 16 * 60
_SCHEMA = """
CREATE TABLE IF NOT EXISTS time_minutes (
    day TEXT NOT NULL, area TEXT NOT NULL, source TEXT NOT NULL, minutes REAL NOT NULL,
    PRIMARY KEY (day, area, source));
"""


class TimeError(RuntimeError):
    """German, goes to Noah as is."""


@dataclass(frozen=True)
class TrackingConfig:
    enabled: bool
    idle_minutes: float
    programs: dict[str, str]  # lower-case exe name → area

    @classmethod
    def load(cls, path: Path) -> TrackingConfig:
        """Missing or broken file → tracking off (nothing is watched by accident)."""
        try:
            raw = yaml.safe_load(path.read_text("utf-8")) or {}
        except (OSError, yaml.YAMLError, ValueError):
            return cls(False, 5.0, {})
        if not isinstance(raw, dict):
            return cls(False, 5.0, {})
        programs: dict[str, str] = {}
        areas = raw.get("areas") if isinstance(raw.get("areas"), dict) else {}
        for area, names in areas.items():
            if area not in AREAS or not isinstance(names, list):
                continue
            for name in names:
                if isinstance(name, str) and name.strip():
                    programs.setdefault(name.strip().lower(), area)
        idle = raw.get("idle_minutes", 5)
        idle = float(idle) if isinstance(idle, int | float) and 1 <= idle <= 60 else 5.0
        return cls(raw.get("enabled") is True, idle, programs)


class TimeLog:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        db.script(_SCHEMA)
        self._clock = clock

    def today(self) -> date:
        return self._clock().astimezone(BERLIN).date()

    def _add(self, day: date, area: str, source: str, minutes: float) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO time_minutes (day, area, source, minutes) VALUES (?,?,?,?)"
                " ON CONFLICT(day, area, source) DO UPDATE SET minutes = minutes + excluded.minutes",
                (day.isoformat(), area, source, float(minutes)),
            )

    def add_auto(self, area: str, minutes: float) -> None:
        if area in AREAS and 0 < minutes <= MAX_TICK_MINUTES:
            self._add(self.today(), area, "auto", minutes)

    def add_said(self, amount: str, unit: str, area: str, day: str = "") -> str:
        """Noah's own entry: „2 Stunden Trading“, „90 Minuten Content“ (also for a past day)."""
        area = (area or "").strip().lower()
        if area not in AREAS:
            raise TimeError(f"Bereich bitte einer von: {', '.join(AREA_DE.values())}.")
        try:
            value = float(str(amount).replace(",", ".").strip())
        except ValueError:
            raise TimeError("Dauer nicht verstanden.") from None
        minutes = value * 60 if unit.lower().startswith(("h", "stund")) else value
        if not 1 <= minutes <= MAX_MANUAL_MINUTES:
            raise TimeError("Dauer bitte zwischen 1 Minute und 16 Stunden.")
        try:
            when = date.fromisoformat(day) if day else self.today()
        except ValueError:
            raise TimeError("Datum bitte als JJJJ-MM-TT.") from None
        if when > self.today():
            raise TimeError("Zeit in der Zukunft trage ich nicht ein.")
        self._add(when, area, "noah", minutes)
        return f"{_hours_de(minutes)} {AREA_DE[area]} eingetragen."

    def totals(self, days: int) -> dict[str, dict[str, float]]:
        """{day: {area: minutes}} of the last ``days`` days (Berlin), auto + said together."""
        today = self.today()
        start = (today - timedelta(days=days - 1)).isoformat()
        rows = self._db.query(
            "SELECT day, area, SUM(minutes) AS m FROM time_minutes WHERE day >= ? AND day <= ?"
            " GROUP BY day, area",
            (start, today.isoformat()),
        )
        out: dict[str, dict[str, float]] = {}
        for row in rows:
            out.setdefault(row["day"], {})[row["area"]] = float(row["m"])
        return out

    def span_days(self, days: int, period: str) -> int:
        """The ONE reading of a request for window and spoken line alike (Codex round 1)."""
        today = self.today()
        calendar = {"today": 1, "week": today.weekday() + 1, "month": today.day}
        if period and period not in calendar:
            raise TimeError("Zeitraum bitte heute, Woche oder Monat.")
        return calendar[period] if period else max(1, min(int(days), 366))

    def window(self, days: int = 7, *, period: str = "", watching: str = "") -> dict[str, Any]:
        today = self.today()
        days = self.span_days(days, period)
        title = {
            "today": "Zeitaufwand — heute",
            "week": "Zeitaufwand — diese Woche",
            "month": "Zeitaufwand — dieser Monat",
        }.get(period, f"Zeitaufwand — letzte {days} Tage")
        data = self.totals(days)
        base = {"id": "app-time", "title": title, "workspace": "business", "monitor": "os",
                "actions": [{"id": "refresh", "label_de": "Aktualisieren"}]}  # fmt: skip
        if not data:
            reason = (
                f"Noch nichts erfasst — Ace zählt {watching}" if watching else "Automatisches Zählen ist aus"
            )
            figures = [
                {"label": AREA_DE[a], "value": None, "state": "neutral", "reason": reason[:200]}
                for a in AREAS
            ]
            return {**base, "type": "stats", "data": {"figures": figures}}
        span = [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        series = [
            {"name": AREA_DE[a], "values": [round(data.get(d, {}).get(a, 0.0) / 60, 2) for d in span]}
            for a in AREAS
            if any(a in bucket for bucket in data.values())
        ]
        total = sum(sum(bucket.values()) for bucket in data.values())
        return {
            **base,
            "title": f"{title} ({_hours_de(total)} gesamt)"[:200],
            "type": "chart",
            "data": {"kind": "bar", "categories": [d[5:] for d in span], "unit": "h", "y_label": "Stunden",
                     "series": series},
        }  # fmt: skip

    def summary(self, days: int = 7, *, period: str = "") -> str:
        """One spoken line — hours per area (Noah's own time is ``personal``, fine for voice)."""
        days = self.span_days(days, period)
        sums: dict[str, float] = {}
        for bucket in self.totals(days).values():
            for area, minutes in bucket.items():
                sums[area] = sums.get(area, 0.0) + minutes
        if not sums:
            return "Dafür habe ich noch keine Zeit erfasst."
        parts = [f"{AREA_DE[a]} {_hours_de(sums[a])}" for a in AREAS if sums.get(a)]
        return "Zeitaufwand: " + ", ".join(parts) + ". Details im Fenster."


def _hours_de(minutes: float) -> str:
    minutes = round(minutes)
    if minutes < 60:
        return "1 Minute" if minutes == 1 else f"{minutes} Minuten"
    hours, rest = divmod(minutes, 60)
    whole = "1 Stunde" if hours == 1 else f"{hours} Stunden"
    return whole if rest == 0 else f"{whole} {_hours_de(rest)}"


# --- what Windows says --------------------------------------------------------------------------------------
def foreground_program() -> str | None:
    """Lower-case exe name of the window in front — read and compared, never stored."""
    if sys.platform != "win32":
        return None
    import psutil

    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    try:
        return psutil.Process(pid.value).name().lower()
    except (psutil.Error, ValueError):
        return None


def idle_seconds() -> float:
    """Seconds since the last mouse/keyboard input of this session (GetLastInputInfo)."""
    if sys.platform != "win32":
        return 0.0

    class LastInput(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LastInput(ctypes.sizeof(LastInput), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return float("inf")  # unknown = not counted, never „active now“ (Codex 27.08)
    now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
    return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0  # both wrap after 49.7 days


#: the policy switch for the automatic count (policy.yaml): anything but ``auto`` = nothing is written
TRACK_RULE = "analytics.track_time"


class TimeClock:
    """One look per minute. ``focus_topic()`` = the topic of a running focus session or None.
    ``policy.yaml`` decides like for every tool: ``analytics.track_time`` must be ``auto`` (Codex round 1)."""

    def __init__(
        self,
        log: TimeLog,
        config: TrackingConfig,
        *,
        killswitch: Any,
        policy: Any,
        focus_topic: Callable[[], str | None] = lambda: None,
        program: Callable[[], str | None] = foreground_program,
        idle: Callable[[], float] = idle_seconds,
        monotonic: Callable[[], float] | None = None,
        every_s: float = TICK_S,
    ) -> None:
        import time

        self._log = log
        self._config = config
        self._kill = killswitch
        self._policy = policy
        self._focus_topic = focus_topic
        self._program = program
        self._idle = idle
        self._now = monotonic or time.monotonic
        self._every = every_s
        self._last = self._now()
        self._stop = asyncio.Event()
        self._stopped = threading.Event()  # read by the worker thread of a running tick
        #: last check + write vs. ``stop()``: once stop() returned, no tick writes any more (Codex round 2).
        #: The kill switch is checked right before the write, like every mutation in Ace (PLAN §12).
        self._writing = threading.Lock()

    def _may_write(self) -> bool:
        from .agents import should_stop

        if not self._config.enabled or self._stopped.is_set() or self._kill.is_set() or should_stop():
            return False
        return self._policy.rule_for(TRACK_RULE)[0] == "auto"

    def area_now(self) -> str | None:
        if self._idle() >= self._config.idle_minutes * 60:
            return None  # away: the minute is not work, whatever is in front
        topic = self._focus_topic()
        if topic in AREAS:
            return topic
        name = self._program()
        return self._config.programs.get(name) if name else None

    def tick(self) -> str | None:
        now = self._now()
        minutes = max(0.0, (now - self._last) / 60)
        self._last = now
        if minutes > MAX_TICK_MINUTES:  # asleep or hung: nobody knows what that time was (Codex 27.05)
            return None
        if minutes <= 0 or not self._may_write():
            return None
        area = self.area_now()
        # asking Windows takes a moment: a Not-Aus or stop in between wins (Codex round 1)
        with self._writing:
            if area is None or not self._may_write():
                return None
            self._log.add_auto(area, minutes)
        return area

    async def run(self) -> None:
        self._last = self._now()
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._every)
            if self._stop.is_set():
                break
            try:
                await asyncio.to_thread(self.tick)
            except Exception:  # noqa: BLE001 — one bad look never ends the clock
                from loguru import logger

                logger.exception("Zeitaufwand: Messung fehlgeschlagen")

    def stop(self) -> None:
        with self._writing:  # waits for a write in progress — after this, nothing more is stored
            self._stopped.set()
        self._stop.set()


def watching_text(config: TrackingConfig) -> str:
    if not config.enabled or not config.programs:
        return ""
    areas = sorted({AREA_DE[a] for a in config.programs.values()})
    return f"{', '.join(areas)} (Programme laut time_tracking.yaml) und deine Einträge."
