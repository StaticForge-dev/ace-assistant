"""Codex round 22 (connector hub + spend, `docs/plan-audit-gaps-22.md`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_kernel.spend import SpendGuard

BUDGET = """version: 1
cap_eur: 60
providers:
  gemini_free:
    monthly_cap_usd: 10
    prices_usd_per_mtok:
      cheap: {input: 5.0, output: 1.0}
      pricey: {input: 1.0, output: 9.0}
"""


def guard(tmp_path: Path, text: str = BUDGET) -> SpendGuard:
    (tmp_path / "budget.yaml").write_text(text, "utf-8")
    return SpendGuard(tmp_path / "budget.yaml", tmp_path / "spend.json")


def test_an_unknown_model_counts_at_the_highest_input_and_output_price(tmp_path: Path) -> None:
    """22.05: the most expensive output price alone undercounted a model with a dearer input."""
    assert guard(tmp_path).cost("gemini_free", "neu", 1_000_000, 1_000_000) == pytest.approx(5.0 + 9.0)


@pytest.mark.parametrize("bad", ["nan", "-1", "x"])
def test_a_broken_or_negative_price_blocks_the_provider(tmp_path: Path, bad: str) -> None:
    """22.04: a negative or NaN price would lower the spend — the provider is blocked instead."""
    spend = guard(tmp_path, BUDGET.replace("input: 5.0", f"input: {bad}"))
    assert not spend.allowed("gemini_free") and spend.reserve("gemini_free", 0.5) is None


def test_reservations_must_be_finite_and_positive(tmp_path: Path) -> None:
    """22.04: NaN passed the cap comparison, a negative amount freed budget."""
    spend = guard(tmp_path)
    assert spend.reserve("gemini_free", float("nan")) is None
    assert spend.reserve("gemini_free", -5.0) is None
    month = spend.reserve("gemini_free", 2.0)
    assert month is not None
    assert not spend.settle("gemini_free", 2.0, float("nan"), month)
    assert spend.spent("gemini_free") == pytest.approx(2.0)  # nothing refunded by a broken bill


def test_connector_probes_never_get_a_paid_api_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """22.07: ANTHROPIC_API_KEY in the environment would switch the subscription CLI to per-token billing."""
    from ace_desktop.connectors.probe import run_env

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    env = run_env()
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDE_CODE_USE_BEDROCK" not in env
    assert env["ENABLE_TOOL_SEARCH"] == "true"


def test_r2_negative_tokens_never_refund_and_odd_lines_block(tmp_path: Path) -> None:
    """22 r2: negative tokens subtracted; a list of prices or a huge number crashed the guard."""
    spend = guard(tmp_path)
    spend.record("gemini_free", "cheap", 1_000_000, 0)
    spend.record("gemini_free", "cheap", -1_000_000, 0)
    assert spend.spent("gemini_free") == pytest.approx(5.0)
    for odd in ("prices_usd_per_mtok: [1, 2]", "monthly_cap_usd: " + "9" * 400):
        text = (
            BUDGET.replace("prices_usd_per_mtok:", odd + "\n    x:")
            if "prices" in odd
            else BUDGET.replace("monthly_cap_usd: 10", odd)
        )
        assert not guard(tmp_path, text).allowed("gemini_free")
