"""Time in one place, so tests can freeze and advance it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

Clock = Callable[[], datetime]


def system_clock() -> datetime:
    return datetime.now(UTC)


def to_wire(moment: datetime) -> str:
    """Wire timestamp (ISO-8601 UTC, milliseconds, ``Z``); sorts lexicographically."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def from_wire(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))
