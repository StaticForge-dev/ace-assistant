"""What Ace said by himself — announcements, reminders, briefings, reports (live test 2026-10-14).

Ace announced „in 60 Minuten laut Forex Factory …“ and a moment later did not know he had said it: the clocks
spoke through their own path, past the conversation. Every announcement now lands here (in ``desktop.db``,
so a restart forgets nothing) and the brain sees the newest ones with every answer (``voice/context.py``).

* **Once per announcement:** the same text goes out by voice, HUD and Telegram — stored once (2 min window).
* **Data class kept:** an announcement from mail, shop or trading is ``sensitive``. The brain context (sent to
  the free models) then only says THAT Ace reported something there, never what — the details stay in Ace-OS
  and in the reading tools that speak for themselves (PLAN §7: the voice brain sees no mail/shop content).
* Bounded: the newest ``KEEP`` rows stay, the context shows at most ``SHOWN`` lines.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from ace_kernel.db import Database

KEEP = 300
SHOWN = 10
MAX_CHARS = 300
SAME_WINDOW = timedelta(minutes=2)
#: what the free brain hears instead of a sensitive announcement's words
TOPIC_DE = {"trading": "Trading", "shop": "Shop", "mail": "Mail", "content": "Content"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ace_said (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    topic TEXT NOT NULL,
    data_class TEXT NOT NULL,
    text TEXT NOT NULL
);
"""


class SaidLog:
    def __init__(self, db: Database, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._db = db
        self._clock = clock
        self._lock = threading.Lock()
        db.script(_SCHEMA)

    def add(self, text: str, *, topic: str = "ace", data_class: str = "personal") -> bool:
        """Store one announcement; False when the same words were stored a moment ago (other channel)."""
        from .. import keys  # lazy: keys pulls the vault in

        text = keys.redact(" ".join(str(text or "").split()))[:MAX_CHARS]  # never a key in memory (28.02)
        if not text:
            return False
        now = self._clock()
        with self._lock, self._db.transaction() as conn:
            last = conn.execute("SELECT ts, text FROM ace_said ORDER BY id DESC LIMIT 1").fetchone()
            if last is not None and last["text"] == text:
                if now - datetime.fromisoformat(last["ts"]) < SAME_WINDOW:
                    return False
            conn.execute(
                "INSERT INTO ace_said (ts, topic, data_class, text) VALUES (?,?,?,?)",
                (now.isoformat(), topic, data_class, text),
            )
            conn.execute(
                "DELETE FROM ace_said WHERE id NOT IN (SELECT id FROM ace_said ORDER BY id DESC LIMIT ?)",
                (KEEP,),
            )
        return True

    def recent(self, limit: int = SHOWN) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT ts, topic, data_class, text FROM ace_said ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [dict(r) for r in reversed(rows)]

    def lines(self, limit: int = SHOWN, tz: Any = None) -> list[str]:
        """For the brain: „- 13:30 In 60 Minuten …“, oldest first; sensitive ones without their words."""
        out = []
        today = self._clock().astimezone(tz).date() if tz is not None else None
        for row in self.recent(limit):
            when = datetime.fromisoformat(row["ts"])
            local = when.astimezone(tz) if tz is not None else when
            stamp = f"{local:%H:%M}" if today is None or local.date() == today else f"{local:%d.%m. %H:%M}"
            if row["data_class"] == "sensitive":
                topic = TOPIC_DE.get(row["topic"], "Geschäft")
                out.append(f"- {stamp} (eine {topic}-Meldung — Inhalt steht nur in Ace-OS)")
            else:
                out.append(f"- {stamp} {row['text']}")
        return out


def recording(
    send: Callable[[str], Any], said: SaidLog, *, topic: str, data_class: str
) -> Callable[[str], Any]:
    """A channel that first records what goes out, then sends it — keeps the channel's name (the clocks
    track each channel by name)."""

    async def channel(text: str) -> Any:
        try:
            said.add(text, topic=topic, data_class=data_class)
        except Exception:  # noqa: BLE001 — remembering never keeps an announcement from going out
            from loguru import logger

            logger.exception("Ansage nicht gemerkt")
        return await send(text)

    channel.__name__ = getattr(send, "__name__", "Kanal")
    return channel
