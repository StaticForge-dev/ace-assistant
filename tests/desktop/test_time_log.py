"""Zeitaufwand: area minutes only — never program names."""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.analytics_desk import AnalyticsDesk
from ace_desktop.reflex.analytics import parse
from ace_desktop.time_log import (
    MAX_TICK_MINUTES,
    TimeClock,
    TimeError,
    TimeLog,
    TrackingConfig,
    foreground_program,
    idle_seconds,
    watching_text,
)
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import analytics as analytics_tools
from ace_desktop.tools.focus import FocusMode
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)  # a Saturday

    def __call__(self) -> datetime:
        return self.now


class Kill:
    def __init__(self) -> None:
        self.on = False

    def is_set(self) -> bool:
        return self.on

    def ensure_allowed(self) -> None:
        if self.on:
            raise RuntimeError("Not-Aus")

    def register(self, *_: Any) -> None:
        pass


class Policy:
    def __init__(self, rule: str = "auto") -> None:
        self.rule = rule

    def rule_for(self, key: str) -> tuple[str, str]:
        assert key == "analytics.track_time"
        return self.rule, key


TRACKING = TrackingConfig(True, 5.0, {"tradingview.exe": "trading", "capcut.exe": "content"})


def ticking(db: Database, **kwargs: Any) -> tuple[TimeClock, dict[str, Any]]:
    state: dict[str, Any] = {"t": 0.0, "program": "tradingview.exe", "idle": 0.0, "topic": None}
    kwargs.setdefault("config", TRACKING)
    clock = TimeClock(
        TimeLog(db, Clock()),
        kwargs.pop("config"),
        killswitch=kwargs.pop("kill", Kill()),
        policy=kwargs.pop("policy", Policy()),
        focus_topic=lambda: state["topic"],
        program=lambda: state["program"],
        idle=lambda: state["idle"],
        monotonic=lambda: state["t"],
    )
    return clock, state


def minute(clock: TimeClock, state: dict[str, Any], seconds: float = 60) -> str | None:
    state["t"] += seconds
    return clock.tick()


# --- config -------------------------------------------------------------------------------------------------
def test_the_repo_config_watches_the_three_areas() -> None:
    config = TrackingConfig.load(CONFIG / "time_tracking.yaml")
    assert config.enabled and config.programs["tradingview.exe"] == "trading"
    assert set(config.programs.values()) == {"trading", "content", "business"}
    assert "chrome.exe" not in config.programs and "discord.exe" not in config.programs


def test_a_missing_or_broken_config_switches_watching_off(tmp_path: Path) -> None:
    assert not TrackingConfig.load(tmp_path / "fehlt.yaml").enabled
    bad = tmp_path / "t.yaml"
    bad.write_text("enabled: true\nidle_minutes: 999\nareas: {gaming: [game.exe], trading: [TV.exe, 5]}\n")
    config = TrackingConfig.load(bad)
    assert config.programs == {"tv.exe": "trading"} and config.idle_minutes == 5.0  # unknown area ignored
    bad.write_text("- nur eine liste\n")
    assert not TrackingConfig.load(bad).enabled


# --- the minute clock ---------------------------------------------------------------------------------------
def test_a_listed_program_in_front_counts_its_minute(tmp_path: Path) -> None:
    db = Database(tmp_path / "d.db")
    clock, state = ticking(db)
    assert minute(clock, state) == "trading"
    state["program"] = "capcut.exe"
    assert minute(clock, state) == "content"
    state["program"] = "chrome.exe"  # not listed: not counted at all
    assert minute(clock, state) is None
    assert TimeLog(db, Clock()).totals(1) == {"2026-10-17": {"trading": 1.0, "content": 1.0}}


def test_nothing_but_area_minutes_is_ever_stored(tmp_path: Path) -> None:
    db = Database(tmp_path / "d.db")
    clock, state = ticking(db)
    for name in ("tradingview.exe", "geheimes-programm.exe", "capcut.exe"):
        state["program"] = name
        minute(clock, state)
    stored = " ".join(str(tuple(r)) for r in db.query("SELECT * FROM time_minutes"))
    assert ".exe" not in stored and "geheim" not in stored


def test_away_from_the_pc_counts_nothing(tmp_path: Path) -> None:
    clock, state = ticking(Database(tmp_path / "d.db"))
    state["idle"] = 5 * 60
    assert minute(clock, state) is None


def test_a_focus_topic_wins_over_the_program(tmp_path: Path) -> None:
    clock, state = ticking(Database(tmp_path / "d.db"))
    state["topic"], state["program"] = "content", "chrome.exe"  # researching for a video in the browser
    assert minute(clock, state) == "content"
    state["idle"] = 600
    assert minute(clock, state) is None


