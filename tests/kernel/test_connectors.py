"""M6i part 1 (PLAN §13b/§15): classified tools only, known prices only, an atomic credit ledger, Spar-Modus,
and no paid call without a fresh signed Core status + reservation."""

from __future__ import annotations

import json
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.credit_ledger import CreditLedger
from ace_kernel.config import load_policy
from ace_kernel.connectors import (
    ConnectorRefused,
    PaidGate,
    PriceBook,
    load_connectors,
    load_manifest,
    load_prices,
    monthly_budget,
    public_key_of,
    sign_status,
)
from ace_kernel.db import Database
from ace_kernel.policy import Policy

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"
KEY = bytes(range(32))  # the Core's private key (Ed25519, test only)
VIDEO = "mcp__claude_ai_Higgsfield__generate_video"
DECK = "mcp__claude_ai_Gamma__generate"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def connectors() -> Any:
    return load_connectors(CONFIG / "connectors.yaml")


def prices(**extra: int) -> PriceBook:
    book = load_prices(CONFIG / "connector_prices.yaml")
    return PriceBook(book.version, book.checked_at, {**book.max_cost, **extra})


def budget_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "budget.yaml"
    path.write_text(text, "utf-8")
    return path


OK_BUDGET = "version: 1\ncap_eur: 30\nusd_to_eur: 0.92\nsubscriptions:\n  x: { usd_per_month: 22 }\n"


def test_unknown_tool_is_blocked_and_classes_map_to_policy(connectors: Any, tmp_path: Path) -> None:
    policy = Policy(load_policy(CONFIG / "policy.yaml"), home=tmp_path, repo_root=REPO)
    assert connectors.tool("mcp__claude_ai_Higgsfield__deploy_website") is None  # not classified = blocked
    assert policy.config.unknown_tool == "blocked"
    rules = {name: policy.rule_for(connectors.tool(name).rule)[0] for name in (
        "mcp__claude_ai_Higgsfield__balance", VIDEO, "mcp__claude_ai_Google_Drive__share_file",
        "mcp__claude_ai_Lovable__deploy_project", "mcp__claude_ai_Higgsfield__cancel_trial_auto_renewal",
    )}  # fmt: skip
    assert list(rules.values()) == ["auto", "auto", "auto", "auto", "blocked"]


def test_only_manifest_ok_connectors_are_offered(connectors: Any, tmp_path: Path) -> None:
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"entries": [
        {"connector": "Gamma", "tool": "mcp__claude_ai_Gamma__get_themes", "ok": True},
        {"connector": "Higgsfield", "tool": "mcp__claude_ai_Higgsfield__balance", "ok": False},
    ]}), "utf-8")  # fmt: skip
    m = load_manifest(manifest)
    assert connectors.allowed_tools("Higgsfield", m) == []  # probe failed → connector off
    gamma = connectors.allowed_tools("Gamma", m)
    assert DECK in gamma and all("*" not in t for t in gamma)
    assert load_manifest(tmp_path / "missing.json").ok_connectors == frozenset()
    assert "mcp__claude_ai_Higgsfield__cancel_trial_auto_renewal" not in connectors.allowed_tools(
        "Higgsfield", load_manifest(manifest).__class__(frozenset(), frozenset({"Higgsfield"}))
    )  # purchase is never offered


def test_unknown_or_stale_price_is_refused() -> None:
    book = prices()
    with pytest.raises(ConnectorRefused, match="Preis unbekannt"):
        book.price(VIDEO, date(2026, 10, 4))  # Higgsfield not priced yet
    assert book.price(DECK, date(2026, 10, 4)) == 1
    with pytest.raises(ConnectorRefused, match="30 Tage"):
        book.price(DECK, date(2026, 11, 10))
    assert load_prices(Path("missing.yaml")).max_cost == {}


