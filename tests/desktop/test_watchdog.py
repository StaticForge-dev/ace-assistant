"""PLAN §15: Spar-Modus reminder once a day, every change to protected config in the audit log."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.watchdog import PROTECTED, Watchdog, budget_status
from ace_kernel.db import Database

OK_BUDGET = "version: 1\ncap_eur: 50\nsubscriptions:\n  vps: {eur_per_month: 5}\n"
OVER_BUDGET = "version: 1\ncap_eur: 50\nsubscriptions:\n  big: {eur_per_month: 80}\n"


class Clock:
    now = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)  # 12:00 Berlin

    def __call__(self) -> datetime:
        return self.now


class Kill:
    set_ = False

    def is_set(self) -> bool:
        return self.set_


class Audit:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, *, kind: str, domain: str, actor: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, payload))


@pytest.fixture
def world(tmp_path: Path) -> Any:
    config = tmp_path / "config"
    config.mkdir()
    for name in PROTECTED:
        (config / name).write_text("version: 1\n", "utf-8")
    (config / "budget.yaml").write_text(OK_BUDGET, "utf-8")
    said: list[str] = []

    async def channel(text: str) -> None:
        said.append(text)

    clock, kill, audit = Clock(), Kill(), Audit()
    dog = Watchdog(Database(tmp_path / "w.db"), config, audit, [channel], killswitch=kill, clock=clock)
    return dog, config, said, clock, kill, audit


def test_the_status_bar_knows_the_spar_mode(tmp_path: Path) -> None:
    (tmp_path / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    assert budget_status(tmp_path)["spar"] is True
    (tmp_path / "budget.yaml").write_text(OK_BUDGET, "utf-8")
    assert budget_status(tmp_path) == {"spar": False, "reason": "5.00 € von 50.00 €"}
    (tmp_path / "budget.yaml").write_text(
        "version: 1\ncap_eur: 50\nsubscriptions:\n  x: {eur_per_month: 50.004}\n", "utf-8"
    )
    assert budget_status(tmp_path)["spar"] is True  # never rounded down under the cap (Codex)
    (tmp_path / "budget.yaml").write_text("version: 1\nsubscriptions:\n  geheim-token-123: 5\n", "utf-8")
    assert budget_status(tmp_path) == {"spar": True, "reason": "budget.yaml fehlt oder ist ungültig"}
    (tmp_path / "budget.yaml").unlink()
    assert budget_status(tmp_path)["spar"] is True  # missing file = Spar-Modus (fail closed)


def test_spar_mode_is_said_once_a_day(world: Any) -> None:
    dog, config, said, clock, _, _ = world
    assert asyncio.run(dog.remind()) == 0  # all fine: nothing to say
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    assert asyncio.run(dog.remind()) == 1
    assert "Spar-Modus" in said[0] and "budget.yaml" in said[0]
    assert asyncio.run(dog.remind()) == 0  # once a day
    clock.now += timedelta(days=1)
    assert asyncio.run(dog.remind()) == 1
    assert len(said) == 2


def test_no_reminder_before_nine_or_after_ace_stopp(world: Any) -> None:
    dog, config, said, clock, kill, _ = world
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    clock.now = datetime(2026, 10, 13, 5, 0, tzinfo=UTC)  # 07:00 Berlin
    assert not asyncio.run(dog.remind())
    clock.now = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)
    kill.set_ = True
    assert not asyncio.run(dog.remind())
    kill.set_ = False
    assert asyncio.run(dog.remind())  # the day was not used up by the stop


def test_each_channel_owes_its_own_reminder(world: Any) -> None:
    """Codex: HUD success never excuses a failed Telegram — that channel is tried again."""
    dog, config, said, *_ = world
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    telegram: list[str] = []
    up = {"ok": False}

    async def tg(text: str) -> None:
        if not up["ok"]:
            raise ConnectionError("Telegram weg")
        telegram.append(text)

    dog._channels.append(tg)  # noqa: SLF001
    assert asyncio.run(dog.remind()) == 1  # the first channel got it, Telegram not
    up["ok"] = True
    assert asyncio.run(dog.remind()) == 1  # only Telegram, again
    assert len(said) == 1 and len(telegram) == 1
    assert asyncio.run(dog.remind()) == 0


def test_a_send_cut_by_a_crash_comes_again_after_its_lease(world: Any) -> None:
    dog, config, said, clock, *_ = world
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    assert dog._claim("2026-10-13", "channel")  # noqa: SLF001 — claimed, then Ace died
    assert asyncio.run(dog.remind()) == 0  # still within the lease
    clock.now += timedelta(minutes=11)
    assert asyncio.run(dog.remind()) == 1


def test_a_hanging_channel_never_blocks_the_others(world: Any) -> None:
    dog, config, said, *_ = world
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")

    async def hang(text: str) -> None:
        await asyncio.sleep(60)

    dog._channels.append(hang)  # noqa: SLF001
    dog._timeout = 0.05  # noqa: SLF001
    assert asyncio.run(dog.remind()) == 1 and len(said) == 1


def test_every_change_to_protected_config_is_audited(world: Any) -> None:
    dog, config, _, _, _, audit = world
    assert dog.check_config() == []  # first look: the starting state
    assert [k for k, _ in audit.events] == ["config.baseline"] * len(PROTECTED)
    audit.events.clear()
    assert dog.check_config() == []
    assert audit.events == []
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    (config / "policy.yaml").unlink()
    assert sorted(dog.check_config()) == ["budget.yaml", "policy.yaml"]
    kinds = {payload["file"]: (kind, payload["after"]) for kind, payload in audit.events}
    assert kinds["budget.yaml"][0] == "config.changed" and kinds["policy.yaml"] == ("config.changed", "fehlt")


def test_an_unreadable_file_never_hides_the_others(world: Any, monkeypatch: Any) -> None:
    import ace_desktop.watchdog as module

    dog, config, *_ = world
    dog.check_config()
    real = module.fingerprint
    monkeypatch.setattr(
        module, "fingerprint", lambda path: "unlesbar:13" if path.name == "connectors.yaml" else real(path)
    )
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    assert sorted(dog.check_config()) == ["budget.yaml", "connectors.yaml"]


def test_a_channel_that_says_false_delivered_nothing(world: Any) -> None:
    """Codex: Telegram unpaired returns False — that is no delivery, it comes again."""
    dog, config, *_ = world
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    answers = [False, True]

    async def Telegram(text: str) -> bool:  # noqa: N802 — the real channel's name
        return answers.pop(0)

    dog._channels = [Telegram]  # noqa: SLF001
    assert asyncio.run(dog.remind()) == 0
    assert asyncio.run(dog.remind()) == 1


def test_a_crash_between_noticing_and_logging_never_loses_the_change(world: Any) -> None:
    """Codex: observed B, crashed before the log, Noah restored A — both changes still reach the log."""
    dog, config, _, _, _, audit = world
    dog.check_config()
    audit.events.clear()
    real = audit.append

    def crash(**kwargs: Any) -> None:
        raise OSError("Absturz")

    audit.append = crash
    (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
    dog.check_config()  # B noticed + stored, log failed
    (config / "budget.yaml").write_text(OK_BUDGET, "utf-8")  # back to A
    audit.append = real
    dog.check_config()
    afters = [p["after"][:8] for kind, p in audit.events if p["file"] == "budget.yaml"]
    assert len(afters) == 2 and afters[0] != afters[1]  # A→B and B→A


def test_every_round_checks_the_evidence_with_the_key_even_when_idle(tmp_path: Path) -> None:
    """Codex 1.60 r6: both dates moved forward on day 89, Ace keeps running and writes nothing — the
    watchdog's keyed purge still removes the record (the keyless file purge could not)."""
    import os

    from ace_kernel.clock import to_wire
    from ace_kernel.evidence import EvidenceStore, purge_file

    config = tmp_path / "config"
    config.mkdir()
    for name in PROTECTED:
        (config / name).write_text("version: 1\n", "utf-8")
    (config / "budget.yaml").write_text(OK_BUDGET, "utf-8")
    clock = Clock()
    path = tmp_path / "evidence.db"
    store = EvidenceStore(Database(path), os.urandom(32), clock=clock)
    ref = store.put({"text": "Angebot"})["evidence"]
    clock.now += timedelta(days=89)  # day 89: both dates moved to „today“ — plausible to the keyless purge
    with Database(path).transaction() as conn:
        conn.execute(
            "UPDATE evidence SET created_at=?, expires_at=? WHERE id=?",
            (to_wire(clock.now), to_wire(clock.now + timedelta(days=90)), ref),
        )
    clock.now += timedelta(days=2)  # past the real 90 days
    assert purge_file(path, clock.now) == 0  # the keyless purge alone keeps it (Codex 1.60 r7)
    dog = Watchdog(
        Database(tmp_path / "w.db"), config, Audit(), [], killswitch=Kill(), clock=clock,
        evidence=path, evidence_store=store,
    )  # fmt: skip
    asyncio.run(dog.round())
    assert Database(path).query("SELECT id FROM evidence") == []


