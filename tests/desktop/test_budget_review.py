"""Onboarding-Frage nach Ace-Kosten (PLAN §15): Ace ASKS — budget.yaml stays Noah's, never written by Ace."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.budget_review import REVIEW_DAYS, BudgetError, BudgetReview, setup_items
from ace_desktop.hud.apps import HudApps, setup_window
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import budget as budget_tools
from ace_kernel import build_kernel
from ace_kernel.connectors import budget_from_text, monthly_budget
from ace_kernel.db import Database
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 17, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def budget_file(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "budget.yaml"
    path.write_text(
        "version: 1\ncap_eur: 50\nusd_to_eur: 0.9\n"
        "subscriptions:\n  elevenlabs_creator: {usd_per_month: 22}\n" + extra
        + "providers:\n  gemini_free: {monthly_cap_usd: 10}\n",
        "utf-8",
    )  # fmt: skip
    return path


def test_text_and_file_give_the_same_sum() -> None:
    path = CONFIG / "budget.yaml"
    assert budget_from_text(path.read_text("utf-8")) == monthly_budget(path)


def test_the_review_lists_every_position_and_what_is_planned_but_missing(tmp_path: Path) -> None:
    review = BudgetReview(Database(":memory:"), budget_file(tmp_path), Clock()).review()
    assert review.valid and review.ask and review.total_eur == pytest.approx(28.8)
    assert [(n, round(e, 2), k) for n, e, k in review.positions] == [
        ("elevenlabs_creator", 19.8, "Abo"),
        ("gemini_free", 9.0, "Höchstgrenze"),
    ]
    assert len(review.missing) == 2  # VPS + Domain not booked yet
    booked = BudgetReview(
        Database(":memory:"), budget_file(tmp_path, "  hetzner_vps: {eur_per_month: 5}\n")
    ).review()
    assert [m.split()[0] for m in booked.missing] == ["Domain"]


def test_noah_confirms_exactly_the_version_he_saw(tmp_path: Path) -> None:
    clock, path = Clock(), budget_file(tmp_path)
    review = BudgetReview(Database(tmp_path / "d.db"), path, clock)
    shown = review.review().sha256[:16]
    path.write_text(
        path.read_text("utf-8").replace("cap_eur: 50", "cap_eur: 60"), "utf-8"
    )  # changed meanwhile
    with pytest.raises(BudgetError, match="geändert"):
        review.confirm(shown)
    shown = review.review().sha256[:16]
    with pytest.raises(BudgetError):
        review.confirm(shown[:8])  # too short to name a version
    assert "bestätigt" in review.confirm(shown)
    assert review.review().ask is False
    clock.now += timedelta(days=REVIEW_DAYS + 1)
    assert review.review().ask is True  # a month later Ace asks again
    clock.now -= timedelta(days=REVIEW_DAYS + 1)
    path.write_text(path.read_text("utf-8") + "\n# neuer Kommentar\n", "utf-8")
    assert review.review().ask is True  # any change → asked again


def test_a_broken_file_is_said_and_cannot_be_confirmed(tmp_path: Path) -> None:
    path = tmp_path / "budget.yaml"
    path.write_text("version: 2\n", "utf-8")
    review = BudgetReview(Database(":memory:"), path)
    items, buttons = setup_items(review.review())
    assert items[0]["chip"]["label"] == "Fehler" and buttons == []
    with pytest.raises(BudgetError, match="ungültig"):
        review.confirm(review.review().sha256)
    assert setup_items(BudgetReview(Database(":memory:"), tmp_path / "fehlt.yaml").review())[1] == []


def test_the_setup_window_asks_first_and_validates(tmp_path: Path) -> None:
    review = BudgetReview(Database(":memory:"), budget_file(tmp_path)).review()
    window = setup_window([], setup_items(review))
    Window.model_validate(window)
    assert window["data"]["items"][0]["title"].startswith("Ace-Kosten: 28,80 € von 50,00 €")
    assert window["actions"][0]["id"] == f"budget_ok:{review.sha256[:16]}"
    assert setup_window([])["actions"] == [{"id": "refresh", "label_de": "Aktualisieren"}]


class Hub:
    connected = True

    def __init__(self) -> None:
        from ace_desktop.hud.hub import HudHub

        self.sent: list[dict[str, Any]] = []
        self._real = HudHub()

    async def broadcast(self, message: dict[str, Any]) -> None:
        self.sent.append(message)
        self._real._remember_buttons(message)  # noqa: SLF001

    def issued(self, window_id: str, action_id: str) -> bool:
        return self._real.issued(window_id, action_id)


def test_the_button_confirms_through_the_kernel_and_budget_yaml_stays_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    path = budget_file(tmp_path / "config")
    before = path.read_bytes()
    monkeypatch.setenv("ACE_ROOT", str(tmp_path))
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="bud",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    budget_tools.register(kernel.registry, ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch,
                          data_dir=tmp_path / "data", config_dir=tmp_path / "config"))  # fmt: skip
    hub = Hub()
    apps = HudApps(kernel, hub, checks=lambda: [])
    assert asyncio.run(apps.open("setup"))
    button = hub.sent[-1]["payload"]["actions"][0]["id"]
    assert not asyncio.run(apps.action("app-setup", "budget_ok:0000000000000000"))  # never issued
    assert asyncio.run(apps.action("app-setup", button))
    after = hub.sent[-1]["payload"]
    costs = next(i for i in after["data"]["items"] if i.get("id") == "budget-0")  # the guide comes first
    assert costs["chip"]["label"] == "bestätigt"
    assert [a["id"] for a in after["actions"]] == ["refresh"]  # asked no more
    assert path.read_bytes() == before
    assert kernel.policy.is_protected(str(CONFIG / "budget.yaml"))
    assert any(e["kind"].startswith("tool") and "budget.confirm" in str(e) for e in kernel.audit.recent(20))


def test_what_the_payment_gate_refuses_is_never_confirmable(tmp_path: Path) -> None:
    """Codex round 1: invalid UTF-8 (even in a comment) makes monthly_budget() refuse — so does the review."""
    path = budget_file(tmp_path)
    path.write_bytes(path.read_bytes() + b"# kaputt \xff\n")
    assert not monthly_budget(path).valid
    review = BudgetReview(Database(":memory:"), path).review()
    assert not review.valid and setup_items(review)[1] == []


def test_a_cost_list_too_long_to_show_cannot_be_confirmed(tmp_path: Path) -> None:
    """Codex round 1: never confirm costs Noah did not see."""
    from ace_desktop.budget_review import MAX_POSITIONS

    many = "".join(f"  abo_{i}: {{eur_per_month: 0.5}}\n" for i in range(MAX_POSITIONS + 1))
    review = BudgetReview(Database(":memory:"), budget_file(tmp_path, many)).review()
    items, buttons = setup_items(review)
    assert review.valid and buttons == [] and items[0]["chip"]["label"] == "zu viele"
    fewer = "".join(f"  abo_{i}: {{eur_per_month: 0.5}}\n" for i in range(MAX_POSITIONS - 2))
    fits = BudgetReview(
        Database(":memory:"), budget_file(tmp_path, fewer)
    ).review()  # + 2 = exactly the limit
    shown, buttons = setup_items(fits)
    assert buttons and sum(1 for i in shown if i["title"].startswith("  abo_")) == MAX_POSITIONS - 2
