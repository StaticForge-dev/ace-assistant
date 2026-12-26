"""Gemini billing: every answer is metered, the monthly cap is never exceeded."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice.brain import VoiceLLM
from ace_desktop.voice.spend import SpendGuard
from ace_kernel.config import load_models, load_providers
from ace_kernel.router import Router
from api_on_config import api_on_config

CONFIG = api_on_config()
BUDGET = """
version: 1
providers:
  gemini_free:
    monthly_cap_usd: 0.01
    prices_usd_per_mtok:
      gemini-2.5-flash: { input: 0.30, output: 2.50 }
"""


def _guard(tmp_path: Path, now: datetime = datetime(2026, 9, 21, tzinfo=UTC)) -> SpendGuard:
    budget = tmp_path / "budget.yaml"
    budget.write_text(BUDGET, "utf-8")
    return SpendGuard(budget, tmp_path / "spend.json", now=lambda: now)


def test_cost_follows_the_price_list(tmp_path: Path) -> None:
    guard = _guard(tmp_path)
    assert guard.cost("gemini_free", "gemini-2.5-flash", 1_000_000, 0) == pytest.approx(0.30)
    assert guard.cost("gemini_free", "gemini-2.5-flash", 0, 1_000_000) == pytest.approx(2.50)
    assert guard.cost("gemini_free", "unbekannt", 0, 1_000_000) == pytest.approx(2.50)  # never cheaper


def test_the_cap_stops_the_provider_until_next_month(tmp_path: Path) -> None:
    guard = _guard(tmp_path)
    assert guard.allowed("gemini_free")
    guard.record("gemini_free", "gemini-2.5-flash", 750, 4_000)  # 0.0102 $ > 0.01 $
    assert not guard.allowed("gemini_free")
    assert guard.allowed("claude_cli")  # not metered
    october = _guard(tmp_path, datetime(2026, 10, 1, tzinfo=UTC))
    assert october.allowed("gemini_free") and october.spent("gemini_free") == 0


def test_the_ledger_survives_a_restart(tmp_path: Path) -> None:
    _guard(tmp_path).record("gemini_free", "gemini-2.5-flash", 1000, 100)
    assert _guard(tmp_path).spent("gemini_free") == pytest.approx(0.00055)


class FakeClaude:
    async def ask(self, text: str) -> AsyncIterator[str]:
        yield "Von Claude."


def _router() -> Router:
    return Router(
        load_providers(CONFIG / "providers.yaml"), load_models(CONFIG / "models.yaml"), host="desktop"
    )


def test_each_gemini_answer_is_metered_and_the_cap_hands_over_to_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def sse(provider: str, url: str, payload: dict, headers: dict) -> AsyncIterator[dict]:
        calls.append(provider)
        yield {"candidates": [{"content": {"parts": [{"text": "Ja."}]}}]}
        yield {"usageMetadata": {"promptTokenCount": 750, "candidatesTokenCount": 4000}}

    monkeypatch.setattr(brain_mod, "_sse", sse)
    guard = _guard(tmp_path)
    key = lambda name: "g" if name == "GEMINI_API_KEY" else None  # noqa: E731
    llm = VoiceLLM(_router(), key=key, soul="p", claude=FakeClaude(), spend=guard)
    messages = [{"role": "user", "content": "Hallo"}]

    async def collect() -> str:
        return "".join([p async for p in llm.stream(messages)])

    assert asyncio.run(collect()) == "Ja."
    assert guard.spent("gemini_free") > 0.01  # usage from Google's own report
    assert asyncio.run(collect()) == "Von Claude."  # cap reached → subscription
    assert calls == ["gemini_free"]


def test_an_interrupted_answer_is_still_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def sse(provider: str, url: str, payload: dict, headers: dict) -> AsyncIterator[dict]:
        yield {"candidates": [{"content": {"parts": [{"text": "Das ist eine lange Antwort"}]}}]}
        await asyncio.sleep(60)

    monkeypatch.setattr(brain_mod, "_sse", sse)
    guard = _guard(tmp_path)
    key = lambda name: "g" if name == "GEMINI_API_KEY" else None  # noqa: E731
    llm = VoiceLLM(_router(), key=key, soul="p" * 900, claude=FakeClaude(), spend=guard)

    async def barge_in() -> Any:
        stream = llm.stream([{"role": "user", "content": "Hallo"}])
        await anext(stream)
        await stream.aclose()

    asyncio.run(barge_in())
    assert guard.spent("gemini_free") > 0  # estimated, never zero


def test_a_cap_without_prices_never_runs(tmp_path: Path) -> None:
    budget = tmp_path / "budget.yaml"
    budget.write_text("version: 1\ncap_eur: 60\nproviders:\n  anthropic_api: {monthly_cap_usd: 8}\n", "utf-8")
    assert not SpendGuard(budget, tmp_path / "spend.json").allowed("anthropic_api")  # would count 0 $


def test_a_broken_ledger_blocks_instead_of_starting_a_fresh_month(tmp_path: Path) -> None:
    guard = _guard(tmp_path)
    (tmp_path / "spend.json").write_text("{kaputt", "utf-8")
    assert guard.spent("gemini_free") == float("inf") and not guard.allowed("gemini_free")
    guard.record("gemini_free", "gemini-2.5-flash", 1000, 1000)
    assert (tmp_path / "spend.json").read_text("utf-8") == "{kaputt"  # never overwritten with a fresh month


def test_the_core_claude_api_is_always_metered(tmp_path: Path) -> None:
    from ace_kernel.spend import ALWAYS_METERED

    assert "anthropic_api" in ALWAYS_METERED
    assert not SpendGuard(tmp_path / "missing.yaml", tmp_path / "spend.json").allowed("anthropic_api")


@pytest.mark.parametrize(
    "month", ["null", "[]", '"x"', '{"gemini_free": "1"}', '{"gemini_free": -3}', '{"gemini_free": true}']
)
def test_a_malformed_month_blocks_and_is_never_rewritten(tmp_path: Path, month: str) -> None:
    guard = _guard(tmp_path)
    raw = '{"2026-09": ' + month + "}"
    (tmp_path / "spend.json").write_text(raw, "utf-8")
    assert not guard.allowed("gemini_free") and not guard.reserve("gemini_free", 0.01)
    guard.record("gemini_free", "gemini-2.5-flash", 1000, 1000)
    assert (tmp_path / "spend.json").read_text("utf-8") == raw


def test_reserve_then_settle_books_the_real_cost(tmp_path: Path) -> None:
    guard = _guard(tmp_path)
    month = guard.reserve("gemini_free", 0.005)
    assert month == "2026-09"
    assert guard.spent("gemini_free") == pytest.approx(0.005)
    guard.settle("gemini_free", 0.005, 0.001, month)
    assert guard.spent("gemini_free") == pytest.approx(0.001)
    guard.settle("gemini_free", 0.005, 0.0, month)
    assert guard.spent("gemini_free") == 0.0  # never below zero
    assert not guard.reserve("gemini_free", 0.02)  # more than the whole 0.01 $ cap: refused


def test_a_reservation_is_settled_in_its_own_month(tmp_path: Path) -> None:
    now = {"t": datetime(2026, 9, 30, 23, 59, 59, tzinfo=UTC)}
    budget = tmp_path / "budget.yaml"
    budget.write_text(BUDGET, "utf-8")
    guard = SpendGuard(budget, tmp_path / "spend.json", now=lambda: now["t"])
    month = guard.reserve("gemini_free", 0.004)
    assert month == "2026-09"
    now["t"] = datetime(2026, 10, 1, 0, 0, 5, tzinfo=UTC)
    assert guard.reserve("gemini_free", 0.003)  # October's own reservation
    guard.settle("gemini_free", 0.004, 0.001, month)  # the September request finished in October
    assert guard.spent("gemini_free") == pytest.approx(0.003)  # October untouched by September's refund


def test_an_unwritable_ledger_means_no_paid_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tempfile as tf

    def full(*a: object, **k: object) -> None:
        raise OSError(28, "No space left on device")

    guard = _guard(tmp_path)
    monkeypatch.setattr(tf, "mkstemp", full)
    assert guard.reserve("gemini_free", 0.001) is None


def test_the_reservation_checks_and_books_one_month(tmp_path: Path) -> None:
    """Codex r3: the cap check may not read December while the booking goes into November."""
    ticks = iter([datetime(2026, 9, 30, 23, 59, 59, tzinfo=UTC)] + [datetime(2026, 10, 1, tzinfo=UTC)] * 20)
    budget = tmp_path / "budget.yaml"
    budget.write_text(BUDGET, "utf-8")
    (tmp_path / "spend.json").write_text('{"2026-09": {"gemini_free": 0.009}}', "utf-8")
    guard = SpendGuard(budget, tmp_path / "spend.json", now=lambda: next(ticks))
    assert (
        guard.reserve("gemini_free", 0.005) is None
    )  # September has 0.001 left, October's emptiness is no excuse
