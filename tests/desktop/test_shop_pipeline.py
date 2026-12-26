"""Plan audit 6.29: the order pipeline's stages live on the core. A simulated Shopify adapter with a real
and a test order → the PC's poll → order folder → the stage the folder shows → the PC's durable outbox →
the core's inbox → the core's stage table (forward only, Noah may correct, survives a restart, waits out a
Not-Aus)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ace_core import shop_pipeline
from ace_core.serve import CoreInbox
from ace_core.shop_pipeline import ShopPipeline
from ace_core.shopify import ShopClient, ShopSettings, ShopStore
from ace_desktop.duties_pc import PcDuties
from ace_desktop.order_folders import OrderFolders
from ace_desktop.services import ShopClock
from ace_desktop.shop_desk import ShopDesk
from ace_kernel.db import Database
from ace_kernel.link import Outbox
from core.shop_fakes import FakeShop
from test_order_folders import TEMPLATE

PC = "desktop-noah"


class Kill:
    on = False

    def is_set(self) -> bool:
        return self.on

    def ensure_allowed(self) -> None:
        if self.on:
            raise RuntimeError("Not-Aus")


class Clock:
    now = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _world(tmp_path: Path) -> Any:
    base = tmp_path / "Shopify" / "auftraege"
    (base / "_VORLAGEN").mkdir(parents=True)
    (base / "_VORLAGEN" / "intake-fragen.md").write_text(TEMPLATE, "utf-8", newline="\n")
    (base / "LOG.md").write_text("# Auftrags-Log\n", "utf-8", newline="\n")
    clock, kill, shop = Clock(), Kill(), FakeShop()
    keys = {"SHOPIFY_ADMIN_TOKEN": "shpat_test"}
    settings = ShopSettings(enabled=True)
    pc_db = Database(tmp_path / "pc.db")
    store = ShopStore(pc_db, clock=clock)
    desk = ShopDesk(
        kernel=SimpleNamespace(killswitch=kill), store=store, settings=settings, keys_get=keys.get,
        clock=clock, client=ShopClient(settings, lambda: keys.get("SHOPIFY_ADMIN_TOKEN"), transport=shop),
    )  # fmt: skip
    duties = PcDuties(pc_db, SimpleNamespace(outbox=Outbox(pc_db, PC)))
    desk.report = duties.send
    core_db = Database(tmp_path / "core.db")
    w = SimpleNamespace(
        base=base, clock=clock, kill=kill, shop=shop, desk=desk, store=store, pc_db=pc_db, core_db=core_db,
        folders=OrderFolders(root=tmp_path / "Shopify", store=store, killswitch=kill, clock=clock),
        inbox=CoreInbox(core_db), pipeline=ShopPipeline(core_db, lambda: [PC], killswitch=kill, clock=clock),
        seq=1,
    )  # fmt: skip
    desk.poll()  # the baseline: an empty shop
    return w


def _round(w: Any) -> None:
    """One real ``ShopClock`` round: poll, folders, stages."""
    w.clock.now += timedelta(minutes=5)
    asyncio.run(ShopClock(w.desk, [], killswitch=w.kill, folders=w.folders).round())


def _deliver(w: Any) -> int:
    """The link in miniature: what the PC's outbox holds for the core lands in the core's inbox."""
    batch = Outbox(w.pc_db, PC).next_batch("core", "s1", w.seq)
    for envelope in batch:
        asyncio.run(w.inbox.dispatch(PC, envelope))
    w.seq += len(batch)
    return len(batch)


def _service_order(w: Any, number: int, *, test: bool = False) -> str:
    order_id = w.shop.add_order(number, test=test, updated="2026-10-03T12:03:00Z")
    w.shop.orders[-1]["_all"][0]["sku"] = "SRV-WEB-STARTER"
    return order_id


def test_a_service_order_moves_through_the_stages_on_the_core(tmp_path: Path) -> None:
    w = _world(tmp_path)
    real = _service_order(w, 42)
    _service_order(w, 43, test=True)  # a test order: the pipeline runs, the core never counts it
    _round(w)
    assert [p.name for p in w.base.glob("1042-*")]  # the PC made the folder
    assert _deliver(w) == 1  # only the real order is reported
    assert w.pipeline.handle() == 1
    assert w.pipeline.stages() == {real: "briefing"}
    assert w.pipeline.summary() == "Aufträge: 1 wartet auf Briefing."

    _round(w)  # nothing changed: nothing reported again
    assert _deliver(w) == 0

    folder = next(w.base.glob("1042-*"))
    (folder / "01-BRIEFING.md").write_text("Betrieb: Bäckerei Kunde", "utf-8")
    _round(w)
    assert _deliver(w) == 1 and w.pipeline.handle() == 1
    assert w.pipeline.stages() == {real: "in_arbeit"} and w.pipeline.summary() == "Aufträge: 1 in Arbeit."

    w.desk.set_stage("#1042", "geliefert")
    _deliver(w)
    w.pipeline.handle()
    assert w.pipeline.stages() == {real: "geliefert"} and w.pipeline.summary() == "Aufträge: keine offen."
    assert w.store.order_by_name("#1042").stage == "geliefert"  # the PC's window shows the same

    w.desk.set_stage("#1042", "in_arbeit")
    _deliver(w)
    w.pipeline.handle()
    assert w.pipeline.stages() == {real: "in_arbeit"}


def test_stages_from_before_or_without_a_link_reach_the_core_later(tmp_path: Path) -> None:
    w = _world(tmp_path)
    report, w.desk.report = w.desk.report, None  # no core link yet
    real = _service_order(w, 42)
    download = w.shop.add_order(44, updated="2026-10-03T12:03:00Z")  # no service: never a folder
    _round(w)
    assert w.store.order_by_name("#1042").stage == "briefing" and _deliver(w) == 0  # waits on the PC
    w.store.set_stage(download, "in_arbeit")
    w.desk.report = report  # linked (next start)
    _round(w)
    assert _deliver(w) == 2 and w.pipeline.handle() == 2
    assert w.pipeline.stages() == {real: "briefing", download: "in_arbeit"}
    w.store.set_stage(download, "erfasst")  # back to the start: the core knows it, so it hears that too
    w.desk.sync_core()
    _deliver(w)
    w.pipeline.handle()
    assert (
        w.pipeline.stages()[download] == "erfasst"
        and w.pipeline.summary() == "Aufträge: 1 neu erfasst, 1 wartet auf Briefing."
    )


def test_the_stage_survives_a_restart_and_a_not_aus_stops_mid_batch(tmp_path: Path) -> None:
    w = _world(tmp_path)
    first = _service_order(w, 42)
    second = _service_order(w, 45)
    _round(w)
    assert _deliver(w) == 3  # Codex 17.24: the second one's first stage „erfasst“ is reported too

    class StopAfterOne:
        calls = 0

        def is_set(self) -> bool:
            self.calls += 1
            return self.calls > 1

    stopping = ShopPipeline(w.core_db, lambda: [PC], killswitch=StopAfterOne(), clock=w.clock)
    assert stopping.handle() == 1 and stopping.stages() == {first: "briefing"}  # the second row waits
    restarted = ShopPipeline(w.core_db, lambda: [PC], killswitch=w.kill, clock=w.clock)
    assert restarted.handle() == 2 and restarted.stages() == {first: "briefing", second: "briefing"}
    assert restarted.handle() == 0  # used up, kept


def test_a_crash_while_reporting_reports_again(tmp_path: Path) -> None:
    w = _world(tmp_path)
    real = _service_order(w, 42)
    send = w.desk.report
    w.desk.report = lambda *a: (_ for _ in ()).throw(OSError("disk"))  # the outbox write fails
    with pytest.raises(OSError):  # ShopClock.run logs it and goes on
        _round(w)
    assert w.store.order_by_name("#1042").stage == "briefing" and _deliver(w) == 0  # the PC's stage holds
    mark = w.store.mark_sent
    w.store.mark_sent = lambda o, s: mark(o, s) if s == "?" else (_ for _ in ()).throw(OSError("crash"))
    w.desk.report = send
    with pytest.raises(OSError):  # handed over, but the crash came before marking it
        _round(w)
    w.store.mark_sent = mark
    _round(w)  # → once more; the core simply takes it again
    assert _deliver(w) == 2
    assert w.pipeline.handle() == 2 and w.pipeline.stages() == {real: "briefing"}
    _round(w)
    assert _deliver(w) == 0


def test_the_core_drops_bad_or_foreign_reports(tmp_path: Path) -> None:
    w = _world(tmp_path)
    rows = [
        ("evil-pc", shop_pipeline.report("gid://shopify/Order/1", "in_arbeit")),  # not an enrolled PC
        (PC, shop_pipeline.report("gid://shopify/Order/2", "fertig")),  # no such stage
        (PC, shop_pipeline.report("../etc", "briefing")),  # no order id
        (PC, shop_pipeline.report("gid://shopify/Order/3", "briefing")),
    ]
    with w.core_db.transaction() as conn:
        for n, (device, args) in enumerate(rows):
            payload = json.dumps({"tool": shop_pipeline.TOOL, "args": args})
            conn.execute(
                "INSERT INTO core_inbox VALUES (?, ?, 'command', ?, '2026-10-03T12:00:00.000Z', NULL)",
                (device, f"e{n}", payload),
            )
    assert w.pipeline.handle() == 4
    assert w.pipeline.stages() == {"gid://shopify/Order/3": "briefing"}
    assert w.pipeline.handle() == 0


def test_the_pc_sync_stops_between_rows(tmp_path: Path) -> None:
    w = _world(tmp_path)
    report, w.desk.report = w.desk.report, None
    _service_order(w, 42)
    _service_order(w, 45)
    _round(w)  # both folders, nothing sent (no link)
    w.desk.report = report
    allowed = iter([True, False])
    w.desk.sync_core(lambda: next(allowed))  # the core's authorization runs out after the first
    assert _deliver(w) == 1
    w.desk.sync_core()
    assert _deliver(w) == 1  # the second one follows, the first is not sent twice


def test_a_crash_after_handing_over_never_hides_a_later_correction(tmp_path: Path) -> None:
    w = _world(tmp_path)
    real = _service_order(w, 42)
    _round(w)  # "briefing" sent and marked
    (next(w.base.glob("1042-*")) / "01-BRIEFING.md").write_text("Betrieb: Kunde", "utf-8")
    mark = w.store.mark_sent

    def crash_after_send(order_id: str, stage: str) -> None:
        if stage != "?":
            raise OSError("crash")
        mark(order_id, stage)

    w.store.mark_sent = crash_after_send
    with pytest.raises(OSError):
        _round(w)  # "in_arbeit" handed over, then the crash
    w.store.mark_sent = mark
    w.desk.set_stage("#1042", "briefing")
    _deliver(w)
    w.pipeline.handle()
    assert w.pipeline.stages() == {real: "briefing"}


def test_a_folder_stage_read_before_never_overwrites_noahs_newer_one(tmp_path: Path) -> None:
    w = _world(tmp_path)
    real = _service_order(w, 42)
    _round(w)
    (next(w.base.glob("1042-*")) / "01-BRIEFING.md").write_text("Betrieb: Kunde", "utf-8")
    [(order, stage)] = w.folders.stages()  # read: briefing → in_arbeit
    w.desk.set_stage("#1042", "geliefert")
    w.desk.staged(order, stage)
    assert w.store.order_by_name("#1042").stage == "geliefert"
    _deliver(w)
    w.pipeline.handle()
    assert w.pipeline.stages() == {real: "geliefert"}
