"""M6c Shopify — desktop (PLAN §12/§14, Build-Plan M6c acceptance):

* a product text change runs autonomously and can be undone
* a price change outside the guardrail → approval; Noah's approval → exactly that price
* the order pipeline runs on a test order
* the brain never gets shop tools; voice/Telegram never carry products, values, customers or amounts
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.shopify import ShopClient, ShopSettings, ShopStore, ShopTransient
from ace_desktop.reflex.shop import parse as parse_shop
from ace_desktop.shop_desk import ShopDesk
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import shop as shop_tools
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from core.shop_fakes import PRODUCT, VARIANT, FakeShop

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def setup(tmp_path: Path) -> Any:
    kernel = build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="shop-test",
        registry=ToolRegistry(),
        home=tmp_path,
    )
    shop = FakeShop.with_trade_desk()
    keys = {"SHOPIFY_ADMIN_TOKEN": "shpat_test"}
    clock = Clock()
    settings = ShopSettings(enabled=True)
    desk = ShopDesk(
        kernel=kernel,
        store=ShopStore(Database(tmp_path / "shop.db"), clock=clock),
        settings=settings,
        keys_get=keys.get,
        clock=clock,
        client=ShopClient(settings, lambda: keys.get("SHOPIFY_ADMIN_TOKEN"), transport=shop),
    )
    env = ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, shop=desk)
    shop_tools.register(kernel.registry, env)

    class Setup:
        pass

    s = Setup()
    s.kernel, s.desk, s.shop, s.keys, s.clock = kernel, desk, shop, keys, clock  # type: ignore[attr-defined]
    return s


def _noah() -> ExecContext:
    """One request of Noah's (voice/Telegram give each sentence its own correlation id)."""
    return ExecContext(actor="noah", live=True, correlation_id=uuid.uuid4().hex)


def _run(s: Any, tool: str, args: dict[str, Any], ctx: ExecContext | None = None) -> Any:
    return s.kernel.executor.execute(tool, args, ctx or _noah())


def _approve(s: Any, outcome: Any, ctx: ExecContext) -> Any:
    request = outcome.approval
    s.kernel.approvals.decide(
        approval_id=request["id"],
        decision="approved",
        decided_by="noah",
        nonce=request["nonce"],
        channel="hud",
    )
    ctx.approval_id = request["id"]
    return s.kernel.executor.execute(request["tool"], outcome.approval_args, ctx)


def _spoken(outcome: Any) -> str:
    return str(outcome.result if outcome.ok else (outcome.error or {}).get("message_de", ""))


# --- acceptance ---------------------------------------------------------------------------------------------


def test_product_text_change_is_autonomous_and_can_be_undone(setup: Any) -> None:
    s = setup
    out = _run(s, "shopify.product_text", {"product_id": PRODUCT, "title": "Trade Desk Pro"})
    assert out.ok and s.shop.products[PRODUCT]["title"] == "Trade Desk Pro"
    assert "Trade Desk" not in _spoken(out)  # the voice never says the product
    change = s.desk.store.last_applied()
    assert change.by == "auto" and change.state == "applied"
    s.clock.now += timedelta(minutes=5)
    undone = _run(s, "shopify.undo", {})
    assert undone.ok and s.shop.products[PRODUCT]["title"] == "Trade Desk"
    assert s.desk.store.change(change.id).state == "undone" and s.desk.store.last_applied() is None
    assert not _run(s, "shopify.undo", {}).ok  # nothing left to undo


def test_price_outside_the_guardrail_needs_approval(setup: Any) -> None:
    s = setup
    inside = _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "14.00"})  # +16.7 %
    assert inside.ok and s.shop.variants[VARIANT]["price"] == "14.00"
    assert "14" not in _spoken(inside) and "12" not in _spoken(inside)
    ctx = _noah()
    outside = _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "5.00"}, ctx)  # −64 %
    assert outside.status == "needs_approval"
    assert outside.approval["risk_text"] == "Preisänderung außerhalb der Leitplanke"
    assert s.shop.variants[VARIANT]["price"] == "14.00"
    done = _approve(s, outside, ctx)
    assert done.ok and s.shop.variants[VARIANT]["price"] == "5.00"
    assert s.desk.store.last_applied().by == "noah"  # recorded from the executor's consumed approval