# --- folder watcher (plan-audit 1.110): seen at once, not at the next minute ----------------------------
def _wait_for(check: Any, seconds: float = 5.0) -> bool:
    import time

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


@pytest.mark.skipif(sys.platform != "win32", reason="ReadDirectoryChangesW")
def test_a_quick_edit_and_undo_is_seen_while_ace_runs(world: Any) -> None:
    dog, config, _, _, _, audit = world
    dog.check_config()  # baseline
    audit.events.clear()
    dog.start_watcher()
    try:
        assert _wait_for(lambda: dog._watcher is not None and dog._watcher.is_alive())
        import time

        time.sleep(0.3)  # the first ReadDirectoryChangesW is armed
        (config / "notes.txt").write_text("not protected", "utf-8")
        import hashlib

        prices = config / "connector_prices.yaml"
        original = prices.read_bytes()
        edited = b"version: 1\nhiggsfield: 999\n"
        prices.write_bytes(edited)
        seen = lambda digest: any(p["after"] == digest[:24] for _k, p in audit.events)  # noqa: E731
        assert _wait_for(lambda: seen(hashlib.sha256(edited).hexdigest()))
        prices.write_bytes(original)  # undone within a second
        # Codex r5: the undo itself is audited — the original fingerprint comes back as a change
        assert _wait_for(lambda: seen(hashlib.sha256(original).hexdigest()))
        assert {p["file"] for _k, p in audit.events} == {"connector_prices.yaml"}
        assert all(k == "config.changed" for k, _p in audit.events)
    finally:
        dog.stop()
    assert dog._watcher is not None
    dog._watcher.join(2)
    assert not dog._watcher.is_alive()


