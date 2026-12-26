"""M9b, Codex r2: money errors are told, rejections before any work release the reservation."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest
from ace_desktop.voice import claude_voice
from ace_desktop.voice.brain import BudgetDenied, ProviderRefused, ProviderUnavailable
from ace_kernel.spend import SpendGuard
from test_claude_voice import BUDGET


def _error(status: int, message: str) -> anthropic.APIStatusError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(status, request=request)
    cls = {429: anthropic.RateLimitError, 400: anthropic.BadRequestError}.get(
        status, anthropic.APIStatusError
    )
    return cls(message, response=response, body=None)


class Failing:
    def __init__(self, exc: Exception) -> None:
        self.messages = self
        self._exc = exc

    def stream(self, **_: Any) -> Any:
        raise self._exc


def _run(tmp_path: Path, exc: Exception) -> tuple[type[Exception], float]:
    budget = tmp_path / "budget.yaml"
    budget.write_text(BUDGET, "utf-8")
    guard = SpendGuard(budget, tmp_path / "spend.json")

    async def go() -> None:
        async for _ in claude_voice.stream(
            Failing(exc), model="claude-sonnet-5-5", persona="p", dynamic="", offered=None, spend=guard,
            history=[{"role": "user", "content": "Hallo"}],
            errors=(ProviderUnavailable, ProviderRefused, BudgetDenied),
        ):  # fmt: skip
            pass

    with pytest.raises(Exception) as caught:
        asyncio.run(go())
    return caught.type, guard.spent(claude_voice.PROVIDER)


@pytest.mark.parametrize(
    ("status", "message"),
    [(402, "payment required"), (400, "Your credit balance is too low"), (429, "spend limit reached")],
)
def test_a_money_problem_is_told_and_costs_nothing(tmp_path: Path, status: int, message: str) -> None:
    kind, spent = _run(tmp_path, _error(status, message))
    assert kind is ProviderRefused and spent == 0


def test_a_plain_rate_limit_releases_the_reservation_and_tries_the_next_brain(tmp_path: Path) -> None:
    kind, spent = _run(tmp_path, _error(429, "rate limited"))
    assert kind is ProviderUnavailable and spent == 0


def test_a_server_error_keeps_the_reservation(tmp_path: Path) -> None:
    kind, spent = _run(tmp_path, _error(529, "overloaded"))
    assert kind is ProviderUnavailable and spent > 0  # the bill is unknown: counted, never forgotten
