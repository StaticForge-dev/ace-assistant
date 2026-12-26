"""Noah 2026-11-25 „Server bewacht“: with the PC off the core watches the paper trades the PC mirrored — same
``PaperDesk`` code, public candles — and tells a hit stop/target/fill by Telegram. The same rule as the
briefings decides who tells (the PC asks first; the core only when no PC was there since it happened)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from ace_core.duties import ASK, Duties
from ace_core.serve import CoreInbox
from ace_core.server_paper import (
    SERVER_NOTE,
    TOOL,
    PaperMirrorStore,
    ServerPaper,
    key_for,
    mirror_args,
    trade_row,
)
from ace_core.trading import PaperDesk, TradingConfig
from ace_kernel.clock import to_wire
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox, make_envelope

PC = "desktop-noah"
T0 = datetime(2026, 11, 25, 22, 0, tzinfo=UTC)
SERIES = "b" * 32
NONCE = "0123456789abcdef0123456789abcdef"
ID = "0123456789ab"


class FakeMarket:
    """Minute candles around 100; ``dips`` / ``peaks``: minute → low / high there."""

    def __init__(self, world: World) -> None:
        self.w = world
        self.dips: dict[datetime, Decimal] = {}
        self.peaks: dict[datetime, Decimal] = {}

    def candles(self, symbol: str, since: datetime, interval: str = "1m") -> list[Any]:
        assert interval == "1m"
        out, t = [], since.replace(second=0, microsecond=0)
        while t + timedelta(minutes=1) <= self.w.now:
            out.append((t, Decimal(100), self.peaks.get(t, Decimal(101)), self.dips.get(t, Decimal(99))))
            t += timedelta(minutes=1)
        return out

    def price_at(self, symbol: str, at: datetime) -> Decimal:
        return Decimal(100)


def trade(**kw: Any) -> dict[str, Any]:
    base = {
        "id": ID, "symbol": "ETH/USDT", "side": "long", "qty": "10", "entry": "100", "stop": "95",
        "target": "110", "risk": "50", "fee": "1", "opened_at": to_wire(T0 - timedelta(hours=1)),
        "checked_until": to_wire(T0), "state": "open", "source": "scanner", "announced": 1,
        "expires_at": None, "hold_until": None, "note": "Claudes Begründung", "quotes": "[]",
    }  # fmt: skip
    base.update(kw)
    return base


class World:
    def __init__(self, tmp: Path) -> None:
        self.now = T0 + timedelta(minutes=10)
        self.db = Database()
        self.registry = DeviceRegistry(self.db)
        self.registry.enroll(self.registry.issue_enrollment(PC, "node-pc"), "node-pc")
        self.outbox = Outbox(self.db, sender="core")
        self.inbox = CoreInbox(self.db)
        self.online = False
        self.duties = Duties(self.db, self.outbox, connected=lambda d: self.online, clock=lambda: self.now)
        self.kill = KillSwitch(tmp / "STOP")
        self.market = FakeMarket(self)
        self.store = PaperMirrorStore(self.db, self.duties.devices, killswitch=self.kill)
        self.desk = PaperDesk(
            db=self.db, config=lambda: TradingConfig(session=None), market=self.market,  # type: ignore[arg-type]
            killswitch=self.kill, news_block=lambda *_: None, clock=lambda: self.now,
        )  # fmt: skip
        self.sent: list[str] = []
        self.fail: BaseException | bool = False
        self.n = self.rev = 0

        async def send(text: str) -> bool:
            if isinstance(self.fail, BaseException):
                raise self.fail
            if self.fail:
                return False
            self.sent.append(text)
            return True

        self.watcher = ServerPaper(
            self.store, self.desk, self.duties, send,
            pc_here=lambda: self.online, clock=lambda: self.now, killswitch=self.kill,
        )  # fmt: skip

    def tick(self) -> int:
        return asyncio.run(self.watcher.tick())

    def from_pc(self, tool: str, args: dict[str, Any]) -> None:
        self.n += 1
        payload = {
            "id": f"pc-{self.n}", "tool": tool, "args": args, "target": "core", "job_id": None,
            "idempotency_key": f"pc-{self.n}",
            "provenance": [{"source": "system", "ref": "pc", "ts": "2026-11-25T08:00:00.000Z"}],
        }  # fmt: skip
        envelope = make_envelope(
            kind="command", payload=payload, sender=PC, recipient="core", session_id="s1", seq=self.n,
            envelope_id=f"e{self.n}",
        )  # fmt: skip
        asyncio.run(self.inbox.dispatch(PC, envelope))

    def mirror(self, *trades: dict[str, Any], rev: int | None = None) -> None:
        if rev is None:
            self.rev += 1
            rev = self.rev
        self.from_pc(TOOL, mirror_args(list(trades), self.now, series=SERIES, rev=rev))
        self.store.handle()

    def row(self, trade_id: str = ID) -> Any:
        rows = self.db.query("SELECT * FROM paper_trades WHERE id = ?", (trade_id,))
        return rows[0] if rows else None

    def ask(self, key: str) -> str:
        self.from_pc(ASK, {"kind": "paper", "key": key, "nonce": NONCE})
        self.duties.handle_pc()
        rows = self.db.query("SELECT payload FROM outbox WHERE recipient=? ORDER BY rowid", (PC,))
        return [json.loads(r["payload"])["args"] for r in rows][-1]["owner"]


@pytest.fixture
def w(tmp_path: Path) -> World:
    return World(tmp_path)


def test_pc_off_a_hit_stop_is_told_once_by_telegram(w: World) -> None:
    w.mirror(trade())
    w.market.dips[T0 + timedelta(minutes=3)] = Decimal(94)
    w.now = T0 + timedelta(minutes=4, seconds=30)  # closed 22:04, the PC gets its minute first
    assert w.tick() == 0 and w.sent == []
    assert w.row()["state"] == "closed" and w.row()["exit_reason"] == "Stop"
    w.now = T0 + timedelta(minutes=6)
    assert w.tick() == 1
    assert w.sent == [f"Paper-Trade ETH geschlossen (Stop) — Details im Trading-Fenster.\n\n{SERVER_NOTE}"]
    assert "$" not in w.sent[0] and "Dollar" not in w.sent[0]  # amounts stay in the HUD
    assert w.tick() == 0 and len(w.sent) == 1  # never twice
    assert w.duties.state("paper", key_for(ID, 2)) == "sent"
    assert w.ask(key_for(ID, 2)) == "core"  # the PC, back, hears it was told and stays quiet


def test_with_the_pc_connected_the_core_only_listens(w: World) -> None:
    w.online = True
    w.mirror(trade())
    w.market.dips[T0 + timedelta(minutes=3)] = Decimal(94)
    assert w.tick() == 0 and w.sent == []
    assert w.row()["state"] == "open"  # not even watched: the PC does it


def test_a_pc_that_was_there_after_the_hit_tells_it_itself(w: World) -> None:
    w.mirror(trade())
    w.market.dips[T0 + timedelta(minutes=3)] = Decimal(94)
    w.duties.connected(PC)  # present at 22:10, after the close at 22:04
    w.duties.disconnected(PC)
    w.now = T0 + timedelta(minutes=12)
    assert w.tick() == 0 and w.sent == []
    assert w.row()["announced"] == 2  # written down as told here, never tried again


def test_the_arena_and_a_fill_get_their_own_sentence(w: World) -> None:
    waiting = trade(
        state="pending", source="arena:claude", side="short", announced=0, entry="102", stop="106",
        target="95", expires_at=to_wire(T0 + timedelta(hours=1)),
    )  # fmt: skip
    w.mirror(waiting)
    w.market.peaks[T0 + timedelta(minutes=2)] = Decimal(103)  # the resting offer at 102 is traded through
    w.now = T0 + timedelta(minutes=5)
    assert w.tick() == 1
    assert w.sent[0].startswith("Arena (Claude): Paper-Short ETH eröffnet")


def test_the_newest_list_wins_and_a_closed_trade_is_never_reopened(w: World) -> None:
    w.mirror(trade())
    w.mirror(trade(stop="96"), rev=1)  # an older list that came late: ignored
    assert w.row()["stop"] == "95"
    w.market.dips[T0 + timedelta(minutes=3)] = Decimal(94)
    w.now = T0 + timedelta(minutes=6)
    w.tick()
    w.mirror(trade())  # the PC, back, still lists it open before it walked the candles
    assert w.row()["state"] == "closed"
    w.mirror()  # gone from the PC's list: a closed copy stays, an open one would go
    assert w.row()["state"] == "closed"
    w.mirror(trade(id="aaaaaaaaaaaa"))
    w.mirror()
    assert w.row("aaaaaaaaaaaa") is None


def test_only_numbers_and_fixed_words_are_taken_in(w: World) -> None:
    assert trade_row(trade()) is not None
    for broken in (
        trade(symbol="FAKE/USDT"), trade(side="up"), trade(state="closed"), trade(qty="1e5"), trade(id="x"),
        trade(source="web"), trade(announced=2), trade(state="pending", expires_at=None), trade(stop="-1"),
        trade(opened_at="2026-11-25T10:00:00"),  # no zone: never a guessed one
    ):  # fmt: skip
        assert trade_row(broken) is None
    w.mirror(trade(), trade(id="bbbbbbbbbbbb", symbol="FAKE/USDT"))
    assert w.row()["note"] == "" and w.row("bbbbbbbbbbbb") is None  # the arena's words never travel


def test_a_send_that_surely_failed_is_tried_again_an_unclear_one_never(w: World) -> None:
    w.mirror(trade())
    w.market.dips[T0 + timedelta(minutes=3)] = Decimal(94)
    w.now = T0 + timedelta(minutes=6)
    w.fail = True
    assert w.tick() == 0 and w.duties.state("paper", key_for(ID, 2)) == "taken"
    w.fail = ConnectionResetError("weg")
    assert w.tick() == 0 and w.duties.state("paper", key_for(ID, 2)) == "sent"
    w.fail = False
    assert w.tick() == 0 and w.sent == []


def test_nothing_while_the_not_aus_holds(w: World) -> None:
    w.kill.trigger("test")
    w.mirror(trade())
    w.market.dips[T0 + timedelta(minutes=3)] = Decimal(94)
    w.now = T0 + timedelta(minutes=6)
    assert w.tick() == 0 and w.sent == [] and w.row() is None  # not even taken in


def test_the_pc_sends_open_trades_without_the_note(tmp_path: Path) -> None:
    from ace_desktop.paper_mirror import PaperMirror, open_rows

    account = Database()
    PaperDesk(
        db=account, config=lambda: TradingConfig(session=None), market=None,  # type: ignore[arg-type]
        killswitch=KillSwitch(tmp_path / "STOP"), news_block=lambda *_: None,
    )  # fmt: skip
    t = trade()
    with account.transaction() as conn:
        conn.execute(
        "INSERT INTO paper_trades (id, symbol, side, qty, entry, stop, target, risk, fee, opened_at,"
        " checked_until, state, source, note, quotes, announced, expires_at, hold_until)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        tuple(t[k] for k in ("id", "symbol", "side", "qty", "entry", "stop", "target", "risk", "fee",
              "opened_at", "checked_until", "state", "source", "note", "quotes", "announced",
              "expires_at", "hold_until")),
    )  # fmt: skip
    [row] = open_rows([account, Database()])  # an account without a paper table: none
    assert "note" not in row and trade_row(row) is not None

    class Link:
        def __init__(self) -> None:
            self.sent: list[Any] = []
            self.outbox = self

        def put(self, to: str, kind: str, payload: Any) -> None:
            self.sent.append(payload)

    link, pc = Link(), Database()
    kill = KillSwitch(tmp_path / "STOP2")
    mirror = PaperMirror([account], link, killswitch=kill, db=pc)
    assert mirror.sync() and not mirror.sync()  # only on a change
    with account.transaction() as conn:
        conn.execute("UPDATE paper_trades SET checked_until = ?", (to_wire(T0 + timedelta(minutes=1)),))
    assert not mirror.sync()  # the last look alone is no change
    with account.transaction() as conn:
        conn.execute("UPDATE paper_trades SET state = 'closed'")
    assert mirror.sync() and link.sent[-1]["args"]["trades"] == []
    assert [p["args"]["rev"] for p in link.sent] == [1, 2] and link.sent[0]["tool"] == TOOL


def test_a_fill_after_the_pc_left_is_told_even_when_its_last_look_was_older(w: World) -> None:
    """Codex 25.11.: the fill's own candle decides — not the order's last look, which may still be from a
    time the PC was there."""
    waiting = trade(state="pending", announced=0, entry="98", expires_at=to_wire(T0 + timedelta(hours=1)))
    w.mirror(waiting)  # last look 22:00
    w.now = T0 + timedelta(minutes=2)
    w.duties.connected(PC)  # the PC was there until 22:02 …
    w.duties.disconnected(PC)
    w.market.dips[T0 + timedelta(minutes=5)] = Decimal(97)  # … the bid at 98 filled 22:05–22:06
    w.now = T0 + timedelta(minutes=9)
    assert w.tick() == 1 and w.sent[0].startswith("Paper-Long ETH eröffnet")


def test_a_fill_the_pc_mirrored_is_the_pcs_notice(w: World) -> None:
    """Codex r2: a trade that comes in already open but untold was filled while its PC was there."""
    w.now = T0 + timedelta(minutes=1)
    w.mirror(trade(announced=0))  # made at 22:01 …
    w.duties.connected(PC)  # … and handed over while the PC was connected
    w.duties.disconnected(PC)
    w.now = T0 + timedelta(minutes=9)
    assert w.tick() == 0 and w.sent == []
    assert w.row()["announced"] == 1  # marked as told here: the PC says it when it is back
