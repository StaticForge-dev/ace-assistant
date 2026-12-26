"""Codex round 36 (queue, sync, artifacts, PLAN §13): fixes so far (``docs/plan-audit-gaps-36.md``)."""

from __future__ import annotations

from typing import Any

import pytest
from ace_core.brain_notes import MAX_BODY, queue


class Outbox:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def put(self, device: str, kind: str, payload: dict[str, Any]) -> None:
        self.sent.append(payload)


def _note(outbox: Outbox, body: str = "Text") -> None:
    queue(outbox, ["pc"], slug="server-notiz", day="2026-12-03", title="T", summary="S", body=body)


def test_36_12_a_note_too_long_is_refused_never_cut() -> None:
    outbox = Outbox()
    with pytest.raises(ValueError, match="zu lang"):
        _note(outbox, "x" * (MAX_BODY + 1))
    assert outbox.sent == []


def test_36_11_a_corrected_note_gets_its_own_key_a_resend_keeps_it() -> None:
    outbox = Outbox()
    _note(outbox, "erste Fassung")
    _note(outbox, "erste Fassung")
    _note(outbox, "korrigiert")
    keys = [p["idempotency_key"] for p in outbox.sent]
    assert keys[0] == keys[1] != keys[2]


def test_36_02_one_key_for_two_different_orders_is_refused(tmp_path: Any) -> None:
    from ace_kernel.db import Database
    from ace_kernel.queue import JobQueue

    q = JobQueue(Database())
    first = q.enqueue(agent="dev", goal="A", target="core", created_by="noah", idempotency_key="k1")
    assert q.enqueue(agent="dev", goal="A", target="core", created_by="noah", idempotency_key="k1") == first
    with pytest.raises(ValueError, match="anderen Auftrag"):
        q.enqueue(agent="dev", goal="B", target="core", created_by="noah", idempotency_key="k1")


def test_36_01_every_worker_mutation_needs_the_current_fence() -> None:
    from ace_kernel.db import Database
    from ace_kernel.queue import JobQueue, QueueError

    q = JobQueue(Database())
    q.enqueue(agent="dev", goal="A", target="core", created_by="noah", idempotency_key="k1")
    job = q.lease(owner="w", target="core")
    assert job is not None
    # the missing fence is the point of this test
    for call in (lambda: q.start(job["id"], "w"), lambda: q.heartbeat(job["id"], "w")):  # type: ignore[call-arg]
        with pytest.raises(TypeError):  # no fence → not even callable
            call()
    with pytest.raises(QueueError, match="veraltet"):  # an older attempt of the same owner
        q.start(job["id"], "w", fence=job["attempts"] - 1)
    q.start(job["id"], "w", fence=job["attempts"])
    with pytest.raises(QueueError, match="veraltet"):
        q.finish(job["id"], "w", "succeeded", fence=job["attempts"] + 1)
    assert q.finish(job["id"], "w", "succeeded", fence=job["attempts"])["status"] == "succeeded"


# --- Brain snapshot (36.08–36.10) ---------------------------------------------------------------------------


def test_36_08_an_older_snapshot_never_replaces_a_newer_one(tmp_path: Any) -> None:
    from ace_core.brain_snapshot import SnapshotRefused
    from ace_desktop.brain_snapshot import Snapshot

    from .test_brain_link import Core, _snapshot

    core = Core(tmp_path)
    newer = _snapshot(tmp_path).wire()
    older = Snapshot("2026-01-01T00:00:00.000Z", newer["pages"][:1]).wire()
    assert core.store.replace(newer) is True
    with pytest.raises(SnapshotRefused, match="älter"):
        core.store.replace(older)
    assert core.store.status()["digest"] == newer["digest"]
    future = Snapshot("2099-01-01T00:00:00.000Z", newer["pages"][:1]).wire()
    with pytest.raises(SnapshotRefused, match="Zukunft"):  # a wrong PC clock would lock out every later one
        core.store.replace(future)


