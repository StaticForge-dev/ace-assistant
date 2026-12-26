"""Claude over the API as the core's brain for Telegram with the PC off (Noah 2026-11-05: pay per use is ok,
"Claude API auf dem Server, wenn es mehr Sinn macht als Groq" — ENTSCHEIDUNGEN).

Same contract as ``GroqBrain.answer``: only Noah's own short sentences (data class ``personal``), no tools, no
history, the model can only talk; what the core answers at all is decided BEFORE in code
(``telegram_answers.py``). ``ServerBrain`` asks Claude first and Groq when Claude says nothing; ``None`` from
both → the message waits for the PC. Web research (``research``) stays with Groq's ``browser_search``.

* Official ``anthropic`` SDK (async). The key comes only from systemd's encrypted credentials
  (``anthropic_api_key``) and lives in the client — never in a URL, a log line or an error text. Errors are
  logged by type and status only, never the sentence, never the answer.
* Money (``ace_kernel.spend.SpendGuard``, ``budget.yaml`` → ``anthropic_api``): before every request the month
  must be below its cap, not in Spar-Modus and the provider must have a price list; every answer's usage is
  recorded (model the API reports, an unknown one at the highest price); no server-side fallback model.
* The model comes from the router (stage ``server_brain`` on host ``core``, fail-closed).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ace_kernel.reminders import BERLIN
from ace_kernel.router import Router
from ace_kernel.spend import SpendGuard
from loguru import logger

from .groq import _WEEKDAY, BRAIN_BLOCK, MAX_ANSWER, MAX_BRAIN_ANSWER, SYSTEM, _clean, core_router

PROVIDER = "anthropic_api"
STAGE = "server_brain"
TIMEOUT_S = 30.0
MAX_TOKENS = 2048  # thinking always runs on the current models and counts as output
MAX_TOKENS_LONG = 4096


def _count(usage: Any, name: str) -> int | None:
    """A real token count, or None (missing, bool, negative): then the bill is incomplete (Codex 35.08)."""
    value = getattr(usage, name, None)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class ClaudeBrain:
    def __init__(
        self,
        key: str,
        *,
        spend: SpendGuard,
        router: Router | None = None,
        client: Any = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if client is None:
            from anthropic import AsyncAnthropic

            # no SDK retries (Codex): a resend would skip the allowed() check and a second reservation
            client = AsyncAnthropic(api_key=key, timeout=TIMEOUT_S, max_retries=0)
        self._client = client
        self._spend = spend
        self._router = router or core_router()
        self._clock = clock or (lambda: datetime.now(UTC))

    def model(self, data_class: str = "personal") -> str | None:
        """The model the router allows on the core right now — None: no Claude answer here."""
        try:
            route = self._router.route(STAGE, data_class, available=lambda p: p == PROVIDER)
        except Exception as exc:  # noqa: BLE001 — NoProviderError / DeferToDesktop: fail-closed
            logger.warning(f"Claude-API auf dem Server nicht erlaubt ({type(exc).__name__})")
            return None
        return route.model if route.provider == PROVIDER else None

    def public(self, provider: str, data_class: str) -> bool:
        return data_class == "public" and self._router.allowed(PROVIDER, data_class)

    def _now(self) -> str:
        local = self._clock().astimezone(BERLIN)
        return f"{_WEEKDAY[local.weekday()]}, {local:%d.%m.%Y %H:%M}"

    async def answer(
        self, text: str, allowed: Callable[[], bool] | None = None, *, context: str = "", long: bool = False
    ) -> str | None:
        """A short German answer, or None (not allowed, over budget, API down, refused, empty) — then Groq."""
        long = long or bool(context)
        model = self.model()
        if model is None or not self._spend.allowed(PROVIDER):
            return None
        system = SYSTEM.format(now=self._now())
        if context:
            system += BRAIN_BLOCK.format(pages=context)
        max_tokens = MAX_TOKENS_LONG if long else MAX_TOKENS
        # worst case booked BEFORE sending (Codex): UTF-8 bytes bound the input tokens, max_tokens the output
        worst = self._spend.worst(PROVIDER, len((system + text).encode("utf-8")), max_tokens)
        if allowed is not None and not allowed():
            return None  # Privat-Modus or a Not-Aus came meanwhile: checked right before sending
        month = self._spend.reserve(PROVIDER, worst)
        if month is None:
            return None  # would not fit under this month's cap, or the ledger could not take it
        if (
            allowed is not None and not allowed()
        ):  # the ledger write took time: ask again right before sending
            self._spend.settle(PROVIDER, worst, 0.0, month)  # nothing was sent: release the reservation
            return None
        try:
            response = await self._client.beta.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": text}],
                output_config={"effort": "low"},  # short chat answers: low effort is enough
            )  # no server-side fallback model: a 2nd billed attempt the reservation would not cover (35.07)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            logger.warning(
                f"Claude-API: {type(exc).__name__}{f' {status}' if status else ''} — Groq antwortet"
            )
            return None  # the bill is unknown (a timeout may still be charged): the reservation stays
        usage = getattr(response, "usage", None)
        tokens_in, tokens_out = _count(usage, "input_tokens"), _count(usage, "output_tokens")
        if tokens_in is not None and tokens_out is not None:
            # billed even when the answer is unusable below: settle to the real cost — only on a complete
            # bill; a missing count keeps the whole reservation (Codex 35.08)
            actual = self._spend.cost(PROVIDER, str(getattr(response, "model", model)), tokens_in, tokens_out)
            self._spend.settle(PROVIDER, worst, actual, month)
        if getattr(response, "stop_reason", None) == "refusal":
            logger.warning("Claude-API lehnt ab — Groq antwortet")
            return None
        parts = [
            block.text
            for block in getattr(response, "content", None) or []
            if getattr(block, "type", None) == "text" and isinstance(getattr(block, "text", None), str)
        ]
        answer = _clean("\n".join(parts), MAX_BRAIN_ANSWER if long else MAX_ANSWER)
        return answer or None


class ServerBrain:
    """Claude first, Groq as the free fallback; research only through Groq (``browser_search``)."""

    def __init__(self, claude: ClaudeBrain, groq: Any = None) -> None:
        self._claude = claude
        self._groq = groq

    def public(self, provider: str, data_class: str) -> bool:
        """Brain pages go to every brain that may answer — so all of them must allow ``public``. A Claude
        switched off (``hosts: []``) answers nothing and vetoes nothing (Codex 35.12)."""
        brains = [b for b in (self._groq,) if b is not None]
        if self._claude.model() is not None:
            brains.append(self._claude)
        return bool(brains) and all(b.public(provider, data_class) for b in brains)

    async def answer(
        self, text: str, allowed: Callable[[], bool] | None = None, *, context: str = "", long: bool = False
    ) -> str | None:
        found = await self._claude.answer(text, allowed, context=context, long=long)
        if found is not None or self._groq is None:
            return found
        if allowed is not None and not allowed():
            return None
        return await self._groq.answer(text, allowed, context=context, long=long)

    async def research(self, query: str, allowed: Callable[[], bool] | None = None) -> str | None:
        return None if self._groq is None else await self._groq.research(query, allowed)
