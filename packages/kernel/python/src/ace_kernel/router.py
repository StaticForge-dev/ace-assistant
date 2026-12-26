"""Model router (PLAN §7, ADR 0002): first allowed provider per stage, fail-closed.

A provider is usable only if providers.yaml lists it, its review date has not passed, it may run
on this host, and it is allowed for the data class. The data class is never taken on trust: the
router uses the strictest of the declared class and what the context's provenance says (mail →
sensitive), so a mislabelled call cannot leak to a free model. Sensitive work on the core has no
provider at all (G2) and must be deferred to the desktop queue.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .clock import Clock, system_clock
from .config import DATA_CLASSES, Candidate, ProvidersConfig
from .taint import ExecContext, strictest_class

#: Privat-Modus („nur über dein Claude-Abo“, local STT/voice): only these provider kinds, never an API
PRIVATE_KINDS = frozenset({"subscription_cli", "local"})


class NoProviderError(RuntimeError):
    pass


class DeferToDesktop(RuntimeError):
    """Sensitive work on the core: queue it as a desktop job (ADR 0002 / G2)."""


@dataclass(frozen=True)
class Route:
    stage: str
    provider: str
    model: str
    data_class: str


class Router:
    def __init__(
        self,
        providers: ProvidersConfig,
        models: dict[str, tuple[Candidate, ...]],
        host: str,
        clock: Clock = system_clock,
    ) -> None:
        self._providers = providers
        self._models = models
        self._host = host
        self._clock = clock

    def allowed(self, provider: str, data_class: str) -> bool:
        entry = self._providers.entries.get(provider)
        return (
            entry is not None
            and self._clock().date() <= entry.review_by
            and self._host in entry.hosts
            and data_class in entry.allowed_data_classes
        )

    def route(
        self,
        stage: str,
        data_class: str,
        private_mode: bool = False,
        ctx: ExecContext | None = None,
        available: Callable[[str], bool] | None = None,
    ) -> Route:
        """``available`` can only narrow the choice (e.g. provider has no API key on this PC); it never
        admits a provider that providers.yaml does not allow."""
        if data_class not in DATA_CLASSES:
            raise ValueError(f"unbekannte Datenklasse {data_class!r}")
        effective = strictest_class(data_class, ctx.derived_data_class() if ctx is not None else "public")
        if private_mode:  # Privat-Modus: everything is sensitive (local STT, subscription brain)
            effective = "sensitive"
        for candidate in self._models.get(stage, ()):
            entry = self._providers.entries.get(candidate.provider)
            if private_mode and (entry is None or entry.kind not in PRIVATE_KINDS):
                continue
            if self.allowed(candidate.provider, effective) and (
                available is None or available(candidate.provider)
            ):
                return Route(stage, candidate.provider, candidate.model, effective)
        if effective == "sensitive" and self._host == "core":
            raise DeferToDesktop(
                f"{stage}: sensible Daten nur auf dem PC — Auftrag wartet, bis der PC an ist."
            )
        raise NoProviderError(f"Kein erlaubter Anbieter für {stage} ({effective}) auf {self._host}.")
