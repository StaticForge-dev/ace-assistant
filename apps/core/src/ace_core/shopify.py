"""Shopify (M6c, PLAN §12/§14): Noah's shop over the Admin GraphQL API — deterministic, no model involved.

* **Pinned API version** (``config/shopify.yaml``, protected) and HTTPS to exactly ``<shop>.myshopify.com``:
  no redirects, bounded answers, the token only in the request header (from ``.env`` / Credential Manager).
  Every answer must say it was served by exactly that version (Shopify falls back silently otherwise).
* **Operation journal before every write:** a change is stored as ``pending`` (with its before-value and the
  day's quota reserved atomically, one open operation per target) BEFORE Shopify is touched, then
  ``applied``/``failed``; an unclear outcome (timeout, crash) is settled later by reading the shop
  (``conflict`` when it shows neither value). That journal is also the undo.
* **Orders by polling** (every 5 minutes, no webhooks — PLAN §14), every page and every line item: new orders
  land as ``erfasst`` in the order pipeline (ex ``shop-auftraege``). The first poll is a baseline (completed
  only after all its pages) — old orders are never announced. Customer names, notes and amounts are
  ``sensitive`` → only the HUD window shows them.
* **Guardrails are code** (policy.yaml ``limits.shopify``): price ±30 %, discounts ≤ 30 %, 20 changes a day;
  legal notices in product texts never disappear (Brain: „Produkthinweise nicht entfernen“); no active HTML.

Natural-language shop work by Claude (products, SEO, marketing) uses the Shopify connector of the
subscription worker (PLAN §13b, M6i); this module is what that path — and Noah — can rely on.
"""

from __future__ import annotations

import hashlib
import html
import http.client
import json
import re
import ssl
import threading
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import certifi
import yaml
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from loguru import logger

BERLIN = ZoneInfo("Europe/Berlin")


def berlin_midnight(moment: datetime) -> datetime:
    """Start of Noah's day (Europe/Berlin) for ``moment``, in UTC — the daily shop quota counts from here."""
    local = moment.astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(UTC)


#: The shop from the plan (PLAN §14); config may name another, but always a *.myshopify.com host.
DEFAULT_SHOP = "example-shop.myshopify.com"
DEFAULT_API_VERSION = "2026-07"
MAX_RESPONSE_BYTES = 4_000_000
MAX_PAGES = (
    40  # 40 × 50 orders per poll; a bigger backlog continues next round (cursor only moves on success)
)
MAX_ITEM_PAGES = 10  # 1000 line items per order; more → the order is marked incomplete
PIPELINE_STAGES = ("erfasst", "briefing", "in_arbeit", "geliefert")
#: Legal notices that must stay in a product text (Brain: Shopify-Shop → „Produkthinweise nicht entfernen“).
PROTECTED_NOTICES = ("keine anlageberatung", "keine steuerberatung", "keine rechtsberatung")
#: Codex 17.15: „keine Anlage-/Steuer-/Rechtsberatung“, „keine Anlage- oder Steuerberatung“, „no financial
#: advice“ … — a negation, then up to the LAST „beratung“/„advice“ of the same sentence (r2: a list of three
#: is one notice); the whole notice stays word for word (r2: „Keine Garantie für Anlageberatung“ is none)
_NOTICE = re.compile(r"\b(?:keine?|no|not)\b[^.!?\n]{0,160}(?:beratung|advice)\w*", re.I)
_NOTICE_KINDS = (
    ("anlage", ("anlage", "invest", "finanz", "financial")),
    ("steuer", ("steuer", "tax")),
    ("recht", ("recht", "legal")),
)
#: An operation still ``pending`` after this long was interrupted (crash) → settled by reading the shop.
#: Also the window in which a write whose answer got lost may still land — only after it a shop that still
#: shows the before-value proves "not taken" (Codex review round 2).
STALE_OPERATION = timedelta(minutes=10)
_SHOP_HOST = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}\.myshopify\.com$")
_VERSION = re.compile(r"^20\d\d-(01|04|07|10)$")
_GID = re.compile(r"^gid://shopify/(Product|ProductVariant|DiscountCodeNode|Order)/\d{1,20}$")
_ACTIVE_HTML = re.compile(
    r"<\s*(script|iframe|object|embed|form|input|style|link|meta|base|svg|math)\b|\bon\w+\s*=|javascript:"
    r"|data:text/html|<!--",
    re.I,
)
_TAG = re.compile(r"<[^>]*>")
CODE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,31}$")


class ShopError(RuntimeError):
    """Message is German and goes to Noah as is (never contains the token)."""


class ShopTransient(ShopError):
    """Rate limit, timeout, 5xx — for a write the outcome is unclear and gets settled by reading the shop."""


class ShopPermanent(ShopError):
    """Wrong token/scopes/version, unknown object, refused input — retrying will not help."""


class ShopRejected(ShopPermanent):
    """Shopify PROVABLY did not apply it (userErrors, no access, not found) — the only "failed" after
    sending."""


class ShopBusy(ShopError):
    """Another operation on the same target is still open — never two at once."""


# --- configuration ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ShopSettings:
    """``config/shopify.yaml`` (protected) — no secrets."""

    enabled: bool = False
    shop: str = DEFAULT_SHOP
    api_version: str = DEFAULT_API_VERSION
    poll_s: int = 300
    currency: str = "EUR"