def test_order_pipeline_runs_on_a_test_order(setup: Any) -> None:
    s = setup
    s.desk.poll()  # first poll: baseline
    assert s.desk.news_for("hud", quiet=True).notices == []
    s.shop.add_order(7, test=True, updated="2026-10-03T12:30:00Z")
    s.desk.poll()
    news = s.desk.news_for("hud", quiet=True)
    (notice,) = news.notices
    assert not notice.loud and "Test-Bestellung" in notice.text
    assert s.desk.news_for("Telegram", quiet=False).notices == []  # a test order is never said out loud
    (order,) = s.desk.store.orders()
    assert order.test and order.stage == "erfasst" and order.customer == "Max Kunde"
    assert s.desk.news_for("hud", quiet=True).notices  # not acknowledged yet → said again
    s.desk.ack("hud", news)
    s.shop.add_order(8, updated="2026-10-03T12:40:00Z")
    s.desk.poll()
    (loud,) = s.desk.news_for("Telegram", quiet=False).notices
    assert loud.loud and "Max" not in loud.text and "24" not in loud.text and "Shop-Fenster" in loud.text
    staged = _run(s, "shopify.order_stage", {"order_name": "#1008", "stage": "briefing"})
    assert staged.ok and "1008" not in _spoken(staged)
    text = json.dumps(s.desk.window(), ensure_ascii=False)
    assert "TEST Bestellung #1007" in text and "Briefing" in text and "Max Kunde" in text
    spoken = s.desk.summary()
    assert "Max" not in spoken and "Position" not in spoken and "eine offene Bestellung" in spoken


# --- guardrails ---------------------------------------------------------------------------------------------


def test_legal_notice_and_active_html_are_blocked_even_with_approval(setup: Any) -> None:
    s = setup
    gone = _run(s, "shopify.product_text", {"product_id": PRODUCT, "description": "<p>Neu.</p>"})
    assert gone.status == "error" and gone.error["code"] == "POLICY_BLOCKED"
    hidden = "<p>Neu.</p><!-- Keine Anlageberatung -->"
    assert _run(s, "shopify.product_text", {"product_id": PRODUCT, "description": hidden}).status == "error"
    script = _run(s, "shopify.product_text", {"product_id": PRODUCT, "description": "<script>x</script>"})
    assert script.status == "error" and script.error["code"] == "POLICY_BLOCKED"
    # the tool checks itself too — also when called as if approved
    with pytest.raises(Exception, match="Hinweis"):
        s.desk.update_text({"product_id": PRODUCT, "description": "<p>Neu.</p>"}, approved=True)
    with pytest.raises(Exception, match="aktives HTML"):
        s.desk.update_text({"product_id": PRODUCT, "description": "<script>x</script>"}, approved=True)
    assert s.shop.calls == []


def test_seo_title_alone_leaves_the_description(setup: Any) -> None:
    s = setup
    s.shop.products[PRODUCT]["seo"]["description"] = "Noah hat das gerade selbst geändert"
    assert _run(s, "shopify.product_text", {"product_id": PRODUCT, "seo_title": "Trade Desk – Journal"}).ok
    assert s.shop.products[PRODUCT]["seo"] == {
        "title": "Trade Desk – Journal",
        "description": "Noah hat das gerade selbst geändert",
    }


def test_discount_limits_and_undo_only_if_unchanged(setup: Any) -> None:
    s = setup
    out = _run(s, "shopify.discount", {"code": "herbst20", "percent": 20, "days": 7})
    assert out.ok and "20" not in _spoken(out)
    (node_id,) = s.shop.discounts
    assert s.shop.discounts[node_id]["code"] == "HERBST20"
    big = _run(s, "shopify.discount", {"code": "HALB", "percent": 50, "days": 7})
    assert big.status == "needs_approval" and big.approval["risk_text"].startswith(
        "Rabatt über der Leitplanke"
    )
    assert _run(s, "shopify.discount", {"code": "LANG", "percent": 10, "days": 90}).status == "needs_approval"
    assert _run(s, "shopify.discount", {"code": "x y", "percent": 10, "days": 7}).status == "error"
    s.shop.discounts[node_id]["percentage"] = 0.25
    s.clock.now += timedelta(minutes=5)
    refused = _run(s, "shopify.undo", {})
    assert refused.status == "error" and "inzwischen" in refused.error["message_de"]
    assert s.shop.discounts[node_id]["status"] == "ACTIVE"
    s.shop.discounts[node_id]["percentage"] = 0.2
    assert _run(s, "shopify.undo", {}).ok and s.shop.discounts[node_id]["status"] == "EXPIRED"