def test_a_folder_that_cannot_be_watched_leaves_the_minute_round(tmp_path: Path) -> None:
    dog = Watchdog(Database(tmp_path / "w.db"), tmp_path / "gone", Audit(), [], killswitch=Kill())
    dog.start_watcher()
    if dog._watcher is not None:
        dog._watcher.join(2)
        assert not dog._watcher.is_alive()  # ended with a warning, nothing crashed
    assert dog.check_config() == []  # the minute look still works (all files missing → baseline)


@pytest.mark.skipif(sys.platform != "win32", reason="ReadDirectoryChangesW")
def test_run_ends_with_the_watcher_gone_also_when_cancelled(world: Any) -> None:
    """Codex r1: the thread must be joined before the database/audit it uses go away."""
    dog = world[0]

    async def main() -> None:
        task = asyncio.create_task(dog.run())
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert dog._watcher is not None and not dog._watcher.is_alive()


def test_a_watcher_that_cannot_start_never_stops_the_round(world: Any, monkeypatch: Any) -> None:
    from types import SimpleNamespace

    from ace_desktop import watchdog as watchdog_mod

    dog, _config, _, _, _, audit = world

    def refuse(**_kw: Any) -> None:
        raise RuntimeError("can't start new thread")

    # only the watchdog's own thread fails — asyncio's worker threads must keep working
    monkeypatch.setattr(watchdog_mod, "threading", SimpleNamespace(Thread=refuse))
    monkeypatch.setattr(sys, "platform", "win32")

    async def main() -> None:
        task = asyncio.create_task(dog.run())
        await asyncio.sleep(0.2)
        dog.stop()
        await task

    asyncio.run(main())
    assert dog._watcher is None and len(audit.events) == len(PROTECTED)  # the first round still looked


def test_run_waits_for_a_slow_look_even_when_cancelled_twice(world: Any) -> None:
    """Codex r2: no time limit, and a cancel during the cleanup must not release the caller early."""
    import threading

    dog = world[0]
    release = threading.Event()
    dog._watcher = threading.Thread(target=release.wait, daemon=True)  # a look that is still busy
    dog._watcher.start()

    async def main() -> None:
        task = asyncio.create_task(dog.run())
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.sleep(0.2)
        task.cancel()  # cancelled again during the cleanup
        await asyncio.sleep(0.2)
        assert not task.done()  # still waiting for the watcher
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert not dog._watcher.is_alive()


@pytest.mark.skipif(sys.platform != "win32", reason="ReadDirectoryChangesW")
def test_any_name_the_folder_reports_triggers_a_look(world: Any) -> None:
    """Codex r3: Windows may name a file by its 8.3 short name — no name filter, every report looks."""
    import time

    dog, config = world[0], world[1]
    looks: list[int] = []
    real = dog._observed
    dog._observed = lambda: (looks.append(1), real())
    dog.start_watcher()
    try:
        time.sleep(0.3)
        (config / "CONNEC~1.YAM").write_text("x", "utf-8")  # what a short name report looks like
        assert _wait_for(lambda: looks)
    finally:
        dog.stop()
        dog._watcher.join(2)


@pytest.mark.skipif(sys.platform != "win32", reason="ReadDirectoryChangesW")
def test_an_overflow_when_arming_looks_and_keeps_watching(world: Any, monkeypatch: Any) -> None:
    """Codex r4: ERROR_NOTIFY_ENUM_DIR can come from ReadDirectoryChangesW itself."""
    import time

    import pywintypes
    import win32file

    dog, config, _, _, _, audit = world
    dog.check_config()
    audit.events.clear()
    real = win32file.ReadDirectoryChangesW
    calls: list[int] = []

    def flaky(*args: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise pywintypes.error(1022, "ReadDirectoryChangesW", "overflow")
        return real(*args)

    monkeypatch.setattr(win32file, "ReadDirectoryChangesW", flaky)
    looks: list[int] = []
    real_look = dog._observed
    dog._observed = lambda: (looks.append(1), real_look())
    dog.start_watcher()
    try:
        assert _wait_for(lambda: looks and len(calls) >= 2)  # looked at once, then armed again
        time.sleep(0.3)
        (config / "budget.yaml").write_text(OVER_BUDGET, "utf-8")
        assert _wait_for(lambda: any(p["file"] == "budget.yaml" for _k, p in audit.events))
    finally:
        dog.stop()
        dog._watcher.join(2)