def test_spar_modus_from_budget_file(tmp_path: Path) -> None:
    assert not monthly_budget(budget_file(tmp_path, OK_BUDGET)).spar
    over = OK_BUDGET + "  vps: { eur_per_month: 12 }\n"
    assert monthly_budget(budget_file(tmp_path, over)).spar  # 20.24 + 12 > 30
    assert monthly_budget(tmp_path / "nope.yaml").spar  # missing → spar
    assert monthly_budget(budget_file(tmp_path, "- kaputt\n")).spar
    assert monthly_budget(budget_file(tmp_path, "subscriptions:\n  x: {}\n")).spar  # no amount = invalid
    for broken in (
        "{}\n",
        OK_BUDGET + "  minus: { eur_per_month: -50 }\n",
        OK_BUDGET + "  nan: { eur_per_month: .nan }\n",
        OK_BUDGET.replace("cap_eur: 30", "cap_eur: .inf"),
        "version: 1\nproviders:\n  g: {}\n",
        OK_BUDGET + "  f: { eur_per_month: false }\n",
        OK_BUDGET + "  e: { eur_per_month: '' }\n",
        OK_BUDGET + "  l: { usd_per_month: [] }\n",
    ):
        assert monthly_budget(budget_file(tmp_path, broken)).spar, broken  # fmt: skip
    real = monthly_budget(CONFIG / "budget.yaml")
    assert real.valid and real.total_eur <= real.cap_eur


def ledger(
    tmp_path: Path, connectors: Any, budget: str = OK_BUDGET, **extra: int
) -> tuple[CreditLedger, Clock]:
    clock = Clock()
    led = CreditLedger(
        db=Database(tmp_path / "core.db"), connectors=connectors, prices=prices(**extra),
        budget_file=budget_file(tmp_path, budget), key=KEY, clock=clock,
    )  # fmt: skip
    return led, clock