def test_daily_limit_asks_and_counts_per_berlin_day(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    s = setup
    monkeypatch.setitem(
        s.kernel.policy.config.limits, "shopify", {"changes_per_day": 2, "price_change_pct": 30}
    )
    for price in ("12.50", "13.00"):
        assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": price}).ok
    third = _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.50"})
    assert third.status == "needs_approval"
    assert third.approval["risk_text"] == "Tageslimit für Shop-Änderungen erreicht"
    s.clock.now += timedelta(days=1)
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.50"}).ok


def test_undo_through_the_same_guardrails(setup: Any) -> None:
    """Codex: 10 → 7 (−30 %) is fine, but 7 → 10 back is +43 % → approval; the approval names the change."""
    s = setup
    s.shop.variants[VARIANT]["price"] = "10.00"
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "7.00"}).ok
    change = s.desk.store.last_applied()
    ctx = _noah()
    asked = _run(s, "shopify.undo", {"change_id": change.id}, ctx)
    assert asked.status == "needs_approval" and asked.approval["risk_text"].startswith("Preisänderung")
    assert _approve(s, asked, ctx).ok and s.shop.variants[VARIANT]["price"] == "10.00"
    with pytest.raises(Exception, match="bestimmte Änderung"):  # an approval for "the last one" never runs
        s.desk.undo("", approved=True)


def test_undo_never_overwrites_a_later_change_nor_repeats_blindly(setup: Any) -> None:
    s = setup
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.00"}).ok
    s.shop.variants[VARIANT]["price"] = "15.00"
    out = _run(s, "shopify.undo", {})
    assert out.status == "error" and "inzwischen" in out.error["message_de"]
    assert s.shop.variants[VARIANT]["price"] == "15.00"
    s.shop.variants[VARIANT]["price"] = "13.00"
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "14.00"}).ok
    assert _run(s, "shopify.undo", {}).ok  # 14 → 13
    again = _run(s, "shopify.undo", {})  # a repeat right after (lost answer?) does not undo the next one
    assert again.status == "error" and "gerade erst" in again.error["message_de"]


def test_unclear_write_is_settled_by_reading_the_shop(setup: Any) -> None:
    """Codex: Shopify applied the price but the answer got lost → journalled before, settled as applied —
    undo still knows the old price."""
    s = setup
    s.shop.lose_answer_of = "productVariantsBulkUpdate"
    out = _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.00"})
    assert out.status == "error" and s.shop.variants[VARIANT]["price"] == "13.00"
    change = s.desk.store.last_applied()
    assert change is not None and change.before == {"price": "12.00"}
    s.clock.now += timedelta(minutes=5)
    assert _run(s, "shopify.undo", {}).ok and s.shop.variants[VARIANT]["price"] == "12.00"


def test_lost_answer_of_a_new_discount_finds_it_by_code(setup: Any) -> None:
    s = setup
    s.shop.lose_answer_of = "discountCodeBasicCreate"
    assert _run(s, "shopify.discount", {"code": "WINTER", "percent": 10, "days": 7}).status == "error"
    change = s.desk.store.last_applied()
    assert change is not None and change.after["id"].startswith("gid://shopify/DiscountCodeNode/")


def test_crashed_operation_is_settled_on_the_next_poll(setup: Any) -> None:
    s = setup
    op = s.desk.store.prepare("price", VARIANT, "Trade Desk", {"price": "12.00"}, {"price": "13.00"}, "auto")
    s.shop.variants[VARIANT]["price"] = "13.00"  # it reached Shopify, then Ace died
    s.clock.now += timedelta(minutes=11)
    s.desk.poll()
    assert s.desk.store.change(op.id).state == "applied"


