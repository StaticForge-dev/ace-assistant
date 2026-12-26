"""HUD apps „Live-Aktivität“ and „Rückblick“ (PLAN §11 standard apps) — both read the hash-chained audit log.

* Live-Aktivität: what Ace did just now, in words (the tool's own German description, never its arguments),
  live via ``window.update`` whenever the log grows.
* Rückblick: this week (Monday 00:00 Berlin until now) in numbers, compared with the same span last week.
  Every figure is a count from the log — a 0 is a real 0, never a placeholder.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from ace_kernel.clock import to_wire

from ..reflex.reminders import BERLIN

ACTIVITY_LINES = 200  # lines shown; twice as many events are read, because every tool start is skipped
_SKIP = {"tool.started"}  # a start is followed by its end; the end says what happened
_WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")


def _label(event: dict[str, Any], describe: Callable[[str], str | None]) -> str:
    tool = str((event.get("payload_redacted") or {}).get("tool") or "")
    text = describe(tool) if tool else None
    return f"{text} ({tool})" if text else (tool or event.get("domain") or "Ace")


def _line(event: dict[str, Any], describe: Callable[[str], str | None]) -> tuple[str, str] | None:
    kind = str(event.get("kind", ""))
    if kind in _SKIP:
        return None
    payload = event.get("payload_redacted") or {}
    label = _label(event, describe)
    if kind == "tool.finished":
        return "info", f"✓ {label}"
    if kind == "tool.failed":
        return "error", f"✗ {label} — fehlgeschlagen: {payload.get('error', '')}".rstrip(": ")
    if kind == "tool.interrupted":
        return "warn", f"■ {label} — abgebrochen"
    if kind == "tool.denied":
        return "error", f"⛔ {label} — nicht erlaubt: {payload.get('reason', '')}".rstrip(": ")
    if kind == "tool.rejected":
        return "warn", f"{label} — Eingabe abgelehnt"
    if kind == "approval.requested":
        return "warn", f"? Freigabe angefragt: {label}"
    if kind == "killswitch.triggered":
        return "error", "NOT-AUS ausgelöst"
    return "info", f"{kind} · {event.get('domain', '')}"


def activity_window(events: list[dict[str, Any]], describe: Callable[[str], str | None]) -> dict[str, Any]:
    lines = []
    for event in events:
        line = _line(event, describe)
        if line is not None:
            lines.append({"ts": event["ts"], "level": line[0], "text": line[1][:1000]})
    return {
        "id": "app-activity",
        "type": "log",
        "title": "Live-Aktivität",
        "workspace": "system",
        "monitor": "os",
        "data": {"lines": lines[-ACTIVITY_LINES:]},
        "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
    }


def week_start(now: datetime) -> datetime:
    """Monday 00:00 in Berlin of ``now``'s week (an aware datetime)."""
    local = now.astimezone(BERLIN)
    monday = (local - timedelta(days=local.weekday())).date()
    return datetime(monday.year, monday.month, monday.day, tzinfo=BERLIN)


def week_spans(now: datetime) -> tuple[tuple[str, str], tuple[str, str]]:
    """(this week so far, the same span last week) as wire timestamps [start, end). „The same span“ is the
    same calendar span in Berlin — Monday 00:00 until the same weekday and wall-clock time a week ago — so
    a week with a clock change compares like a person would (one hour more or less, said in the code)."""
    start = week_start(now)
    last_start = week_start(start - timedelta(days=1))
    wall = now.astimezone(BERLIN).replace(tzinfo=None) - timedelta(days=7)
    last_end = wall.replace(tzinfo=BERLIN)
    return (to_wire(start), to_wire(now)), (to_wire(last_start), to_wire(last_end))


def _counts(events: list[dict[str, Any]]) -> Counter[str]:
    return Counter(str(e.get("kind", "")) for e in events)


def _trend(now: int, before: int) -> str:
    return "up" if now > before else "down" if now < before else "flat"


def review_window(
    this_week: list[dict[str, Any]], last_week: list[dict[str, Any]], now: datetime
) -> dict[str, Any]:
    c, b = _counts(this_week), _counts(last_week)

    def count(kind: str, counter: Counter[str]) -> int:
        return counter.get(kind, 0)  # exact kinds — a future „approval.decided“ never counts as a request

    figures: list[dict[str, Any]] = []
    for label, prefix, tone in (
        ("Erledigt", "tool.finished", "ok"),
        ("Fehlgeschlagen", "tool.failed", "error"),
        ("Nicht erlaubt", "tool.denied", "warn"),
        ("Freigaben angefragt", "approval.requested", "warn"),
        ("Abgebrochen", "tool.interrupted", "warn"),
        ("Not-Aus", "killswitch.triggered", "error"),
    ):
        value = count(prefix, c)
        figures.append(
            {"label": label, "value": value, "trend": _trend(value, count(prefix, b)),
             "state": tone if value else "neutral"}
        )  # fmt: skip
    done = [e for e in this_week if e.get("kind") == "tool.finished"]
    domains = Counter(str(e.get("domain", "")) for e in done)
    if domains:
        name, n = domains.most_common(1)[0]
        figures.append({"label": "Meiste Arbeit", "value": f"{name} ({n})"[:40]})
    else:
        figures.append(
            {"label": "Meiste Arbeit", "value": None, "reason": "diese Woche noch nichts erledigt"}
        )
    days = Counter(
        datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).astimezone(BERLIN).weekday() for e in done
    )
    if days:
        day, n = days.most_common(1)[0]
        figures.append({"label": "Aktivster Tag", "value": f"{_WEEKDAYS[day]} ({n})"})
    else:
        figures.append(
            {"label": "Aktivster Tag", "value": None, "reason": "diese Woche noch nichts erledigt"}
        )
    start = week_start(now)
    return {
        "id": "app-review",
        "type": "stats",
        "title": f"Rückblick — Woche ab {start.strftime('%d.%m.')} (Audit-Log, Pfeil = zur Vorwoche)",
        "workspace": "system",
        "monitor": "os",
        "data": {"figures": figures},
        "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
    }