def load_shop_settings(path: Path) -> ShopSettings | None:
    """Missing file, ``enabled: false`` or a broken value → None (no shop tools, no clock — never a guess)."""
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning(f"shopify.yaml unlesbar: {exc}")
        return None
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    shop = str(data.get("shop", DEFAULT_SHOP)).strip().lower()
    version = str(data.get("api_version", DEFAULT_API_VERSION)).strip()
    poll = data.get("poll_s", 300)
    currency = str(data.get("currency", "EUR")).strip().upper()
    if (
        not _SHOP_HOST.match(shop)
        or not _VERSION.match(version)
        or not isinstance(poll, int)
        or isinstance(poll, bool)
        or not 60 <= poll <= 3600
        or not re.fullmatch(r"[A-Z]{3}", currency)
    ):
        logger.warning("shopify.yaml ungültig — Shop bleibt aus")
        return None
    return ShopSettings(enabled=True, shop=shop, api_version=version, poll_s=poll, currency=currency)


# --- transport --------------------------------------------------------------------------------------------

#: ``(host, path, body, headers, timeout) -> (status, headers, body)`` — the real one is ``https_post``.
Transport = Callable[[str, str, bytes, dict[str, str], float], tuple[int, dict[str, str], bytes]]


def _shop_tls() -> ssl.SSLContext:
    """Certificate check against Mozilla's CA list (certifi), not the Windows store: Noah's Windows did not
    know the new Let's Encrypt chain (Root YE) of *.myshopify.com and called it "expired" (2026-10-04).
    Still full verification — host name and chain — just a current list of roots."""
    return ssl.create_default_context(cafile=certifi.where())


