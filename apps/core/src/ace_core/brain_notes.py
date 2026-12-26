"""Brain notes from the server (PLAN §13): a core agent's note for Noah's AI-Brain waits in the
durable outbox for the PC; the desktop Brain-Keeper writes it into the vault (the core never touches
OneDrive).

The PC lands it in its inbox (one row per envelope, repeats ignored) and files it at its next run — page,
``index.md`` and ``log.md`` each only once, so a resend or a crash in between never files anything twice.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from ace_kernel.clock import system_clock, to_wire

TOOL = "brain.note"
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,58}[A-Za-z0-9]")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_TITLE, MAX_SUMMARY, MAX_BODY = 120, 200, 20_000


def queue(
    outbox: Any,
    devices: list[str],
    *,
    slug: str,
    day: str,
    title: str,
    summary: str,
    body: str,
    clock: Callable[[], datetime] = system_clock,
) -> int:
    """One note to every enrolled PC; returns how many got it. Refuses what the PC would refuse anyway."""
    if not _SLUG.fullmatch(slug) or not _DAY.fullmatch(day):
        raise ValueError("Notiz: Name oder Datum ungültig")
    date.fromisoformat(day)
    if not title.strip() or not summary.strip() or not body.strip():
        raise ValueError("Notiz: Titel, Zusammenfassung und Text dürfen nicht leer sein")
    if len(title) > MAX_TITLE or len(summary) > MAX_SUMMARY or len(body) > MAX_BODY:
        raise ValueError("Notiz zu lang")  # never cut silently: the end would be lost (Codex 36.12)
    args = {"slug": slug, "day": day, "title": title, "summary": summary, "body": body}
    # the key covers the content: a corrected note on the same day is a new note, a resend stays one (36.11)
    content = json.dumps([slug, day, title, summary, body], ensure_ascii=False)  # unambiguous (Codex r3.05)
    key = "brain-note-" + hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()[:32]
    for device in devices:
        outbox.put(device, "command", {
            "id": f"note-{uuid.uuid4().hex}", "tool": TOOL, "args": args, "target": "desktop",
            "job_id": None,
            "idempotency_key": key,
            "provenance": [{"source": "system", "ref": "core", "ts": to_wire(clock())}],
        })  # fmt: skip
    return len(devices)
