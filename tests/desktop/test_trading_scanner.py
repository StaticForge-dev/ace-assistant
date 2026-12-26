"""Ace's playbook scanner on the desktop."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core import playbook as pb
from ace_core.setup_lab import parse_rules
from ace_core.trading import TradingConfig, TradingRefused
from ace_desktop.reflex.trading import parse
from ace_desktop.services import ScannerClock
from ace_desktop.trading_view import Scanner
from ace_kernel.clock import to_wire
from ace_kernel.db import Database

NOW = datetime(2026, 10, 6, 10, 5, tzinfo=UTC)  # 12:05 in Berlin — inside the session
SIGNAL = pb.Signal(
    "trend_pullback", "BTC/USDT", NOW.replace(minute=0) - timedelta(hours=1), 100.0, 98.0, 104.0, "Pullback"
)


@dataclass
class Trade:
    id: str


class FakePaper:
    def __init__(self, refuse: str = "") -> None:
        self.orders: list[tuple[Any, str, str]] = []
        self.limits: list[tuple[Any, Any]] = []
        self.holds: list[Any] = []
        self.refuse = refuse

    def open(self, order: Any, *, source: str = "noah", note: str = "") -> Trade:
        if self.refuse:
            raise TradingRefused(self.refuse)
        self.orders.append((order, source, note))
        return Trade(f"t{len(self.orders)}")

    def place_limit(
        self, order: Any, limit: Any, expires: Any, *, source: str, note: str = "", hold: Any = None
    ) -> Trade:
        self.limits.append((limit, expires))
        self.holds.append(hold)
        return self.open(order, source=source, note=note)


def make(tmp_path: Path, *, active: bool, refuse: str = "", monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(
        pb, "scan", lambda symbol, cfg, enabled, **kw: [SIGNAL] if symbol == "BTC/USDT" else []
    )
    monkeypatch.setattr(pb.SignalBook, "resolve", lambda self, *a, **k: 0)
    path = tmp_path / "report.json"
    pb.save_report(
        {"schema": 1, "generated_at": to_wire(NOW - timedelta(days=1)),
         "fingerprint": pb.fingerprint(pb.PlaybookConfig(), TradingConfig()),
         "setups": {"trend_pullback": {"active": active, "name": "Trend-Pullback"}}},
        path,
    )  # fmt: skip
    paper = FakePaper(refuse)
    scanner = Scanner(
        paper,
        lambda: TradingConfig(),
        lambda: pb.PlaybookConfig(),
        pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: NOW),
        path,
        clock=lambda: NOW,
    )
    return scanner, paper


def test_a_passed_setup_opens_a_paper_trade_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, paper = make(tmp_path, active=True, monkeypatch=monkeypatch)
    assert scanner.scan_once(lambda: True) == 1
    order, source, note = paper.orders[0]
    assert source == "scanner" and order.side == "long" and str(order.stop) == "98.00"
    assert note.startswith("trend_pullback")
    limit, expires = paper.limits[0]
    assert str(limit) == "100.00" and expires == NOW.replace(minute=0) + timedelta(hours=1)
    assert paper.holds == [TradingConfig().max_hold]  # the time stop from trading.yaml reaches the order
    assert scanner.scan_once(lambda: True) == 0  # the same candle again: claimed, never a second trade
    assert len(paper.orders) == 1
    assert scanner.book.recent()[0]["outcome"] == "paper"


def test_a_passed_lab_rule_trades_paper_through_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = parse_rules(json.dumps({"rules": [{
        "name": "Dip", "why": "", "stop_atr": 1.5, "rr": 2,
        "conditions": [{"a": "close", "op": ">", "b": "ema20"}, {"a": "high", "op": ">", "b": "high_24"}],
    }]}))[0]  # fmt: skip
    found = pb.Signal(rule.setup, "BTC/USDT", SIGNAL.bar_open, 100.0, 98.0, 104.0, "Dip")

    def scan(symbol: str, cfg: Any, enabled: Any, extra: Any = None, **kw: Any) -> list[pb.Signal]:
        assert extra is not None  # the detectors of the passed rules reach the scan
        return [found] if symbol == "BTC/USDT" else []

    class Lab:
        def passed(self, made_under: str) -> list[Any]:
            return [rule]

        def items(self, made_under: str) -> list[dict[str, Any]]:
            return [{"id": "setup-lab"}]

    scanner, paper = make(tmp_path, active=False, monkeypatch=monkeypatch)
    monkeypatch.setattr(pb, "scan", scan)
    scanner.lab = Lab()
    assert scanner.scan_once(lambda: True) == 1
    assert paper.orders[0][1] == "scanner" and paper.orders[0][2].startswith(rule.setup)
    assert any(item["id"] == "setup-lab" for item in scanner.items())
    assert "eigene Regeln" in scanner.spoken()


def test_knowledge_questions_about_trading_go_to_the_brain_not_the_balance() -> None:
    """22.11. live check: „Was steht in meinem Brain über Trading-Setups?“ answered with the paper balance."""
    for text in ("Was steht in meinem Brain über Trading-Setups?", "Was ist ein Trading-Plan?",
                 "Wie funktioniert Trading mit Hebel?"):  # fmt: skip
        assert parse(text) is None, text
    for text in ("Wie läuft das Trading?", "Was ist mit meinen Trades?", "Sind gerade Trades offen?",
                 "Kannst du mal nachschauen, was der Trader macht?"):  # fmt: skip
        assert parse(text).tool == "trading.status", text  # type: ignore[union-attr]


def test_the_sentence_starts_the_setup_research() -> None:
    for text in ("Such neue Setups", "Finde neue Trading-Setups", "Starte den Setup-Forscher"):
        assert parse(text).tool == "trading.research_setups"  # type: ignore[union-attr]


def test_a_setup_without_edge_is_only_observed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, paper = make(tmp_path, active=False, monkeypatch=monkeypatch)
    assert scanner.scan_once(lambda: True) == 0
    assert paper.orders == []
    row = scanner.book.recent()[0]
    assert row["mode"] == "beobachtung" and row["outcome"] == "offen"


def test_the_gate_refusal_is_journaled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, _ = make(tmp_path, active=True, refuse="News-Regel: CPI", monkeypatch=monkeypatch)
    assert scanner.scan_once(lambda: True) == 0
    row = scanner.book.recent()[0]
    assert row["outcome"] == "abgelehnt" and "CPI" in row["note"]


def test_stopped_means_nothing_opens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, paper = make(tmp_path, active=True, monkeypatch=monkeypatch)
    assert scanner.scan_once(lambda: False) == 0 and paper.orders == []


def test_a_stale_report_activates_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, paper = make(tmp_path, active=True, monkeypatch=monkeypatch)
    scanner._clock = lambda: NOW + timedelta(days=10)
    scanner.scan_once(lambda: True)
    assert paper.orders == []
    assert scanner.needs_backtest() is True


def test_a_rule_change_retests_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, _ = make(tmp_path, active=True, monkeypatch=monkeypatch)
    assert scanner.needs_backtest() is False  # fresh report, today's rules
    scanner._trading = lambda: TradingConfig(maker_fee_pct=TradingConfig().maker_fee_pct + 1)
    assert scanner.needs_backtest() is True


def test_outside_the_session_no_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, paper = make(tmp_path, active=True, monkeypatch=monkeypatch)
    scanner._clock = lambda: NOW.replace(hour=20)  # 22:05 Berlin
    assert scanner.scan_once(lambda: True) == 0 and scanner.book.recent() == []


def test_scan_once_per_finished_hour(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, _ = make(tmp_path, active=True, monkeypatch=monkeypatch)
    scanner._clock = lambda: NOW.replace(minute=0, second=30)
    assert scanner.due() is False  # the candle closed less than a minute ago
    scanner._clock = lambda: NOW
    assert scanner.due() is True
    scanner.scan_once(lambda: True)
    assert scanner.due() is False


def test_window_shows_the_playbook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, _ = make(tmp_path, active=False, monkeypatch=monkeypatch)
    scanner.scan_once(lambda: True)
    items = scanner.items()
    assert items[0]["title"].startswith("Aces Playbook: 0 von 3")
    assert any(i["id"] == "setup-trend_pullback" and i["chip"]["label"] == "beobachtet" for i in items)
    assert any(i["id"].startswith("signal-") for i in items)


def test_clock_runs_the_backtest_first_and_tells_the_hud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Fake:
        ran: list[str] = []

        def needs_backtest(self) -> bool:
            return not self.ran

        def run_backtest(self, allowed: Any) -> str:
            self.ran.append("bt")
            return "Backtest fertig"

        def due(self) -> bool:
            return True

        def scan_once(self, allowed: Any) -> int:
            self.ran.append("scan")
            return 0

    class Kill:
        def is_set(self) -> bool:
            return False

    said: list[str] = []

    async def quiet(text: str) -> None:
        said.append(text)

    fake = Fake()
    asyncio.run(ScannerClock(fake, killswitch=Kill(), quiet=quiet).round())
    assert fake.ran == ["bt", "scan"] and said == ["Backtest fertig"]


@pytest.mark.parametrize(
    ("sentence", "tool"),
    [("Wie laufen die Setups?", "trading.show_window"), ("Teste die Setups neu", "trading.backtest"),
     ("Mach den Backtest", "trading.backtest")],
)  # fmt: skip
def test_reflex(sentence: str, tool: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool


def test_a_rule_change_since_the_test_activates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanner, paper = make(tmp_path, active=True, monkeypatch=monkeypatch)
    scanner._playbook = lambda: pb.PlaybookConfig(rr=3.0)
    scanner.scan_once(lambda: True)
    assert paper.orders == [] and scanner.book.recent()[0]["mode"] == "beobachtung"
    assert "Regeln seitdem geändert" in scanner.items()[0]["detail"]


def test_a_pass_withdrawn_during_the_scan_books_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanner, paper = make(tmp_path, active=True, monkeypatch=monkeypatch)
    calls = {"n": 0}
    real = scanner.report

    def report() -> Any:
        calls["n"] += 1
        data = real()
        if calls["n"] > 1 and data:  # a new backtest landed while the candles were fetched
            data["setups"]["trend_pullback"]["active"] = False
        return data

    scanner.report = report  # type: ignore[method-assign]
    assert scanner.scan_once(lambda: True) == 0 and paper.orders == []
    assert scanner.book.recent()[0]["outcome"] == "abgelehnt"


def test_a_signal_from_the_last_hour_expires_at_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanner, paper = make(tmp_path, active=True, monkeypatch=monkeypatch)
    times = iter([NOW, NOW + timedelta(hours=1)])  # the scan starts at 12:05 and books after 13:00
    scanner._clock = lambda: next(times, NOW + timedelta(hours=1))
    assert scanner.scan_once(lambda: True) == 0 and paper.orders == []
    assert "veraltet" in scanner.book.recent()[0]["note"]


def test_rules_changed_during_the_scan_book_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scanner, paper = make(tmp_path, active=True, monkeypatch=monkeypatch)
    configs = iter([pb.PlaybookConfig()])
    scanner._playbook = lambda: next(configs, pb.PlaybookConfig(rr=3.0))
    assert scanner.scan_once(lambda: True) == 0 and paper.orders == []
    assert "Regeln" in scanner.book.recent()[0]["note"]


def test_a_passed_fifteen_minute_rule_is_scanned_every_quarter_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noah 22.11. („ab 15 min“): a passed 15-minute lab rule looks at every finished quarter hour; its limit
    order lives one 15-minute candle; an hour scan is not repeated at the quarters."""
    rule = parse_rules(json.dumps({"rules": [{
        "name": "Kurz", "why": "", "stop_atr": 1.5, "rr": 2, "tf": "15m",
        "conditions": [{"a": "close", "op": ">", "b": "ema20"}, {"a": "high", "op": ">", "b": "high_24"}],
    }]}))[0]  # fmt: skip
    clock = [NOW.replace(minute=16)]  # 10:16 UTC: the 10:00–10:15 candle has just closed
    hourly_scans: list[str] = []

    def scan(symbol: str, cfg: Any, enabled: Any, **kw: Any) -> list[pb.Signal]:
        hourly_scans.append(symbol)
        return []

    def scan_fine(symbol: str, cfg: Any, extra: Any, **kw: Any) -> list[pb.Signal]:
        quarter = clock[0].replace(second=0) - timedelta(minutes=clock[0].minute % 15)
        opened = quarter - timedelta(minutes=15)
        return (
            [pb.Signal(rule.setup, symbol, opened, 100.0, 98.0, 104.0, "Kurz")]
            if symbol == "BTC/USDT"
            else []
        )

    class Lab:
        def passed(self, made_under: str) -> list[Any]:
            return [rule]

    scanner, paper = make(tmp_path, active=False, monkeypatch=monkeypatch)
    monkeypatch.setattr(pb, "scan", scan)
    monkeypatch.setattr(pb, "scan_fine", scan_fine)
    scanner.lab = Lab()
    scanner._clock = lambda: clock[0]  # type: ignore[method-assign]
    assert rule.fine and scanner.due()
    assert scanner.scan_once(lambda: True) == 1
    limit, expires = paper.limits[0]
    assert str(limit) == "100.00" and expires == NOW.replace(minute=30)  # closed 10:15 + one 15-min candle
    assert len(hourly_scans) == len(TradingConfig().allowlist) and not scanner.due()
    clock[0] = NOW.replace(minute=31)
    assert scanner.due() and scanner.scan_once(lambda: True) == 1
    assert len(hourly_scans) == len(TradingConfig().allowlist)  # the hour was scanned already
    clock[0] = NOW.replace(minute=30, second=30)
    scanner._fine_scanned = None
    assert not scanner.due()  # never inside the first minute after the close


