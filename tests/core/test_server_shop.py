"""New orders with the PC off (Bauliste 4): the core knows that an order exists, never who bought what."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.serve import _server_shop
from ace_core.server_shop import CHANNEL, SERVER_NOTE, ServerShop, order_text
from ace_core.shopify import Q_ORDER_SIGNS, ShopStore
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitch

NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
CONFIG = Path(__file__).resolve().parents[2] / "config"


def node(number: int, *, test: bool = False, created: datetime = NOW) -> dict[str, Any]:
    stamp = created.isoformat().replace("+00:00", "Z")
    return {"id": f"gid://shopify/Order/{number}", "name": f"#{number}", "createdAt": stamp,
            "updatedAt": stamp, "test": test}  # fmt: skip


class Client:
    def __init__(self) -> None:
        self.nodes: list[dict[str, Any]] = []
        self.documents: list[str] = []

    def query(self, document: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        self.documents.append(document)
        return {"orders": {"nodes": self.nodes, "pageInfo": {"hasNextPage": False}}}


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.now = NOW
        self.store = ShopStore(Database(tmp_path / "core.db"), clock=lambda: self.now)
        self.client = Client()
        self.sent: list[str] = []
        self.paired = True
        self.pc = False
        self.kill = KillSwitch(tmp_path / "STOP")
        self.shop = ServerShop(
            self.store, self.client, self.send, pc_here=lambda: self.pc, clock=lambda: self.now,  # type: ignore[arg-type]
            killswitch=self.kill, poll_s=300,
        )  # fmt: skip

    async def send(self, text: str) -> bool:
        if isinstance(self.paired, Exception):
            raise self.paired
        if self.paired:
            self.sent.append(text)
        return bool(self.paired)

    def tick(self) -> int:
        """A round five minutes later; the first round in a test is the baseline."""
        self.now += timedelta(minutes=5)
        return asyncio.run(self.shop.tick())


@pytest.fixture
def world(tmp_path: Path) -> World:
    w = World(tmp_path)
    w.tick()  # baseline: nothing before this moment is ever announced
    return w


def later(w: World, number: int, **kwargs: Any) -> dict[str, Any]:
    return node(number, created=w.now + timedelta(minutes=1), **kwargs)


def test_an_order_with_the_pc_off_comes_once_by_telegram(world: World) -> None:
    world.client.nodes = [later(world, 1001)]
    assert world.tick() == 1 and world.sent == [order_text(1)]
    assert world.tick() == 0 and len(world.sent) == 1


def test_the_text_names_nothing_about_the_order(world: World) -> None:
    world.client.nodes = [later(world, 1001), later(world, 1002)]
    world.tick()
    assert (
        "2 neue Bestellungen" in world.sent[0]
        and SERVER_NOTE in world.sent[0]
        and "#100" not in world.sent[0]
    )


def test_the_core_asks_only_for_the_order_signs(world: World) -> None:
    assert set(world.client.documents) == {Q_ORDER_SIGNS}
    for field in ("customer", "note", "currentTotalPriceSet", "lineItems"):
        assert field not in Q_ORDER_SIGNS


def test_a_connected_pc_says_it_itself(world: World) -> None:
    world.pc = True
    world.client.nodes = [later(world, 1001)]
    assert world.tick() == 0 and world.sent == []
    world.pc = False
    assert world.tick() == 0 and world.sent == []  # not told late


def test_baseline_orders_and_test_orders_stay_quiet(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.client.nodes = [node(900, created=NOW - timedelta(days=30))]
    assert w.tick() == 0
    w.client.nodes = [later(w, 901, test=True)]
    assert w.tick() == 0 and w.sent == []


def test_not_paired_tries_again_next_round(world: World) -> None:
    world.paired = False
    world.client.nodes = [later(world, 1001)]
    assert world.tick() == 0
    world.paired = True
    assert world.tick() == 1 and len(world.sent) == 1


def test_an_unclear_send_is_tried_again(world: World) -> None:
    world.paired = OSError("weg")  # type: ignore[assignment]
    world.client.nodes = [later(world, 1001)]
    with pytest.raises(OSError):
        world.tick()
    assert world.store.unannounced(CHANNEL)
    world.paired = True
    assert world.tick() == 1


def test_the_not_aus_fetches_and_says_nothing(world: World) -> None:
    calls = len(world.client.documents)
    world.kill.trigger("test")
    world.client.nodes = [later(world, 1001)]
    assert world.tick() == 0 and len(world.client.documents) == calls and world.sent == []
    world.kill.clear("noah")
    assert world.tick() == 1


def test_the_not_aus_stops_between_pages(world: World) -> None:
    pages: list[int] = []

    def query(document: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        pages.append(1)
        world.kill.trigger("test")  # comes while the first page is being fetched
        info = {"hasNextPage": True, "endCursor": "weiter"}
        return {"orders": {"nodes": [later(world, 1001)], "pageInfo": info}}

    world.client.query = query  # type: ignore[method-assign]
    assert world.tick() == 0 and len(pages) == 1 and world.sent == []
    world.kill.clear("noah")


def test_a_broken_round_does_not_end_the_clock(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    rounds: list[int] = []

    async def tick() -> int:
        rounds.append(1)
        world.shop.stop()
        raise RuntimeError("Shopify weg")

    monkeypatch.setattr(world.shop, "tick", tick)
    asyncio.run(world.shop.run())
    assert rounds == [1]


def test_no_keys_on_the_server_means_no_clock(tmp_path: Path) -> None:
    db = Database(tmp_path / "core.db")
    kill = KillSwitch(tmp_path / "STOP")

    async def send(text: str) -> bool:
        return True

    config = tmp_path / "config"
    config.mkdir()
    shop = (CONFIG / "shopify.yaml").read_text("utf-8").replace("enabled: false", "enabled: true")
    (config / "shopify.yaml").write_text(shop, "utf-8")
    assert _server_shop(db, send, kill, config, None, lambda: False) is None
    assert _server_shop(db, send, kill, config, lambda name: None, lambda: False) is None
    assert _server_shop(db, send, kill, config, lambda name: "x", lambda: False) is not None
    assert _server_shop(db, send, kill, CONFIG, lambda name: "x", lambda: False) is None  # repo: shop off
