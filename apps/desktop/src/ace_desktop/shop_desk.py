"""The shop desk (M6c, PLAN §12/§14): what Ace does with Noah's Shopify shop, on the PC until M5d.

* **Every change is a kernel tool** (``shopify.product_text``, ``.price_change``, ``.discount``, ``.undo``):
  the policy decides, with checks that read the LIVE shop — never a value the caller claims:
  price ±``limits.shopify.price_change_pct`` · discount ≤ ``discount_max_pct`` and ≤ 31 days ·
  ``changes_per_day``. Outside → Noah's approval card. Hard limits (legal notices disappearing, active HTML,
  absurd values) are blocked — and checked again inside the tool, also after an approval.
* **Journal first, then Shopify:** each change is stored as ``pending`` (quota reserved atomically, one open
  operation per target) before the request; right before sending the live value must still equal the
  journalled before-value. Unclear outcomes are settled by reading the shop (``settle``).
* **Undo** puts "before" back only while the shop still shows exactly Ace's "after", through the same
  guardrails as a change; "the last change" works only without an approval (an approval always names the
  change — the HUD window offers one button per change).
* **Voice and Telegram never carry shop data** (``sensitive``): only "erledigt"/counts; values, products,
  customers and amounts are in the HUD window "Shop". Order notices count as delivered only after they were.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ace_core import shop_pipeline
from ace_core.shop_pipeline import TOOL as SHOP_STAGE
from ace_core.shopify import (
    CODE,
    M_DISCOUNT,
    M_DISCOUNT_OFF,
    M_PRICE,
    M_PRODUCT,
    PIPELINE_STAGES,
    Q_DISCOUNT,
    Q_DISCOUNT_BY_CODE,
    Q_PRODUCT,
    Q_VARIANT,
    STALE_OPERATION,
    Change,
    ShopClient,
    ShopError,
    ShopPermanent,
    ShopRejected,
    ShopSettings,
    ShopStore,
    ShopTokens,
    discount_state,
    money,
    notice_removed,
    poll_orders,
    price_out_of_limit,
    text_fields,
    text_invalid,
    valid_gid,
)
from ace_kernel.clock import Clock, from_wire, system_clock
from ace_kernel.executor import RUNNING_CONTEXT

from .mail_desk import Notice, strictest

BERLIN = ZoneInfo("Europe/Berlin")
WINDOW_ROWS = 12
KIND_DE = {"product_text": "Produkttext", "price": "Preis", "discount": "Rabattcode"}
STAGE_DE = {"erfasst": "Erfasst", "briefing": "Briefing", "in_arbeit": "In Arbeit", "geliefert": "Geliefert"}
MAX_DISCOUNT_DAYS = 31
#: Shopify's full definition of a new discount is journalled only within this time after creating it.
DISCOUNT_SNAPSHOT_WINDOW = timedelta(minutes=15)
#: What Ace creates (all products, all customers) as Shopify names it — a snapshot showing anything else is
#: not Ace's original. (Unknown names on the live shop only make undo refuse — the safe side; live smoke.)
CREATED_ITEMS = "AllDiscountItems"
CREATED_CONTEXT = "DiscountBuyerSelectionAll"
#: "Die letzte Änderung rückgängig" right after an undo: maybe a repeat of a lost answer → not again blindly.
UNDO_REPEAT_GUARD = timedelta(seconds=90)
UNDO_BUTTONS = 3
TEXT_NAMES = ("title", "description", "seo_title", "seo_description")


class ShopAlreadyDone(ShopError):
    """The same undo request ran before — its outcome, not a second undo."""


@dataclass
class ShopNews:
    """What one poll has to say — ``order_ids`` are marked announced only after delivery."""

    notices: list[Notice] = field(default_factory=list)
    order_ids: list[str] = field(default_factory=list)


def _wanted_text(args: dict[str, Any]) -> dict[str, str]:
    return {n: str(args.get(n) or "") for n in TEXT_NAMES if str(args.get(n) or "")}


class ShopDesk:
    def __init__(
        self,
        *,
        kernel: Any,
        store: ShopStore,
        settings: ShopSettings,
        keys_get: Callable[[str], str | None],
        clock: Clock = system_clock,
        client: ShopClient | None = None,
        blockers: Any = None,
    ) -> None:
        self.kernel = kernel
        self.blockers = blockers
        self.store = store
        self.settings = settings
        self._keys = keys_get
        self._clock = clock
        self.tokens = ShopTokens(settings, keys_get, clock=clock)
        self.client = client or ShopClient(settings, self.tokens)
        #: ``PcDuties.send`` — stage changes to the core (``ace_core.shop_pipeline``); None = no core
        self.report: Callable[[str, dict[str, Any]], None] | None = None
        self._syncing = threading.Lock()

    @property
    def connected(self) -> bool:
        return self.tokens.connected()

    @property
    def limits(self) -> dict[str, Any]:
        raw = self.kernel.policy.config.limits.get("shopify") or {}
        return raw if isinstance(raw, dict) else {}

    def _limit(self, name: str, fallback: int) -> int:
        value = self.limits.get(name, fallback)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else fallback

    def _day(self) -> tuple[datetime, int]:
        """Today in Noah's time zone + the daily limit (undos and failed changes do not count)."""
        midnight = self._clock().astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight.astimezone(UTC), self._limit("changes_per_day", 20)

    def _daily(self) -> str | None:
        start, limit = self._day()
        return "rule:shopify.daily_limit" if self.store.changes_since(start) >= limit else None

    # --- live reads ------------------------------------------------------------------------------------
    def product(self, product_id: str) -> dict[str, Any]:
        if not valid_gid(product_id, "Product"):
            raise ShopPermanent("Unbekannte Produkt-ID.")
        product = self.client.query(Q_PRODUCT, {"id": product_id}).get("product")
        if not isinstance(product, dict):
            raise ShopPermanent("Produkt nicht gefunden.")
        return product

    def variant(self, variant_id: str) -> dict[str, Any]:
        if not valid_gid(variant_id, "ProductVariant"):
            raise ShopPermanent("Unbekannte Varianten-ID.")
        variant = self.client.query(Q_VARIANT, {"id": variant_id}).get("productVariant")
        if not isinstance(variant, dict):
            raise ShopPermanent("Variante nicht gefunden.")
        return variant

    def _discount(self, discount_id: str) -> dict[str, Any] | None:
        return discount_state(self.client.query(Q_DISCOUNT, {"id": discount_id}).get("codeDiscountNode"))

    # --- the tools' deterministic checks (policy risk_for; an exception there means "ask") ---------------
    def text_risk(self, args: dict[str, Any]) -> str | None:
        wanted = _wanted_text(args)
        if not wanted or text_invalid(wanted):  # static checks first — no network needed to refuse
            return "blocked"
        before = text_fields(self.product(str(args.get("product_id", ""))))
        if notice_removed(before, wanted):
            return "blocked"  # Brain: legal notices are never removed — not even with an approval
        return self._daily()

    def price_risk(self, args: dict[str, Any]) -> str | None:
        new = money(args.get("price"))
        if new <= 0:
            return "blocked"  # free or negative: never by Ace
        old = money(self.variant(str(args.get("variant_id", ""))).get("price"))
        out = price_out_of_limit(old, new, self._limit("price_change_pct", 30))
        return strictest("rule:shopify.price_outside_limit" if out else None, self._daily())

    @staticmethod
    def _discount_invalid(code: str, percent: Any, days: Any) -> bool:
        return (
            not CODE.match(code)
            or not isinstance(percent, int)
            or isinstance(percent, bool)
            or not 1 <= percent <= 100
            or not isinstance(days, int)
            or isinstance(days, bool)
            or not 1 <= days <= 365
        )

    def discount_risk(self, args: dict[str, Any]) -> str | None:
        code = str(args.get("code", "")).strip().upper()
        percent, days = args.get("percent"), args.get("days")
        if self._discount_invalid(code, percent, days):
            return "blocked"
        large = percent > self._limit("discount_max_pct", 30) or days > MAX_DISCOUNT_DAYS
        return strictest("rule:shopify.discount_large" if large else None, self._daily())

    def undo_risk(self, args: dict[str, Any]) -> str | None:
        """The inverse goes through the same guardrails as a change (a −30 % change undone is +43 %). A retry
        of a request that already undid its change has nothing left to check."""
        try:
            change = self._undo_target(str(args.get("change_id", "")), approved=False, checking=True)
        except ShopAlreadyDone:
            return None
        if change.kind == "price":
            if money(change.before["price"]) <= 0:
                return "blocked"  # Codex 17.17: a price of 0 is never written, not even back
            back = price_out_of_limit(
                money(change.after["price"]),
                money(change.before["price"]),
                self._limit("price_change_pct", 30),
            )
            return "rule:shopify.price_outside_limit" if back else None
        if change.kind == "product_text":
            current = text_fields(self.product(change.target))
            invalid = text_invalid(change.before, strict=False) or notice_removed(current, change.before)
            return "blocked" if invalid else None
        return None

    # --- one operation: journal → final read → send → settle -------------------------------------------
    def _run(
        self, op: Change, current: Callable[[], dict[str, Any]], send: Callable[[], dict[str, Any] | None]
    ) -> None:
        """``current()`` reads the live value in the journal's shape; it must still be ``op.before`` right
        before sending (a change in between → no write, ``failed``).

        Only a PROVEN rejection (Shopify said no: ``ShopPermanent``, or we never sent) ends as ``failed``. Any
        other failure after sending is an unknown outcome: the operation stays ``pending`` — quota and the
        target lock stay reserved — until reading the shop settles it (Codex review round 2)."""
        sent = False
        try:
            if current() != op.before:
                raise ShopError("Der Shop hat sich gerade geändert — ich schreibe nichts darüber.")
            self.kernel.killswitch.ensure_allowed()  # right before the remote change
            ctx = RUNNING_CONTEXT.get()
            gate = getattr(getattr(self.kernel, "executor", None), "epoch", None)  # command still runs)
            paused = gate.blocks(
                live=bool(ctx and ctx.live), actor=ctx.actor if ctx else "system", mutating=True
            ) if gate is not None else None  # fmt: skip
            if paused:
                raise ShopError(f"{paused} — nichts geändert.")
            if not self.store.claim_send(op.id):  # recovery took it over (we stalled) → never send late
                raise ShopError("Diese Änderung hat zu lange gedauert — ich sende sie nicht mehr.")
            sent = True
            extra = send()
        except ShopRejected:  # Shopify PROVABLY did not take it
            self.store.finish(op.id, "failed")
            raise
        except BaseException:  # sent → unknown (also a wrong version header on the answer)
            if sent:
                self.settle(op)  # unclear: applied → applied, anything else stays open for later rounds
            else:
                self.store.finish(op.id, "failed")
            raise
        self.store.finish(op.id, "applied", after=(op.after | extra) if extra else None, proven=True)

    def settle(self, op: Change, current: Callable[[], dict[str, Any]] | None = None) -> str:
        """Settle an unclear operation by reading the shop: shows "after" → applied, "before" → failed,
        anything else → conflict (Noah looks in the window)."""
        reader = current or self._reader(op)
        try:
            now = reader()
        except ShopError:
            return "pending"  # still unknown — next round
        seen = {k: v for k, v in now.items() if k != "id"}
        target = {k: v for k, v in op.after.items() if k in seen}
        if seen != target and seen == op.before and self.store.age(op) < STALE_OPERATION:
            return "pending"  # "before" now does not prove "not taken" — Shopify may still commit it
        state = "applied" if seen == target else "failed" if seen == op.before else "conflict"
        extra = {"id": now["id"]} if now.get("id") else None
        self.store.finish(op.id, state, after=(op.after | extra) if extra else None)
        if state == "applied":
            self._complete_discount(op.id)
        return state

    def _complete_discount(self, op_id: str) -> None:
        """A created discount is undoable only with Shopify's FULL definition journalled (scope, limits) —
        after a normal answer as well as after a settle (Codex review round 3). The read is adopted only if it
        still shows exactly what Ace created (code, percent, start, end, once per customer, no limits) and
        it happens soon after creating — a later snapshot could already be Noah's edit (round 4). Otherwise
        the journal stays incomplete and undo refuses."""
        done = self.store.change(op_id)
        if done is None or done.kind != "discount" or done.undo_of is not None or done.state != "applied":
            return
        discount_id = str(done.after.get("id") or "")
        if not discount_id or "scope" in done.after:
            return
        try:
            full = self._discount(discount_id)
        except ShopError:
            return
        if full is None or self._clock() - from_wire(done.created_at) > DISCOUNT_SNAPSHOT_WINDOW:
            return
        created = {k: done.after[k] for k in ("code", "percent", "ends_at", "active") if k in done.after}
        scope = json.loads(full.get("scope") or "{}")
        if (
            {k: full.get(k) for k in created} != created
            or ("starts_at" in done.after and full.get("starts_at") != done.after["starts_at"])
            or scope.get("once") is not True
            or scope.get("usage_limit") is not None
            or scope.get("minimum") is not None
            or scope.get("items") != CREATED_ITEMS
            or scope.get("context") != CREATED_CONTEXT  # all customers, as created
            or any((scope.get("combines") or {}).values())
            or scope.get("codes") != 1  # Codex 17.23: exactly the one code Ace made
        ):
            return  # not (or no longer) what Ace made — never adopt it as the original
        self.store.set_after(op_id, full)

    def _reader(self, op: Change) -> Callable[[], dict[str, Any]]:
        if op.kind == "product_text":
            return lambda: {k: text_fields(self.product(op.target))[k] for k in op.after}
        if op.kind == "price":
            return lambda: {"price": str(money(self.variant(op.target).get("price")))}
        if op.kind == "discount" and op.undo_of is None:  # created? look it up by its code

            def by_code() -> dict[str, Any]:
                node = self.client.query(Q_DISCOUNT_BY_CODE, {"code": op.after["code"]})
                found = discount_state(node.get("codeDiscountNodeByCode"))
                if found is None:
                    return {"active": False}
                return {k: v for k, v in found.items() if k in op.after or k == "id"}

            return by_code
        return lambda: {
            k: v for k, v in (self._discount(op.target) or {"active": False}).items() if k != "id"
        }

    def settle_open(self) -> int:
        """Operations left ``pending`` by a crash (older than ``STALE_OPERATION``)."""
        settled = 0
        for op in self.store.open_operations(self._clock() - STALE_OPERATION):
            settled += self.settle(op) != "pending"
        return settled

    # --- the tools' own work ---------------------------------------------------------------------------
    def update_text(self, args: dict[str, Any], *, approved: bool) -> str:
        product_id = str(args.get("product_id", ""))
        wanted = _wanted_text(args)
        if not wanted or text_invalid(wanted):
            raise ShopError("Diesen Text setzt Ace nie (leer, zu lang oder aktives HTML).")
        product = self.product(product_id)
        before = text_fields(product)
        if notice_removed(before, wanted):
            raise ShopError("Der rechtliche Hinweis bleibt im Produkttext.")
        changed = {k: v for k, v in wanted.items() if before[k] != v}
        if not changed:
            return "Steht schon so im Shop."
        op = self.store.prepare(
            "product_text", product_id, str(product.get("title") or ""), {k: before[k] for k in changed},
            changed, "noah" if approved else "auto", daily=None if approved else self._day(),
        )  # fmt: skip
        self._run(op, self._reader(op), lambda: self._write_text(product_id, changed))
        return "Produkttext geändert — Details im Shop-Fenster."

    def _write_text(self, product_id: str, changed: dict[str, str]) -> None:
        """Only the fields being changed — SEO title and description separately (SEOInput is partial)."""
        payload: dict[str, Any] = {"id": product_id}
        if "title" in changed:
            payload["title"] = changed["title"]
        if "description" in changed:
            payload["descriptionHtml"] = changed["description"]
        seo = {
            key: changed[name]
            for name, key in (("seo_title", "title"), ("seo_description", "description"))
            if name in changed
        }
        if seo:
            payload["seo"] = seo
        self.client.mutate(M_PRODUCT, {"product": payload}, "productUpdate")

    def change_price(self, variant_id: str, price: str, *, approved: bool) -> str:
        variant = self.variant(variant_id)
        old, new = money(variant.get("price")), money(price)
        if new <= 0:
            raise ShopError("Ein Preis von 0 € oder weniger setzt Ace nie.")
        if not approved and price_out_of_limit(old, new, self._limit("price_change_pct", 30)):
            raise ShopError("Der Preis im Shop hat sich seit der Prüfung geändert — bitte noch einmal.")
        if old == new:
            return "Der Preis steht schon so."
        product = variant.get("product") or {}
        product_id = str(product.get("id") or "")
        op = self.store.prepare(
            "price", variant_id, str(product.get("title") or ""), {"price": str(old)}, {"price": str(new)},
            "noah" if approved else "auto", daily=None if approved else self._day(),
        )  # fmt: skip
        self._run(op, self._reader(op), lambda: self._write_price(product_id, variant_id, str(new)))
        return "Preis geändert — Details im Shop-Fenster."

    def _write_price(self, product_id: str, variant_id: str, price: str) -> None:
        self.client.mutate(
            M_PRICE, {"productId": product_id, "variants": [{"id": variant_id, "price": price}]},
            "productVariantsBulkUpdate",
        )  # fmt: skip

    def create_discount(self, code: str, percent: int, days: int, *, approved: bool) -> str:
        code = code.strip().upper()
        if self._discount_invalid(code, percent, days):
            raise ShopError("Diesen Rabattcode legt Ace nie an.")
        if not approved and (percent > self._limit("discount_max_pct", 30) or days > MAX_DISCOUNT_DAYS):
            raise ShopError("Dieser Rabatt braucht deine Freigabe.")
        start = self._clock().replace(microsecond=0)  # Shopify answers in whole seconds
        ends = (start + timedelta(days=days)).astimezone(UTC).isoformat().replace("+00:00", "Z")
        discount = {
            "title": f"Ace {code}",
            "code": code,
            "startsAt": start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "endsAt": ends,
            "context": {"all": "ALL"},
            "customerGets": {"value": {"percentage": round(percent / 100, 4)}, "items": {"all": True}},
            "appliesOncePerCustomer": True,
        }
        op = self.store.prepare(
            "discount", f"code:{code}", code, {"active": False},
            {"active": True, "code": code, "percent": float(percent), "ends_at": ends,
             "starts_at": discount["startsAt"]},
            "noah" if approved else "auto", daily=None if approved else self._day(),
        )  # fmt: skip

        def send() -> dict[str, Any]:
            node = self.client.mutate(M_DISCOUNT, {"discount": discount}, "discountCodeBasicCreate")
            return {"id": str((node.get("codeDiscountNode") or {}).get("id") or "")}

        def before_now() -> dict[str, Any]:  # a code of that name already there → not "before"
            return {"active": False} if not self._reader(op)().get("active") else {"active": True}

        self._run(op, before_now, send)
        self._complete_discount(op.id)  # the WHOLE definition Shopify created: undo compares all of it
        return "Rabattcode angelegt — Details im Shop-Fenster."

    def _undo_target(self, change_id: str, *, approved: bool, checking: bool = False) -> Change:
        if not change_id:
            if approved:  # an approval must name WHICH change — "the last one" can move while it waits
                raise ShopError("Eine Freigabe muss eine bestimmte Änderung nennen — bitte im Shop-Fenster.")
            ctx = RUNNING_CONTEXT.get()
            request = (ctx.correlation_id or ctx.job_id) if ctx is not None else None
            if request is None and not checking:  # the policy check runs before; the tool itself must bind
                raise ShopError("Welche Änderung? Bitte im Shop-Fenster wählen.")
            bound = self.store.undo_binding(request) if request else None
            if bound is not None:  # a retry of the same request means the same change — never the next one
                change = self.store.change(bound)
                if change is not None and change.state == "undone":
                    raise ShopAlreadyDone("Schon zurückgenommen.")
            else:
                last_undo = self.store.last_undo_at()
                if not checking and last_undo is not None and self._clock() - last_undo < UNDO_REPEAT_GUARD:
                    raise ShopError(
                        "Ich habe gerade erst etwas zurückgenommen — welche noch? Bitte im Shop-Fenster."
                    )
                change = self.store.last_applied()
                if change is not None and not checking:
                    change = self.store.change(self.store.bind_undo(request, change.id))
        else:
            change = self.store.change(change_id)
        if change is None or change.state != "applied" or change.undo_of is not None:
            raise ShopError("Da gibt es nichts rückgängig zu machen.")
        return change

    def undo(self, change_id: str = "", *, approved: bool = False) -> str:
        try:
            change = self._undo_target(change_id, approved=approved)
        except ShopAlreadyDone as done:
            return str(done)
        if change.kind == "discount":
            discount_id = str(change.after.get("id") or "")
            if "scope" not in change.after:
                self._complete_discount(change.id)  # e.g. the read right after creating failed
                change = self.store.change(change.id) or change
            if "scope" not in change.after:
                raise ShopError("Die Rabatt-Definition ist nicht vollständig bekannt — bitte im Shop-Admin.")
            now = self._discount(discount_id) if discount_id else None
            expected = {k: v for k, v in change.after.items() if k != "id"}
            if now is None or {k: now.get(k) for k in expected} != expected:
                raise ShopError("Der Rabattcode wurde inzwischen geändert — ich deaktiviere ihn nicht.")
            # the final read before sending compares the WHOLE definition again (scope, limits included)
            whole = {k: v for k, v in now.items() if k != "id"}
            op = self.store.prepare(
                "discount", discount_id, change.label, whole, whole | {"active": False},
                "noah" if approved else "auto", undo_of=change.id,
            )  # fmt: skip
            self._run(
                op, self._reader(op),
                lambda: self.client.mutate(M_DISCOUNT_OFF, {"id": discount_id}, "discountCodeDeactivate"),
            )  # fmt: skip
            return "Rabattcode deaktiviert."
        reader = self._reader(change)
        if reader() != change.after:
            raise ShopError(
                f"{KIND_DE[change.kind]} wurde inzwischen anders geändert — ich überschreibe das nicht."
            )
        if change.kind == "price":
            back = price_out_of_limit(
                money(change.after["price"]),
                money(change.before["price"]),
                self._limit("price_change_pct", 30),
            )
            if money(change.before["price"]) <= 0:  # Codex 17.17: the same hard limit as change_price
                raise ShopError("Einen Preis von 0 setze ich nie — bitte im Shop-Admin.")
            if back and not approved:
                raise ShopError("Das Zurücksetzen liegt außerhalb der Preis-Leitplanke — bitte freigeben.")
            product_id = str((self.variant(change.target).get("product") or {}).get("id") or "")

            def send() -> None:
                self._write_price(product_id, change.target, change.before["price"])

        else:
            current = text_fields(self.product(change.target))
            if text_invalid(change.before, strict=False) or notice_removed(current, change.before):
                raise ShopError("Den alten Text setze ich so nicht zurück (Hinweis/HTML).")

            def send() -> None:
                self._write_text(change.target, change.before)

        op = self.store.prepare(
            change.kind, change.target, change.label, change.after, change.before,
            "noah" if approved else "auto", undo_of=change.id,
        )  # fmt: skip
        self._run(op, reader, send)
        return f"{KIND_DE[change.kind]} zurückgesetzt."

    def set_stage(self, order_name: str, stage: str) -> str:
        if stage not in PIPELINE_STAGES:
            raise ShopError(f"Unbekannte Stufe: {stage}")
        order = self.store.order_by_name(order_name)
        if order is None:
            raise ShopError("Diese Bestellung kenne ich nicht.")
        self.kernel.killswitch.ensure_allowed()  # right before the (local) change
        if not self.staged(order, stage):  # Codex 39.15: changed meanwhile — never a false „weitergesetzt“
            raise ShopError("Die Bestellung wurde gerade anders weitergesetzt — bitte noch einmal ansehen.")
        return "Bestellung weitergesetzt."

    def staged(self, order: Any, stage: str, go: Callable[[], bool] = lambda: True) -> bool:
        """A new pipeline stage: here first, then to the core (plan audit 6.29). Only from the stage ``order``
        was read with — a change Noah made meanwhile wins (Codex r5)."""
        if not go():  # the worker thread may start after a Not-Aus or the core's authorization ran out
            return False
        changed = self.store.set_stage(order.id, stage, was=order.stage)
        self.sync_core(go)
        return changed

    def sync_core(self, go: Callable[[], bool] = lambda: True) -> None:
        """Every stage the core has not got yet, through the durable outbox; marked only after handing it
        over (a crash in between sends it once more — the core takes the latest). Without a core link the
        stages wait here and go out once the PC is linked. Test orders never go (``unsent_stages``).
        One sync at a time: a stage written meanwhile is read by the next one, so it always goes out last
        (Codex r2)."""
        if self.report is None:
            return
        with self._syncing:
            for order_id, stage in self.store.unsent_stages():
                if not go():
                    return  # the rest waits for the next round
                self.store.mark_sent(order_id, "?")  # a crash after handing over → the current stage again
                self.report(SHOP_STAGE, shop_pipeline.report(order_id, stage))
                self.store.mark_sent(order_id, stage)

    # --- the order clock (blocking: called in a worker thread) -------------------------------------------
    def poll(self) -> None:
        """Settle interrupted operations and fetch orders (blocking: called in a worker thread)."""
        if not self.connected:
            return
        try:
            self.settle_open()
            # Codex 17.13: the Not-Aus stops between pages, never only before the first one
            poll_orders(
                self.store, self.client, clock=self._clock, go=lambda: not self.kernel.killswitch.is_set()
            )
        except ShopError as exc:
            self.store.set_health(False, str(exc))
            raise
        self.store.set_health(True, "verbunden")

    def news_for(self, channel: str, *, quiet: bool) -> ShopNews:
        """What ``channel`` still has to say: loud channels real orders, the quiet one (HUD) test orders —
        each channel acknowledges for itself after delivering (a failed Telegram is retried even when the
        voice said it)."""
        news = ShopNews()
        orders = [o for o in self.store.unannounced(channel) if o.test == quiet]
        if not orders:
            return news
        if quiet:
            news.notices.append(Notice("Test-Bestellung eingegangen — Pipeline läuft.", loud=False))
        else:
            many = f"{len(orders)} neue Bestellungen"
            text = "Eine neue Bestellung ist eingegangen" if len(orders) == 1 else many
            news.notices.append(Notice(text + " — Details im Shop-Fenster."))
        news.order_ids = [o.id for o in orders]
        return news

    def ack(self, channel: str, news: ShopNews) -> None:
        self.store.mark_delivered(channel, news.order_ids)

    # --- HUD -------------------------------------------------------------------------------------------
    def window(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = list(self.blockers.window_items()) if self.blockers is not None else []
        health = self.store.health()
        if not self.connected:
            items.append(
                {
                    "title": "Shop nicht verbunden",
                    "detail": "Es fehlen: SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET (in .env eintragen)",
                    "chip": {"label": "nicht verbunden", "tone": "warn"},
                }
            )
        elif health is not None and not health[0]:
            items.append(
                {
                    "title": "Shop nicht erreichbar",
                    "detail": health[1],
                    "chip": {"label": "Fehler", "tone": "error"},
                }
            )
        for order in self.store.orders(WINDOW_ROWS):
            lines = ", ".join(f"{i.get('quantity')}× {i.get('title')}" for i in order.items)
            detail = f"{order.customer or 'Kunde'} · {order.total} {order.currency} · {lines}"
            if order.incomplete:
                detail = "UNVOLLSTÄNDIG (zu viele Positionen) · " + detail
            if order.note:
                detail += f"\nNotiz: {order.note}"
            items.append(
                {
                    "id": f"order-{order.id.rsplit('/', 1)[-1]}",
                    "title": f"{'TEST ' if order.test else ''}Bestellung {order.name}"[:200],
                    "detail": detail[:497] + ("…" if len(detail) > 497 else ""),
                    "chip": {"label": STAGE_DE.get(order.stage, order.stage), "tone": "live"},
                }
            )
        actions = [{"id": "refresh", "label_de": "Aktualisieren"}]
        tone = {
            "applied": "ok",
            "undone": "neutral",
            "pending": "live",
            "failed": "error",
            "conflict": "warn",
        }
        state_de = {
            "applied": "aktiv",
            "undone": "rückgängig",
            "pending": "läuft",
            "failed": "fehlgeschlagen",
            "conflict": "unklar — prüfen",
        }
        for change in self.store.recent_changes(6):
            items.append(
                {
                    "id": f"change-{change.id[:12]}",
                    "title": f"{KIND_DE.get(change.kind, change.kind)}: {change.label}"[:200],
                    "detail": f"vorher {_short(change.before)} → nachher {_short(change.after)}"[:500],
                    "chip": {
                        "label": state_de.get(change.state, change.state),
                        "tone": tone.get(change.state, "neutral"),
                    },
                }
            )
            if change.state == "applied" and len(actions) <= UNDO_BUTTONS:
                label = f"Rückgängig: {KIND_DE.get(change.kind, '')} {change.label}"
                actions.append({"id": f"undo:{change.id}", "label_de": label[:80]})
        return {
            "id": "app-shop",
            "type": "list",
            "title": "Shop",
            "workspace": "business",
            "monitor": "os",
            "data": {"items": items, "empty_text": "Noch keine Bestellungen oder Änderungen."},
            "actions": actions,
        }

    def summary(self) -> str:
        """Spoken: counts only — never a customer, product or amount (``sensitive``)."""
        if not self.connected:
            return "Der Shop ist noch nicht verbunden."
        count = self.store.open_orders()
        parts = ["eine offene Bestellung" if count == 1 else f"{count} offene Bestellungen"]
        if self.store.last_applied() is not None:
            parts.append("die letzte Änderung lässt sich rückgängig machen")
        return ", ".join(parts) + ". Details im Shop-Fenster."


def _short(values: dict[str, Any]) -> str:
    shown = {k: v for k, v in values.items() if k != "id"}
    text = "; ".join(f"{k}: {v}" for k, v in shown.items())
    return text[:200] + ("…" if len(text) > 200 else "")