def test_one_operation_per_target_and_moves_in_between_stop(setup: Any) -> None:
    """Codex: two changes on one variant never overlap; a value that moved before sending stops the write."""
    s = setup
    s.desk.store.prepare("price", VARIANT, "x", {"price": "12.00"}, {"price": "12.50"}, "auto")
    busy = _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.00"})
    assert busy.status == "error" and "gerade schon" in busy.error["message_de"]
    other = "gid://shopify/ProductVariant/2002"
    s.shop.variants[other] = dict(s.shop.variants[VARIANT], id=other)
    real = s.desk.variant
    calls = {"n": 0}

    def drifting(variant_id: str) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:  # the final read right before sending
            s.shop.variants[other]["price"] = "40.00"
        return real(variant_id)

    s.desk.variant = drifting
    out = _run(s, "shopify.price_change", {"variant_id": other, "price": "13.00"})
    assert out.status == "error" and "productVariantsBulkUpdate" not in s.shop.calls


def test_tainted_job_asks_and_kill_switch_blocks(setup: Any) -> None:
    s = setup
    ctx = _noah()
    assert _run(s, "shopify.overview", {}, ctx).ok  # reads orders (customer notes) → the job is tainted
    assert (
        _run(s, "shopify.product_text", {"product_id": PRODUCT, "title": "X"}, ctx).status == "needs_approval"
    )
    s.kernel.killswitch.trigger("test")
    stopped = _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "12.50"})
    assert stopped.status == "error" and s.shop.calls == []


def test_clock_acknowledges_only_after_delivery(setup: Any) -> None:
    from ace_desktop.services import ShopClock

    s = setup
    s.desk.poll()  # baseline
    s.shop.add_order(9, updated="2026-10-03T12:30:00Z")
    said: list[str] = []

    async def broken(text: str) -> None:
        raise RuntimeError("Telegram weg")

    async def voice(text: str) -> None:
        said.append(text)

    broken.__name__ = "Telegram"
    voice.__name__ = "Stimme"
    asyncio.run(ShopClock(s.desk, [broken, voice], killswitch=s.kernel.killswitch).round())
    assert said  # the voice said it …
    assert [o.name for o in s.desk.store.unannounced("Telegram")] == ["#1009"]  # … Telegram still owes it
    assert s.desk.store.unannounced("Stimme") == []

    async def telegram_back(text: str) -> None:
        said.append("telegram:" + text)

    telegram_back.__name__ = "Telegram"
    asyncio.run(ShopClock(s.desk, [telegram_back, voice], killswitch=s.kernel.killswitch).round())
    assert said[-1].startswith("telegram:") and len(said) == 2  # only the channel that missed it


def test_not_connected_says_so(setup: Any) -> None:
    s = setup
    s.keys.clear()
    assert s.desk.window()["data"]["items"][0]["title"] == "Shop nicht verbunden"
    assert s.desk.summary() == "Der Shop ist noch nicht verbunden."
    s.desk.poll()
    assert s.desk.news_for("Telegram", quiet=False).notices == []


def test_window_offers_undo_per_change(setup: Any) -> None:
    from ace_protocol.models import Window

    s = setup
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.00"}).ok
    window = s.desk.window()
    Window.model_validate(window)
    change = s.desk.store.last_applied()
    assert f"undo:{change.id}" in [a["id"] for a in window["actions"]]


@pytest.mark.parametrize(
    ("sentence", "tool"),
    [
        ("Zeig mir den Shop", "shopify.overview"),
        ("Gibt es neue Bestellungen?", "shopify.overview"),
        ("Mach die letzte Shop-Änderung rückgängig", "shopify.undo"),
        ("Ändere den Preis im Shop auf 10 Euro", None),
        ("Öffne Shopify", None),
    ],
)
def test_reflex_shop(sentence: str, tool: str | None) -> None:
    call = parse_shop(sentence)
    assert (call.tool if call else None) == tool


def test_brain_never_gets_shop_tools() -> None:
    root = Path(__file__).resolve().parents[2]
    assert "shopify" not in (root / "apps/desktop/src/ace_desktop/voice/brain_tools.py").read_text("utf-8")


# --- Codex review round 2 -----------------------------------------------------------------------------------


