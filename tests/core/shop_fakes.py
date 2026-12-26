"""An in-memory Shopify Admin GraphQL for tests: answers what ``ace_core.shopify`` sends, keeps state."""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

PRODUCT = "gid://shopify/Product/1001"
VARIANT = "gid://shopify/ProductVariant/2001"


@dataclass
class FakeShop:
    products: dict[str, dict[str, Any]] = field(default_factory=dict)
    variants: dict[str, dict[str, Any]] = field(default_factory=dict)
    discounts: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: list[dict[str, Any]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    status: int = 200
    version: str = "2026-07"
    errors: list[dict[str, Any]] | None = None
    user_errors: list[dict[str, Any]] = field(default_factory=list)
    seen_headers: dict[str, str] = field(default_factory=dict)
    page_size: int = 50
    item_page: int = 100
    #: name of a mutation that is APPLIED but whose answer gets lost (timeout) — an unclear outcome
    lose_answer_of: str | None = None
    #: name of a mutation that is APPLIED but answered with a foreign API version header
    wrong_version_on: str | None = None
    token_requests: int = 0
    issued: str | None = None
    #: a token Shopify now refuses (401) — e.g. the app was reinstalled
    revoke_token: str | None = None

    @classmethod
    def with_trade_desk(cls) -> FakeShop:
        shop = cls()
        shop.products[PRODUCT] = {
            "id": PRODUCT, "title": "Trade Desk", "status": "DRAFT", "handle": "trade-desk",
            "descriptionHtml": "<p>Dein Trading-Journal. Keine Anlageberatung.</p>",
            "seo": {"title": "Trade Desk", "description": "Trading-Journal"},
        }  # fmt: skip
        shop.variants[VARIANT] = {"id": VARIANT, "title": "Default", "price": "12.00", "product_id": PRODUCT}
        return shop

    def add_order(
        self, number: int, *, test: bool = False, updated: str = "2026-10-03T10:00:00Z", items: int = 1
    ) -> str:
        order_id = f"gid://shopify/Order/{5000 + number}"
        self.orders.append(
            {
                "id": order_id, "name": f"#{1000 + number}", "createdAt": updated, "updatedAt": updated,
                "test": test, "displayFinancialStatus": "PAID", "displayFulfillmentStatus": "UNFULFILLED",
                "note": "Bitte mit Logo",
                "currentTotalPriceSet": {"shopMoney": {"amount": "24.0", "currencyCode": "EUR"}},
                "customer": {"displayName": "Max Kunde"},
                "_all": [
                    {"title": f"Position {n + 1}", "quantity": 1, "sku": f"WT-{n:02}"} for n in range(items)
                ],
            }
        )  # fmt: skip
        self.orders.sort(key=lambda o: o["updatedAt"])  # Shopify: sortKey UPDATED_AT, oldest first
        return order_id

    # --- the transport (same signature as ace_core.shopify.https_post) ----------------------------------
    def __call__(
        self, host: str, path: str, body: bytes, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        if path == "/admin/oauth/access_token":  # client-credentials grant (Dev-Dashboard apps)
            form = dict(urllib.parse.parse_qsl(body.decode("ascii")))
            self.token_requests += 1
            if form != {"grant_type": "client_credentials", "client_id": "cid", "client_secret": "csecret"}:
                return 400, {}, b'{"error": "invalid_client"}'
            self.issued = f"shpat_cc_{self.token_requests}"
            return 200, {}, json.dumps({"access_token": self.issued, "expires_in": 86399}).encode()
        self.seen_headers = dict(headers)
        answer_headers = {"X-Shopify-API-Version": self.version}
        if self.revoke_token is not None and headers.get("X-Shopify-Access-Token") == self.revoke_token:
            return 401, answer_headers, b"{}"
        if self.status != 200:
            return self.status, answer_headers, b"{}"
        request = json.loads(body)
        doc, var = request["query"], request.get("variables") or {}
        if self.errors is not None:
            return 200, answer_headers, json.dumps({"errors": self.errors}).encode()
        data = self._answer(doc, var)
        for name in ("productUpdate", "productVariantsBulkUpdate", "discountCodeBasicCreate"):
            if self.lose_answer_of == name and f"{name}(" in doc:
                self.lose_answer_of = None
                raise TimeoutError("answer lost")
        if self.wrong_version_on and f"{self.wrong_version_on}(" in doc:
            self.wrong_version_on = None
            answer_headers = {"X-Shopify-API-Version": "2025-01"}
        return 200, answer_headers, json.dumps({"data": data}).encode()

    def _variant_out(self, v: dict[str, Any]) -> dict[str, Any]:
        product = self.products[v["product_id"]]
        return {
            "id": v["id"], "title": v["title"], "price": v["price"],
            "product": {"id": product["id"], "title": product["title"]},
        }  # fmt: skip

    def _discount_out(self, node_id: str) -> dict[str, Any]:
        d = self.discounts[node_id]
        return {
            "id": node_id,
            "codeDiscount": {
                "title": f"Ace {d['code']}", "status": d["status"], "endsAt": d["endsAt"],
                "codes": {"nodes": [{"code": d["code"]}]},
                "codesCount": {"count": d.get("codes_count", 1)},
                "customerGets": {"value": {"percentage": d["percentage"]},
                                 "items": {"__typename": d.get("items", "AllDiscountItems")}},
                "startsAt": d["input"]["startsAt"], "usageLimit": d.get("usageLimit"),
                "appliesOncePerCustomer": d["input"]["appliesOncePerCustomer"],
                "minimumRequirement": None,
                "context": {"__typename": d.get("context", "DiscountBuyerSelectionAll")},
                "combinesWith": {
                    "orderDiscounts": False, "productDiscounts": False, "shippingDiscounts": False,
                },
            },
        }  # fmt: skip

    def _items(self, order: dict[str, Any], after: str | None) -> dict[str, Any]:
        start = int(after or 0)
        chunk = order["_all"][start : start + self.item_page]
        more = start + self.item_page < len(order["_all"])
        return {"pageInfo": {"hasNextPage": more, "endCursor": str(start + self.item_page)}, "nodes": chunk}

    def _answer(self, doc: str, var: dict[str, Any]) -> dict[str, Any]:
        if "productUpdate(" in doc:
            self.calls.append("productUpdate")
            if self.user_errors:
                return {"productUpdate": {"product": None, "userErrors": self.user_errors}}
            p = var["product"]
            product = self.products[p["id"]]
            if "title" in p:
                product["title"] = p["title"]
            if "descriptionHtml" in p:
                product["descriptionHtml"] = p["descriptionHtml"]
            if "seo" in p:
                product["seo"] = product["seo"] | dict(p["seo"])  # SEOInput is partial
            return {"productUpdate": {"product": {"id": p["id"]}, "userErrors": []}}
        if "productVariantsBulkUpdate(" in doc:
            self.calls.append("productVariantsBulkUpdate")
            for v in var["variants"]:
                self.variants[v["id"]]["price"] = v["price"]
            return {"productVariantsBulkUpdate": {"productVariants": var["variants"], "userErrors": []}}
        if "discountCodeBasicCreate(" in doc:
            self.calls.append("discountCodeBasicCreate")
            d = var["discount"]
            node_id = f"gid://shopify/DiscountCodeNode/{3000 + len(self.discounts)}"
            self.discounts[node_id] = {
                "code": d["code"], "status": "ACTIVE", "endsAt": d["endsAt"],
                "percentage": d["customerGets"]["value"]["percentage"], "input": d,
            }  # fmt: skip
            return {"discountCodeBasicCreate": {"codeDiscountNode": {"id": node_id}, "userErrors": []}}
        if "discountCodeDeactivate(" in doc:
            self.calls.append("discountCodeDeactivate")
            self.discounts[var["id"]]["status"] = "EXPIRED"
            return {"discountCodeDeactivate": {"codeDiscountNode": {"id": var["id"]}, "userErrors": []}}
        if "productVariant(" in doc:
            v = self.variants.get(var["id"])
            return {"productVariant": self._variant_out(v) if v else None}
        if "product(" in doc:
            return {"product": self.products.get(var["id"])}
        if "codeDiscountNodeByCode(" in doc:
            hit = next((i for i, d in self.discounts.items() if d["code"] == var["code"]), None)
            return {"codeDiscountNodeByCode": self._discount_out(hit) if hit else None}
        if "codeDiscountNode(" in doc:
            return {
                "codeDiscountNode": self._discount_out(var["id"]) if var["id"] in self.discounts else None
            }
        if "orders(" in doc:
            query = var.get("q")
            since = query.split("'")[1].replace(".000", "") if query else None
            matching = [o for o in self.orders if since is None or o["updatedAt"] > since]
            start = int(var.get("after") or 0)
            page = matching[start : start + self.page_size]
            nodes = [
                {k: v for k, v in o.items() if k != "_all"} | {"lineItems": self._items(o, None)}
                for o in page
            ]
            more = start + self.page_size < len(matching)
            return {"orders": {"pageInfo": {"hasNextPage": more, "endCursor": str(start + self.page_size)},
                               "nodes": nodes}}  # fmt: skip
        if "order(" in doc:
            order = next(o for o in self.orders if o["id"] == var["id"])
            return {"order": {"lineItems": self._items(order, var.get("after"))}}
        raise AssertionError(f"unbekanntes Dokument: {doc[:60]}")
