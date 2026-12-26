"""Noah 6.12.: a switched-off provider must never show a cap in the setup window ("Obergrenze 36,80 €" for
an API that was off made him think money was spent) — so budget.yaml lists only providers that run."""

from __future__ import annotations

from pathlib import Path

import yaml
from ace_kernel.config import load_providers

CONFIG = Path(__file__).resolve().parents[2] / "config"


def test_every_capped_provider_in_budget_is_switched_on() -> None:
    budget = yaml.safe_load((CONFIG / "budget.yaml").read_text("utf-8"))
    providers = load_providers(CONFIG / "providers.yaml").entries
    off = [
        name for name in (budget.get("providers") or {}) if name not in providers or not providers[name].hosts
    ]
    assert not off, f"in budget.yaml, aber ausgeschaltet (hosts: []): {off} — Posten raus oder einschalten"
