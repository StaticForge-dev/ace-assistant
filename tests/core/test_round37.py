"""Codex audit round 37 (PLAN §14 trading): the paper desk books what really happened, never more."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from ace_core.trading import MAX_IMPORT, Order, TradingError, TradingRefused
from ace_kernel.clock import from_wire, to_wire

from .test_server_paper import World, trade
from .test_trading import LONG, SLIP, setup  # noqa: F401 — the fixture

Q = Decimal("0.00000001")


def test_37_01_37_02_a_limit_filled_and_stopped_in_one_gapped_candle(setup: Any) -> None:  # noqa: F811
    s = setup
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.clock.now = t0
    waiting = s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner")
    s.feed.candles = [(t0, "60600", "60300")]
    s.feed.opens = {t0: "60500"}  # opened under the limit AND under the 61,000 stop
    s.clock.now = t0 + timedelta(minutes=2)
    [closed] = s.desk.watch()
    assert closed.id == waiting.id and closed.exit_reason == "Stop"
    assert closed.exit == (Decimal("60500") * (1 - SLIP)).quantize(Q)  # the gap, not the stop (37.02)
    assert s.desk.open_trades() == []


def test_37_04_a_waiting_order_is_cancelled_by_a_loss_booked_meanwhile(setup: Any) -> None:  # noqa: F811
    s = setup
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.clock.now = t0
    waiting = s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner")
    with s.desk._db.transaction() as conn:  # a big loss closed before the fill: daily stop reached
        conn.execute(
            "INSERT INTO paper_trades (id, symbol, side, qty, entry, stop, risk, fee, opened_at,"
            " checked_until, state, source, quotes, pnl, result_r, closed_at) VALUES ('loss1', 'ETH/USDT',"
            " 'long', '1', '1',"
            " '0.5', '1', '0', ?, '', 'closed', 'noah', '[]', '-1000', '-1', ?)",
            (f"{t0:%Y-%m-%dT%H:%M}:00Z", f"{t0:%Y-%m-%dT%H:%M}:10Z"),
        )
    # the bid is traded through in the NEXT minute: the loss (10:30:10) came before that fill
    s.feed.candles = [(t0, "62100", "62050"), (t0 + timedelta(minutes=1), "62100", "61900")]
    s.clock.now = t0 + timedelta(minutes=3)
    assert s.desk.watch() == [] and s.desk.open_trades() == []
    row = s.desk._db.query("SELECT state, exit_reason FROM paper_trades WHERE id=?", (waiting.id,))[0]
    assert row["state"] == "expired" and row["exit_reason"].startswith("storniert: Tagesverlust")


@pytest.mark.parametrize("stop", ["0", "-1", "NaN", "Infinity"])
def test_37_07_only_real_prices_pass_the_gate(setup: Any, stop: str) -> None:  # noqa: F811
    with pytest.raises((TradingRefused, TradingError)):
        setup.desk.open(Order("BTC/USDT", "long", stop=Decimal(stop), target=Decimal("64000")))
    assert setup.desk.open_trades() == []


def test_37_08_a_candle_with_low_over_high_is_refused(setup: Any) -> None:  # noqa: F811
    s = setup
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles = [(t0, "61000", "62000")]  # low above high
    s.clock.now = t0 + timedelta(minutes=2)
    with pytest.raises(TradingError, match="fehlerhaft"):
        s.desk._market.candles("BTC/USDT", t0)


def test_37_10_an_oversized_export_is_refused_never_cut(setup: Any) -> None:  # noqa: F811
    with pytest.raises(TradingError, match="zu groß"):
        setup.desk.import_trade_desk(json.dumps([{}] * (MAX_IMPORT + 1)))


def test_37_18_an_unreadable_row_never_deletes_its_position(tmp_path: Any) -> None:
    w = World(tmp_path)
    w.mirror(trade())
    w.mirror(trade(stop="-1"))  # the same trade, unreadable this time: it stays as it was
    assert w.row()["state"] == "open" and w.row()["stop"] == "95"
    w.mirror(trade(id=5))  # a row without a readable id could be any trade: nothing is deleted
    assert w.row() is not None
    w.mirror()  # really gone from the PC's list
    assert w.row() is None


def test_37_04_r1_a_loss_inside_the_fill_minute_never_cancels_the_fill(setup: Any) -> None:  # noqa: F811
    """Codex r1: which came first inside one candle is unknown — the fill is judged at the candle's start."""
    s = setup
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.clock.now = t0
    waiting = s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner")
    _loss(s, t0 + timedelta(seconds=50))
    s.feed.candles = [(t0, "62100", "61900")]
    s.clock.now = t0 + timedelta(minutes=2)
    s.desk.watch()
    assert [t.id for t in s.desk.open_trades()] == [waiting.id]


def test_37_04_r1_a_fill_waits_until_every_other_trade_is_walked_to_it(setup: Any) -> None:  # noqa: F811
    s = setup
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.clock.now = t0
    waiting = s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner")
    with s.desk._db.transaction() as conn:  # another live trade, not walked past 10:00
        conn.execute(
            "INSERT INTO paper_trades (id, symbol, side, qty, entry, stop, risk, fee, opened_at,"
            " checked_until, state, source, quotes) VALUES ('other', 'ETH/USDT', 'long', '1', '100', '90',"
            " '10', '0', ?, ?, 'open', 'noah', '[]')",
            ("2026-10-06T10:00:00.000Z", "2026-10-06T10:00:00.000Z"),
        )
    s.feed.candles = [(t0 + timedelta(minutes=k), "62100", "62050") for k in range(3)]
    s.feed.candles += [(t0 + timedelta(minutes=3), "62100", "61900")]
    s.clock.now = t0 + timedelta(minutes=5)
    assert s.desk._reconcile(waiting) == ("unclear", None)
    row = s.desk._db.query("SELECT state, checked_until FROM paper_trades WHERE id=?", (waiting.id,))[0]
    assert row["state"] == "pending" and from_wire(row["checked_until"]) == t0 + timedelta(minutes=3)


def test_37_10_r1_two_equal_trades_in_one_export_are_two_trades(setup: Any) -> None:  # noqa: F811
    same = {"datetime": "2026-09-01T10:00", "asset": "BTC", "direction": "Long", "entry": 100, "stop": 99,
            "resultR": -1, "status": "closed"}  # fmt: skip
    assert setup.desk.import_trade_desk(json.dumps([{**same, "id": 1}, {**same, "id": 2}])) == (2, 0)
    # the same trade re-exported later under a new id is not counted again
    assert setup.desk.import_trade_desk(json.dumps([{**same, "id": 3}])) == (0, 1)


def test_37_18_r1_an_empty_id_never_lets_the_list_delete(tmp_path: Any) -> None:
    w = World(tmp_path)
    w.mirror(trade())
    w.mirror(trade(id=""))
    assert w.row() is not None


def _loss(s: Any, at: Any) -> None:
    with s.desk._db.transaction() as conn:
        conn.execute(
            "INSERT INTO paper_trades (id, symbol, side, qty, entry, stop, risk, fee, opened_at,"
            " checked_until, state, source, quotes, pnl, result_r, closed_at) VALUES ('loss2', 'ETH/USDT',"
            " 'long', '1', '1', '0.5', '1', '0', ?, '', 'closed', 'noah', '[]', '-1000', '-1', ?)",
            (to_wire(at - timedelta(hours=1)), to_wire(at)),
        )