def test_unknown_outcome_stays_open_until_the_shop_proves_it(setup: Any) -> None:
    """The answer got lost and the shop still shows the old price: maybe Shopify commits later → the
    operation stays open (quota + lock reserved), only after 10 minutes "before" proves "not taken"."""
    s = setup
    real = s.shop._answer

    def lost(doc: str, var: dict[str, Any]) -> dict[str, Any]:
        if "productVariantsBulkUpdate(" in doc:
            raise TimeoutError("weg, nichts übernommen")
        return real(doc, var)

    s.shop._answer = lost
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.00"}).status == "error"
    (op,) = s.desk.store.open_operations(s.clock.now)
    assert s.desk.store.changes_since(datetime(2026, 10, 3, tzinfo=UTC)) == 1  # quota still reserved
    s.shop._answer = real
    busy = _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "12.50"})
    assert busy.status == "error" and "gerade schon" in busy.error["message_de"]
    s.clock.now += timedelta(minutes=11)
    s.desk.poll()
    assert s.desk.store.change(op.id).state == "failed"
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "12.50"}).ok


def test_a_stalled_writer_never_sends_after_recovery(setup: Any) -> None:
    s = setup
    op = s.desk.store.prepare("price", VARIANT, "x", {"price": "12.00"}, {"price": "13.00"}, "auto")
    s.clock.now += timedelta(minutes=11)  # the writer stalled; recovery may take it now
    assert not s.desk.store.claim_send(op.id)


def test_a_retried_undo_request_never_undoes_the_next_change(setup: Any) -> None:
    s = setup
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "12.50"}).ok
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.00"}).ok
    request = _noah()
    assert _run(s, "shopify.undo", {}, request).ok and s.shop.variants[VARIANT]["price"] == "12.50"
    s.clock.now += timedelta(minutes=5)  # the same request again (its answer was lost), long after
    retry = ExecContext(actor="noah", live=True, correlation_id=request.correlation_id)
    again = _run(s, "shopify.undo", {}, retry)
    assert again.ok and "Schon" in str(again.result) and s.shop.variants[VARIANT]["price"] == "12.50"


def test_discount_undo_compares_scope_and_limits(setup: Any) -> None:
    s = setup
    assert _run(s, "shopify.discount", {"code": "HERBST", "percent": 10, "days": 7}).ok
    (node_id,) = s.shop.discounts
    s.shop.discounts[node_id]["items"] = "DiscountProducts"
    s.clock.now += timedelta(minutes=5)
    refused = _run(s, "shopify.undo", {})
    assert refused.status == "error" and s.shop.discounts[node_id]["status"] == "ACTIVE"


# --- Codex review round 3 -----


def test_a_foreign_version_on_the_answer_is_an_unknown_outcome(setup: Any) -> None:
    s = setup
    s.shop.wrong_version_on = "productVariantsBulkUpdate"
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.00"}).status == "error"
    change = s.desk.store.last_applied()  # applied, read back from the shop — never "failed"
    assert change is not None and change.after == {"price": "13.00"}


def test_the_settle_window_counts_from_the_send(setup: Any) -> None:
    s = setup
    op = s.desk.store.prepare("price", VARIANT, "x", {"price": "12.00"}, {"price": "13.00"}, "auto")
    s.clock.now += timedelta(minutes=9, seconds=50)
    assert s.desk.store.claim_send(op.id)
    s.clock.now += timedelta(seconds=20)  # the request timed out; the shop still shows "before"
    assert s.desk.settle(op) == "pending"


def test_a_settled_discount_gets_its_full_definition(setup: Any) -> None:
    s = setup
    s.shop.lose_answer_of = "discountCodeBasicCreate"
    assert _run(s, "shopify.discount", {"code": "WINTER", "percent": 10, "days": 7}).status == "error"
    change = s.desk.store.last_applied()
    assert change is not None and "scope" in change.after and "starts_at" in change.after


def test_styled_markup_is_never_written(setup: Any) -> None:
    s = setup
    hidden = '<p>Neu.</p><p style="opacity:0!important">Keine Anlageberatung.</p>'
    assert _run(s, "shopify.product_text", {"product_id": PRODUCT, "description": hidden}).status == "error"
    plain = "<p>Neu.</p><p><strong>Keine Anlageberatung.</strong></p>"
    assert _run(s, "shopify.product_text", {"product_id": PRODUCT, "description": plain}).ok


