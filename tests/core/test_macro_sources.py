"""plan-audit 1.101c / PLAN §14 (a guard, said exactly): every address written in the study's modules and in
macro.yaml is on a host of a free source.

Ace has no backfill: the study grows from its own archive (consensus at T-60, official first values, 1-min
candles), and every address it can reach for that is one of these free endpoints (no paid feed, no login;
BLS v2 and BEA need a free key). A new source in any of the modules fails here until added on purpose."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

CORE = Path(__file__).resolve().parents[2] / "apps" / "core" / "src" / "ace_core"
CONFIG = Path(__file__).resolve().parents[2] / "config"
FREE_HOSTS = {
    "nfs.faireconomy.media",  # Forex Factory week feed (consensus, previous)
    "api.bls.gov",  # CPI, NFP, unemployment (v1 without key, v2 free key)
    "apps.bea.gov",  # PCE, GDP (free key)
    "www.federalreserve.gov",  # FOMC statements
    "data-api.binance.vision",  # 1-min candles BTC/ETH/EUR-USDT, public mirror
}
MODULES = (
    "macro.py",
    "official.py",
    "prices.py",
    "macro_radar.py",
    "event_study.py",
    "macro_t0.py",
    "macro_views.py",
)


def test_every_address_of_the_study_is_a_free_source() -> None:
    found = {
        urlsplit(url.replace("\\.", ".")).hostname  # also the escaped dots of a URL pattern
        for name in MODULES
        for url in re.findall(r"https?://[^\s\"'\)]+", (CORE / name).read_text("utf-8"))
    }
    found.add(urlsplit(yaml.safe_load((CONFIG / "macro.yaml").read_text("utf-8"))["url"]).hostname)
    assert found <= FREE_HOSTS, found - FREE_HOSTS
