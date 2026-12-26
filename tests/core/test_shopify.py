"""M6c Shopify — core (PLAN §12/§14): client error mapping, TLS contract, journal, order pipeline, checks."""

from __future__ import annotations

import http.server
import json
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from ace_core.shopify import (
    Q_ORDERS,
    ShopBusy,
    ShopClient,
    ShopPermanent,
    ShopSettings,
    ShopStore,
    ShopTransient,
    https_post,
    load_shop_settings,
    money,
    notice_removed,
    poll_orders,
    price_out_of_limit,
    text_invalid,
)
from ace_kernel.db import Database

from .mail_servers import client_context, make_certificate
from .shop_fakes import FakeShop

SETTINGS = ShopSettings(enabled=True)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> ShopStore:
    return ShopStore(Database(tmp_path / "shop.db"), clock=clock)


def _client(shop: FakeShop, token: str | None = "shpat_test") -> ShopClient:
    return ShopClient(SETTINGS, lambda: token, transport=shop)


# --- configuration ------------------------------------------------------------------------------------------


def test_settings_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "shopify.yaml"
    assert load_shop_settings(path) is None
    path.write_text("enabled: true\nshop: evil.example.com\n", "utf-8")
    assert load_shop_settings(path) is None  # only *.myshopify.com
    path.write_text("enabled: true\napi_version: '2026-08'\n", "utf-8")
    assert load_shop_settings(path) is None  # Shopify versions are quarterly
    path.write_text("enabled: true\n", "utf-8")
    assert load_shop_settings(path) == ShopSettings(enabled=True)
    real = (Path(__file__).resolve().parents[2] / "config" / "shopify.yaml").read_text("utf-8")
    path.write_text(real.replace("enabled: false", "enabled: true"), "utf-8")
    assert load_shop_settings(path) is not None  # the repo file stays valid while the shop is switched off


# --- client -------------------------------------------------------------------------------------------------


def test_token_only_in_the_header_and_errors_mapped() -> None:
    shop = FakeShop.with_trade_desk()
    _client(shop).query(Q_ORDERS, {"q": None})
    assert shop.seen_headers["X-Shopify-Access-Token"] == "shpat_test"
    with pytest.raises(ShopPermanent, match="nicht verbunden"):
        _client(shop, token=None).query(Q_ORDERS)
    for status, kind in (
        (401, ShopPermanent),
        (403, ShopPermanent),
        (429, ShopTransient),
        (502, ShopTransient),
    ):
        shop.status = status
        with pytest.raises(kind) as raised:
            _client(shop).query(Q_ORDERS)
        assert "shpat_test" not in str(raised.value)
    shop.status = 200
    shop.errors = [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]
    with pytest.raises(ShopTransient):
        _client(shop).query(Q_ORDERS)
    shop.errors = [{"message": "no", "extensions": {"code": "ACCESS_DENIED"}}]
    with pytest.raises(ShopPermanent, match="Scope"):
        _client(shop).query(Q_ORDERS)


def test_user_errors_refuse_the_mutation() -> None:
    from ace_core.shopify import M_PRODUCT

    shop = FakeShop.with_trade_desk()
    shop.user_errors = [{"field": ["title"], "message": "Title is too long"}]
    with pytest.raises(ShopPermanent, match="Title is too long"):
        _client(shop).mutate(M_PRODUCT, {"product": {"id": "x", "title": "y"}}, "productUpdate")


