"""plan-audit 1.69 / PLAN §13: daily cleanup of the artifact store, alert on failure, Telegram at 80/90 %."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_core.artifact_watch import ArtifactWatch, level, warning_text
from ace_core.artifacts import ArtifactStore, Usage
from ace_kernel.db import Database


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Kill:
    def __init__(self) -> None:
        self.on = False

    def is_set(self) -> bool:
        return self.on


class Telegram:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.up = True

    async def __call__(self, text: str) -> bool:
        if not self.up:
            return False
        self.sent.append(text)
        return True


@pytest.fixture
def world(tmp_path: Path) -> tuple[Database, ArtifactStore, FakeClock, Kill, Telegram]:
    clock = FakeClock()
    db = Database(tmp_path / "core.db")
    store = ArtifactStore(db, tmp_path / "store", quota=1000, max_file=1000, clock=clock, min_footprint=0)
    return db, store, clock, Kill(), Telegram()


def _watch(world: tuple) -> ArtifactWatch:
    db, store, clock, kill, telegram = world
    return ArtifactWatch(store, db, telegram, clock=clock, killswitch=kill)


def _reserve(store: ArtifactStore, artifact_id: str, size: int) -> None:
    store.begin(
        artifact_id, sha256=hashlib.sha256(b"x").hexdigest(), mime="video/mp4", size=size, source="test"
    )


def test_levels_and_texts_say_what_happens() -> None:
    assert [level(Usage(used, 1000)) for used in (0, 799, 800, 899, 900, 1000)] == [0, 0, 1, 1, 2, 2]
    assert "80 %" in warning_text(Usage(800, 1000)) and "Ab 90 %" in warning_text(Usage(800, 1000))
    assert "nimmt er nicht mehr an" in warning_text(Usage(950, 1000))


def test_cleanup_runs_once_a_day_and_a_restart_neither_skips_nor_repeats_it(
    world: tuple, monkeypatch
) -> None:
    db, store, clock, _, _ = world
    runs = 0
    real = store.cleanup

    def counted(allowed=lambda: True) -> list[str]:  # noqa: ANN001
        nonlocal runs
        runs += 1
        return real(allowed)

    monkeypatch.setattr(store, "cleanup", counted)
    _reserve(store, "abandoned", 100)
    clock.now += timedelta(days=3)  # the upload nobody continued is abandoned now
    asyncio.run(_watch(world).tick())
    assert store.usage().used == 0 and runs == 1
    _reserve(store, "fresh", 100)  # not abandoned yet when the next day's run comes
    clock.now += timedelta(hours=23)
    asyncio.run(_watch(world).tick())  # a new instance (restart): the last run is in core.db → not due yet
    assert runs == 1
    clock.now += timedelta(days=3)
    asyncio.run(_watch(world).tick())  # due again, and the upload is abandoned by now
    assert store.usage().used == 0 and runs == 2


def test_a_failed_cleanup_alerts_once_a_day_and_is_tried_again(world: tuple, monkeypatch) -> None:
    _, store, clock, _, telegram = world
    calls = 0

    def broken(allowed=None) -> list[str]:  # noqa: ANN001
        nonlocal calls
        calls += 1
        raise OSError("disk")

    monkeypatch.setattr(store, "cleanup", broken)
    watch = _watch(world)
    asyncio.run(watch.tick())
    asyncio.run(watch.tick())  # tried again (not marked done), but the alert is not repeated the same day
    assert calls == 2
    assert len(telegram.sent) == 1 and "fehlgeschlagen" in telegram.sent[0] and "OSError" in telegram.sent[0]
    clock.now += timedelta(days=1, minutes=1)
    asyncio.run(watch.tick())
    assert len(telegram.sent) == 2


def test_80_and_90_percent_are_said_once_each_and_again_after_falling_below(world: tuple) -> None:
    _, store, _, _, telegram = world
    watch = _watch(world)
    _reserve(store, "a", 500)
    asyncio.run(watch.tick())
    assert telegram.sent == []
    _reserve(store, "b", 300)  # 80 %
    asyncio.run(watch.tick())
    asyncio.run(watch.tick())
    assert len(telegram.sent) == 1 and "80 %" in telegram.sent[0]
    _reserve(store, "c", 100)  # 90 % — begin() refuses anything beyond, so this is how full it gets
    asyncio.run(watch.tick())
    assert len(telegram.sent) == 2 and "nimmt er nicht mehr an" in telegram.sent[1]
    with store._db.transaction() as conn:  # noqa: SLF001 — test: two uploads failed, their space is free again
        conn.execute("UPDATE artifacts SET upload_state='failed' WHERE artifact_id IN ('b', 'c')")
    asyncio.run(watch.tick())  # 50 %: below both levels
    _reserve(store, "d", 350)  # 85 % again
    asyncio.run(watch.tick())
    assert len(telegram.sent) == 3 and "85 %" in telegram.sent[2]


def test_a_warning_that_did_not_go_out_is_tried_again(world: tuple) -> None:
    _, store, _, _, telegram = world
    telegram.up = False  # no bot / not paired
    watch = _watch(world)
    _reserve(store, "a", 850)
    asyncio.run(watch.tick())
    assert telegram.sent == []
    telegram.up = True
    asyncio.run(watch.tick())
    assert len(telegram.sent) == 1


def test_not_aus_deletes_nothing_and_says_nothing(world: tuple) -> None:
    _, store, clock, kill, telegram = world
    _reserve(store, "abandoned", 900)
    clock.now += timedelta(days=3)
    kill.on = True
    asyncio.run(_watch(world).tick())
    assert store.usage().used == 900 and telegram.sent == []
    kill.on = False
    asyncio.run(_watch(world).tick())
    assert store.usage().used == 0  # cleaned once the stop is lifted; nothing left to warn about
    assert telegram.sent == []


def test_a_failure_alert_survives_no_bot_restart_and_a_later_good_cleanup(world: tuple, monkeypatch) -> None:
    """Codex 2026-10-21: the alert is kept until it went out — never swallowed."""
    _, store, clock, _, telegram = world
    real = store.cleanup

    def broken(allowed=None) -> list[str]:  # noqa: ANN001
        raise OSError("disk")

    monkeypatch.setattr(store, "cleanup", broken)
    telegram.up = False
    asyncio.run(_watch(world).tick())
    monkeypatch.setattr(store, "cleanup", real)  # the next day's cleanup works again
    clock.now += timedelta(days=1, minutes=1)
    asyncio.run(_watch(world).tick())  # restart (new instance), still no bot
    assert telegram.sent == []
    telegram.up = True
    asyncio.run(_watch(world).tick())
    assert len(telegram.sent) == 1 and "OSError" in telegram.sent[0]
    asyncio.run(_watch(world).tick())
    assert len(telegram.sent) == 1  # said once, then gone


def test_a_not_aus_in_the_middle_stops_the_cleanup_at_the_next_artifact(world: tuple) -> None:
    _, store, clock, kill, _ = world
    for name in ("a", "b", "c"):
        _reserve(store, name, 100)
    clock.now += timedelta(days=3)
    asked = 0

    def allowed() -> bool:
        nonlocal asked
        asked += 1
        return asked <= 1  # the Not-Aus comes right after the first deletion

    assert len(store.cleanup(allowed)) == 1 and store.usage().used == 200
    kill.on = True
    asyncio.run(_watch(world).tick())  # stopped: nothing more goes
    assert store.usage().used == 200
    kill.on = False
    asyncio.run(_watch(world).tick())
    assert store.usage().used == 0


def test_a_broken_sender_never_keeps_the_fill_level_from_being_checked(world: tuple, monkeypatch) -> None:
    """Codex 2026-10-21: the parts run on their own; trouble in one is logged, the others still run."""
    _, store, _, _, _ = world
    attempts: list[str] = []

    async def exploding(text: str) -> bool:
        attempts.append(text)
        raise RuntimeError("telegram")

    def broken(allowed=None) -> list[str]:  # noqa: ANN001
        raise OSError("disk")

    monkeypatch.setattr(store, "cleanup", broken)
    _reserve(store, "a", 850)
    db = world[0]
    watch = ArtifactWatch(store, db, exploding, clock=world[2], killswitch=world[3])
    asyncio.run(watch.tick())  # never raises
    assert any("fehlgeschlagen" in a for a in attempts) and any("85 %" in a for a in attempts)


def test_a_stop_lifted_again_during_the_run_still_leaves_the_run_unfinished(
    world: tuple, monkeypatch
) -> None:
    """Codex round 2: a run the Not-Aus cut short is never recorded as the day's cleanup."""
    _, store, _, kill, _ = world
    runs = 0
    real = store.cleanup

    def flickering(allowed) -> list[str]:  # noqa: ANN001
        nonlocal runs
        runs += 1
        if runs == 1:
            kill.on = True
            allowed()  # the stop is seen during the run …
            kill.on = False  # … and lifted before it ends
        return real(allowed)

    monkeypatch.setattr(store, "cleanup", flickering)
    watch = _watch(world)
    asyncio.run(watch.tick())
    asyncio.run(watch.tick())  # same moment: due again, because the first run did not count
    assert runs == 2
    asyncio.run(watch.tick())
    assert runs == 2  # the second, complete run did count
