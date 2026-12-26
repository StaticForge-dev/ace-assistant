"""Calendar window of Ace-OS (PLAN §11 standard app "Kalender", M6a): Ace's own events and reminders.

The window carries **wall-clock strings** only: this module converts every UTC moment into Noah's time zone,
so the renderer never has to guess what "today" or "10:00" means. Empty days are part of the answer — an
empty week is the truth, not a missing window.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ace_kernel.calendar import Entry

from ..reflex.reminders import BERLIN

DAYS = 7
MAX_ENTRIES_PER_DAY = 100

_WEEKDAY_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def _label(day: datetime, offset: int) -> str:
    stamp = f"{_WEEKDAY_DE[day.weekday()]}, {day.day}.{day.month}."
    if offset == 0:
        return f"Heute — {stamp}"
    if offset == 1:
        return f"Morgen — {stamp}"
    return stamp


def calendar_window(entries: list[Entry], now: datetime, *, days: int = DAYS) -> dict[str, Any]:
    """Build the protocol ``Window`` for ``entries`` (as returned by ``Calendar.between``)."""
    if now.tzinfo is None:
        raise ValueError("Zeit ohne Zeitzone")  # never guess: a naive time is a bug upstream
    local_now = now.astimezone(BERLIN)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    buckets: dict[str, list[dict[str, Any]]] = {}
    day_list = [midnight + timedelta(days=offset) for offset in range(max(days, 1))]
    for day in day_list:
        buckets[day.strftime("%Y-%m-%d")] = []
    for entry in entries:
        start = entry.starts_at.astimezone(BERLIN)
        bucket = buckets.get(start.strftime("%Y-%m-%d"))
        if bucket is None or len(bucket) >= MAX_ENTRIES_PER_DAY:
            continue  # outside the shown week — the caller decides the range, we never invent a day
        item: dict[str, Any] = {
            "id": entry.id,
            "kind": entry.kind,
            "title": entry.title[:200],
            "at": f"{start:%H:%M}",
        }
        if start < local_now:
            item["past"] = True
        bucket.append(item)
    return {
        "id": "app-calendar",
        "type": "calendar",
        "title": "Kalender",
        "workspace": "system",
        "monitor": "os",
        "data": {
            "days": [
                {
                    "date": day.strftime("%Y-%m-%d"),
                    "label": _label(day, offset),
                    "today": offset == 0,
                    "entries": buckets[day.strftime("%Y-%m-%d")],
                }
                for offset, day in enumerate(day_list)
            ],
            "now": f"{local_now:%H:%M}",
            "empty_text": "Diese Woche steht nichts an — sag mir, woran ich dich erinnern soll.",
        },
        "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
    }