def test_kill_switch_and_off_count_nothing(tmp_path: Path) -> None:
    kill = Kill()
    clock, state = ticking(Database(tmp_path / "d.db"), kill=kill)
    kill.on = True
    assert minute(clock, state) is None
    off, state = ticking(Database(tmp_path / "e.db"), config=TrackingConfig(False, 5.0, TRACKING.programs))
    assert minute(off, state) is None


def test_a_long_gap_after_sleep_adds_nothing_and_the_next_minute_counts(tmp_path: Path) -> None:
    db = Database(tmp_path / "d.db")
    clock, state = ticking(db)
    minute(clock, state, seconds=3 * 3600)  # PC woke up from standby: nobody knows what those hours were
    assert TimeLog(db, Clock()).totals(1) == {}
    minute(clock, state, seconds=MAX_TICK_MINUTES * 60)  # measuring starts again from the wake-up (27.05)
    assert TimeLog(db, Clock()).totals(1)["2026-10-17"]["trading"] == MAX_TICK_MINUTES


@pytest.mark.skipif(sys.platform != "win32", reason="Windows APIs")
def test_windows_answers_without_opening_anything() -> None:
    assert foreground_program() is None or foreground_program().endswith(".exe")
    assert idle_seconds() >= 0


# --- said + shown -------------------------------------------------------------------------------------------
def test_noah_s_own_entries_are_checked(tmp_path: Path) -> None:
    log = TimeLog(Database(tmp_path / "d.db"), Clock())
    assert log.add_said("2", "stunden", "trading") == "2 Stunden Trading eingetragen."
    assert (
        log.add_said("90", "minuten", "content", "2026-10-16") == "1 Stunde 30 Minuten Content eingetragen."
    )
    for bad in (
        ("2", "stunden", "gaming", ""),
        ("0", "minuten", "content", ""),
        ("17", "stunden", "content", ""),
        ("x", "stunden", "content", ""),
        ("1", "stunden", "content", "2026-10-18"),
    ):
        with pytest.raises(TimeError):
            log.add_said(*bad)
    assert log.totals(7) == {"2026-10-17": {"trading": 120.0}, "2026-10-16": {"content": 90.0}}


def test_the_window_shows_hours_or_says_honestly_that_nothing_is_there(tmp_path: Path) -> None:
    log = TimeLog(Database(tmp_path / "d.db"), Clock())
    empty = log.window(7, watching=watching_text(TRACKING))
    Window.model_validate(empty)
    assert empty["type"] == "stats" and "Content, Trading" in empty["data"]["figures"][0]["reason"]
    log.add_said("2", "stunden", "trading")
    log.add_auto("trading", 1.0)
    log.add_said("30", "minuten", "content", "2026-10-13")  # Monday: inside „diese Woche“
    chart = log.window(period="week")
    Window.model_validate(chart)
    series = {s["name"]: s["values"] for s in chart["data"]["series"]}
    assert chart["data"]["categories"][0] == "10-12" and len(chart["data"]["categories"]) == 6
    assert sum(series["Trading"]) == pytest.approx(2.02) and sum(series["Content"]) == 0.5
    assert "2 Stunden 31 Minuten gesamt" in chart["title"]
    assert (
        log.summary(period="week")
        == "Zeitaufwand: Trading 2 Stunden 1 Minute, Content 30 Minuten. Details im Fenster."
    )


@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        (
            "Trag 2 Stunden Trading ein",
            "analytics.add_time",
            {"amount": "2", "unit": "stunden", "area": "trading"},
        ),
        (
            "Ich habe 90 Minuten Content gemacht",
            "analytics.add_time",
            {"amount": "90", "unit": "minuten", "area": "content"},
        ),
        (
            "Ich hab 2 Stunden getradet",
            "analytics.add_time",
            {"amount": "2", "unit": "stunden", "area": "trading"},
        ),
        (
            "Ich habe 1,5 Stunden an Business gearbeitet",
            "analytics.add_time",
            {"amount": "1.5", "unit": "stunden", "area": "business"},
        ),
        ("Wie viel Zeit habe ich diese Woche gesteckt?", "analytics.time", {"period": "week"}),
        ("Zeig mir den Zeitaufwand", "analytics.time", {"days": 7}),
        ("Trag 120 € Website ein", "revenue.add", {"amount": "120", "source": "website"}),  # unchanged
    ],
)
def test_reflex(sentence: str, tool: str, args: dict[str, str]) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool and call.args == args