def https_post(
    host: str,
    path: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float,
    *,
    port: int = 443,
    context: ssl.SSLContext | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """One HTTPS POST, certificate checked, no redirects (http.client never follows), bounded answer.
    (``port``/``context`` exist for the TLS contract test only.)"""
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=context or _shop_tls())
    try:
        conn.request("POST", path, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ShopTransient("Antwort des Shops zu groß.")
        return response.status, {k.lower(): v for k, v in response.getheaders()}, data
    finally:
        conn.close()


class ShopTokens:
    """Where the Admin API token comes from.

    Apps made in Shopify's Dev Dashboard (2026) show no fixed token: Ace exchanges the app's client ID and
    secret (``SHOPIFY_CLIENT_ID`` / ``SHOPIFY_CLIENT_SECRET``) for one via the client-credentials grant —
    valid about 24 h, kept only in memory, renewed 5 minutes before it runs out or when Shopify says 401.
    A classic ``SHOPIFY_ADMIN_TOKEN`` (old custom app) still works and wins. The token is never logged."""

    RENEW_BEFORE = timedelta(minutes=5)

    def __init__(
        self,
        settings: ShopSettings,
        keys_get: Callable[[str], str | None],
        *,
        transport: Transport = https_post,
        clock: Clock = system_clock,
        timeout_s: float = 20.0,
    ) -> None:
        self._settings = settings
        self._keys = keys_get
        self._transport = transport
        self._clock = clock
        self._timeout = timeout_s
        self._lock = threading.Lock()
        self._token: str | None = None
        self._until: datetime | None = None
        self._pair: str | None = None  # which client ID + secret the cached token belongs to (hash only)

    def connected(self) -> bool:
        return bool(self._keys("SHOPIFY_ADMIN_TOKEN")) or bool(
            self._keys("SHOPIFY_CLIENT_ID") and self._keys("SHOPIFY_CLIENT_SECRET")
        )

    def invalidate(self, used: str | None = None) -> None:
        """Forget the token — only if it is still the one that was refused (a late 401 for an old token
        never throws away a fresh one)."""
        with self._lock:
            if used is None or used == self._token:
                self._token, self._until = None, None

    def __call__(self) -> str | None:
        fixed = self._keys("SHOPIFY_ADMIN_TOKEN")
        if fixed:
            return fixed
        client_id, secret = self._keys("SHOPIFY_CLIENT_ID"), self._keys("SHOPIFY_CLIENT_SECRET")
        if not client_id or not secret:
            return None
        with self._lock:
            now = self._clock()
            pair = hashlib.sha256(f"{client_id}\x00{secret}".encode()).hexdigest()
            if self._pair != pair:  # other credentials (another app) → never reuse the old app's token
                self._token, self._until, self._pair = None, None, pair
            if self._token and self._until and now < self._until - self.RENEW_BEFORE:
                return self._token
            body = urllib.parse.urlencode(
                {"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}
            ).encode("ascii")
            headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
            try:
                status, _h, raw = self._transport(
                    self._settings.shop, "/admin/oauth/access_token", body, headers, self._timeout
                )
            except ShopError:
                raise
            except (TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
                raise ShopTransient(f"Shopify-Anmeldung nicht erreichbar ({type(exc).__name__}).") from None
            if status in (400, 401, 403):
                raise ShopRejected(
                    "Shopify lehnt Client-ID/Secret ab — Werte in .env prüfen, App installiert?"
                )
            if status == 429 or status >= 500:
                raise ShopTransient(f"Shopify-Anmeldung gerade überlastet ({status}).")
            if status != 200:
                raise ShopPermanent(f"Unerwartete Antwort der Shopify-Anmeldung ({status}).")
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ShopTransient("Antwort der Shopify-Anmeldung unlesbar.") from None
            token = data.get("access_token") if isinstance(data, dict) else None
            lifetime = data.get("expires_in", 86_399) if isinstance(data, dict) else 0
            if not isinstance(token, str) or not token or not isinstance(lifetime, int) or lifetime <= 0:
                raise ShopTransient("Shopify-Anmeldung ohne gültigen Token.")
            self._token, self._until = token, now + timedelta(seconds=min(lifetime, 86_400))
            return token


class ShopClient:
    """Admin GraphQL. ``token`` is asked for per request (Credential Manager), never stored or logged."""

    def __init__(
        self,
        settings: ShopSettings,
        token: Callable[[], str | None],
        *,
        transport: Transport = https_post,
        timeout_s: float = 20.0,
    ) -> None:
        self._settings = settings
        self._token = token
        self._transport = transport
        self._timeout = timeout_s

    def query(self, document: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self._query(document, variables)
        except ShopRejected as exc:
            # a 24-h token may have run out early (app reinstalled, secret rotated): renew once, then trust it
            renew = getattr(self._token, "invalidate", None)
            if renew is None or "Zugang" not in str(exc):
                raise
            renew(getattr(exc, "token", None))
            return self._query(document, variables)

    def _query(self, document: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        token = self._token()
        if not token:
            raise ShopPermanent("Shop nicht verbunden — SHOPIFY_CLIENT_ID und SHOPIFY_CLIENT_SECRET fehlen.")
        body = json.dumps({"query": document, "variables": variables or {}}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Shopify-Access-Token": token,
            "User-Agent": "Ace/2.0 (Noah)",
        }
        path = f"/admin/api/{self._settings.api_version}/graphql.json"
        try:
            status, answer_headers, raw = self._transport(
                self._settings.shop, path, body, headers, self._timeout
            )
        except ShopError:
            raise
        except (TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
            raise ShopTransient(f"Shop nicht erreichbar ({type(exc).__name__}).") from None
        if status in (401, 403):
            refused = ShopRejected(f"Shop lehnt den Zugang ab ({status}) — Token oder Berechtigungen prüfen.")
            refused.token = token  # type: ignore[attr-defined] — which token was refused (never shown)
            raise refused
        if status == 404:
            raise ShopRejected("Shop oder API-Version nicht gefunden (404).")
        if status == 429 or status >= 500:
            raise ShopTransient(f"Shop gerade überlastet ({status}).")
        if status != 200:
            raise ShopPermanent(f"Unerwartete Antwort des Shops ({status}).")
        served = {k.lower(): v for k, v in answer_headers.items()}.get("x-shopify-api-version", "")
        if served != self._settings.api_version:
            # Shopify serves another version when the pinned one is gone — never run on a foreign schema
            raise ShopPermanent(
                f"Shop antwortet mit API-Version „{served or '?'}“ statt {self._settings.api_version} — "
                "Version in shopify.yaml prüfen."
            )
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ShopTransient("Shop-Antwort unlesbar.") from None
        errors = data.get("errors") if isinstance(data, dict) else None
        if errors:
            codes = {str((e.get("extensions") or {}).get("code", "")) for e in errors if isinstance(e, dict)}
            if "THROTTLED" in codes:
                raise ShopTransient("Shop drosselt gerade (Rate-Limit).")
            if "ACCESS_DENIED" in codes:
                raise ShopRejected("Fehlende Berechtigung (Scope) für diese Shop-Aktion.")
            raise ShopPermanent("Shop lehnt die Anfrage ab.")
        result = data.get("data") if isinstance(data, dict) else None
        if not isinstance(result, dict):
            raise ShopTransient("Shop-Antwort ohne Daten.")
        return result

    def mutate(self, document: str, variables: dict[str, Any], root: str) -> dict[str, Any]:
        payload = self.query(document, variables).get(root)
        if not isinstance(payload, dict):
            raise ShopTransient("Shop-Antwort ohne Ergebnis.")
        problems = [e for e in payload.get("userErrors") or [] if isinstance(e, dict)]
        if problems:
            text = "; ".join(str(e.get("message", ""))[:120] for e in problems[:3])
            raise ShopRejected(f"Shop lehnt ab: {text}")
        return payload


# --- GraphQL documents (Admin API, pinned version) ----------------------------------------------------------

Q_PRODUCT = """query($id: ID!) { product(id: $id) { id title status handle descriptionHtml
  seo { title description } } }"""
Q_VARIANT = """query($id: ID!) { productVariant(id: $id) { id title price product { id title } } }"""
_ITEMS = "{ pageInfo { hasNextPage endCursor } nodes { title quantity sku } }"
Q_ORDERS = (
    "query($q: String, $after: String) { orders(first: 50, after: $after, sortKey: UPDATED_AT, query: $q) {\n"
    "  pageInfo { hasNextPage endCursor }\n"
    "  nodes { id name createdAt updatedAt test displayFinancialStatus displayFulfillmentStatus note\n"
    "    currentTotalPriceSet { shopMoney { amount currencyCode } } customer { displayName }\n"
    f"    lineItems(first: 100) {_ITEMS} }} }} }}"
)
#: what the core may hold (``server_shop.py``): that an order exists, never who bought what for how much
Q_ORDER_SIGNS = (
    "query($q: String, $after: String) { orders(first: 50, after: $after, sortKey: UPDATED_AT, query: $q) {\n"
    "  pageInfo { hasNextPage endCursor }\n"
    "  nodes { id name createdAt updatedAt test } } }"
)
Q_ORDER_ITEMS = (
    "query($id: ID!, $after: String) {\n"
    f"  order(id: $id) {{ lineItems(first: 100, after: $after) {_ITEMS} }} }}"
)
_DISCOUNT_FIELDS = """id codeDiscount { ... on DiscountCodeBasic { title status startsAt endsAt usageLimit
  appliesOncePerCustomer minimumRequirement { __typename } context { __typename }
  customerGets { items { __typename } } combinesWith { orderDiscounts productDiscounts shippingDiscounts }
  codes(first: 1) { nodes { code } } codesCount { count }
  customerGets { value { ... on DiscountPercentage { percentage } } } } }"""
Q_DISCOUNT = f"query($id: ID!) {{ codeDiscountNode(id: $id) {{ {_DISCOUNT_FIELDS} }} }}"
Q_DISCOUNT_BY_CODE = (
    f"query($code: String!) {{ codeDiscountNodeByCode(code: $code) {{ {_DISCOUNT_FIELDS} }} }}"
)
M_PRODUCT = """mutation($product: ProductUpdateInput!) { productUpdate(product: $product) {
  product { id } userErrors { field message } } }"""
M_PRICE = """mutation($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
  productVariants { id price } userErrors { field message } } }"""
M_DISCOUNT = """mutation($discount: DiscountCodeBasicInput!) {
  discountCodeBasicCreate(basicCodeDiscount: $discount) {
  codeDiscountNode { id } userErrors { field message } } }"""
M_DISCOUNT_OFF = """mutation($id: ID!) { discountCodeDeactivate(id: $id) {
  codeDiscountNode { id } userErrors { field message } } }"""


def valid_gid(value: str, kind: str) -> bool:
    match = _GID.match(value or "")
    return bool(match and match.group(1) == kind)


def money(value: Any) -> Decimal:
    """A price as Decimal with 2 places — strings only from the API or Noah, never floats."""
    try:
        amount = Decimal(str(value).replace(",", ".").strip())
    except (InvalidOperation, ValueError):
        raise ShopPermanent(f"Kein gültiger Preis: {value!r}") from None
    if not amount.is_finite():
        raise ShopPermanent(f"Kein gültiger Preis: {value!r}")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def text_fields(product: dict[str, Any]) -> dict[str, str]:
    seo = product.get("seo") or {}
    return {
        "title": str(product.get("title") or ""),
        "description": str(product.get("descriptionHtml") or ""),
        "seo_title": str(seo.get("title") or ""),
        "seo_description": str(seo.get("description") or ""),
    }


def discount_state(node: dict[str, Any] | None) -> dict[str, Any] | None:
    """The parts of a discount Ace created and compares before undoing it (None = gone)."""
    if not isinstance(node, dict):
        return None
    code = node.get("codeDiscount") or {}
    codes = ((code.get("codes") or {}).get("nodes")) or [{}]
    value = (code.get("customerGets") or {}).get("value") or {}
    percentage = value.get("percentage")
    gets = code.get("customerGets") or {}
    return {
        "id": str(node.get("id") or ""),
        "code": str(codes[0].get("code") or "").upper(),
        "percent": round(float(percentage) * 100, 2) if isinstance(percentage, int | float) else None,
        "starts_at": str(code.get("startsAt") or ""),
        "ends_at": str(code.get("endsAt") or ""),
        "active": str(code.get("status") or "") in ("ACTIVE", "SCHEDULED"),
        "scope": json.dumps(
            {
                "items": ((gets.get("items") or {}).get("__typename")),
                "context": ((code.get("context") or {}).get("__typename")),
                "minimum": ((code.get("minimumRequirement") or {}).get("__typename")),
                "usage_limit": code.get("usageLimit"),
                "once": code.get("appliesOncePerCustomer"),
                "combines": code.get("combinesWith"),
                "codes": (code.get("codesCount") or {}).get("count"),
            },
            sort_keys=True,
        ),
    }


TEXT_LIMITS = {"title": 255, "description": 20_000, "seo_title": 70, "seo_description": 320}


_HIDING_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|opacity\s*:\s*0(?:\.0*)?\s*(?:;|$)"
    r"|color\s*:\s*transparent|(?:width|height)\s*:\s*0|clip|position\s*:\s*absolute|text-indent\s*:\s*-",
    re.I,
)
_HIDING_CLASS = re.compile(r"hidden|sr-only|visually|invisible|screen-reader|offscreen", re.I)
_BLOCK = frozenset(
    "p br div li ul ol h1 h2 h3 h4 h5 h6 blockquote tr td th table section article header footer hr".split()
)
_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())


class _Visible(HTMLParser):
    """Text outside every element that could hide it (style, hidden, aria-hidden, hiding classes)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._stack: list[bool] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK:
            self.parts.append(
                " "
            )  # words only part at structural boundaries — „Anlage<b>beratung</b>“ is one
        if tag in _VOID:
            return
        names = {k.lower(): (v or "") for k, v in attrs}
        hides = (
            "hidden" in names
            or names.get("aria-hidden", "").lower() == "true"
            or bool(_HIDING_STYLE.search(names.get("style", "")))
            or bool(_HIDING_CLASS.search(names.get("class", "")))
            or tag in ("template", "noscript", "details", "title")
        )
        self._stack.append(hides or (bool(self._stack) and self._stack[-1]))

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCK:
            self.parts.append(" ")
        if tag not in _VOID and self._stack:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        if not (self._stack and self._stack[-1]):
            self.parts.append(data)


def visible(text: str) -> str:
    """What a customer sees: hidden elements dropped, tags out, entities resolved, whitespace folded."""
    parser = _Visible()
    parser.feed(text)
    parser.close()
    return " ".join("".join(parser.parts).split()).lower()


_ALLOWED_TAGS = frozenset("p br strong b em i u ul ol li h2 h3 h4 a span blockquote".split())
_ALLOWED_ATTRS = {"a": frozenset({"href"})}


class _Markup(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.bad = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        allowed = _ALLOWED_ATTRS.get(tag, frozenset())
        if tag not in _ALLOWED_TAGS or any(k.lower() not in allowed for k, _v in attrs):
            self.bad = True
        for k, v in attrs:
            if k.lower() == "href" and not re.match(r"^(https://|mailto:)", (v or "").strip(), re.I):
                self.bad = True

    def handle_comment(self, data: str) -> None:
        self.bad = True


def _active(value: str) -> bool:
    """Active HTML in the raw text OR once entities are decoded and the tabs/new lines a browser drops are
    gone (Codex 17.16: ``java&#115;cript:``, ``java\tscript:``) — undo included."""
    decoded = re.sub(r"[\t\n\r\x00]", "", html.unescape(html.unescape(value)))
    return bool(_ACTIVE_HTML.search(value) or _ACTIVE_HTML.search(decoded))


def markup_ok(text: str) -> bool:
    parser = _Markup()
    parser.feed(text)
    parser.close()
    return not parser.bad


def text_invalid(after: dict[str, str], *, strict: bool = True) -> bool:
    """Hard limits that no approval overrides: too long, active HTML (incl. comments), empty title — and,
    for text Ace writes (``strict``), only allowlisted markup. ``strict=False`` = putting Noah's own earlier
    text back (undo): only the active-HTML and length limits apply."""
    for name, value in after.items():
        if name not in TEXT_LIMITS or len(value) > TEXT_LIMITS[name] or _active(value):
            return True
        if strict and name == "description" and not markup_ok(value):
            return True
        if strict and name != "description" and "<" in value:
            return True
    return "title" in after and not after["title"].strip()


def notice_kinds(text: str) -> set[str]:
    """Which legal notices (anlage / steuer / recht) the visible text carries, in any wording."""
    kinds: set[str] = set()
    for match in _NOTICE.finditer(visible(text).lower()):
        part = match.group(0)
        kinds |= {kind for kind, words in _NOTICE_KINDS if any(w in part for w in words)}
    return kinds


def _plain(text: str) -> str:
    return " ".join(visible(text).lower().split())


def notice_removed(before: dict[str, str], after: dict[str, str]) -> bool:
    """Would a legal notice disappear from or change in what customers see (per field)? Never allowed: every
    notice of the old text must still stand word for word in the new one (Noah edits them himself)."""
    for name, old in before.items():
        new = _plain(after.get(name, old))
        plain = _plain(old)
        for match in _NOTICE.finditer(plain):
            if not notice_kinds(match.group(0)):
                continue
            # r3/r4: the WHOLE sentence carrying the notice — from the previous sentence end to its own — must
            # stand in the new text with the same boundaries („… advice is excluded“, „does not apply: …“)
            start = max(plain.rfind(c, 0, match.start()) for c in ".!?") + 1
            tail = re.search(r"[.!?]|$", plain[match.end() :])
            end = match.end() + (tail.end() if tail else 0)
            sentence = plain[start:end].strip()
            if not re.search(rf"(?:^|[.!?]\s*){re.escape(sentence)}(?:\s|$)", new):
                return True
    return False


def price_out_of_limit(old: Decimal, new: Decimal, pct: int) -> bool:
    if old <= 0:
        return True
    return abs(new - old) / old * 100 > Decimal(pct)


# --- store ------------------------------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS shop_ops (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, label TEXT NOT NULL, before TEXT NOT NULL,
    after TEXT NOT NULL, state TEXT NOT NULL, by TEXT NOT NULL, undo_of TEXT, counts INTEGER NOT NULL,
    created_at TEXT NOT NULL, finished_at TEXT, sending_at TEXT);
CREATE TABLE IF NOT EXISTS shop_undo_requests (request TEXT PRIMARY KEY, change_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shop_notified (
    order_id TEXT NOT NULL, channel TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (order_id, channel));
CREATE INDEX IF NOT EXISTS shop_ops_at ON shop_ops (created_at);
CREATE UNIQUE INDEX IF NOT EXISTS shop_ops_one_open ON shop_ops (target) WHERE state='pending';
CREATE TABLE IF NOT EXISTS shop_orders (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    test INTEGER NOT NULL, financial TEXT NOT NULL, fulfillment TEXT NOT NULL, total TEXT NOT NULL,
    currency TEXT NOT NULL, customer TEXT NOT NULL, items TEXT NOT NULL, incomplete INTEGER NOT NULL,
    note TEXT NOT NULL, stage TEXT NOT NULL, announced INTEGER NOT NULL, seen_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS shop_orders_name ON shop_orders (name);
CREATE TABLE IF NOT EXISTS shop_cursor (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shop_core_sent (order_id TEXT PRIMARY KEY, stage TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shop_health (
    name TEXT PRIMARY KEY, ok INTEGER NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL);
"""


@dataclass(frozen=True)
class Change:
    id: str
    kind: str
    target: str
    label: str
    before: dict[str, Any]
    after: dict[str, Any]
    state: str
    by: str
    undo_of: str | None
    created_at: str


@dataclass(frozen=True)
class Order:
    id: str
    name: str
    created_at: str
    test: bool
    financial: str
    fulfillment: str
    total: str
    currency: str
    customer: str
    items: tuple[dict[str, Any], ...]
    incomplete: bool
    note: str
    stage: str


@dataclass
class PollReport:
    new: list[Order] = field(default_factory=list)
    updated: int = 0
    pages: int = 0


def _change(row: Any) -> Change:
    return Change(
        row["id"], row["kind"], row["target"], row["label"],
        json.loads(row["before"]), json.loads(row["after"]),
        row["state"], row["by"], row["undo_of"], row["created_at"],
    )  # fmt: skip


def _order(row: Any) -> Order:
    return Order(
        row["id"], row["name"], row["created_at"], bool(row["test"]), row["financial"], row["fulfillment"],
        row["total"], row["currency"], row["customer"], tuple(json.loads(row["items"])),
        bool(row["incomplete"]), row["note"], row["stage"],
    )  # fmt: skip


class ShopStore:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)
        if "sending_at" not in {r["name"] for r in db.query("PRAGMA table_info(shop_ops)")}:
            db.script("ALTER TABLE shop_ops ADD COLUMN sending_at TEXT")

    # operation journal ------------------------------------------------------------------------------------
    def prepare(
        self,
        kind: str,
        target: str,
        label: str,
        before: dict[str, Any],
        after: dict[str, Any],
        by: str,
        *,
        daily: tuple[datetime, int] | None = None,
        undo_of: str | None = None,
    ) -> Change:
        """Journal an operation BEFORE it is sent. ``daily`` = (day start, limit): the quota is reserved in
        the same transaction (two parallel changes can never both be number 20). Raises ``ShopBusy`` when
        another operation on this target is still open."""
        moment = self._clock()
        now = to_wire(moment)
        op_id = uuid.uuid4().hex[:20]  # unique even for the same change twice in one moment
        with self._db.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM shop_ops WHERE target=? AND state='pending'", (target,)
            ).fetchone():
                raise ShopBusy("An diesem Produkt läuft gerade schon eine Änderung — gleich noch einmal.")
            if daily is not None:
                start, limit = daily
                # the day of THIS entry (Codex 17.19): a midnight between the caller's look at the clock and
                # this transaction must not count the change for yesterday
                start = max(start, berlin_midnight(moment))
                used = self._count(conn, start)
                if used >= limit:
                    raise ShopPermanent("Tageslimit für Shop-Änderungen erreicht.")
            conn.execute(
                "INSERT INTO shop_ops (id, kind, target, label, before, after, state, by, undo_of, counts,"
                " created_at) VALUES (?,?,?,?,?,?, 'pending', ?, ?, ?, ?)",
                (op_id, kind, target, label[:200], json.dumps(before, ensure_ascii=False),
                 json.dumps(after, ensure_ascii=False), by, undo_of, int(undo_of is None), now),
            )  # fmt: skip
        found = self.change(op_id)
        assert found is not None
        return found

    def finish(
        self, op_id: str, state: str, *, after: dict[str, Any] | None = None, proven: bool = False
    ) -> bool:
        """pending → applied | failed | conflict (``after`` may add what Shopify returned, e.g. an id). An
        applied undo marks its original ``undone`` in the same transaction. ``proven``: Shopify's own answer
        said it took the change — that beats a recovery that meanwhile guessed ``failed``/``conflict`` from
        a stalled writer (PC asleep between claim and send, Codex 39.14)."""
        if state not in ("applied", "failed", "conflict"):
            raise ValueError(state)
        now = to_wire(self._clock())
        with self._db.transaction() as conn:
            settled = "('pending','failed','conflict')" if proven and state == "applied" else "('pending')"
            row = conn.execute(
                f"SELECT undo_of FROM shop_ops WHERE id=? AND state IN {settled}", (op_id,)
            ).fetchone()
            if row is None:
                return False
            if after is not None:
                conn.execute(
                    "UPDATE shop_ops SET after=? WHERE id=?", (json.dumps(after, ensure_ascii=False), op_id)
                )
            conn.execute("UPDATE shop_ops SET state=?, finished_at=? WHERE id=?", (state, now, op_id))
            if state == "applied" and row["undo_of"]:
                conn.execute(
                    "UPDATE shop_ops SET state='undone', finished_at=? WHERE id=? AND state='applied'",
                    (now, row["undo_of"]),
                )
            return True

    def claim_send(self, op_id: str) -> bool:
        """Right before the request: the operation is still ours (pending, not yet handed to recovery).
        Recovery only settles operations whose start AND send claim are older than ``STALE_OPERATION`` —
        far longer than one request may take (timeout 20 s)."""
        now = self._clock()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE shop_ops SET sending_at=? WHERE id=? AND state='pending' AND created_at > ?",
                (to_wire(now), op_id, to_wire(now - STALE_OPERATION)),
            )
            return cursor.rowcount > 0

    def set_after(self, op_id: str, after: dict[str, Any]) -> None:
        """What Shopify actually made of an applied change (e.g. a discount's full definition)."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE shop_ops SET after=? WHERE id=? AND state='applied'",
                (json.dumps(after, ensure_ascii=False), op_id),
            )

    def change(self, op_id: str) -> Change | None:
        rows = self._db.query("SELECT * FROM shop_ops WHERE id=?", (op_id,))
        return _change(rows[0]) if rows else None

    def last_applied(self) -> Change | None:
        rows = self._db.query(
            "SELECT * FROM shop_ops WHERE state='applied' AND undo_of IS NULL"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1"
        )
        return _change(rows[0]) if rows else None

    def last_undo_at(self) -> datetime | None:
        rows = self._db.query(
            "SELECT finished_at FROM shop_ops WHERE undo_of IS NOT NULL AND state='applied'"
            " ORDER BY finished_at DESC LIMIT 1"
        )
        return from_wire(rows[0]["finished_at"]) if rows else None

    def recent_changes(self, limit: int = 10) -> list[Change]:
        rows = self._db.query(
            "SELECT * FROM shop_ops WHERE undo_of IS NULL ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        )
        return [_change(r) for r in rows]

    def open_operations(self, older_than: datetime) -> list[Change]:
        rows = self._db.query(
            "SELECT * FROM shop_ops WHERE state='pending' AND COALESCE(sending_at, created_at) <= ?",
            (to_wire(older_than),),
        )
        return [_change(r) for r in rows]

    def age(self, op: Change) -> timedelta:
        """Since the operation was SENT (or prepared, if never sent) — the window in which Shopify may still
        commit a request whose answer got lost is measured from the send (Codex review round 3)."""
        rows = self._db.query(
            "SELECT COALESCE(sending_at, created_at) AS t FROM shop_ops WHERE id=?", (op.id,)
        )
        return self._clock() - from_wire(rows[0]["t"] if rows else op.created_at)

    # "the last change" bound to ONE request (a retry of it means the same change) -------------------------
    def undo_binding(self, request: str) -> str | None:
        rows = self._db.query("SELECT change_id FROM shop_undo_requests WHERE request=?", (request,))
        return rows[0]["change_id"] if rows else None

    def bind_undo(self, request: str, change_id: str) -> str:
        """First binding wins (two parallel retries agree on one change)."""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO shop_undo_requests (request, change_id) VALUES (?, ?)",
                (request, change_id),
            )
            return str(
                conn.execute(
                    "SELECT change_id FROM shop_undo_requests WHERE request=?", (request,)
                ).fetchone()[0]
            )

    @staticmethod
    def _count(conn: Any, since: datetime) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM shop_ops WHERE counts=1 AND state != 'failed' AND created_at >= ?",
            (to_wire(since),),
        ).fetchone()
        return int(row["n"])

    def changes_since(self, since: datetime) -> int:
        """Changes Ace made or is making (failed ones and undos do not count)."""
        with self._db.transaction() as conn:
            return self._count(conn, since)

    # orders -----------------------------------------------------------------------------------------------
    def cursor(self, name: str = "orders_updated_at") -> str | None:
        rows = self._db.query("SELECT value FROM shop_cursor WHERE name=?", (name,))
        return rows[0]["value"] if rows else None

    def clear_cursor(self, *names: str) -> None:
        with self._db.transaction() as conn:
            for name in names:
                conn.execute("DELETE FROM shop_cursor WHERE name=?", (name,))

    def set_cursor(self, name: str, value: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO shop_cursor (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET"
                " value=excluded.value",
                (name, value),
            )

    def upsert_orders(self, nodes: list[dict[str, Any]], *, known_until: str | None) -> PollReport:
        """Store one page in one transaction. A new order is announced unless it existed before the
        baseline (``known_until``: created at or before that moment). An existing order gets every
        Shopify-owned field refreshed — only when the snapshot is newer (a stale poll never rolls back);
        Ace's own pipeline stage stays."""
        report = PollReport()
        now = to_wire(self._clock())
        with self._db.transaction() as conn:
            for node in nodes:
                order_id = str(node.get("id") or "")
                try:  # one wire format, so comparisons are exact
                    updated = to_wire(from_wire(str(node.get("updatedAt"))))
                    created = to_wire(from_wire(str(node.get("createdAt") or node.get("updatedAt"))))
                except (TypeError, ValueError):
                    continue
                if not valid_gid(order_id, "Order"):
                    continue
                total = ((node.get("currentTotalPriceSet") or {}).get("shopMoney")) or {}
                items = [
                    {"title": str(i.get("title") or "")[:200], "quantity": int(i.get("quantity") or 0),
                     "sku": str(i.get("sku") or "")[:64]}
                    for i in node.get("_items") or [] if isinstance(i, dict)
                ]  # fmt: skip
                fields = (
                    str(node.get("name") or "")[:40], created, updated, int(bool(node.get("test"))),
                    str(node.get("displayFinancialStatus") or "")[:40],
                    str(node.get("displayFulfillmentStatus") or "")[:40],
                    str(total.get("amount") or "0")[:20], str(total.get("currencyCode") or "")[:3],
                    str((node.get("customer") or {}).get("displayName") or "")[:120],
                    json.dumps(items, ensure_ascii=False), int(bool(node.get("_incomplete"))),
                    str(node.get("note") or "")[:2000],
                )  # fmt: skip
                old = known_until is not None and created <= known_until
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO shop_orders (id, name, created_at, updated_at, test, financial,"
                    " fulfillment, total, currency, customer, items, incomplete, note, stage, announced,"
                    " seen_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'erfasst', ?, ?)",
                    (order_id, *fields, int(old), now),
                )
                if cursor.rowcount > 0:
                    if not old:
                        row = conn.execute("SELECT * FROM shop_orders WHERE id=?", (order_id,)).fetchone()
                        report.new.append(_order(row))
                    continue
                refreshed = conn.execute(
                    "UPDATE shop_orders SET name=?, created_at=?, updated_at=?, test=?, financial=?,"
                    " fulfillment=?, total=?, currency=?, customer=?, items=?, incomplete=?, note=?"
                    " WHERE id=? AND updated_at < ?",
                    (*fields, order_id, updated),
                )
                report.updated += refreshed.rowcount
        return report

    def unannounced(self, channel: str | None = None) -> list[Order]:
        """New orders (never the baseline ones) not yet delivered to ``channel`` (None: to no channel)."""
        if channel is None:
            rows = self._db.query(
                "SELECT * FROM shop_orders o WHERE announced=0 AND NOT EXISTS"
                " (SELECT 1 FROM shop_notified n WHERE n.order_id=o.id) ORDER BY created_at"
            )
        else:
            rows = self._db.query(
                "SELECT * FROM shop_orders o WHERE announced=0 AND NOT EXISTS"
                " (SELECT 1 FROM shop_notified n WHERE n.order_id=o.id AND n.channel=?) ORDER BY created_at",
                (channel,),
            )
        return [_order(r) for r in rows]

    def mark_delivered(self, channel: str, order_ids: list[str]) -> None:
        """Only after this channel delivered (a failure there is retried — other channels do not count)."""
        now = to_wire(self._clock())
        with self._db.transaction() as conn:
            for order_id in order_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO shop_notified (order_id, channel, at) VALUES (?, ?, ?)",
                    (order_id, channel, now),
                )

    def orders_created_since(self, since_utc: str) -> list[Order]:
        """EVERY order created at or after that moment (analytics: no silent cut-off)."""
        rows = self._db.query(
            "SELECT * FROM shop_orders WHERE created_at >= ? ORDER BY created_at", (since_utc,)
        )
        return [_order(r) for r in rows]

    def orders(self, limit: int = 15) -> list[Order]:
        rows = self._db.query("SELECT * FROM shop_orders ORDER BY created_at DESC LIMIT ?", (limit,))
        return [_order(r) for r in rows]

    def order_by_name(self, name: str) -> Order | None:
        wanted = "#" + name.strip().lstrip("#")
        rows = self._db.query("SELECT * FROM shop_orders WHERE name=? OR name=?", (wanted, wanted[1:]))
        return _order(rows[0]) if len(rows) == 1 else None

    def real_orders_in(self, *stages: str) -> list[Order]:
        marks = ",".join("?" * len(stages))
        rows = self._db.query(
            f"SELECT * FROM shop_orders WHERE test=0 AND stage IN ({marks}) ORDER BY created_at", stages
        )
        return [_order(r) for r in rows]

    def unsent_stages(self) -> list[tuple[str, str]]:
        """(order id, stage) of real orders whose stage the core has not got yet (``shop_pipeline``) — the
        first ``erfasst`` too (Codex 17.24: the core must not depend on its own Shopify poll to know it)."""
        rows = self._db.query(
            "SELECT o.id, o.stage FROM shop_orders o LEFT JOIN shop_core_sent s ON s.order_id = o.id"
            " WHERE o.test = 0 AND s.stage IS NOT o.stage ORDER BY o.created_at"
        )
        return [(r["id"], r["stage"]) for r in rows]

    def mark_sent(self, order_id: str, stage: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO shop_core_sent (order_id, stage) VALUES (?, ?)"
                " ON CONFLICT(order_id) DO UPDATE SET stage = excluded.stage",
                (order_id, stage),
            )

    def open_orders(self) -> int:
        rows = self._db.query("SELECT COUNT(*) AS n FROM shop_orders WHERE stage != 'geliefert' AND test=0")
        return int(rows[0]["n"])

    def set_stage(self, order_id: str, stage: str, *, was: str | None = None) -> bool:
        """``was``: only while the order is still at that stage (a newer change in between wins)."""
        if stage not in PIPELINE_STAGES:
            raise ValueError(stage)
        with self._db.transaction() as conn:
            return (
                conn.execute(
                    "UPDATE shop_orders SET stage=? WHERE id=? AND (? IS NULL OR stage=?)",
                    (stage, order_id, was, was),
                ).rowcount
                > 0
            )

    # health -----------------------------------------------------------------------------------------------
    def set_health(self, ok: bool, detail: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO shop_health (name, ok, detail, at) VALUES ('shop', ?, ?, ?) ON CONFLICT(name)"
                " DO UPDATE SET ok=excluded.ok, detail=excluded.detail, at=excluded.at",
                (int(ok), detail[:300], to_wire(self._clock())),
            )

    def health(self) -> tuple[bool, str, str] | None:
        rows = self._db.query("SELECT ok, detail, at FROM shop_health WHERE name='shop'")
        return (bool(rows[0]["ok"]), rows[0]["detail"], rows[0]["at"]) if rows else None


def _all_items(client: ShopClient, node: dict[str, Any], go: Callable[[], bool] = lambda: True) -> None:
    """Every line item of an order (paged); ``_incomplete`` when even MAX_ITEM_PAGES were not enough. A stop
    between pages leaves it incomplete (Codex 17.13) — the page is then not stored (``poll_orders``)."""
    connection = node.get("lineItems") or {}
    items = list(connection.get("nodes") or [])
    page = connection.get("pageInfo") or {}
    pages = 1
    while page.get("hasNextPage") and pages < MAX_ITEM_PAGES:
        if not go():
            raise ShopError("Abgebrochen.")
        more = (
            client.query(Q_ORDER_ITEMS, {"id": node["id"], "after": page.get("endCursor")}).get("order") or {}
        )
        connection = more.get("lineItems") or {}
        items += list(connection.get("nodes") or [])
        page = connection.get("pageInfo") or {}
        pages += 1
    node["_items"] = items
    node["_incomplete"] = bool(page.get("hasNextPage"))


def poll_orders(
    store: ShopStore,
    client: ShopClient,
    *,
    clock: Clock = system_clock,
    overlap: timedelta = timedelta(minutes=2),
    document: str = Q_ORDERS,
    go: Callable[[], bool] = lambda: True,
) -> PollReport:
    """One poll over the pages updated since the cursor (minus an overlap — duplicates fall out by id).

    * A failure halfway replays next round (the cursor moves only when a scan is through).
    * A backlog bigger than ``MAX_PAGES`` continues next round exactly where it stopped (query + page cursor
      are kept) — never "the same first pages again" (Codex review round 2).
    * Baseline: the first poll fixes a moment (``baseline_until``) — orders created up to then are known,
      never announced; it counts as done only after all its pages."""
    cursor = store.cursor()
    known_until = store.cursor("baseline_until")
    if cursor is None and known_until is None:
        known_until = to_wire(clock())
        store.set_cursor("baseline_until", known_until)
    after = store.cursor("scan_after")
    if after is not None:  # continue an unfinished scan with the same query
        query = store.cursor("scan_query") or None
        newest = store.cursor("scan_newest") or cursor
    else:
        query = f"updated_at:>'{to_wire(from_wire(cursor) - overlap)}'" if cursor is not None else None
        newest = cursor
    report = PollReport()
    while True:
        if not go():  # stopped between pages: the cursor stays, the next round replays
            return report
        data = client.query(document, {"q": query, "after": after}).get("orders") or {}
        nodes = [n for n in data.get("nodes") or [] if isinstance(n, dict)]
        for node in nodes:
            _all_items(client, node, go)
        if not go():  # Codex 17.13: a stop during the item pages stores nothing — the round replays
            return report
        page = store.upsert_orders(nodes, known_until=known_until)
        report.new += page.new
        report.updated += page.updated
        report.pages += 1
        for node in nodes:
            try:
                stamp = to_wire(from_wire(str(node.get("updatedAt"))))
            except (TypeError, ValueError):
                continue
            newest = max(newest or stamp, stamp)
        info = data.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        after = info.get("endCursor")
        if report.pages >= MAX_PAGES:  # enough for one round: remember exactly where to go on
            store.set_cursor("scan_query", query or "")
            store.set_cursor("scan_after", str(after))
            if newest is not None:
                store.set_cursor("scan_newest", newest)
            return report
    store.set_cursor("orders_updated_at", newest or known_until or to_wire(clock()))
    store.clear_cursor("scan_query", "scan_after", "scan_newest")
    return report