def test_an_hour_catch_up_never_uses_up_a_quarter_before_it_is_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 22.11.: at 10:15:20 the hour round may run, the 10:15 quarter only from 10:16."""
    rule = parse_rules(json.dumps({"rules": [{
        "name": "Kurz", "why": "", "stop_atr": 1.5, "rr": 2, "tf": "15m",
        "conditions": [{"a": "close", "op": ">", "b": "ema20"}, {"a": "high", "op": ">", "b": "high_24"}],
    }]}))[0]  # fmt: skip
    clock = [NOW.replace(minute=15, second=20)]
    quarters: list[datetime] = []

    def scan_fine(symbol: str, cfg: Any, extra: Any, **kw: Any) -> list[pb.Signal]:
        quarters.append(clock[0])
        return []

    class Lab:
        def passed(self, made_under: str) -> list[Any]:
            return [rule]

    scanner, _paper = make(tmp_path, active=False, monkeypatch=monkeypatch)
    monkeypatch.setattr(pb, "scan", lambda *a, **k: [])
    monkeypatch.setattr(pb, "scan_fine", scan_fine)
    scanner.lab = Lab()
    scanner._clock = lambda: clock[0]  # type: ignore[method-assign]
    assert scanner.due()  # the hour has not been looked at yet
    scanner.scan_once(lambda: True)
    assert quarters == [] and not scanner.due()
    clock[0] = NOW.replace(minute=16)
    assert scanner.due() and scanner.scan_once(lambda: True) == 0 and set(quarters) == {clock[0]}
