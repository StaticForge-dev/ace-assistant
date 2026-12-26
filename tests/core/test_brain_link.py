"""M5d / PLAN §13 „Brain-Snapshot zum Core“: the PC mirrors its allowlisted brain pages to the core over https
(enrolled device, pinned certificate) — only when they changed; the core checks every page itself, refuses
strangers and takes nothing while the Not-Aus holds."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from ace_core.brain_snapshot import BrainSnapshotStore, brain_routes
from ace_desktop import brain_snapshot as pc_snapshot
from ace_desktop import core_link, services
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.killswitch import KillSwitch
from aiohttp import web
from aiohttp.test_utils import TestServer

from .test_brain_snapshot import NOW, _rules, _vault

PC, DEVICE = "node-pc", "desktop-noah"


class Core:
    def __init__(self, tmp: Path) -> None:
        self.db = Database(tmp / "core.db")
        self.registry = DeviceRegistry(self.db)
        self.token = self.registry.enroll(self.registry.issue_enrollment(DEVICE, PC), PC).token
        self.store = BrainSnapshotStore(self.db, _rules(tmp))
        self.kill = KillSwitch(tmp / "STOP")

    def app(self) -> web.Application:
        async def whois(ip: str | None) -> str | None:
            return PC

        made = web.Application()
        made.add_routes(brain_routes(self.store, self.registry, whois, killswitch=self.kill))
        return made


def _call(core: Core, method: str, *, body: bytes | None = None, token: str | None = None) -> tuple[int, Any]:
    async def scenario() -> tuple[int, Any]:
        server = TestServer(core.app())
        await server.start_server()
        try:
            headers = {"X-Ace-Device": DEVICE, "Authorization": f"Bearer {token or core.token}"}
            async with aiohttp.ClientSession() as http:
                async with http.request(
                    method, server.make_url("/brain/snapshot"), data=body, headers=headers
                ) as response:
                    return response.status, await response.json()
        finally:
            await server.close()

    return asyncio.run(scenario())


def _snapshot(tmp: Path) -> pc_snapshot.Snapshot:
    return pc_snapshot.build(_vault(tmp), _rules(tmp), clock=lambda: NOW)


def test_the_enrolled_pc_stores_a_snapshot_once(tmp_path: Path) -> None:
    core = Core(tmp_path)
    wire = _snapshot(tmp_path).wire()
    body = json.dumps(wire).encode()
    assert _call(core, "GET") == (200, {"digest": None, "pages": 0})
    status, answer = _call(core, "PUT", body=body)
    assert status == 200 and answer == {"stored": True, "digest": wire["digest"]}
    assert _call(core, "PUT", body=body)[1]["stored"] is False  # the same again: no change
    assert _call(core, "GET")[1]["digest"] == wire["digest"]


def test_strangers_get_nothing(tmp_path: Path) -> None:
    core = Core(tmp_path)
    assert _call(core, "GET", token="falsch")[0] == 403
    assert _call(core, "PUT", body=b"{}", token="falsch")[0] == 403


def test_a_page_outside_the_rules_is_refused_whole(tmp_path: Path) -> None:
    core = Core(tmp_path)
    wire = _snapshot(tmp_path).wire()
    page = {**wire["pages"][0], "name": "wiki/raw/geheim.md"}
    wire["pages"].append(page)
    status, answer = _call(core, "PUT", body=json.dumps(wire).encode())
    assert status == 422 and "geheim" in answer["error"]
    assert core.store.status() is None  # nothing stored


def test_garbage_and_oversize_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    core = Core(tmp_path)
    assert _call(core, "PUT", body=b"\xff\xfe kein json")[0] == 400
    from ace_core import brain_snapshot as core_snapshot

    monkeypatch.setattr(core_snapshot, "MAX_BODY_BYTES", 100)
    assert _call(core, "PUT", body=b"x" * 200)[0] == 413


def test_nothing_is_taken_during_the_not_aus(tmp_path: Path) -> None:
    core = Core(tmp_path)
    core.kill.trigger("test")
    body = json.dumps(_snapshot(tmp_path).wire()).encode()
    assert _call(core, "PUT", body=body)[0] == 423
    assert _call(core, "GET")[0] == 200  # reading the digest stays possible
    assert core.store.status() is None


def _with_server(core: Core, monkeypatch: pytest.MonkeyPatch, work: Any) -> Any:
    async def scenario() -> Any:
        server = TestServer(core.app())
        await server.start_server()
        base = str(server.make_url("")).rstrip("/")

        async def target(link: Any = None, whois: Any = None) -> core_link.Target:
            return core_link.Target(base, DEVICE, core.token, False)

        monkeypatch.setattr(core_link, "pinned_target", target)
        try:
            return await work()
        finally:
            await server.close()

    return asyncio.run(scenario())


def test_the_pc_uploads_only_what_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    core = Core(tmp_path)
    snapshot = _snapshot(tmp_path)

    async def twice() -> tuple[bool, bool]:
        return await pc_snapshot.sync(snapshot), await pc_snapshot.sync(snapshot)

    assert _with_server(core, monkeypatch, twice) == (True, False)
    assert core.store.status()["digest"] == snapshot.digest()


def test_the_pc_names_a_refusal_without_page_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    core = Core(tmp_path)
    core.kill.trigger("test")
    snapshot = _snapshot(tmp_path)

    async def once() -> None:
        await pc_snapshot.sync(snapshot)

    with pytest.raises(pc_snapshot.UploadError, match="Not-Aus"):
        _with_server(core, monkeypatch, once)


def test_the_clock_mirrors_only_when_enrolled_and_not_stopped(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    config = tmp_path / "brain_snapshot.yaml"
    _rules(tmp_path)  # writes the rules file
    data = tmp_path / "data"
    data.mkdir()
    sent: list[int] = []

    async def fake_sync(snapshot: pc_snapshot.Snapshot, **_: Any) -> bool:
        sent.append(len(snapshot.pages))
        return True

    kill = KillSwitch(tmp_path / "STOP")
    clock = services.BrainSnapshotClock(vault, config, data, killswitch=kill, sync=fake_sync)
    assert asyncio.run(clock.round()) is None and sent == []  # not enrolled
    (data / "link.json").write_text("{}", "utf-8")
    kill.trigger("test")
    assert asyncio.run(clock.round()) is None and sent == []  # Not-Aus
    kill.clear("noah")
    assert asyncio.run(clock.round()) is True and sent and sent[0] > 0


def test_the_core_offers_the_routes_with_its_rules(tmp_path: Path) -> None:
    from ace_core.serve import build

    async def nobody(ip: str | None) -> str | None:
        return None

    core = build(tmp_path, nobody)
    assert core.brain is not None
    paths = {r.resource.canonical for r in core.app.router.routes() if r.resource is not None}
    assert "/brain/snapshot" in paths


def test_a_stop_during_storing_rolls_everything_back(tmp_path: Path) -> None:
    core = Core(tmp_path)
    first = _snapshot(tmp_path / "a").wire()
    assert core.store.replace(first) is True
    (tmp_path / "b").mkdir()
    second = _snapshot(tmp_path / "b").wire()
    second["pages"] = second["pages"][:1]
    from ace_core.brain_snapshot import Stopped
    from ace_desktop.brain_snapshot import Snapshot

    second = Snapshot("2026-10-18T00:00:00.000Z", second["pages"]).wire()  # newer: only the stop refuses it
    with pytest.raises(Stopped):
        core.store.replace(second, lambda: False)  # the Not-Aus came while it was being written
    assert core.store.status()["digest"] == first["digest"]  # the previous snapshot is intact


def test_the_pc_s_not_aus_during_the_check_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = Core(tmp_path)
    snapshot = _snapshot(tmp_path)
    calls = {"n": 0}

    def allowed() -> bool:  # true for the GET, false right before the PUT
        calls["n"] += 1
        return False

    async def once() -> None:
        await pc_snapshot.sync(snapshot, allowed=allowed)

    with pytest.raises(pc_snapshot.UploadError, match="Not-Aus am PC"):
        _with_server(core, monkeypatch, once)
    assert core.store.status() is None


def test_every_new_connection_wakes_the_snapshot_but_not_more_than_every_few_minutes(tmp_path: Path) -> None:
    """PLAN §13 „bei jeder Verbindung“: a connection wakes the clock (after a short delay); a flapping link
    does not upload again and again (``min_gap_s``)."""
    rounds: list[float] = []
    now = [0.0]

    class Counting(services.BrainSnapshotClock):
        async def round(self) -> bool | None:  # noqa: D102
            rounds.append(now[0])
            return True

    kill = KillSwitch(tmp_path / "STOP")
    clock = Counting(
        tmp_path, tmp_path / "x.yaml", tmp_path, killswitch=kill, every_s=3600, first_s=3600,
        min_gap_s=300, connect_delay_s=0.01, monotonic=lambda: now[0],
    )  # fmt: skip

    async def run() -> None:
        task = asyncio.create_task(clock.run())
        await asyncio.sleep(0.05)
        clock.wake()  # the link came up before the first hour: one round now
        await asyncio.sleep(0.1)
        assert len(rounds) == 1
        now[0] = 60.0
        clock.wake()  # it flapped a minute later: no second upload
        await asyncio.sleep(0.1)
        assert len(rounds) == 1
        now[0] = 400.0
        clock.wake()  # minutes later: again
        await asyncio.sleep(0.1)
        assert len(rounds) == 2
        clock.stop()
        await asyncio.wait_for(task, 2)

    asyncio.run(run())


def _counting(tmp_path: Path, now: list[float], **kw: Any) -> tuple[Any, list[float], asyncio.Event | None]:
    rounds: list[float] = []
    gate: dict[str, asyncio.Event | None] = {"block": None}

    class Counting(services.BrainSnapshotClock):
        async def round(self) -> bool | None:  # noqa: D102
            rounds.append(now[0])
            if gate["block"] is not None:
                await gate["block"].wait()
            return True

    options = {"every_s": 3600, "first_s": 3600, "min_gap_s": 300, "connect_delay_s": 0.01} | kw
    clock = Counting(
        tmp_path, tmp_path / "x.yaml", tmp_path, killswitch=KillSwitch(tmp_path / "STOP"),
        monotonic=lambda: now[0], **options,
    )  # fmt: skip
    return clock, rounds, gate  # type: ignore[return-value]


def test_a_connection_before_the_clock_runs_is_not_lost(tmp_path: Path) -> None:
    now = [0.0]
    clock, rounds, _ = _counting(tmp_path, now)

    async def run() -> None:
        clock.wake()  # the link was quicker than the clock's first round
        task = asyncio.create_task(clock.run())
        await asyncio.sleep(0.1)
        assert len(rounds) == 1
        clock.stop()
        await asyncio.wait_for(task, 2)

    asyncio.run(run())


def test_a_connection_during_a_long_round_brings_the_next_one_soon(tmp_path: Path) -> None:
    now = [0.0]
    clock, rounds, gate = _counting(tmp_path, now)

    async def run() -> None:
        gate["block"] = asyncio.Event()  # type: ignore[index]
        clock.wake()
        task = asyncio.create_task(clock.run())
        await asyncio.sleep(0.05)
        assert len(rounds) == 1  # running, blocked
        now[0] = 400.0  # the round took long …
        clock.wake()  # … and the link came up again meanwhile
        gate["block"].set()  # type: ignore[index]
        gate["block"] = None  # type: ignore[index]
        await asyncio.sleep(0.1)
        assert len(rounds) == 2
        clock.stop()
        await asyncio.wait_for(task, 2)

    asyncio.run(run())


def test_the_connect_delay_never_pushes_a_round_past_its_hour(tmp_path: Path) -> None:
    import time

    rounds: list[float] = []

    class Counting(services.BrainSnapshotClock):
        async def round(self) -> bool | None:  # noqa: D102
            rounds.append(time.monotonic())
            return True

    clock = Counting(
        tmp_path, tmp_path / "x.yaml", tmp_path, killswitch=KillSwitch(tmp_path / "STOP"),
        every_s=3600, first_s=0.3, min_gap_s=300, connect_delay_s=30.0,
    )  # real clock  # fmt: skip

    async def run() -> None:
        started = time.monotonic()
        task = asyncio.create_task(clock.run())
        await asyncio.sleep(0.1)
        clock.wake()  # 0.2 s before the first round; the delay alone would be 30 s
        await asyncio.wait_for(_until_len(rounds, 1), 3)
        assert 0.25 <= rounds[0] - started <= 1.0  # at the deadline (0.3 s), not 30 s later
        clock.stop()
        await asyncio.wait_for(task, 2)

    asyncio.run(run())


def test_cancelling_the_clock_leaves_no_waiter_behind(tmp_path: Path) -> None:
    now = [0.0]

    async def run() -> None:
        for wake in (False, True):  # in the long sleep, then in the connection delay
            clock, _r, _ = _counting(tmp_path, now, connect_delay_s=60.0)
            if wake:
                clock.wake()
            before = asyncio.all_tasks()
            task = asyncio.create_task(clock.run())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0)
            assert asyncio.all_tasks() == before  # every helper task is gone

    asyncio.run(run())


def test_stopping_ends_every_kind_of_wait(tmp_path: Path) -> None:
    now = [0.0]
    clock, _rounds, _ = _counting(tmp_path, now, connect_delay_s=60.0)

    async def run() -> None:
        task = asyncio.create_task(clock.run())
        await asyncio.sleep(0.05)
        clock.stop()  # in the long sleep
        await asyncio.wait_for(task, 2)
        clock2, _r, _ = _counting(tmp_path, now, connect_delay_s=60.0)
        clock2.wake()
        task2 = asyncio.create_task(clock2.run())
        await asyncio.sleep(0.05)
        clock2.stop()  # in the connection delay
        await asyncio.wait_for(task2, 2)

    asyncio.run(run())


async def _until_len(items: list[Any], n: int) -> None:
    while len(items) < n:
        await asyncio.sleep(0.01)


def test_a_core_with_older_rules_is_told_to_noah(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """20.11.: the core refused every snapshot for three days (a page kind the PC knew, its rules not rolled
    out) and only a console line said so — the health check now names it, a later success clears it."""
    from ace_desktop import health

    vault = _vault(tmp_path)
    config = tmp_path / "brain_snapshot.yaml"
    _rules(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    (data / "link.json").write_text("{}", "utf-8")
    refuse = [True]

    async def fake_sync(snapshot: pc_snapshot.Snapshot, **_: Any) -> bool:
        if refuse[0]:
            raise pc_snapshot.CoreOutdated("Core lehnt den Snapshot ab (422) wiki/x.md: steht nicht in …")
        return True

    monkeypatch.setattr(pc_snapshot, "OUTDATED", False)
    clock = services.BrainSnapshotClock(
        vault, config, data, killswitch=KillSwitch(tmp_path / "STOP"), sync=fake_sync
    )
    assert asyncio.run(clock.round()) is None
    assert health.snapshot_refused() is not None and "ausrollen" in str(health.snapshot_refused())
    refuse[0] = False
    assert asyncio.run(clock.round()) is True and health.snapshot_refused() is None
