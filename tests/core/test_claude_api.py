"""The core's Claude API brain: Claude first, Groq as the free fallback, capped spend."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ace_core.claude_api import PROVIDER, ClaudeBrain, ServerBrain
from ace_kernel.config import load_models, load_providers
from ace_kernel.router import Router
from ace_kernel.spend import SpendGuard

CONFIG = Path(__file__).resolve().parents[2] / "config"
PROVIDER_ENTRY = """
  anthropic_api:
    kind: paid_api
    hosts: [core]
    region: US
    data_use: "test"
    source: https://example.invalid
    allowed_data_classes: [public, personal]
    review_by: 2099-01-01
"""
STAGE = """
  server_brain:
    - { provider: anthropic_api, model: claude-opus-5-5 }
    - { provider: groq, model: openai/gpt-oss-120b }
"""
BUDGET = """version: 1
cap_eur: 60
providers:
  anthropic_api:
    monthly_cap_usd: 1
    prices_usd_per_mtok:
      claude-opus-5-5: { input: 4.00, output: 20.00 }
"""


def router(tmp_path: Path, *, with_stage: bool = True) -> Router:
    providers = tmp_path / "providers.yaml"
    import re

    real = re.sub(r"\n  anthropic_api:\n(?:    .*\n)+", "\n", (CONFIG / "providers.yaml").read_text("utf-8"))
    providers.write_text(real.replace("\nproviders:\n", "\nproviders:" + PROVIDER_ENTRY, 1), "utf-8")
    models = tmp_path / "models.yaml"
    text = re.sub(r"\n  server_brain:.*\n(?:    - .*\n)+", "\n", (CONFIG / "models.yaml").read_text("utf-8"))
    models.write_text(text.replace("\nstages:\n", "\nstages:" + STAGE, 1) if with_stage else text, "utf-8")
    return Router(load_providers(providers), load_models(models), host="core")


class Client:
    """Stands in for AsyncAnthropic: records each request, answers with ``reply`` or raises ``error``."""

    def __init__(self, reply: Any = None, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reply = reply
        self.error = error
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.reply


def reply(text: str = "Klar, mach ich.", *, stop: str = "end_turn", out: int = 100) -> Any:
    return SimpleNamespace(
        model="claude-opus-5-5",
        stop_reason=stop,
        usage=SimpleNamespace(input_tokens=500, output_tokens=out),
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
    )


def brain(tmp_path: Path, client: Client, **kw: Any) -> tuple[ClaudeBrain, SpendGuard]:
    (tmp_path / "budget.yaml").write_text(BUDGET, "utf-8")
    spend = SpendGuard(tmp_path / "budget.yaml", tmp_path / "spend.json")
    clock = lambda: datetime(2026, 11, 5, 19, 0, tzinfo=UTC)  # noqa: E731
    return ClaudeBrain(
        "sk-test", spend=spend, router=router(tmp_path, **kw), client=client, clock=clock
    ), spend


def test_claude_answers_and_the_spend_is_booked(tmp_path: Path) -> None:
    client = Client(reply())
    claude, spend = brain(tmp_path, client)
    assert asyncio.run(claude.answer("Was steht heute an?")) == "Klar, mach ich."
    call = client.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["output_config"] == {"effort": "low"}
    assert "fallbacks" not in call and "betas" not in call  # one attempt, one bounded bill (Codex 35.07)
    assert call["messages"] == [{"role": "user", "content": "Was steht heute an?"}] and "tools" not in call
    assert spend.spent(PROVIDER) == pytest.approx((500 * 4 + 100 * 20) / 1_000_000)


def test_over_the_cap_claude_is_never_asked(tmp_path: Path) -> None:
    client = Client(reply(out=60_000))  # 1.2 $ — over the 1 $ test cap
    claude, _ = brain(tmp_path, client)
    asyncio.run(claude.answer("eins"))
    assert asyncio.run(claude.answer("zwei")) is None and len(client.calls) == 1


def test_a_refusal_is_no_answer_but_still_billed(tmp_path: Path) -> None:
    client = Client(reply("", stop="refusal"))
    claude, spend = brain(tmp_path, client)
    assert asyncio.run(claude.answer("x")) is None and spend.spent(PROVIDER) > 0


def test_an_api_error_never_leaks_the_sentence(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from loguru import logger

    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level="WARNING")
    try:
        claude, _ = brain(tmp_path, Client(error=ConnectionError("Was steht heute an? sk-test")))
        assert asyncio.run(claude.answer("Was steht heute an?")) is None
    finally:
        logger.remove(sink)
    assert seen and not [m for m in seen if "steht heute" in m or "sk-test" in m]


def test_a_stop_before_sending_sends_nothing(tmp_path: Path) -> None:
    client = Client(reply())
    claude, _ = brain(tmp_path, client)
    assert asyncio.run(claude.answer("x", lambda: False)) is None and client.calls == []


def test_without_the_stage_claude_stays_silent(tmp_path: Path) -> None:
    client = Client(reply())
    claude, _ = brain(tmp_path, client, with_stage=False)
    assert asyncio.run(claude.answer("x")) is None and client.calls == []


class Groq:
    def __init__(self) -> None:
        self.asked: list[str] = []

    def public(self, provider: str, data_class: str) -> bool:
        return data_class == "public"

    async def answer(self, text: str, allowed: Any = None, *, context: str = "", long: bool = False) -> str:
        self.asked.append(text)
        return "Groq sagt hallo."

    async def research(self, query: str, allowed: Any = None) -> str:
        return "Recherche über Groq"


def test_the_server_brain_falls_back_to_groq(tmp_path: Path) -> None:
    groq = Groq()
    claude, _ = brain(tmp_path, Client(error=TimeoutError()))
    server = ServerBrain(claude, groq)
    assert asyncio.run(server.answer("hallo")) == "Groq sagt hallo." and groq.asked == ["hallo"]
    assert asyncio.run(server.research("wetter")) == "Recherche über Groq"
    assert server.public("groq", "public") and not server.public("groq", "personal")


def test_when_claude_answers_groq_is_not_asked(tmp_path: Path) -> None:
    groq = Groq()
    claude, _ = brain(tmp_path, Client(reply()))
    assert asyncio.run(ServerBrain(claude, groq).answer("hallo")) == "Klar, mach ich." and groq.asked == []


def test_the_real_config_keeps_the_desktop_on_its_own_brain() -> None:
    """The API provider may never reach the PC (ADR 0002: the PC uses the subscription CLI)."""
    providers = load_providers(CONFIG / "providers.yaml")
    entry = providers.entries.get(PROVIDER)
    assert entry is None or set(entry.hosts) <= {"core"}


def test_the_real_server_key_never_takes_sensitive_and_has_a_cap(tmp_path: Path) -> None:
    """6.16 (PLAN §2 B2): the live config: core only, public/personal, never ``sensitive``; a USD cap."""
    import yaml

    providers = load_providers(CONFIG / "providers.yaml")
    entry = providers.entries[PROVIDER]
    assert set(entry.hosts) <= {"core"}
    assert set(entry.allowed_data_classes) <= {"public", "personal"}
    real = Router(providers, load_models(CONFIG / "models.yaml"), host="core")
    assert not real.allowed(PROVIDER, "sensitive")
    budget = yaml.safe_load((CONFIG / "budget.yaml").read_text("utf-8"))
    cap = (budget.get("providers") or {}).get(PROVIDER)
    if cap is None:
        from ace_kernel.spend import SpendGuard

        assert not SpendGuard(CONFIG / "budget.yaml", tmp_path / "ledger.json").allowed(PROVIDER)
    else:
        assert 0 < float(cap["monthly_cap_usd"]) <= 8


def test_a_timeout_keeps_the_worst_case_booked(tmp_path: Path) -> None:
    claude, spend = brain(tmp_path, Client(error=TimeoutError()))
    assert asyncio.run(claude.answer("hallo")) is None
    assert spend.spent(PROVIDER) >= 2048 * 20 / 1_000_000  # the bill is unknown: never counted as 0


def test_a_request_that_could_cross_the_cap_is_never_sent(tmp_path: Path) -> None:
    client = Client(reply())
    claude, spend = brain(tmp_path, client)
    spend.settle(
        PROVIDER,
        0.0,
        0.99,
        spend._month(),  # noqa: SLF001 — the guard's own month, never a fixed date
    )  # 0.99 of the 1 $ test cap used: the worst case (~4 ct) no longer fits
    assert asyncio.run(claude.answer("hallo")) is None and client.calls == []


def test_the_sdk_never_retries_on_its_own() -> None:
    from ace_kernel.spend import SpendGuard as Guard

    claude = ClaudeBrain("sk-test", spend=Guard(Path("missing.yaml"), Path("missing.json")), router=None)
    assert claude._client.max_retries == 0  # noqa: SLF001 — a resend would skip allowed() and the reservation


def test_a_ledger_failure_lets_groq_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = Client(reply())
    claude, spend = brain(tmp_path, client)
    monkeypatch.setattr(spend, "reserve", lambda provider, amount: None)
    groq = Groq()
    assert asyncio.run(ServerBrain(claude, groq).answer("hallo")) == "Groq sagt hallo." and client.calls == []


def test_a_stop_during_the_reservation_sends_nothing_and_releases_it(tmp_path: Path) -> None:
    client = Client(reply())
    claude, spend = brain(tmp_path, client)
    answers = iter([True, False])  # allowed before the reservation, Not-Aus right after it
    assert asyncio.run(claude.answer("hallo", lambda: next(answers))) is None
    assert client.calls == [] and spend.spent(PROVIDER) == 0.0


def test_noah_24_11_the_server_brain_is_groq_only() -> None:
    real = Router(load_providers(CONFIG / "providers.yaml"), load_models(CONFIG / "models.yaml"), host="core")
    assert not real.allowed(PROVIDER, "personal")
    assert real.route("server_brain", "personal").provider == "groq"