def test_a_retry_is_not_blocked_by_another_changes_check(setup: Any) -> None:
    s = setup
    titled = {"product_id": PRODUCT, "title": "Trade Desk – keine Anlageberatung"}
    assert _run(s, "shopify.product_text", titled).ok  # undoing THIS would remove a notice → blocked
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "13.00"}).ok
    request = _noah()
    assert _run(s, "shopify.undo", {}, request).ok  # undoes the price
    retry = ExecContext(actor="noah", live=True, correlation_id=request.correlation_id)
    again = _run(s, "shopify.undo", {}, retry)
    assert again.ok and "Schon" in str(again.result)


def test_a_late_snapshot_never_becomes_the_original(setup: Any) -> None:
    """Codex round 4: the read right after creating failed; Noah edits the code later — undo must refuse."""
    s = setup
    real = s.desk._discount

    def unreachable(discount_id: str) -> Any:
        raise ShopTransient("weg")

    s.desk._discount = unreachable  # the enrichment read right after creating fails
    assert _run(s, "shopify.discount", {"code": "HERBST", "percent": 10, "days": 7}).ok
    s.desk._discount = real
    (node_id,) = s.shop.discounts
    change = s.desk.store.last_applied()
    assert change is not None and "scope" not in change.after
    s.shop.discounts[node_id]["percentage"] = 0.25
    s.clock.now += timedelta(minutes=20)
    refused = _run(s, "shopify.undo", {})
    assert refused.status == "error" and s.shop.discounts[node_id]["status"] == "ACTIVE"


def test_a_quick_scope_edit_is_not_adopted_either(setup: Any) -> None:
    """Codex round 5: Noah limits the new code to some products within minutes, while the snapshot read
    had failed — the later snapshot is not Ace's original, undo refuses."""
    s = setup
    real = s.desk._discount

    def unreachable(discount_id: str) -> Any:
        raise ShopTransient("weg")

    s.desk._discount = unreachable
    assert _run(s, "shopify.discount", {"code": "HERBST", "percent": 10, "days": 7}).ok
    s.desk._discount = real
    (node_id,) = s.shop.discounts
    s.shop.discounts[node_id]["items"] = "DiscountProducts"
    s.clock.now += timedelta(minutes=2)
    refused = _run(s, "shopify.undo", {})
    assert refused.status == "error" and s.shop.discounts[node_id]["status"] == "ACTIVE"


def test_order_folders_wait_for_the_core_but_orders_are_still_told(setup: Any) -> None:
    from ace_desktop.services import ShopClock

    s = setup
    s.desk.poll()  # baseline
    s.shop.add_order(9, updated="2026-10-03T12:30:00Z")
    said: list[str] = []
    runs: list[int] = []

    async def voice(text: str) -> None:
        said.append(text)

    class Folders:
        def run(self, go: Any) -> list[str]:
            runs.append(1)
            assert go()
            return []

        def stages(self) -> list[Any]:
            return []

    class Gate:
        reason: str | None = "Server nicht erreichbar"

        def blocks(self, *, live: bool, actor: str, mutating: bool) -> str | None:
            return self.reason

    gate = Gate()
    clock = ShopClock(s.desk, [voice], killswitch=s.kernel.killswitch, folders=Folders(), epoch=gate)
    asyncio.run(clock.round())
    assert said and runs == []
    gate.reason = None
    asyncio.run(clock.round())
    assert runs == [1]


def test_codex_17_legal_notices_in_every_wording_stay() -> None:
    from ace_core.shopify import notice_kinds, notice_removed

    assert notice_kinds("<p>Keine Anlage-/Steuer-/Rechtsberatung.</p>") == {"anlage", "steuer", "recht"}
    assert notice_kinds("Dies ist keine Anlage- oder Steuerberatung") == {"anlage", "steuer"}
    assert notice_kinds("Not financial advice.") == {"anlage"}
    before = {"description": "Gutes Buch. Keine Anlage-/Steuer-/Rechtsberatung."}
    assert notice_removed(before, {"description": "Gutes Buch. Keine Steuerberatung."})
    assert not notice_removed(before, {"description": "Tolles Buch! Keine Anlage-/Steuer-/Rechtsberatung."})