def test_36_09_a_device_revoked_while_sending_stores_nothing(tmp_path: Any) -> None:
    import asyncio
    import json

    import aiohttp
    from ace_core.brain_snapshot import brain_routes
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from .test_brain_link import DEVICE, PC, Core, _snapshot

    core = Core(tmp_path)
    asks: list[int] = []

    async def whois(ip: str | None) -> str | None:  # the node is gone by the second look
        asks.append(1)
        return PC if len(asks) == 1 else None

    async def scenario() -> int:
        app = web.Application()
        app.add_routes(brain_routes(core.store, core.registry, whois, killswitch=core.kill))
        server = TestServer(app)
        await server.start_server()
        try:
            headers = {"X-Ace-Device": DEVICE, "Authorization": f"Bearer {core.token}"}
            body = json.dumps(_snapshot(tmp_path).wire()).encode()
            async with aiohttp.ClientSession() as http:
                async with http.put(
                    server.make_url("/brain/snapshot"), data=body, headers=headers
                ) as response:
                    return response.status
        finally:
            await server.close()

    assert asyncio.run(scenario()) == 403
    assert core.store.status() is None


def test_36_10_an_incomplete_snapshot_never_leaves_the_pc_nor_lands(tmp_path: Any) -> None:
    import asyncio

    from ace_core.brain_snapshot import SnapshotRefused
    from ace_desktop import brain_snapshot as pc

    from .test_brain_link import Core, _snapshot

    snapshot = _snapshot(tmp_path)
    snapshot.skipped.append("wiki/Risikoregeln.md (gerade gesperrt)")
    assert snapshot.wire()["complete"] is False
    with pytest.raises(pc.Incomplete):  # raised before any connection is opened
        asyncio.run(pc.sync(snapshot, link=None, whois=None))
    with pytest.raises(SnapshotRefused, match="unvollständig"):  # and the core refuses one anyway
        Core(tmp_path).store.replace(snapshot.wire())


# --- Artifact store (36.03–36.06) -------------------------------------------------------------------------


def _store(tmp_path: Any, **extra: Any) -> Any:
    from ace_core.artifacts import ArtifactStore
    from ace_kernel.db import Database

    return ArtifactStore(Database(), tmp_path / "store", **extra)


def _begin(store: Any, name: str, data: bytes, **extra: Any) -> None:
    import hashlib

    sha = hashlib.sha256(data).hexdigest()
    store.begin(name, sha256=sha, mime="video/mp4", size=len(data), source="clipcutter", **extra)


def test_36_03_a_late_finisher_never_touches_the_retry(tmp_path: Any) -> None:
    import threading

    from ace_core.artifacts import ArtifactError

    store = _store(tmp_path)
    _begin(store, "c", b"echt")
    store.write("c", 0, b"FALS")  # complete but corrupt
    assert store.finish("c")["upload_state"] == "failed"
    _begin(store, "c", b"echt")  # the PC retries
    store.write("c", 0, b"ec")
    with pytest.raises(ArtifactError, match="unvollständig"):  # the second, late finisher re-reads the row
        store.finish("c")
    assert store._part("c").exists() and store.status("c")["upload_state"] == "partial"  # noqa: SLF001
    store.write("c", 2, b"ht")
    results: list[str] = []
    racers = [
        threading.Thread(target=lambda: results.append(store.finish("c")["upload_state"])) for _ in range(2)
    ]
    for racer in racers:
        racer.start()
    for racer in racers:
        racer.join()
    assert results == ["verified", "verified"]  # two finishers at once: no 500 from a rename race


def test_36_04_a_stop_inside_the_lock_commits_nothing(tmp_path: Any) -> None:
    from ace_core.artifacts import Stopped

    store = _store(tmp_path)
    with pytest.raises(Stopped):
        _begin(store, "x", b"abcd", allowed=lambda: False)
    _begin(store, "c", b"abcd")
    with pytest.raises(Stopped):
        store.write("c", 0, b"abcd", allowed=lambda: False)
    assert store.status("c")["received"] == 0
    store.write("c", 0, b"abcd")
    with pytest.raises(Stopped):  # stopped while it hashed: nothing published
        store.finish("c", allowed=lambda: False)
    assert store.status("c")["upload_state"] == "partial"
    assert store.finish("c")["upload_state"] == "verified"


def test_36_05_cleanup_removes_files_no_row_knows(tmp_path: Any) -> None:
    store = _store(tmp_path)
    _begin(store, "keep", b"abcd")
    store.write("keep", 0, b"abcd")
    store.finish("keep")
    orphan = tmp_path / "store" / ("ab" * 32)
    orphan.write_bytes(b"left by a power cut")
    (tmp_path / "store" / ("cd" * 32 + ".part")).write_bytes(b"x")
    stranger = tmp_path / "store" / "notiz.txt"  # not the store's own name: never touched
    stranger.write_text("x")
    store.cleanup()
    assert not orphan.exists() and not (tmp_path / "store" / ("cd" * 32 + ".part")).exists()
    assert stranger.exists() and b"".join(store.chunks("keep")) == b"abcd"


