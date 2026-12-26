"""The small CRM on the desktop: voice sentences, kernel tools, the „Leads“ window + form, website deals in
the revenue window, and that lead data never reaches the free brain or a Telegram text."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from ace_core.crm import CrmStore
from ace_desktop.hud.approvals import REMOTE_BLOCKED_DOMAINS
from ace_desktop.hud.apps import HudApps
from ace_desktop.hud.hub import HudHub
from ace_desktop.reflex.crm import parse
from ace_desktop.reflex.fastpath import match
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import crm as crm_tools
from ace_desktop.voice import brain_tools
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Hub:
    """Records what was sent; which buttons/forms were issued is decided by the real HudHub logic."""

    connected = True

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self._real = HudHub()

    def publish(self, message: dict[str, Any]) -> None:
        self.sent.append(message)
        self._real._remember_buttons(message)

    async def broadcast(self, message: dict[str, Any]) -> None:
        self.publish(message)

    def issued(self, window_id: str, action_id: str) -> bool:
        return self._real.issued(window_id, action_id)

    @property
    def forms(self) -> Any:
        return self._real.forms


@pytest.fixture
def world(tmp_path: Path) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="crm",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    hub = Hub()
    store = CrmStore(Database(tmp_path / "d.db"))
    env = ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, hud=hub, crm=store)
    crm_tools.register(kernel.registry, env)
    apps = HudApps(kernel, hub, checks=lambda: [])
    apps.use_crm(store)
    return kernel, hub, store, apps


def noah() -> ExecContext:
    ctx = ExecContext(actor="noah", host="desktop", live=True)
    ctx.add_provenance("noah")
    return ctx


# --- voice ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        ("Neuer Lead: Friseur Müller, will eine Website", "crm.add",
         {"name": "Friseur Müller", "note": "will eine Website"}),
        ("Ace, neuer Lead Bäckerei Schmidt", "crm.add", {"name": "Bäckerei Schmidt"}),
        ("Lead Friseur Müller ist gewonnen für 800 Euro", "crm.move",
         {"lead": "Friseur Müller", "stage": "gewonnen", "amount": "800"}),
        ("Der Lead Schmidt steht jetzt im Angebot", "crm.move", {"lead": "Schmidt", "stage": "angebot"}),
        ("Setz den Lead Müller auf Demo", "crm.move", {"lead": "Müller", "stage": "demo"}),
        ("Lead Weber ist angerufen", "crm.move", {"lead": "Weber", "stage": "kontaktiert"}),
        ("Lead Roth ist verloren.", "crm.move", {"lead": "Roth", "stage": "verloren"}),
        ("Lead Roth ist gewonnen für 1.200,50 €", "crm.move",
         {"lead": "Roth", "stage": "gewonnen", "amount": "1.200,50"}),
        ("Zeig mir die Leads", "crm.show_window", {}),
        ("Zeig mir das CRM", "crm.show_window", {}),
        ("Welche Leads habe ich?", "crm.show_window", {}),
    ],
)  # fmt: skip
def test_sentences(sentence: str, tool: str, args: dict[str, Any]) -> None:
    call = parse(sentence)
    assert call is not None and (call.tool, call.args) == (tool, args)
    hit = match(sentence, {})
    assert hit and hit[0].tool == tool  # through the real fastpath


def test_other_sentences_stay_out() -> None:
    for sentence in ("Was ist ein Lead?", "Zeig mir den Shop", "Lead", "Neuer Lead"):
        assert parse(sentence) is None, sentence


def test_the_free_brain_never_gets_crm_tools_and_telegram_never_its_content(world: Any) -> None:
    kernel = world[0]
    names = {s.name for s in brain_tools.select("Leg einen neuen Lead an und setz Müller auf gewonnen",
                                                kernel.registry)}  # fmt: skip
    assert not any(n.startswith("crm.") for n in names)
    assert "crm" in REMOTE_BLOCKED_DOMAINS


# --- tools ----------------------------------------------------------------------------------------------
def test_voice_adds_and_moves_with_generic_words_only(world: Any) -> None:
    kernel, hub, store, _ = world
    out = kernel.executor.execute("crm.add", {"name": "Friseur Müller", "note": "will Website"}, noah())
    assert out.ok and "Müller" not in str(out.result)
    out = kernel.executor.execute(
        "crm.move", {"lead": "Müller", "stage": "gewonnen", "amount": "800"}, noah()
    )
    said = str(out.result)
    assert out.ok and "800" not in said and "Müller" not in said and "gewonnen" not in said.lower()
    assert store.all()[0]["value"] == "800.00"
    window = hub.sent[-1]["payload"]
    Window.model_validate(window)
    assert window["id"] == "app-crm" and "800,00 €" in window["data"]["items"][0]["detail"]


def test_a_lead_from_foreign_content_asks_first_and_is_marked(world: Any) -> None:
    kernel, _, store, _ = world
    ctx = noah()
    ctx.add_provenance("mail", "m-1")
    out = kernel.executor.execute("crm.add", {"name": "Spam GmbH"}, ctx)
    assert out.status == "needs_approval" and store.all() == []


def test_kill_switch_blocks_a_change(world: Any) -> None:
    kernel, _, store, _ = world
    kernel.killswitch.trigger("test")
    assert not kernel.executor.execute("crm.add", {"name": "Friseur Müller"}, noah()).ok
    assert store.all() == []


# --- the window and its form ----------------------------------------------------------------------------
def _open_form(apps: HudApps, hub: Any, key: str) -> tuple[dict[str, Any], str]:
    assert asyncio.run(apps.open("crm"))
    assert asyncio.run(apps.action("app-crm", f"crm_edit:{key}"))
    form = hub.sent[-1]["payload"]
    Window.model_validate(form)
    assert form["id"] == "app-crmedit"
    return form, form["data"]["submit"].split(":", 1)[1]


def _values(form: dict[str, Any], **change: str) -> dict[str, Any]:
    values = {f["key"]: f.get("value", "") for f in form["data"]["fields"]}
    return {**values, **change}


def test_noah_creates_and_changes_a_lead_in_the_form(world: Any) -> None:
    kernel, hub, store, apps = world
    form, ticket = _open_form(apps, hub, "new")
    values = _values(form, name="Kanzlei Roth", contact="info@roth.example", stage="demo", value="900")
    assert asyncio.run(apps.action("app-crmedit", f"crm_save:{ticket}", values))
    lead = store.all()[0]
    assert (lead["name"], lead["stage"], lead["value"]) == ("Kanzlei Roth", "demo", "900.00")
    form, ticket = _open_form(apps, hub, lead["id"])
    assert "Verlauf:" in form["data"]["note"]
    assert asyncio.run(apps.action("app-crmedit", f"crm_save:{ticket}", _values(form, stage="gewonnen")))
    assert store.get(lead["id"])["stage"] == "gewonnen"
    # the used ticket is gone; an invented lead id has no button
    assert asyncio.run(apps.action("app-crmedit", f"crm_save:{ticket}", _values(form))) in (True, False)
    assert store.get(lead["id"])["rev"] == 2
    assert not asyncio.run(apps.action("app-crm", "crm_edit:deadbeef00"))


def test_an_older_form_instance_never_saves(world: Any) -> None:
    kernel, hub, store, apps = world
    lead = store.add("Bäckerei Schmidt")
    old_form, old_ticket = _open_form(apps, hub, lead["id"])
    _open_form(apps, hub, lead["id"])  # opened again: the first form is void
    asyncio.run(apps.action("app-crmedit", f"crm_save:{old_ticket}", _values(old_form, note="alt")))
    assert store.get(lead["id"])["note"] == ""


def test_no_credentials_in_a_lead(world: Any) -> None:
    kernel, hub, store, apps = world
    form, ticket = _open_form(apps, hub, "new")
    asyncio.run(apps.action("app-crmedit", f"crm_save:{ticket}",
                            _values(form, name="Shop XY", note="Passwort ist Hund123")))  # fmt: skip
    assert store.all() == []
    assert "Hund123" not in json.dumps(kernel.audit.recent(200), default=str)


# --- revenue ------------------------------------------------------------------------------------------
def test_won_deals_show_up_in_the_revenue_window(tmp_path: Path) -> None:
    from ace_desktop.analytics_desk import AnalyticsDesk

    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="rv",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    db = Database(tmp_path / "d.db")
    store = CrmStore(db)
    lead = store.add("Friseur Müller")
    store.move(lead["id"], "gewonnen", "800")
    desk = AnalyticsDesk(kernel=kernel, db=db, crm=store)
    window = desk.revenue_window(7)
    names = [s["name"] for s in window["data"]["series"]]
    assert "Website-Deals (CRM)" in names
    deals = window["data"]["series"][names.index("Website-Deals (CRM)")]["values"]
    assert sum(deals) == 800.0
    empty = AnalyticsDesk(
        kernel=kernel, db=Database(tmp_path / "e.db"), crm=CrmStore(Database(tmp_path / "e.db"))
    )
    labels = [f["label"] for f in empty.revenue_window(7)["data"]["figures"]]
    assert "Website-Deals (CRM)" in labels


@pytest.mark.parametrize(
    ("sentence", "name", "note"),
    [
        ("Neuer Lead Test GmbH, bau eine Demo-Website", "Test GmbH", None),
        ("Neuer Lead Test GmbH und bau ihm eine Demo-Website", "Test GmbH", None),
        ("Neuer Lead: Friseur Müller, will eine Website, bau gleich eine Demo-Seite", "Friseur Müller",
         "will eine Website"),
    ],
)  # fmt: skip
def test_a_new_lead_with_a_demo_order_does_both(sentence: str, name: str, note: str | None) -> None:
    """Noah's live test 2026-10-14: „Neuer Lead Test GmbH, bau eine Demo-Website“ only saved the lead."""
    from ace_desktop import assistant
    from ace_desktop.reflex import ToolCall, match

    add = {"name": name, **({"note": note} if note else {})}
    assert match(sentence, assistant.load_targets()) == (
        ToolCall("crm.add", add),
        ToolCall("crm.build_demo", {"lead": name}),
    )
