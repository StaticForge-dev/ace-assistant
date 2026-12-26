"""Codex round 27 (analytics, revenue, CRM, time log — M6e): real numbers or an honest gap, never quiet."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from typing import Any

from ace_core.crm import CrmStore
from ace_desktop.analytics_desk import youtube_totals
from ace_desktop.ig_comments import CommentClock
from ace_desktop.social_stats import profile_counts
from ace_kernel.db import Database


class YouTube:
    def __init__(self, rows: list[list[Any]]) -> None:
        self.rows = rows

    def _auth(self) -> dict[str, str]:
        return {}

    def _request(self, *a: Any) -> tuple[int, dict[str, str], bytes]:
        heads = [{"name": n} for n in ("day", "views", "estimatedMinutesWatched")]
        return 200, {}, json.dumps({"columnHeaders": heads, "rows": self.rows}).encode()


def test_a_day_without_a_value_makes_that_metric_unknown() -> None:  # 27.02
    totals = youtube_totals(
        YouTube([["2026-11-29", 100, 50], ["2026-11-30", None, 20]]), date(2026, 11, 1), date(2026, 11, 30)
    )
    assert "views" not in totals and totals["estimatedMinutesWatched"] == 70
    short = youtube_totals(YouTube([["2026-11-29", 100]]), date(2026, 11, 1), date(2026, 11, 30))
    assert "views" not in short and "estimatedMinutesWatched" not in short
    tail = youtube_totals(YouTube([["2026-11-29", 100, 50], []]), date(2026, 11, 1), date(2026, 11, 30))
    assert tail == {"until": "29.11."}  # both metrics unknown, the request itself does not fail


def test_only_the_whole_handle_counts() -> None:  # 27.03
    page = "@notnoah 999 Follower … weiter unten @noah 42 Follower"
    assert profile_counts("instagram", page, "noah")["followers"][0] == 42
    assert profile_counts("instagram", "@notnoah 999 Follower", "noah") == {}


class Clock:
    def __call__(self) -> datetime:
        return datetime(2026, 12, 1, 12, tzinfo=UTC)


def test_foreign_content_in_an_edit_marks_the_lead() -> None:  # 27.10
    crm = CrmStore(Database(":memory:"), clock=Clock())
    lead = crm.add("Friseur Müller")
    crm.edit(lead["id"], lead["rev"], {"name": "Friseur Müller", "stage": "neu", "note": "aus einer Mail"},
             source="fremd")  # fmt: skip
    after = crm.get(lead["id"]) or {}
    assert after["source"] == "fremd"
    crm.move("Müller", "kontaktiert")
    assert (crm.get(lead["id"]) or {})["source"] == "fremd"


def test_a_broken_key_lookup_does_not_end_the_comment_clock() -> None:  # 27.14
    class Watch:
        def connected(self) -> bool:
            raise OSError("Tresor gesperrt")

    off = type("Off", (), {"is_set": lambda self: False})()
    asyncio.run(CommentClock(Watch(), killswitch=off).round())  # no exception: the next round tries again