def test_36_06_tiny_uploads_cannot_slip_past_the_quota(tmp_path: Any, monkeypatch: Any) -> None:
    from ace_core import artifacts
    from ace_core.artifacts import StoreFull

    store = _store(tmp_path, quota=1_000_000)
    accepted = 0
    with pytest.raises(StoreFull):
        for n in range(100):
            _begin(store, f"t{n}", b"x")
            accepted += 1
    assert (
        accepted == 13
    )  # 13 × (1 B + 64 KiB) fit under 90 % of 1 MB; counted bytes alone would allow 900 000
    monkeypatch.setattr(artifacts, "MAX_ARTIFACTS", 2)
    many = _store(tmp_path / "d")
    _begin(many, "a", b"x")
    _begin(many, "b", b"x")
    with pytest.raises(StoreFull, match="Artefakte"):
        _begin(many, "c", b"x")


# --- Codex review r1 of round 36 ----------------------------------------------------------------------------


def test_r1_01_cleanup_waits_for_a_finisher(tmp_path: Any) -> None:
    import threading

    store = _store(tmp_path)
    _begin(store, "c", b"abcd")
    store.write("c", 0, b"abcd")
    seen: list[bool] = []
    lock = store._lock("c")  # noqa: SLF001
    with lock:  # a finisher holds it while hashing
        runner = threading.Thread(target=lambda: seen.append(bool(store.cleanup())))
        runner.start()
        runner.join(0.3)
        assert runner.is_alive()  # cleanup waits instead of deleting under the finisher's feet
    runner.join()


def test_r1_03_the_finish_guard_is_asked_inside_the_database_transaction(tmp_path: Any) -> None:
    store = _store(tmp_path)
    _begin(store, "c", b"abcd")
    store.write("c", 0, b"abcd")
    held: list[bool] = []

    def allowed() -> bool:
        held.append(store._db._lock._is_owned())  # noqa: SLF001 — the database lock is held right now
        return True

    assert store.finish("c", allowed=allowed)["upload_state"] == "verified"
    assert held == [True]


def test_r1_05_locks_stay_bounded_whatever_ids_arrive(tmp_path: Any) -> None:
    from ace_core.artifacts import ArtifactError

    store = _store(tmp_path)
    for n in range(2000):
        with pytest.raises(ArtifactError):
            store.finish(f"gibt-es-nicht-{n}")
    assert len(store._locks) == 256  # noqa: SLF001


def test_r1_06_the_same_moment_with_other_content_is_refused(tmp_path: Any) -> None:
    from ace_core.brain_snapshot import SnapshotRefused
    from ace_desktop.brain_snapshot import Snapshot

    from .test_brain_link import Core, _snapshot

    core = Core(tmp_path)
    first = _snapshot(tmp_path).wire()
    assert core.store.replace(first) is True
    other = Snapshot(first["created_at"], first["pages"][:1]).wire()
    with pytest.raises(SnapshotRefused, match="älter"):
        core.store.replace(other)


def test_r1_07_a_revocation_while_the_snapshot_waits_still_holds(tmp_path: Any) -> None:
    import json

    from .test_brain_link import DEVICE, Core, _call, _snapshot

    core = Core(tmp_path)
    real = core.store.replace

    def late_revoke(snapshot: Any, allowed: Any) -> bool:  # revoked after the second check, before commit
        core.registry.revoke(DEVICE)
        return real(snapshot, allowed)

    core.store.replace = late_revoke  # type: ignore[method-assign]
    status, _ = _call(core, "PUT", body=json.dumps(_snapshot(tmp_path).wire()).encode())
    assert status == 423 and core.store.status() is None


# --- Codex review r2 of round 36 ----------------------------------------------------------------------------


def test_r2_01_the_same_content_later_moves_the_mark_so_an_older_other_one_is_refused(tmp_path: Any) -> None:
    from ace_core.brain_snapshot import SnapshotRefused
    from ace_desktop.brain_snapshot import Snapshot

    from .test_brain_link import Core, _snapshot

    core = Core(tmp_path)
    a1 = _snapshot(tmp_path).wire()
    assert core.store.replace(a1) is True
    a3 = Snapshot("2026-10-18T00:00:00.000Z", a1["pages"]).wire()
    touch = {k: a3[k] for k in ("version", "created_at", "digest")} | {"touch": True}
    assert core.store.touch(touch) is True
    b2 = Snapshot("2026-10-17T23:00:00.000Z", a1["pages"][:1]).wire()  # delayed, between a1 and a3
    with pytest.raises(SnapshotRefused, match="älter"):
        core.store.replace(b2)
    assert core.store.status()["digest"] == a1["digest"]
    assert (
        core.store.touch({**touch, "digest": "0" * 64}) is False
    )  # another content: a touch changes nothing