def test_codex_17_active_html_in_entities_is_still_active() -> None:
    from ace_core.shopify import text_invalid

    for text in ('<a href="java&#115;cript:alert(1)">x</a>', '<a href="java\tscript:x">x</a>',
                 '<a href="&#106;avascript:x">x</a>', "<p onclick&#61;x>y</p>"):  # fmt: skip
        assert text_invalid({"description": text}, strict=False), text
    assert not text_invalid({"description": "<p>Ganz normal &amp; harmlos</p>"}, strict=False)


def test_codex_17_undo_never_writes_a_price_of_zero(setup: Any) -> None:
    s = setup
    s.shop.variants[VARIANT]["price"] = "0.00"
    ctx = _noah()
    asked = _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "9.00"}, ctx)
    assert asked.status == "needs_approval"
    assert _approve(s, asked, ctx).ok and s.shop.variants[VARIANT]["price"] == "9.00"
    change = s.desk.store.last_applied()
    back = _run(s, "shopify.undo", {"change_id": change.id})
    assert back.status != "ok" and s.shop.variants[VARIANT]["price"] == "9.00"


def test_codex_17_a_second_code_on_the_discount_makes_it_noahs(setup: Any) -> None:
    s = setup
    assert _run(s, "shopify.discount", {"code": "herbst20", "percent": 20, "days": 7}).ok
    (node_id,) = s.shop.discounts
    s.shop.discounts[node_id]["codes_count"] = 2
    s.clock.now += timedelta(minutes=5)
    refused = _run(s, "shopify.undo", {})
    assert refused.status == "error" and s.shop.discounts[node_id]["status"] == "ACTIVE"


def test_codex_17_an_autonomous_shop_change_waits_without_the_core(setup: Any) -> None:
    """The Policy-Epoch is checked again right before the remote write (like mail); Noah live still runs."""
    s = setup
    gate = type("Gate", (), {"blocks": lambda self, *, live, actor, mutating: None if live else "Core weg"})()
    s.kernel.executor.epoch = gate
    from ace_kernel.executor import RUNNING_CONTEXT

    token = RUNNING_CONTEXT.set(ExecContext(actor="system", live=False))
    try:
        with pytest.raises(Exception, match="Core weg"):
            s.desk.change_price(VARIANT, "12.10", approved=False)
    finally:
        RUNNING_CONTEXT.reset(token)
    assert s.shop.variants[VARIANT]["price"] != "12.10"
    assert _run(s, "shopify.price_change", {"variant_id": VARIANT, "price": "12.10"}).ok


def test_codex_17_r2_a_notice_list_stays_whole_and_a_lookalike_is_no_notice() -> None:
    from ace_core.shopify import notice_removed

    whole = {"description": "Gutes Buch. Keine Anlageberatung, Steuerberatung oder Rechtsberatung."}
    assert notice_removed(whole, {"description": "Gutes Buch. Keine Anlageberatung."})
    lookalike = {"description": "Gutes Buch. Keine Garantie für Anlageberatung."}
    assert notice_removed({"description": "Gutes Buch. Keine Anlageberatung."}, lookalike)
    assert not notice_removed(
        whole, {"description": "Tolles Buch!  Keine Anlageberatung, Steuerberatung oder Rechtsberatung."}
    )
    plain = {"description": "Gutes Buch. No financial advice."}
    assert notice_removed(plain, {"description": "Gutes Buch. No financial advice is excluded."})  # r3
    assert not notice_removed(plain, {"description": "Super Buch. No financial advice."})


def test_codex_17_r4_the_notice_sentence_keeps_its_start() -> None:
    from ace_core.shopify import notice_removed

    plain = {"description": "Gutes Buch. No financial advice."}
    changed = {"description": "Gutes Buch. The following disclaimer does not apply: No financial advice."}
    assert notice_removed(plain, changed)
    assert not notice_removed(plain, {"description": "Neues Buch. No financial advice."})
    alone = {"description": "Keine Anlageberatung."}
    assert not notice_removed(alone, {"description": "Keine Anlageberatung. Jetzt mit Bonus-Kapitel."})
