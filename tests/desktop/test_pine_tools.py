"""PLAN §3/§14: Pine scripts for TradingView — a proposal on the clipboard, prices never spoken."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import assistant
from ace_desktop.reflex.fastpath import ToolCall, match
from ace_desktop.tools import ToolEnv, pine
from ace_kernel import build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="pine",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    board: list[str] = []
    env = ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path,
                  clock=lambda: datetime(2026, 10, 31, 12, 5, tzinfo=UTC))  # fmt: skip
    pine.register(kernel.registry, env, writer=board.append)
    monkeypatch.setattr("ace_desktop.keys.secret_values", lambda: ["geheim-schluessel-1234"])

    class S:
        pass

    s = S()
    s.kernel, s.board = kernel, board  # type: ignore[attr-defined]
    return s


def noah() -> ExecContext:
    ctx = ExecContext(actor="noah", correlation_id=uuid.uuid4().hex, live=True)
    ctx.add_provenance("noah")
    return ctx


def trade(setup: Any, entry: str = "100", stop: str = "90", target: str = "120", reason: str = "") -> Any:
    args = {"entry": entry, "stop": stop, "target": target, "reason": reason}
    return setup.kernel.executor.execute("pine.mark_trade", args, noah())


def test_yesterday_draws_the_closed_daily_candle(setup: Any) -> None:
    out = setup.kernel.executor.execute("pine.mark_yesterday", {}, noah())
    assert out.ok and "[high[1], low[1]]" in setup.board[0] and "31.10.2026 12:05" in setup.board[0]


def test_trade_script_holds_the_prices_but_the_answer_does_not(setup: Any) -> None:
    out = trade(setup, "4430,5", "4420", "4460,25", "sauberer Pullback")
    script = setup.board[0]
    assert out.ok and "input.float(4430.5," in script and "input.float(4460.25," in script
    assert '"LONG   CRV "' in script and "// sauberer Pullback" in script and "VORSCHLAG" in script
    assert not any(price in str(out.result) for price in ("4430", "4420", "4460"))


def test_short_idea(setup: Any) -> None:
    assert trade(setup, "100", "110", "80").ok and '"SHORT   CRV "' in setup.board[0]


def test_a_crv_below_noahs_rule_stays_off_the_clipboard(setup: Any) -> None:
    assert not trade(setup, "100", "90", "114").ok and setup.board == []
    assert trade(setup, "100", "90", "115").ok and len(setup.board) == 1  # exactly 1.5 is allowed


def test_a_named_side_must_fit_the_prices(setup: Any) -> None:
    args = {"entry": "100", "stop": "90", "target": "120"}
    assert not setup.kernel.executor.execute("pine.mark_trade", {**args, "side": "short"}, noah()).ok
    assert not setup.kernel.executor.execute("pine.mark_trade", {**args, "side": "seitwärts"}, noah()).ok
    assert setup.board == []
    assert setup.kernel.executor.execute("pine.mark_trade", {**args, "side": "Long"}, noah()).ok


@pytest.mark.parametrize(
    ("entry", "stop", "target"),
    [("100", "110", "120"), ("100", "90", "80"), ("100", "100", "120"), ("100", "90", "100"),
     ("nan", "90", "120"), ("100", "inf", "120"), ("-1", "-2", "5"), ("hundert", "90", "120")],
)  # fmt: skip
def test_a_wrong_idea_is_refused_and_nothing_lands_on_the_clipboard(
    setup: Any, entry: str, stop: str, target: str
) -> None:
    assert not trade(setup, entry, stop, target).ok and setup.board == []


def test_the_reason_stays_one_comment_line_without_keys(setup: Any) -> None:
    trade(setup, reason="a\nplot(1) plot(2)\x85plot(3)\x07 geheim-schluessel-1234 " + "x" * 300)
    lines = setup.board[0].splitlines()
    reason = next(line for line in lines[2:] if line.startswith("// a "))
    assert "geheim" not in setup.board[0] and len(reason) <= 3 + pine.MAX_REASON
    assert not any(line.startswith("plot(1)") or line.startswith("plot(2)") for line in lines)


def test_the_kill_switch_stops_it(setup: Any) -> None:
    setup.kernel.killswitch.trigger("test")
    try:
        assert not trade(setup).ok and setup.board == []
        assert not setup.kernel.executor.execute("pine.mark_yesterday", {}, noah()).ok
    finally:
        setup.kernel.killswitch.clear("noah")


@pytest.mark.parametrize(
    "sentence",
    ["Zeichne das Vortageshoch und -tief", "Zeichne Vortageshoch und Vortagestief", "Ace, zeichne den Vortag",
     "Markiere Hoch und Tief von gestern", "Zeichne gestern Hoch und Tief"],
)  # fmt: skip
def test_reflex_yesterday(sentence: str) -> None:
    assert match(sentence, assistant.load_targets()) == (ToolCall("pine.mark_yesterday", {}),)


@pytest.mark.parametrize(
    ("sentence", "args"),
    [("Zeichne Long Einstieg 100 Stop 90 Ziel 120",
      {"entry": "100", "stop": "90", "target": "120", "side": "long"}),
     ("Zeichne Einstieg 100 Stop 110 Ziel 80", {"entry": "100", "stop": "110", "target": "80"}),
     ("Ace, zeichne die Trade-Idee Einstieg 61.000, Stop 60.000, Ziel 64.000,5",
      {"entry": "61000", "stop": "60000", "target": "64000.5"})],
)  # fmt: skip
def test_reflex_trade(sentence: str, args: dict[str, str]) -> None:
    assert match(sentence, assistant.load_targets()) == (ToolCall("pine.mark_trade", args),)