def test_r2_01_the_pc_touches_when_the_core_has_its_content(tmp_path: Any, monkeypatch: Any) -> None:
    from ace_desktop import brain_snapshot as pc

    from .test_brain_link import Core, _snapshot, _with_server

    core = Core(tmp_path)
    first = _snapshot(tmp_path)
    later = pc.Snapshot("2026-10-18T00:00:00.000Z", first.pages)

    async def twice() -> tuple[bool, bool]:
        return await pc.sync(first), await pc.sync(later)

    assert _with_server(core, monkeypatch, twice) == (True, False)
    assert core.store.status()["created_at"] == "2026-10-18T00:00:00.000Z"


def test_r2_02_open_uploads_keep_their_disk_space(tmp_path: Any, monkeypatch: Any) -> None:
    import shutil
    from collections import namedtuple

    from ace_core import artifacts
    from ace_core.artifacts import StoreFull

    store = _store(tmp_path, quota=100 * artifacts.GB, min_footprint=0)
    disk = namedtuple("disk", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: disk(0, 0, 8 * artifacts.GB))
    monkeypatch.setattr(artifacts, "DISK_RESERVE", 0)
    for n in range(4):  # 4 × 2 GB fit on 8 GB free
        store.begin(
            f"g{n}", sha256="a" * 64, mime="video/mp4", size=2 * artifacts.GB - 1, source="clipcutter"
        )
    with pytest.raises(StoreFull, match="Platte"):  # the fifth would need bytes the four still write
        store.begin("g4", sha256="a" * 64, mime="video/mp4", size=2 * artifacts.GB - 1, source="clipcutter")


def test_r2_03_failed_uploads_count_until_the_cleanup(tmp_path: Any, monkeypatch: Any) -> None:
    from ace_core import artifacts
    from ace_core.artifacts import StoreFull

    monkeypatch.setattr(artifacts, "MAX_ARTIFACTS", 2)
    store = _store(tmp_path)
    for name in ("a", "b"):
        store.begin(name, sha256="0" * 64, mime="video/mp4", size=0, source="clipcutter")
        assert store.finish(name)["upload_state"] == "failed"  # wrong digest for zero bytes
    with pytest.raises(StoreFull, match="fehlgeschlagene"):
        _begin(store, "c", b"x")
    store.cleanup()
    _begin(store, "c", b"x")  # the cleanup freed them


def test_r2_04_a_failed_upload_s_file_never_survives(tmp_path: Any, monkeypatch: Any) -> None:
    from ace_core import artifacts

    store = _store(tmp_path)
    _begin(store, "c", b"echt")
    store.write("c", 0, b"FALS")
    synced: list[Any] = []
    original = artifacts._sync_dir  # noqa: SLF001
    monkeypatch.setattr(artifacts, "_sync_dir", lambda folder: (synced.append(folder), original(folder)))
    assert store.finish("c")["upload_state"] == "failed"
    assert synced  # the deletion is on disk before „failed“ frees the reservation
    store._part("c").write_bytes(b"a power cut brought it back")  # noqa: SLF001
    store._sweep_orphans(lambda: True)  # noqa: SLF001
    assert not store._part("c").exists()  # noqa: SLF001


# --- Codex review r3 ---------------------------------------------------------------------------------------


def test_r3_01_a_refused_touch_sends_the_whole_snapshot(tmp_path: Any, monkeypatch: Any) -> None:
    from ace_desktop import brain_snapshot as pc

    from .test_brain_link import Core, _snapshot, _with_server

    core = Core(tmp_path)
    first = _snapshot(tmp_path)
    later = pc.Snapshot("2026-10-18T00:00:00.000Z", first.pages)

    async def race() -> tuple[bool, bool]:
        done = await pc.sync(first)
        # other content landed between the PC's GET and its touch: the core answers touched: false
        monkeypatch.setattr(core.store, "touch", lambda *_a, **_k: False)
        return done, await pc.sync(later)

    assert _with_server(core, monkeypatch, race) == (True, True)  # uploaded in full, not „core had it“
    assert core.store.status()["created_at"] == "2026-10-18T00:00:00.000Z"