def test_real_https_post_over_tls(tmp_path: Path) -> None:
    """The real transport against a local TLS server: certificate checked, JSON round trip, no redirect."""
    cert, key = make_certificate(tmp_path)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "https://evil.example/")
                self.end_headers()
                return
            answer = json.dumps({"data": {"echo": json.loads(body)["variables"]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Shopify-API-Version", "2026-07")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *args: Any) -> None:
            pass

    import ssl

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:

        def transport(host: str, path: str, body: bytes, headers: dict[str, str], timeout: float):  # noqa: ANN202
            return https_post(
                "localhost", path, body, headers, timeout, port=port, context=client_context(cert)
            )

        client = ShopClient(SETTINGS, lambda: "t", transport=transport)
        assert client.query("query { x }", {"a": 1}) == {"echo": {"a": 1}}
        status, _h, _b = transport("localhost", "/redirect", b"{}", {}, 5)
        assert status == 302  # handed back, never followed
        with pytest.raises(OSError):  # an unknown certificate is refused
            https_post("localhost", "/", b"{}", {}, 5, port=port)
    finally:
        server.shutdown()


# --- deterministic checks -----------------------------------------------------------------------------------


def test_money_and_price_limit() -> None:
    assert money("12") == Decimal("12.00") and money("9,999") == Decimal("10.00")
    with pytest.raises(ShopPermanent):
        money("zwölf")
    with pytest.raises(ShopPermanent):
        money("NaN")
    assert not price_out_of_limit(Decimal("10"), Decimal("13"), 30)
    assert price_out_of_limit(Decimal("10"), Decimal("13.01"), 30)
    assert price_out_of_limit(Decimal("10"), Decimal("6.99"), 30)
    assert price_out_of_limit(Decimal("0"), Decimal("1"), 30)


@pytest.mark.parametrize(
    "after",
    [
        {"description": "<p>x</p><script>alert(1)</script>"},
        {"description": '<img src=x onerror="steal()">'},
        {"description": '<a href="javascript:alert(1)">x</a>'},
        {"description": "<!-- versteckt -->"},
        {"title": " "},
        {"seo_title": "x" * 71},
        {"handle": "x"},
    ],
)
def test_hard_text_limits(after: dict[str, str]) -> None:
    assert text_invalid(after)


def test_legal_notice_compares_what_customers_read() -> None:
    before = {
        "description": "<p>Journal. Keine <strong>Anlage&shy;beratung</strong>.</p>".replace("&shy;", "")
    }
    assert not notice_removed(before, {"description": "<p>Neu. <em>Keine Anlageberatung</em>.</p>"})
    assert notice_removed(before, {"description": "<p>Neu und besser.</p>"})
    assert notice_removed(
        before, {"description": "<p>Neu.</p><!-- keine Anlageberatung -->"}
    ) or text_invalid({"description": "<p>Neu.</p><!-- keine Anlageberatung -->"})
    assert not notice_removed(before, {"title": "Trade Desk Pro"})  # other fields keep it


# --- orders -------------------------------------------------------------------------------------------------


def test_first_poll_is_a_baseline_then_new_orders_are_new(store: ShopStore, clock: Clock) -> None:
    shop = FakeShop.with_trade_desk()
    shop.add_order(1, updated="2026-10-01T09:00:00Z")
    first = poll_orders(store, _client(shop), clock=clock)
    assert first.new == [] and store.unannounced() == []  # old orders are never announced
    shop.add_order(2, test=True, updated="2026-10-03T12:30:00Z")
    report = poll_orders(store, _client(shop), clock=clock)
    assert (
        [o.name for o in report.new] == ["#1002"] and report.new[0].test and report.new[0].stage == "erfasst"
    )
    assert [o.name for o in store.unannounced()] == ["#1002"]
    again = poll_orders(
        store, _client(shop), clock=clock
    )  # overlap window: the same order again is no new order
    assert again.new == []


def test_empty_shop_still_gets_a_baseline(store: ShopStore, clock: Clock) -> None:
    shop = FakeShop.with_trade_desk()
    poll_orders(store, _client(shop), clock=clock)
    assert store.cursor() is not None
    shop.add_order(3, updated="2026-10-03T12:10:00Z")
    assert [o.name for o in poll_orders(store, _client(shop), clock=clock).new] == ["#1003"]


def test_journal_first_quota_and_one_open_operation(store: ShopStore) -> None:
    day = (datetime(2026, 10, 3, tzinfo=UTC), 2)
    v1, v2 = "gid://shopify/ProductVariant/1", "gid://shopify/ProductVariant/2"
    op = store.prepare("price", v1, "X", {"price": "10.00"}, {"price": "11.00"}, "auto", daily=day)
    with pytest.raises(ShopBusy):  # never two open operations on one target
        store.prepare("price", v1, "X", {"price": "10.00"}, {"price": "12.00"}, "auto", daily=day)
    store.prepare("price", v2, "Y", {"price": "5.00"}, {"price": "6.00"}, "auto", daily=day)
    with pytest.raises(ShopPermanent, match="Tageslimit"):  # the quota is reserved while pending
        store.prepare("price", "gid://shopify/ProductVariant/3", "Z", {}, {}, "auto", daily=day)
    assert store.finish(op.id, "applied") and not store.finish(op.id, "failed")
    assert store.last_applied().id == op.id  # type: ignore[union-attr]
    undo = store.prepare("price", v1, "X", {"price": "11.00"}, {"price": "10.00"}, "auto", undo_of=op.id)
    assert store.finish(undo.id, "applied")
    assert store.change(op.id).state == "undone"  # type: ignore[union-attr]
    assert store.last_applied() is None  # v2 is still pending, op1 was undone
    assert store.changes_since(day[0]) == 2  # undos do not count


# --- API version, pages, line items -------------------------------------------------------------------------


def test_foreign_api_version_is_refused() -> None:
    shop = FakeShop.with_trade_desk()
    shop.version = "2025-01"  # Shopify fell back to another version
    with pytest.raises(ShopPermanent, match="API-Version"):
        _client(shop).query(Q_ORDERS, {"q": None})


def test_every_page_even_with_one_timestamp(store: ShopStore, clock: Clock) -> None:
    """Codex: 51 orders with the same updatedAt must not stall the poll on the first 50."""
    shop = FakeShop.with_trade_desk()
    poll_orders(store, _client(shop), clock=clock)  # baseline (empty)
    for n in range(120):
        shop.add_order(n, updated="2026-10-03T12:30:00Z")
    report = poll_orders(store, _client(shop), clock=clock)
    assert len(report.new) == 120 and report.pages == 3
    shop.add_order(500, updated="2026-10-03T12:31:00Z")
    assert [o.name for o in poll_orders(store, _client(shop), clock=clock).new] == ["#1500"]


def test_baseline_over_many_pages_announces_nothing_even_after_a_failure(
    store: ShopStore, clock: Clock
) -> None:
    shop = FakeShop.with_trade_desk()
    for n in range(120):
        shop.add_order(n, updated="2026-10-01T09:00:00Z")
    calls = {"n": 0}
    real = shop._answer

    def flaky(doc: str, var: dict[str, Any]) -> dict[str, Any]:
        if "orders(" in doc:
            calls["n"] += 1
            if calls["n"] == 2:
                raise TimeoutError("weg")
        return real(doc, var)

    shop._answer = flaky  # type: ignore[method-assign]
    with pytest.raises(ShopTransient):
        poll_orders(store, _client(shop), clock=clock)
    clock.now += timedelta(minutes=5)
    poll_orders(store, _client(shop), clock=clock)
    assert store.unannounced() == [] and len(store.orders(500)) == 120


def test_all_line_items_and_incomplete_marker(
    store: ShopStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = FakeShop.with_trade_desk()
    shop.item_page = 2
    poll_orders(store, _client(shop), clock=clock)
    shop.add_order(1, updated="2026-10-03T12:30:00Z", items=5)
    (order,) = poll_orders(store, _client(shop), clock=clock).new
    assert len(order.items) == 5 and not order.incomplete
    import ace_core.shopify as module

    monkeypatch.setattr(module, "MAX_ITEM_PAGES", 2)
    shop.add_order(2, updated="2026-10-03T12:40:00Z", items=5)
    (big,) = poll_orders(store, _client(shop), clock=clock).new
    assert len(big.items) == 4 and big.incomplete


def test_changed_orders_are_refreshed_but_never_rolled_back(store: ShopStore, clock: Clock) -> None:
    shop = FakeShop.with_trade_desk()
    poll_orders(store, _client(shop), clock=clock)
    shop.add_order(1, updated="2026-10-03T12:30:00Z")
    poll_orders(store, _client(shop), clock=clock)
    store.set_stage(store.orders()[0].id, "briefing")
    shop.orders[0] |= {"updatedAt": "2026-10-03T12:45:00Z", "note": "Doch ohne Logo"}
    shop.orders[0]["currentTotalPriceSet"]["shopMoney"]["amount"] = "30.0"
    poll_orders(store, _client(shop), clock=clock)
    (order,) = store.orders()
    assert order.note == "Doch ohne Logo" and order.total == "30.0" and order.stage == "briefing"
    stale = dict(shop.orders[0]) | {"updatedAt": "2026-10-03T12:35:00Z", "note": "alt", "_items": []}
    store.upsert_orders([stale], known_until=None)
    assert store.orders()[0].note == "Doch ohne Logo"


@pytest.mark.parametrize(
    "hidden",
    [
        '<p>Neu.</p><p style="display:none">Keine Anlageberatung.</p>',
        '<p>Neu.</p><span class="visually-hidden">Keine Anlageberatung</span>',
        "<p>Neu.</p><div hidden>Keine Anlageberatung</div>",
        '<p>Neu.</p><p style="font-size:0">Keine Anlageberatung</p>',
    ],
)
def test_a_hidden_notice_counts_as_removed(hidden: str) -> None:
    before = {"description": "<p>Journal. Keine Anlageberatung.</p>"}
    assert notice_removed(before, {"description": hidden})


def test_a_big_backlog_continues_where_it_stopped(
    store: ShopStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 2: more same-timestamp orders than MAX_PAGES × page size must not starve the poll."""
    import ace_core.shopify as module

    monkeypatch.setattr(module, "MAX_PAGES", 2)
    shop = FakeShop.with_trade_desk()
    shop.page_size = 2
    poll_orders(store, _client(shop), clock=clock)
    for n in range(5):
        shop.add_order(n, updated="2026-10-03T12:30:00Z")
    first = poll_orders(store, _client(shop), clock=clock)
    assert len(first.new) == 4
    second = poll_orders(store, _client(shop), clock=clock)
    assert len(second.new) == 1 and store.cursor("scan_after") is None
    shop.add_order(9, updated="2026-10-03T12:31:00Z")
    found = [o.name for _ in range(2) for o in poll_orders(store, _client(shop), clock=clock).new]
    assert found == ["#1009"]  # the overlap re-reads the 5 known ones first, the scan goes on next round


def test_a_notice_split_by_inline_tags_is_still_seen() -> None:
    before = {"description": "<p>Keine Anlage<strong>beratung</strong>.</p>"}
    assert notice_removed(before, {"description": "<p>Neu.</p>"})
    assert not notice_removed(before, {"description": "<p>Neu.</p><p>Keine <em>Anlage</em>beratung.</p>"})


# --- token from client ID + secret (Dev-Dashboard apps, 2026)


def test_client_credentials_token_is_fetched_cached_and_renewed(clock: Clock) -> None:
    from ace_core.shopify import ShopTokens

    shop = FakeShop.with_trade_desk()
    keys = {"SHOPIFY_CLIENT_ID": "cid", "SHOPIFY_CLIENT_SECRET": "csecret"}
    tokens = ShopTokens(SETTINGS, keys.get, transport=shop, clock=clock)
    client = ShopClient(SETTINGS, tokens, transport=shop)
    assert tokens.connected()
    client.query(Q_ORDERS, {"q": None})
    client.query(Q_ORDERS, {"q": None})
    assert shop.token_requests == 1 and shop.seen_headers["X-Shopify-Access-Token"] == "shpat_cc_1"
    clock.now += timedelta(hours=23, minutes=56)  # 5 minutes before it runs out → a new one
    client.query(Q_ORDERS, {"q": None})
    assert shop.token_requests == 2
    shop.revoke_token = "shpat_cc_2"  # Shopify refuses it early (app reinstalled) → renewed once
    client.query(Q_ORDERS, {"q": None})
    assert shop.token_requests == 3 and shop.seen_headers["X-Shopify-Access-Token"] == "shpat_cc_3"


def test_wrong_client_secret_is_refused_without_leaking_it(clock: Clock) -> None:
    from ace_core.shopify import ShopRejected, ShopTokens

    shop = FakeShop.with_trade_desk()
    keys = {"SHOPIFY_CLIENT_ID": "cid", "SHOPIFY_CLIENT_SECRET": "falsch-geheim"}
    with pytest.raises(ShopRejected) as raised:
        ShopTokens(SETTINGS, keys.get, transport=shop, clock=clock)()
    assert "falsch-geheim" not in str(raised.value) and "cid" not in str(raised.value)
    assert not ShopTokens(SETTINGS, {}.get, transport=shop, clock=clock).connected()
    legacy = {"SHOPIFY_ADMIN_TOKEN": "shpat_alt"}
    assert ShopTokens(SETTINGS, legacy.get, transport=shop, clock=clock)() == "shpat_alt"


def test_other_credentials_never_reuse_the_old_token_and_late_401_keeps_a_fresh_one(clock: Clock) -> None:
    from ace_core.shopify import ShopTokens

    shop = FakeShop.with_trade_desk()
    keys = {"SHOPIFY_CLIENT_ID": "cid", "SHOPIFY_CLIENT_SECRET": "csecret"}
    tokens = ShopTokens(SETTINGS, keys.get, transport=shop, clock=clock)
    first = tokens()
    tokens.invalidate("shpat_old")  # a late 401 for an older token: the fresh one stays
    assert tokens() == first and shop.token_requests == 1
    keys["SHOPIFY_CLIENT_SECRET"] = "anderes"  # another app's credentials
    with pytest.raises(ShopPermanent):
        tokens()  # the fake only knows csecret → refused; the old token is NOT handed out


def test_codex_17_19_the_quota_counts_the_day_of_the_entry(tmp_path: Path) -> None:
    """The caller computed „today“ at 23:59:59, the entry lands at 00:00:01 — it counts for the NEW day."""
    late = datetime(2026, 11, 27, 22, 59, 59, tzinfo=UTC)  # 23:59:59 in Berlin
    moments = iter([late, late + timedelta(seconds=2), late + timedelta(seconds=3)])
    shop = ShopStore(Database(tmp_path / "shop.db"), clock=lambda: next(moments))
    yesterday = (datetime(2026, 11, 26, 23, 0, tzinfo=UTC), 1)  # Berlin midnight of the 27th, limit 1
    shop.prepare("price", "gid://shopify/ProductVariant/1", "X", {}, {}, "auto", daily=yesterday)  # 27th
    # the second change is already on the 28th: yesterday's change does not use up today's quota
    shop.prepare("price", "gid://shopify/ProductVariant/2", "Y", {}, {}, "auto", daily=yesterday)