def test_parallel_jobs_never_overrun_the_daily_budget(connectors: Any, tmp_path: Path) -> None:
    led, _ = ledger(tmp_path, connectors, **{VIDEO: 30})  # 100 credits/day → at most 3 videos
    granted, refused = [], []

    def job(n: int) -> None:
        try:
            granted.append(led.reserve(VIDEO, 30, f"job{n}", f"key{n}"))
        except ConnectorRefused:
            refused.append(n)

    threads = [threading.Thread(target=job, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(granted) == 3 and len(refused) == 7 and led.used_today("Higgsfield") == 90


def test_settle_is_idempotent_and_books_the_maximum_without_report(connectors: Any, tmp_path: Path) -> None:
    led, _ = ledger(tmp_path, connectors, **{VIDEO: 30})
    led.reserve(VIDEO, 30, "job", "k1")
    with pytest.raises(ConnectorRefused, match="läuft schon"):
        led.reserve(VIDEO, 30, "job", "k1")  # one key = one dispatch, also while it is still open
    assert led.settle("k1", None) == 30 and led.settle("k1", 5) == 30  # one booking, never twice
    with pytest.raises(ConnectorRefused, match="verbraucht"):
        led.reserve(VIDEO, 30, "job", "k1")  # a settled key never authorizes a second call
    led.reserve(VIDEO, 30, "job", "k2")
    assert led.settle("k2", 2) == 2 and led.used_today("Higgsfield") == 32  # the reported cost counts
    led.reserve(VIDEO, 30, "job", "k3")
    open_key = led.reserve(VIDEO, 30, "job", "k5")
    led.settle("k3", 45)  # provider says more than our ceiling → tool blocked until re-priced
    for key in ("k4", "k5"):
        with pytest.raises(ConnectorRefused, match="höheren Preis"):
            led.reserve(VIDEO, 30, "job", key)  # also an older open key gets nothing more
    assert open_key["key"] == "k5"
    led2, _ = ledger(tmp_path / "b", connectors, **{VIDEO: 30})
    led2.reserve(VIDEO, 30, "job", "r")
    led2.release("r")
    assert led2.used_today("Higgsfield") == 0
    with pytest.raises(ConnectorRefused, match="verbraucht"):
        led2.reserve(VIDEO, 30, "job", "r")  # released = gone, not a free call
    with pytest.raises(ConnectorRefused, match="anderen Aufruf"):
        led2.reserve(VIDEO, 30, "other-job", "r")


def test_ledger_refuses_in_spar_modus_and_for_purchases(connectors: Any, tmp_path: Path) -> None:
    led, _ = ledger(tmp_path, connectors, budget="kaputt: [", **{VIDEO: 30})
    with pytest.raises(ConnectorRefused, match="Spar-Modus"):
        led.reserve(VIDEO, 30, "job", "k")
    assert led.budget_status()["state"] == "spar_modus"
    with pytest.raises(ConnectorRefused):
        led.reserve("mcp__claude_ai_Higgsfield__cancel_trial_auto_renewal", 1, "job", "p")


class Core:
    """The desktop's view of the Core (in-process for the test)."""

    def __init__(self, led: CreditLedger | None, *, stale: bool = False) -> None:
        self.led = led
        self.stale = stale

    def budget_status(self) -> dict[str, Any]:
        assert self.led is not None
        if self.stale:
            return sign_status(KEY, "ok", datetime(2026, 10, 4, 11, 40, tzinfo=UTC))
        return self.led.budget_status()

    def reserve(self, tool: str, cost: int, job: str, key: str) -> dict[str, Any]:
        assert self.led is not None
        return self.led.reserve(tool, cost, job, key)


def test_desktop_gate_needs_a_fresh_signed_status_and_a_reservation(connectors: Any, tmp_path: Path) -> None:
    led, clock = ledger(tmp_path, connectors, **{VIDEO: 30})
    book = prices(**{VIDEO: 30})
    video, balance = connectors.tool(VIDEO), connectors.tool("mcp__claude_ai_Higgsfield__balance")
    pub = public_key_of(KEY)  # the desktop only holds the public key
    gate = PaidGate(key=pub, core=Core(led), prices=book, clock=clock)
    assert gate.admit(balance, "job", "free") is None  # free tools run, Core or not
    assert gate.admit(video, "job", "k1")["tool"] == VIDEO
    for core, reason in (
        (None, "Core nicht erreichbar"),
        (Core(led, stale=True), "älter als 10 Minuten"),
    ):
        with pytest.raises(ConnectorRefused, match=reason):
            PaidGate(key=pub, core=core, prices=book, clock=clock).admit(video, "job", "k2")
    assert PaidGate(key=pub, core=None, prices=book, clock=clock).admit(balance, "job", "f") is None
    forged = PaidGate(key=public_key_of(bytes(32)), core=Core(led), prices=book, clock=clock)
    with pytest.raises(ConnectorRefused, match="ungültig"):
        forged.admit(video, "job", "k3")
    spar_led, _ = ledger(tmp_path / "s", connectors, budget="", **{VIDEO: 30})
    with pytest.raises(ConnectorRefused, match="Spar-Modus"):
        PaidGate(key=pub, core=Core(spar_led), prices=book, clock=clock).admit(video, "job", "k4")
    clock.now += timedelta(days=40)
    with pytest.raises(ConnectorRefused, match="30 Tage"):
        gate.admit(video, "job", "k5")


def test_spar_modus_stops_the_metered_voice_brain_but_not_the_free_ones(tmp_path: Path) -> None:
    from ace_kernel.spend import SpendGuard

    price = "prices_usd_per_mtok: { gemini-2.5-flash: { input: 0.3, output: 2.5 } }"
    good = budget_file(
        tmp_path, OK_BUDGET + f"providers:\n  gemini_free: {{ monthly_cap_usd: 5, {price} }}\n"
    )
    guard = SpendGuard(good, tmp_path / "spend.json")
    assert guard.allowed("gemini_free") and guard.allowed("groq")
    good.write_text(OK_BUDGET + f"providers:\n  gemini_free: {{ monthly_cap_usd: 50, {price} }}\n", "utf-8")
    assert not guard.allowed("gemini_free") and guard.allowed("groq")
    gone = SpendGuard(tmp_path / "missing.yaml", tmp_path / "spend.json")
    assert not gone.allowed("gemini_free") and gone.allowed("groq")  # file gone: billed key still stops
    no_cap = SpendGuard(budget_file(tmp_path, OK_BUDGET), tmp_path / "spend.json")
    assert not no_cap.allowed("gemini_free")  # billed but no cap listed: never unlimited


def test_a_delayed_higher_cost_report_still_counts_and_blocks(connectors: Any, tmp_path: Path) -> None:
    led, _ = ledger(tmp_path, connectors, **{VIDEO: 30})
    led.reserve(VIDEO, 30, "job", "k")
    assert led.settle("k", None) == 30  # nothing reported yet → the maximum
    assert led.settle("k", 20) == 30  # a lower report never lowers the booking
    assert led.settle("k", 45) == 45 and led.settle("k", 45) == 45  # higher: booked once, not added
    assert led.used_today("Higgsfield") == 45
    with pytest.raises(ConnectorRefused, match="höheren Preis"):
        led.reserve(VIDEO, 30, "job", "next")