def test_r3_02_a_stop_while_the_sweep_waits_deletes_nothing(tmp_path: Any) -> None:
    store = _store(tmp_path)
    orphan = tmp_path / "store" / ("ab" * 32)
    orphan.write_bytes(b"x")
    answers = iter([True, False])  # cleanup's own check passes, the stop comes before the sweep's
    store.cleanup(allowed=lambda: next(answers))
    assert orphan.exists()


def test_r3_03_a_failed_finish_removes_the_final_file_and_empty_chunks_are_refused(tmp_path: Any) -> None:
    from ace_core.artifacts import ArtifactError

    store = _store(tmp_path)
    _begin(store, "c", b"echt")
    with pytest.raises(ArtifactError, match="Leerer Block"):
        store.write("c", 0, b"")
    store.write("c", 0, b"FALS")
    store._file("c").write_bytes(b"a crash left a final file")  # noqa: SLF001
    assert store.finish("c")["upload_state"] == "failed"
    assert not store._file("c").exists() and not store._part("c").exists()  # noqa: SLF001


def test_r3_04_a_resend_with_other_limits_or_taint_is_another_order() -> None:
    from ace_kernel.db import Database
    from ace_kernel.queue import JobQueue

    q = JobQueue(Database())
    base = {"agent": "dev", "goal": "A", "target": "core", "created_by": "noah", "idempotency_key": "k1"}
    web = [{"source": "web", "ref": "https://x.example", "ts": "2026-12-04T10:00:00.000Z"}]
    first = q.enqueue(**base, budget={"max_steps": 5, "max_seconds": 60}, provenance=web)
    retry = [{**web[0], "ts": "2026-12-04T10:05:00.000Z"}]  # a retry stamps a new time: still the same order
    assert q.enqueue(**base, budget={"max_steps": 5, "max_seconds": 60}, provenance=retry) == first
    with pytest.raises(ValueError, match="anderen Auftrag"):
        q.enqueue(**base, budget={"max_steps": 50, "max_seconds": 60}, provenance=web)
    with pytest.raises(ValueError, match="anderen Auftrag"):
        q.enqueue(**base, budget={"max_steps": 5, "max_seconds": 60})  # other provenance
    clean: dict[str, Any] = {**base, "idempotency_key": "k2"}
    q.enqueue(**clean)
    with pytest.raises(ValueError, match="anderen Auftrag"):  # now tainted: never the clean job's context
        q.enqueue(**clean, tainted=True)


def test_r3_05_note_fields_cannot_shift_into_each_other() -> None:
    a, b = Outbox(), Outbox()
    queue(a, ["pc"], slug="nn", day="2026-12-03", title="T", summary="S", body="B\n\0C")
    queue(b, ["pc"], slug="nn", day="2026-12-03", title="T", summary="S\n\0B", body="C")
    assert a.sent[0]["idempotency_key"] != b.sent[0]["idempotency_key"]


# --- Codex review r4 ---------------------------------------------------------------------------------------


def test_r4_01_rows_from_before_the_fingerprint_are_compared_in_full() -> None:
    from ace_kernel.db import Database
    from ace_kernel.queue import JobQueue

    db = Database()
    q = JobQueue(db)
    order: dict[str, Any] = {"agent": "dev", "goal": "A", "target": "core", "created_by": "noah"}
    tainted = q.enqueue(**order, idempotency_key="old", tainted=True)
    q.clear_taint(q.enqueue(**order, idempotency_key="cleared", tainted=True)["id"], "noah")
    db.script("UPDATE jobs SET request=''")  # rows written before r3.04
    assert q.enqueue(**order, idempotency_key="old", tainted=True) == tainted  # still tainted: unambiguous
    with pytest.raises(ValueError, match="anderen Auftrag"):
        q.enqueue(**order, idempotency_key="old")
    with pytest.raises(ValueError, match="nicht eindeutig"):
        q.enqueue(**order, idempotency_key="cleared")


def test_r4_02_a_stop_during_the_sweep_ends_it(tmp_path: Any) -> None:
    store = _store(tmp_path)
    orphans = [tmp_path / "store" / (c * 64) for c in "ab"]
    for orphan in orphans:
        orphan.write_bytes(b"x")
    answers = iter([True, True, True, False])  # cleanup, sweep start, first file, then the stop
    store.cleanup(allowed=lambda: next(answers))
    assert sum(o.exists() for o in orphans) == 1