def test_reflex_leaves_other_sentences() -> None:
    for sentence in ("Ich habe 2 Stunden geschlafen", "Trag 2 Stunden ein", "Zeit für Pizza"):
        assert parse(sentence) is None


def test_the_tools_run_through_the_kernel(tmp_path: Path) -> None:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="time",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    db = Database(tmp_path / "a.db")
    desk = AnalyticsDesk(kernel=kernel, db=db, time_log=TimeLog(db, Clock()), tracking=TRACKING)
    analytics_tools.register(
        kernel.registry,
        ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, analytics=desk),
    )
    ctx = ExecContext(actor="noah", correlation_id=uuid.uuid4().hex)
    added = kernel.executor.execute(
        "analytics.add_time", {"amount": "2", "unit": "stunden", "area": "trading"}, ctx
    )
    assert added.ok, added
    shown = kernel.executor.execute("analytics.time", {"period": "today"}, ctx)
    assert shown.ok and "Trading 2 Stunden" in str(shown.result)


# --- focus with a topic -------------------------------------------------------------------------------------
def make_focus() -> FocusMode:
    return FocusMode(blocklist_apps=[], blocklist_sites=[], killswitch=Kill(), clock=Clock(),
                     process_iter=lambda: [], close_windows=lambda pid: 0, poll_s=0)  # fmt: skip


def test_a_focus_session_carries_its_topic_until_it_ends() -> None:
    focus = make_focus()
    focus.start(30, "Content")
    assert focus.topic() == "content"
    focus.start(15)  # extending keeps the topic
    assert focus.topic() == "content"
    focus.stop()
    assert focus.topic() is None
    focus.start(30)
    assert focus.topic() is None
    with pytest.raises(ValueError):
        focus.start(30, "gaming")
    focus.stop()


def test_the_policy_can_switch_the_count_off(tmp_path: Path) -> None:
    """Codex round 1: background writes are a mutation like any other — policy.yaml decides."""
    for rule in ("blocked", "ask"):
        clock, state = ticking(Database(tmp_path / f"{rule}.db"), policy=Policy(rule))
        assert minute(clock, state) is None
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="tt",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    assert kernel.policy.rule_for("analytics.track_time")[0] == "auto"


def test_a_not_aus_while_windows_is_asked_writes_nothing(tmp_path: Path) -> None:
    """Codex round 1: the check before AND after the slow look at the foreground program."""
    db = Database(tmp_path / "d.db")
    kill = Kill()
    clock, state = ticking(db, kill=kill)

    def slow_program() -> str:
        kill.on = True  # Not-Aus arrives while Windows answers
        return "tradingview.exe"

    clock._program = slow_program  # noqa: SLF001
    assert minute(clock, state) is None and TimeLog(db, Clock()).totals(1) == {}
    kill.on = False
    clock._program = lambda: "tradingview.exe"  # noqa: SLF001
    clock.stop()
    assert minute(clock, state) is None  # stopped: also no more writes from a running worker


def test_window_and_spoken_line_read_the_period_the_same_way(tmp_path: Path) -> None:
    log = TimeLog(Database(tmp_path / "d.db"), Clock())
    log.add_said("2", "stunden", "trading")
    assert "Trading 2 Stunden" in log.summary(days=0)  # clamped to today, like the chart
    assert log.window(days=0)["data"]["categories"] == ["10-17"]
    with pytest.raises(TimeError):
        log.summary(period="jahr")


def test_stop_waits_for_a_write_in_progress_and_then_nothing_more_is_stored(tmp_path: Path) -> None:
    """Codex round 2: stop() between the last check and the write must not let the write through."""
    import threading

    db = Database(tmp_path / "d.db")
    clock, state = ticking(db)
    entered, release = threading.Event(), threading.Event()
    log = clock._log  # noqa: SLF001
    original = log.add_auto

    def slow_add(area: str, minutes: float) -> None:
        entered.set()
        release.wait(5)
        original(area, minutes)

    log.add_auto = slow_add  # type: ignore[method-assign]
    state["t"] += 60
    worker = threading.Thread(target=clock.tick)
    worker.start()
    assert entered.wait(5)
    stopper = threading.Thread(target=clock.stop)
    stopper.start()
    stopper.join(0.2)
    assert stopper.is_alive()  # stop() waits for the write that already passed every check
    release.set()
    worker.join(5)
    stopper.join(5)
    log.add_auto = original  # type: ignore[method-assign]
    assert minute(clock, state) is None  # after stop() returned: nothing
    assert TimeLog(db, Clock()).totals(1) == {"2026-10-17": {"trading": 1.0}}
