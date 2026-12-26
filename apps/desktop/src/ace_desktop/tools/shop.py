"""Shopify as kernel tools (M6c, PLAN §12/§14).

* ``shopify.overview`` opens the shop window and SAYS only counts (orders, customers and amounts are
  ``sensitive``; customer notes are foreign → the job is tainted, ``taint_source="tool"``).
* ``shopify.product_text`` / ``.price_change`` / ``.discount`` change the shop — autonomous only inside the
  guardrails checked live by ``ShopDesk`` (``risk_for``); outside them Noah's approval card. Whether Noah
  approved comes from the executor (``RUNNING_DECISION``), never from the caller.
* ``shopify.undo`` takes the last (or a named) change back; ``shopify.order_stage`` moves an order through
  the pipeline (erfasst → briefing → in_arbeit → geliefert), local only.

None of them is offered to the voice brain (``voice/brain_tools.py``) — shop data never reaches a free model.
"""

from __future__ import annotations

from typing import Any

from ace_kernel.executor import RUNNING_DECISION
from ace_kernel.tools import ToolRegistry

from . import Spoken, ToolEnv


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    desk: Any = env.shop
    if desk is None:  # shopify.yaml off: no shop tools at all (no placeholders)
        return

    def approved() -> bool:
        return RUNNING_DECISION.get() == "ask"

    @registry.tool(
        domain="shopify", operation="read", mutating=False, data_class_out="sensitive", taint_source="tool"
    )
    def overview() -> str:
        """Zeigt das Shop-Fenster (Bestellungen, letzte Änderungen) und sagt, wie viele offen sind."""
        hub = env.hud
        if hub is not None and hub.connected:
            env.killswitch.ensure_allowed()
            hub.publish({"kind": "window", "payload": desk.window()})
        return Spoken(desk.summary())

    if desk.blockers is not None:
        register_blockers(registry, desk.blockers)

    @registry.tool(
        domain="shopify", operation="product_text", mutating=True, data_class_out="sensitive",
        risk_for=desk.text_risk,  # 39.12: not idempotent — a blind retry could overwrite a newer edit
    )  # fmt: skip
    def product_text(
        product_id: str,
        title: str = "",
        description: str = "",
        seo_title: str = "",
        seo_description: str = "",
    ) -> str:
        """Ändert Titel, Beschreibung oder SEO-Texte eines Produkts (leere Felder bleiben, wie sie sind)."""
        args = {"product_id": product_id, "title": title, "description": description,
                "seo_title": seo_title, "seo_description": seo_description}  # fmt: skip
        return Spoken(desk.update_text(args, approved=approved()))

    @registry.tool(
        domain="shopify", operation="price_change", mutating=True, data_class_out="sensitive",
        risk_for=desk.price_risk,
    )  # fmt: skip
    def price_change(variant_id: str, price: str) -> str:
        """Setzt den Preis einer Produktvariante (in der Shop-Währung, z. B. "19.00")."""
        return Spoken(desk.change_price(variant_id, price, approved=approved()))

    @registry.tool(
        domain="shopify", operation="discount", mutating=True, data_class_out="sensitive",
        risk_for=desk.discount_risk,
    )  # fmt: skip
    def discount(code: str, percent: int, days: int) -> str:
        """Legt einen Rabattcode an (Prozent auf alles, einmal pro Kunde, gültig für so viele Tage)."""
        return Spoken(desk.create_discount(code, percent, days, approved=approved()))

    @registry.tool(
        domain="shopify", operation="undo", mutating=True, data_class_out="sensitive", risk_for=desk.undo_risk
    )
    def undo(change_id: str = "") -> str:
        """Macht die letzte (oder eine bestimmte) Shop-Änderung rückgängig, solange sie so im Shop steht."""
        return Spoken(desk.undo(change_id, approved=approved()))

    @registry.tool(domain="shopify", operation="order_stage", mutating=True, data_class_out="sensitive")
    def order_stage(order_name: str, stage: str) -> str:
        """Setzt eine Bestellung in der Pipeline weiter: erfasst, briefing, in_arbeit, geliefert."""
        return Spoken(desk.set_stage(order_name, stage))


def register_blockers(registry: ToolRegistry, store: Any) -> None:
    """Noah's shop to-dos (PLAN §14, ``shop_blockers.BlockerStore``): read, tick off, reopen."""

    @registry.tool(domain="shopify", operation="blocker_read", mutating=False, data_class_out="personal")
    def blockers() -> str:
        """Sagt, welche Shop-Blocker (Zahlungen, Downloads-App, Gewerbe, Rechtstexte) noch offen sind."""
        return Spoken(store.summary())

    @registry.tool(domain="shopify", operation="blocker", mutating=True, data_class_out="personal")
    def blocker_done(blocker: str) -> str:
        """Hakt einen Shop-Blocker ab, den Noah erledigt hat (id oder Wort wie „gewerbe“)."""
        return Spoken(store.mark_done(blocker))

    @registry.tool(domain="shopify", operation="blocker", mutating=True, data_class_out="personal")
    def blocker_reopen(blocker: str) -> str:
        """Setzt einen Shop-Blocker wieder auf offen."""
        return Spoken(store.reopen(blocker))
