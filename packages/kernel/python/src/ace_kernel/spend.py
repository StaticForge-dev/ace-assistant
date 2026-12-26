"""What a metered model costs per month, and when to stop using it (config/budget.yaml) — PC and core.

Noah 2026-09-21 enabled Gemini billing to see what it costs. Every answer reports its token usage; the cost is
added to ``data/spend.json`` (per calendar month, UTC). Once a provider's monthly cap is reached, the voice
brain skips it until the next month — the Claude subscription answers instead. Never more than the cap.
Since 2026-11-05 (Noah: pay per use is ok) also the core's Claude API brain (``anthropic_api``, own ledger
on the core); moved here from ``ace_desktop.voice.spend`` so both sides share one rule.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import yaml
from loguru import logger


@dataclass(frozen=True)
class Price:
    input: float  # USD per 1M tokens
    output: float


ALWAYS_METERED = frozenset({"gemini_free", "anthropic_api", "anthropic_api_desktop"})


def _finite(value: object) -> bool:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float (Codex 22 r2)
        return False


MAX_USD = 1e12  # bills above are booked as this; a cap above is refused: a clamped bill still closes (35 r4)
CEILING_MICRO = 10**21  # balances stop at 1e15 $: 1000 clamped refunds above every cap, never an overflow


def _exact(value: float) -> Fraction:
    """A finite float as the decimal it prints as (``0.004`` is 0.004, not 0.00400000000000000008): exact
    arithmetic, no float scaling that could round a cap up or a cost down (Codex 35 r5)."""
    return Fraction(repr(float(value)))


def _micro(amount: float) -> int:
    """Dollars → whole micro-dollars, rounded UP (35.09 r2: a positive cost never books as 0)."""
    if not amount <= MAX_USD:  # inf / NaN / absurd: the most, never an exception mid-booking
        amount = MAX_USD
    return math.ceil(_exact(max(amount, -MAX_USD)) * 1_000_000)


def _stored(balance: float) -> int:
    """A ledger balance in whole micro-dollars (a hand-edited fraction counts up); never clamped (35 r5)."""
    return math.ceil(_exact(balance) * 1_000_000)


def _money(value: object) -> float:
    """A price or cap from budget.yaml: a finite number ≥ 0, else ValueError."""
    if not _finite(value) or float(value) < 0:  # type: ignore[arg-type]
        raise ValueError(f"kein gültiger Betrag: {value!r}")
    return float(value)  # type: ignore[arg-type]


class SpendGuard:
    def __init__(
        self,
        budget_file: Path,
        ledger_file: Path,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._ledger = ledger_file
        self._budget_file = budget_file
        self._now = now
        self._caps: dict[str, float] = {}
        self._prices: dict[str, dict[str, Price]] = {}
        self._lock = threading.RLock()  # check + booking are one step for every thread (Codex 22.01)
        try:
            data = yaml.safe_load(budget_file.read_text("utf-8")) if budget_file.exists() else {}
            providers = ((data or {}).get("providers") or {}).items()
        except (OSError, ValueError, yaml.YAMLError, AttributeError) as exc:  # Codex 35.15: fail-closed
            logger.warning(f"budget.yaml unlesbar ({type(exc).__name__}) — alles mit Kosten gesperrt")
            providers = {}.items()
        for provider, entry in providers:
            try:
                cap = _money(entry["monthly_cap_usd"])
                prices = {
                    model: Price(_money(p["input"]), _money(p["output"]))
                    for model, p in (entry.get("prices_usd_per_mtok") or {}).items()
                }
                if cap > MAX_USD:
                    raise ValueError("Deckel")  # a clamped bill must still reach the cap (Codex 35 r4)
                if any(p.input <= 0 or p.output <= 0 for p in prices.values()):
                    raise ValueError("Preis 0")  # never „free“ by a typo (Codex 35.06)
            except (
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
                OverflowError,
            ):  # never „free“ (22.04 r2)
                logger.warning(f"{provider}: Preis/Deckel in budget.yaml unlesbar — gesperrt")
                cap, prices = 0.0, {}
            self._caps[provider] = cap
            self._prices[provider] = prices

    def metered(self, provider: str) -> bool:
        return provider in self._caps

    def _month(self) -> str:
        return self._now().astimezone(UTC).strftime("%Y-%m")

    def _read(self) -> dict[str, Any] | None:
        """The ledger; {} before the first answer, None when it exists but cannot be read (fail-closed)."""
        if not self._ledger.exists():
            return {}
        try:
            data = json.loads(self._ledger.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _amount(self, data: dict[str, Any], provider: str, month: str | None = None) -> float | None:
        """The amount booked in ``month`` (default: this month); 0 when absent, None when malformed (Codex:
        ``null``, ``[]``, a string or a negative number must never read as an empty month)."""
        entry = data.get(month or self._month(), {})
        if not isinstance(entry, dict):
            return None
        value = entry.get(provider, 0.0)
        if not _finite(value) or value < 0:  # also inf / a huge int (Codex 35 r6): broken, fail-closed
            return None
        return float(value)

    def spent(self, provider: str) -> float:
        """This month's spend; a broken ledger counts as the cap used (never a fresh month by accident)."""
        data = self._read()
        amount = None if data is None else self._amount(data, provider)
        return float("inf") if amount is None else amount

    def _add(self, provider: str, micro: int, month: str | None = None) -> float | None:
        """Book ``micro`` micro-dollars in ``month`` (negative: a reservation settled lower), never below 0.
        Whole micro-dollars: a reserve + settle of the same cost nets exactly 0 (no float drift).

        None = the ledger is broken (left untouched) or not writable (disk full, read-only; Codex r2): the
        caller must not spend."""
        month = month or self._month()
        data = self._read()
        current = None if data is None else self._amount(data, provider, month)
        if data is None or current is None:
            logger.warning(f"{provider}: Kostenbuch unlesbar — bleibt gesperrt, nicht überschrieben")
            return None
        entry = data.setdefault(month, {})
        # the stored value in whole micro-dollars (a hand-edited fraction counts up); never below 0
        entry[provider] = min(max(0, _stored(current) + micro), CEILING_MICRO) / 1_000_000
        tmp = None
        try:
            self._ledger.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self._ledger.parent, prefix=".spend-")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._ledger)
            if os.name != "nt":  # Linux (core): the new directory entry is on disk too (Codex 22.03)
                try:  # best effort AFTER the booking took effect: a failure here never reports „not booked“
                    folder = os.open(self._ledger.parent, os.O_RDONLY)  # (else a retry refunds twice, r2)
                    try:
                        os.fsync(folder)
                    finally:
                        os.close(folder)
                except OSError:
                    logger.warning(f"{provider}: Kostenbuch-Ordner nicht synchronisiert")
        except OSError as exc:
            logger.warning(f"{provider}: Kostenbuch nicht schreibbar ({type(exc).__name__}) — nichts bezahlt")
            if tmp is not None:
                try:
                    Path(tmp).unlink(missing_ok=True)
                except OSError:
                    pass  # a read-only disk keeps the temp file; the ledger itself is untouched (Codex r4)
            return None
        return float(entry[provider])

    def worst(self, provider: str, input_tokens: int, output_tokens: int) -> float:
        """The most a request can cost: the highest listed input and output price (the reported model may
        differ from the asked one)."""
        prices = list(self._prices.get(provider, {}).values())
        top_in = max((p.input for p in prices), default=0.0)
        top_out = max((p.output for p in prices), default=0.0)
        return (input_tokens * top_in + output_tokens * top_out) / 1_000_000

    def reserve(self, provider: str, amount: float) -> str | None:
        """Book the worst case BEFORE a paid request (Codex): only if it still fits under the cap and the
        ledger took it; the request may run only on a returned month key. Settle with the real cost in THAT
        month afterwards (Codex r2: a reservation just before midnight UTC) — a request whose bill is unknown
        (timeout, error) keeps the reservation."""
        month = self._month()  # one month for the balance, the cap check and the booking (Codex r3)
        if not _finite(amount) or amount < 0:  # NaN or a negative „reservation“ never books (Codex 22.04)
            return None
        if not self.metered(provider) or not self._open(provider):
            return None
        with self._lock:
            data = self._read()
            booked = None if data is None else self._amount(data, provider, month)
            # the cap holds for what is really booked: whole micro-dollars, rounded up (Codex 35 r3)
            if booked is None or booked + amount > self._caps[provider]:
                return None
            if _stored(booked) + _micro(amount) > math.floor(_exact(self._caps[provider]) * 1_000_000):
                return None
            return month if self._add(provider, _micro(amount), month) is not None else None

    def settle(self, provider: str, reserved: float, actual: float, month: str) -> bool:
        """False = the ledger did not take it (the reservation stays booked: over-, never under-counted)."""
        if not (_finite(reserved) and _finite(actual)) or actual < 0:  # never a fictitious refund (22.04)
            return False
        with self._lock:
            return self._add(provider, _micro(actual) - _micro(reserved), month) is not None

    def allowed(self, provider: str) -> bool:
        """Unmetered providers are free; a metered one only while this month is below its cap — and never in
        Spar-Modus (PLAN §15: budget.yaml over cap_eur, missing or broken → nothing with cost > 0; the
        billed Gemini key counts as metered even when the file is gone, fail-closed)."""
        return self._open(provider) and (
            not self.metered(provider) or self.spent(provider) < self._caps[provider]
        )

    def _open(self, provider: str) -> bool:
        """Every rule but this month's balance: a cap for billed providers, no Spar-Modus, a price list."""
        from ace_kernel.connectors import monthly_budget

        if provider in ALWAYS_METERED and provider not in self._caps:
            return False  # billed but no monthly cap in budget.yaml: never unlimited
        if provider in self._caps and monthly_budget(self._budget_file).spar:
            return False
        if self.metered(provider) and not self._prices.get(provider):
            return False  # no price list: the spend would count 0 and never reach the cap
        return True

    def cost(self, provider: str, model: str, input_tokens: int, output_tokens: int) -> float:
        prices = self._prices.get(provider, {})
        # an unknown model counts at the most expensive known price — never cheaper than reality
        price = prices.get(model) or Price(  # each part at its own maximum (Codex 22.05)
            max((p.input for p in prices.values()), default=0.0),
            max((p.output for p in prices.values()), default=0.0),
        )
        return (input_tokens * price.input + output_tokens * price.output) / 1_000_000

    def record(self, provider: str, model: str, input_tokens: int, output_tokens: int) -> float:
        if not self.metered(provider):
            return 0.0
        amount = self.cost(
            provider, model, max(0, input_tokens), max(0, output_tokens)
        )  # never a refund (r2)
        with self._lock:
            total = self._add(provider, _micro(amount))
        if total is not None and total >= self._caps[provider]:
            logger.warning(
                f"{provider}: Monatsdeckel {self._caps[provider]:.2f} $ erreicht — bis Monatsende Claude-Abo"
            )
        return amount
