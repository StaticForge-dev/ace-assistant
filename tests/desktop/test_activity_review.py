"""PLAN §11 standard apps „Live-Aktivität“ and „Rückblick“ — straight from the audit log, nothing invented."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.hud.activity import activity_window, review_window, week_spans, week_start
from ace_desktop.hud.apps import HudApps
from ace_desktop.hud.hub import HudHub
from ace_desktop.reflex.agents import parse
from ace_desktop.reflex.fastpath import match
from ace_desktop.tools import agents as agent_tools
from ace_kernel import build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"


def event(kind: str, ts: str, tool: str = "", domain: str = "apps", **payload: Any) -> dict[str, Any]:
    return {"kind": kind, "ts": ts, "domain": domain, "payload_redacted": {"tool": tool, **payload}}


def describe(tool: str) -> str | None:
    return {"apps.open": "Öffnet ein Programm oder eine Seite"}.get(tool)


def test_activity_speaks_in_words_and_never_shows_arguments() -> None:
    events = [
        event("tool.started", "2026-10-12T08:00:00.000Z", "apps.open", args={"target": "geheim.example"}),
        event("tool.finished", "2026-10-12T08:00:01.000Z", "apps.open", args={"target": "geheim.example"}),
        event("tool.denied", "2026-10-12T08:01:00.000Z", "files.write", reason="geschützter Pfad"),
        event("tool.failed", "2026-10-12T08:02:00.000Z", "apps.open", error="nicht gefunden"),
        event("approval.requested", "2026-10-12T08:03:00.000Z", "pc.do"),
        event("killswitch.triggered", "2026-10-12T08:04:00.000Z"),
    ]
    window = activity_window(events, describe)
    lines = window["data"]["lines"]
    assert [line["level"] for line in lines] == ["info", "error", "error", "warn", "error"]  # start skipped
    assert lines[0]["text"] == "✓ Öffnet ein Programm oder eine Seite (apps.open)"
    assert "geschützter Pfad" in lines[1]["text"] and "nicht gefunden" in lines[2]["text"]
    assert "geheim.example" not in json.dumps(window)


def test_week_spans_are_monday_berlin_and_the_same_span_last_week() -> None:
    now = datetime(2026, 10, 14, 10, 30, tzinfo=UTC)  # Wednesday 12:30 Berlin
    assert week_start(now).isoformat() == "2026-10-12T00:00:00+02:00"
    (a, b), (c, d) = week_spans(now)
    assert a == "2026-10-11T22:00:00.000Z" and b == "2026-10-14T10:30:00.000Z"
    assert c == "2026-10-04T22:00:00.000Z" and d == "2026-10-07T10:30:00.000Z"
    # across the switch to winter time (25 Oct) Monday is still local midnight
    assert week_start(datetime(2026, 10, 27, 12, tzinfo=UTC)).isoformat() == "2026-10-26T00:00:00+01:00"


def test_review_counts_real_events_with_trend_and_honest_empty_figures() -> None:
    now = datetime(2026, 10, 14, 10, 30, tzinfo=UTC)
    this = [
        event("tool.finished", "2026-10-12T08:00:00.000Z", "apps.open", "apps"),
        event("tool.finished", "2026-10-13T08:00:00.000Z", "shopify.read", "shopify"),
        event("tool.finished", "2026-10-13T09:00:00.000Z", "apps.open", "apps"),
        event("tool.denied", "2026-10-13T09:00:00.000Z", "files.write", "files"),
    ]
    last = [event("tool.finished", "2026-10-05T08:00:00.000Z", "apps.open")] * 5
    figures = {f["label"]: f for f in review_window(this, last, now)["data"]["figures"]}
    assert figures["Erledigt"]["value"] == 3 and figures["Erledigt"]["trend"] == "down"
    assert figures["Nicht erlaubt"]["value"] == 1 and figures["Nicht erlaubt"]["trend"] == "up"
    assert figures["Not-Aus"]["value"] == 0 and figures["Not-Aus"]["state"] == "neutral"
    assert figures["Meiste Arbeit"]["value"] == "apps (2)"
    assert figures["Aktivster Tag"]["value"] == "Dienstag (2)"
    empty = {f["label"]: f for f in review_window([], [], now)["data"]["figures"]}
    assert empty["Meiste Arbeit"]["value"] is None and empty["Meiste Arbeit"]["reason"]
    assert len(review_window(this, last, now)["data"]["figures"]) <= 12


@pytest.mark.parametrize(
    ("sentence", "tool"),
    [
        ("Was hast du gerade gemacht?", "ui.activity"),
        ("Zeig mir die Live-Aktivität", "ui.activity"),
        ("Was machst du gerade?", "ui.activity"),
        ("Wochenrückblick", "ui.review"),
        ("Zeig mir den Rückblick", "ui.review"),
        ("Was hast du diese Woche gemacht?", "ui.review"),
    ],
)
def test_reflex(sentence: str, tool: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool
    result = match(sentence, {})
    assert isinstance(result, tuple) and result[0].tool == tool


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_str(self, data: str) -> None:
        self.sent.append(json.loads(data))


def test_the_apps_read_the_real_audit_log(tmp_path: Path) -> None:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="act",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    hub, socket = HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    agent_tools.register_reports(kernel, None, apps)
    ctx = ExecContext(actor="noah")
    ctx.add_provenance("noah")
    assert kernel.executor.execute("ui.activity", {}, ctx).ok  # no HUD: says so, still logged
    assert asyncio.run(apps.open("activity"))
    lines = socket.sent[-1]["payload"]["data"]["lines"]
    assert any("Live-Aktivität" in line["text"] and line["text"].startswith("✓") for line in lines)
    assert asyncio.run(apps.open("review"))
    figures = {f["label"]: f for f in socket.sent[-1]["payload"]["data"]["figures"]}
    assert figures["Erledigt"]["value"] >= 1
    before = kernel.audit.last_index()
    kernel.executor.execute("ui.review", {}, ctx)
    assert kernel.audit.last_index() > before


@pytest.mark.parametrize(
    ("now", "last_end"),
    [
        (
            datetime(2026, 11, 1, 12, tzinfo=UTC),
            "2026-10-25T12:00:00.000Z",
        ),  # Sunday 13:00 CET ← 13:00 CET (after switch)
        (datetime(2026, 10, 25, 12, tzinfo=UTC), "2026-10-18T11:00:00.000Z"),  # Sunday 13:00 CET ← 13:00 CEST
        (datetime(2027, 3, 28, 12, tzinfo=UTC), "2027-03-21T13:00:00.000Z"),  # Sunday 14:00 CEST ← 14:00 CET
    ],
)
def test_last_week_ends_at_the_same_berlin_wall_clock_time(now: datetime, last_end: str) -> None:
    """Codex round 1: across a clock change the comparison span is the same calendar span, not N hours."""
    (_, _), (_, end) = week_spans(now)
    assert end == last_end


def test_only_the_exact_kinds_are_counted() -> None:
    now = datetime(2026, 10, 14, 10, 30, tzinfo=UTC)
    events = [
        event("approval.decided", "2026-10-13T08:00:00.000Z"),
        event("killswitch.cleared", "2026-10-13T08:00:00.000Z"),
    ]
    figures = {f["label"]: f for f in review_window(events, [], now)["data"]["figures"]}
    assert figures["Freigaben angefragt"]["value"] == 0 and figures["Not-Aus"]["value"] == 0
