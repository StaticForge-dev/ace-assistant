"""Codex round 35 (model routing + costs, PLAN §7/§15): the fixes (``docs/plan-audit-gaps-35.md``)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from ace_core.claude_api import PROVIDER, ServerBrain
from ace_core.groq import GroqBrain
from ace_kernel.config import load_models, load_providers
from ace_kernel.router import Router
from ace_kernel.spend import SpendGuard

from .test_claude_api import BUDGET, CONFIG, Client, Groq, brain, reply


def guard(tmp_path: Path, budget: str) -> SpendGuard:
    (tmp_path / "budget.yaml").write_text(budget, "utf-8")
    return SpendGuard(tmp_path / "budget.yaml", tmp_path / "spend.json")


def test_35_06_a_price_of_zero_blocks_the_provider(tmp_path: Path) -> None:
    spend = guard(tmp_path, BUDGET.replace("input: 4.00", "input: 0"))
    assert not spend.allowed(PROVIDER) and spend.reserve(PROVIDER, 0.01) is None


@pytest.mark.parametrize("broken", ["providers: [", "- eins\n- zwei\n", "providers: 5\n"])
def test_35_15_a_broken_budget_file_closes_every_billed_provider(tmp_path: Path, broken: str) -> None:
    spend = guard(tmp_path, broken)  # never raises: the voice server / core must still start
    assert not spend.allowed(PROVIDER) and not spend.allowed("gemini_free")
    assert spend.reserve(PROVIDER, 0.01) is None


@pytest.mark.parametrize("amount", [0.0000001, 0.0000000004, 4e-13, 5e-300])
def test_35_09_a_booking_is_rounded_up_never_down(tmp_path: Path, amount: float) -> None:
    spend = guard(tmp_path, BUDGET)
    assert spend.reserve(PROVIDER, amount) is not None
    assert spend.spent(PROVIDER) == pytest.approx(0.000001)  # nearest rounding booked 0


def test_35_r3_the_cap_holds_for_the_rounded_booking(tmp_path: Path) -> None:
    spend = guard(tmp_path, BUDGET.replace("monthly_cap_usd: 1", "monthly_cap_usd: 0.0000015"))
    assert spend.reserve(PROVIDER, 0.0000011) is None  # would book 2 µ$ over a 1.5 µ$ cap
    (tmp_path / "b").mkdir()
    almost = guard(tmp_path / "b", BUDGET.replace("monthly_cap_usd: 1", "monthly_cap_usd: 0.0000019999999"))
    assert almost.reserve(PROVIDER, 0.0000011) is None  # the cap is floored, never rounded up first
    (tmp_path / "c").mkdir()
    edge = guard(
        tmp_path / "c", BUDGET.replace("monthly_cap_usd: 1", "monthly_cap_usd: 0.0000049999999999999996")
    )
    assert edge.reserve(PROVIDER, 0.0000041) is None  # exact: the cap is just under 5 µ$
    assert spend.reserve(PROVIDER, 0.0000009) is not None and spend.spent(PROVIDER) == pytest.approx(0.000001)


def test_35_r3_an_absurd_bill_books_the_most_and_never_crashes(tmp_path: Path) -> None:
    spend = guard(tmp_path, BUDGET)
    month = spend.reserve(PROVIDER, 0.5)
    assert month is not None and spend.settle(PROVIDER, 0.5, 1e303, month)
    assert spend.spent(PROVIDER) >= 1e12 and not spend.allowed(PROVIDER)
    assert spend.reserve(PROVIDER, 0.01) is None and spend.settle(PROVIDER, 0.0, 1.0, month)  # no overflow


def test_35_r5_a_refund_never_reopens_an_exhausted_month(tmp_path: Path) -> None:
    spend = guard(tmp_path, BUDGET)  # caps stay small for real: over 1000 € in all is Spar-Modus
    first, second = spend.reserve(PROVIDER, 0.4), spend.reserve(PROVIDER, 0.4)
    assert first is not None and second is not None
    assert spend.settle(PROVIDER, 0.4, 1e303, first) and spend.settle(PROVIDER, 0.4, 0.0, second)
    assert spend.spent(PROVIDER) > 1e11
    assert not spend.allowed(PROVIDER)


def test_35_r4_a_cap_above_the_most_a_bill_books_is_refused(tmp_path: Path) -> None:
    spend = guard(tmp_path, BUDGET.replace("monthly_cap_usd: 1", "monthly_cap_usd: 2.0e+12"))
    assert not spend.allowed(PROVIDER) and spend.reserve(PROVIDER, 0.01) is None


def test_35_09_reserve_and_settle_of_the_same_cost_net_exactly(tmp_path: Path) -> None:
    spend = guard(tmp_path, BUDGET)
    for worst, actual in [(0.0045, 0.004), (0.1, 0.1), (0.3, 0.1 + 0.2), (0.0000004, 0.0)]:
        month = spend.reserve(PROVIDER, worst)
        assert month is not None and spend.settle(PROVIDER, worst, actual, month)
    assert spend.spent(PROVIDER) == pytest.approx(0.004 + 0.1 + 0.3, abs=2e-6)  # no 1 µ$ drift per call


@pytest.mark.parametrize(
    "usage",
    [
        SimpleNamespace(input_tokens=500),
        SimpleNamespace(input_tokens=500, output_tokens=None),
        SimpleNamespace(input_tokens=True, output_tokens=100),
        SimpleNamespace(input_tokens=500, output_tokens=-1),
        None,
    ],
)
def test_35_08_an_incomplete_bill_keeps_the_whole_reservation(tmp_path: Path, usage: object) -> None:
    answer = reply()
    answer.usage = usage
    claude, spend = brain(tmp_path, Client(answer))
    asyncio.run(claude.answer("Was steht heute an?"))
    assert spend.spent(PROVIDER) > (500 * 4 + 100 * 20) / 1_000_000  # the worst case, not a cheap guess


def test_35_12_a_switched_off_claude_neither_answers_nor_vetoes(tmp_path: Path) -> None:
    claude, _ = brain(tmp_path, Client(reply()), with_stage=False)
    assert ServerBrain(claude, Groq()).public("groq", "public")
    assert not ServerBrain(claude, None).public("groq", "public")  # nobody answers: nothing goes out


def test_35_13_groq_on_the_core_uses_its_own_stage(tmp_path: Path) -> None:
    import re

    models = tmp_path / "models.yaml"
    text = re.sub(r"\n  server_brain:.*\n(?:    - .*\n)+", "\n", (CONFIG / "models.yaml").read_text("utf-8"))
    stage = "\n  server_brain:\n    - { provider: groq, model: only-on-the-server }\n"
    models.write_text(text.replace("\nstages:\n", "\nstages:" + stage, 1), "utf-8")
    route = Router(load_providers(CONFIG / "providers.yaml"), load_models(models), host="core")
    assert GroqBrain("k", router=route).model() == "only-on-the-server"
    models.write_text(text, "utf-8")  # no server stage at all: Groq on the core answers nothing
    route = Router(load_providers(CONFIG / "providers.yaml"), load_models(models), host="core")
    assert GroqBrain("k", router=route).model() is None


@pytest.mark.parametrize("balance", ["1e309", "1" + "0" * 400])
def test_35_r6_an_infinite_ledger_balance_fails_closed(tmp_path: Path, balance: str) -> None:
    spend = guard(tmp_path, BUDGET)
    month = spend.reserve(PROVIDER, 0.01)
    assert month is not None
    (tmp_path / "spend.json").write_text(f'{{"{month}": {{"{PROVIDER}": {balance}}}}}', "utf-8")
    assert not spend.allowed(PROVIDER) and spend.reserve(PROVIDER, 0.01) is None
    assert not spend.settle(PROVIDER, 0.01, 0.0, month)  # no crash, ledger left as it is


def test_35_01_noah_3_12_no_billed_gemini_in_any_stage() -> None:
    """Noah 2026-12-03: „Gemini raus“ — subscription and free providers only, never a billed fallback."""
    stages = load_models(CONFIG / "models.yaml")
    assert not [name for name, route in stages.items() for c in route if c.provider == "gemini_free"]
