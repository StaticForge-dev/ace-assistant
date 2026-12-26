"""PLAN §1: „Noahs Slots (Mo–Mi Trading, Mi/Do Content, Fr/Sa Review) gelten für Planung“ — no hours in the
sentence since 14.12. (trading runs 24/7)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ace_core.briefing import Slot, compose, focus_line, load_schedule
from ace_desktop.reflex.news import parse
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import news as news_tools
from ace_kernel import build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"
WEDNESDAY = datetime(2026, 10, 14, 8, 0, tzinfo=UTC)  # 10:00 in Berlin
SUNDAY = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)


def test_the_repo_week_plan_matches_plan_section_1() -> None:
    config = load_schedule(CONFIG / "schedule.yaml")
    assert focus_line(config, WEDNESDAY) == "Heute (Mittwoch): Trading + Content."
    assert focus_line(config, SUNDAY) == "Heute (Sonntag) ist laut Wochenplan frei."
    assert config.week is not None and config.week[4] == ("review",)


@pytest.mark.parametrize(
    "week",
    [
        "week:\n  mo: [gaming]\n",
        "week:\n  montag: [trading]\n",
        "week:\n  mo: trading\n",
        "week: [mo]\n",
        "",
        # Codex round 1: odd values never become a crash or an invented free day
        "week:\n  mo: [{}]\n",
        "week:\n  mo: false\n",
        "week:\n  mo: 0\n",
        "week:\n  mo: ''\n",
        "week:\n  mo: [trading]\nwork_hours: '10:00:x-19:00'\n",
        "week:\n  mo: [trading]\nwork_hours: '19:00-10:00'\n",
        "week:\n  mo: [trading]\nwork_hours: 10\n",
    ],  # fmt: skip
)
def test_a_broken_or_missing_week_means_no_plan_never_a_guess(tmp_path: Path, week: str) -> None:
    path = tmp_path / "schedule.yaml"
    path.write_text("version: 1\nbriefings:\n  - {name: morgen, at: '10:00'}\n" + week, "utf-8")
    config = load_schedule(path)
    assert focus_line(config, WEDNESDAY) is None and len(config.slots) == 1  # briefings still work


def test_the_morning_briefing_names_the_day_the_evening_does_not() -> None:
    line = "Heute (Mittwoch): Trading + Content, 10–19 Uhr."
    morning = compose(slot=Slot("morgen", datetime(2026, 1, 1, 10).time()), now=WEDNESDAY, today=[],
                      tomorrow=[], digest=None, focus=line)  # fmt: skip
    evening = compose(slot=Slot("abend", datetime(2026, 1, 1, 18, 30).time()), now=WEDNESDAY, today=[],
                      tomorrow=[], digest=None, focus=line)  # fmt: skip
    assert line in morning.spoken and "## Wochenplan" in morning.markdown
    assert line not in evening.spoken


@pytest.mark.parametrize(
    ("sentence", "tool"),
    [
        ("Was ist heute dran?", "calendar.week"),
        ("Ace, was steht laut Wochenplan an", "calendar.week"),
        ("Zeig mir den Wochenplan", "calendar.week"),
        ("Briefing", "briefing.now"),
    ],
)
def test_reflex(sentence: str, tool: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool


def test_the_calendar_question_stays_the_calendar_s() -> None:
    assert parse("Was steht heute an?") is None  # that is the calendar reflex (appointments)


def test_the_tool_answers_through_the_kernel(tmp_path: Path) -> None:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="week",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    env = ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, config_dir=CONFIG,
                  clock=lambda: WEDNESDAY)  # fmt: skip
    news_tools.register_week(kernel.registry, env)
    out = kernel.executor.execute(
        "calendar.week", {}, ExecContext(actor="noah", correlation_id=uuid.uuid4().hex)
    )
    assert out.ok and "Trading + Content" in str(out.result)
