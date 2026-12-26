"""Focus mode: closes blocklisted apps (graceful first), never system/foreign/own ones, ends by itself."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import psutil
import pytest
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import focus as focus_mod
from ace_desktop.tools.focus import FocusMode, blocked_sites_for
from ace_kernel.executor import Outcome
from ace_kernel.killswitch import KillSwitch, KillSwitchActive
from ace_kernel.tools import ToolRegistry

ME = psutil.Process().username()
START = datetime(2026, 9, 15, 10, 0)


class FakeProc:
    def __init__(self, pid: int, name: str, user: str = ME, started: float = 1.0) -> None:
        self.pid, self._name, self._user, self._started = pid, name, user, started
        self.terminated = False

    def name(self) -> str:
        return self._name

    def create_time(self) -> float:
        return self._started

    def username(self) -> str:
        return self._user

    def terminate(self) -> None:
        self.terminated = True


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _mode(
    procs: list[FakeProc],
    clock: Clock,
    windows: dict[int, int] | None = None,
    killswitch: KillSwitch | None = None,
    closed: list[int] | None = None,
) -> FocusMode:
    def close_windows(pid: int) -> int:
        if closed is not None:
            closed.append(pid)
        return (windows or {}).get(pid, 0)

    return FocusMode(
        blocklist_apps=["Discord.exe", "steam", "explorer"],
        blocklist_sites=["youtube.com", " Twitch.tv "],
        killswitch=killswitch,
        clock=clock,
        process_iter=lambda: list(procs),
        close_windows=close_windows,
        poll_s=0,  # manual: the test drives poll_once
        grace_s=3,
    )


def test_graceful_close_first_then_terminate_after_the_grace_period(clock: Clock) -> None:
    discord = FakeProc(100, "Discord.exe")
    closed: list[int] = []
    mode = _mode([discord], clock, windows={100: 1}, closed=closed)
    mode.start(30)
    assert closed == [100] and not discord.terminated  # WM_CLOSE, no kill yet
    clock.now += timedelta(seconds=1)
    mode.poll_once()
    assert not discord.terminated  # still inside the grace period, no second WM_CLOSE
    assert closed == [100]
    clock.now += timedelta(seconds=3)
    assert mode.poll_once() == ["Discord.exe (beendet)"] and discord.terminated


def test_windowless_process_is_terminated_at_once(clock: Clock) -> None:
    steam = FakeProc(200, "steam.exe")
    _mode([steam], clock).start(5)
    assert steam.terminated


def test_never_touches_system_foreign_or_own_processes(clock: Clock) -> None:
    import os

    shell = FakeProc(300, "explorer.exe")  # on the blocklist in this test, but NEVER_CLOSE wins
    foreign = FakeProc(301, "discord.exe", user="ANDERER\\jemand")
    own = FakeProc(os.getpid(), "discord.exe", started=psutil.Process().create_time())
    mode = _mode([shell, foreign, own], clock)
    assert "explorer" not in mode.apps
    mode.start(5)
    assert not (shell.terminated or foreign.terminated or own.terminated)


def test_protection_is_by_process_identity_not_a_reusable_pid(clock: Clock) -> None:
    import os

    reused = FakeProc(os.getpid(), "discord.exe", started=12.0)  # same PID, different start time
    _mode([reused], clock).start(5)
    assert reused.terminated


def test_ends_by_itself_when_the_time_is_up(clock: Clock) -> None:
    mode = _mode([], clock)
    mode.start(30)
    assert mode.active and mode.blocked_sites() == ("youtube.com", "twitch.tv")
    assert "noch 30 Min 00 s" in mode.status()
    clock.now += timedelta(minutes=30)
    mode.poll_once()
    assert not mode.active and mode.blocked_sites() == ()
    assert "Zeit abgelaufen" in mode.status()


def test_start_again_extends(clock: Clock) -> None:
    mode = _mode([], clock)
    mode.start(10)
    assert "verlängert auf 45" in mode.start(45)
    assert mode.remaining() == timedelta(minutes=45)


def test_kill_switch_ends_focus_and_blocks_a_new_start(clock: Clock, tmp_path: Path) -> None:
    killswitch = KillSwitch()
    mode = _mode([], clock, killswitch=killswitch)
    mode.start(30)
    killswitch.trigger("Test")
    assert not mode.active
    with pytest.raises(KillSwitchActive):
        mode.start(5)


@pytest.mark.parametrize("minutes", [0, 241, -5])
def test_minutes_out_of_range(clock: Clock, minutes: int) -> None:
    with pytest.raises(ValueError, match="1 bis 240"):
        _mode([], clock).start(minutes)


def test_tools_run_autonomously_and_feed_the_browser_block(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], clock: Clock
) -> None:
    focus_mod.register(registry, env, mode=_mode([], clock))
    assert blocked_sites_for(env.data_dir) == ()
    started = call("focus.start", minutes=25)
    assert started.ok, started.error
    assert blocked_sites_for(env.data_dir) == ("youtube.com", "twitch.tv")
    assert "noch 25 Min" in call("focus.status").result
    assert call("focus.stop").result == "Fokus-Modus beendet."
    assert blocked_sites_for(env.data_dir) == ()
