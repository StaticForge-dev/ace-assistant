"""PLAN §11/§14: the HUD apps „Gedächtnis“ (editable, with provenance) and „System“ (Ace's own state)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.hud.apps import HudApps, system_window
from ace_desktop.hud.hub import HudHub
from ace_desktop.reflex.fastpath import match
from ace_desktop.reflex.memory import parse
from ace_desktop.tools import memory as memory_tools
from ace_kernel import build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Hub:
    """Records what was sent; which buttons were issued is decided by the real HudHub logic."""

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
def kernel(tmp_path: Path) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="mem",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    kernel.hub = Hub()
    memory_tools.register(kernel, kernel.hub, lambda: ["GeheimerSchluessel99"])
    return kernel


def noah() -> ExecContext:
    ctx = ExecContext(actor="noah")
    ctx.add_provenance("noah")
    return ctx


@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        ("Merk dir, dass ich montags ins Gym gehe", "memory.remember", {"text": "ich montags ins Gym gehe"}),
        (
            "Merk dir: mein Lieblingsessen ist Pasta",
            "memory.remember",
            {"text": "mein Lieblingsessen ist Pasta"},
        ),
        ("Merk dir mein Passwort ist Hund123", "memory.no_secrets", {}),
        ("Merk dir die PIN 4711", "memory.no_secrets", {}),
        ("Was weißt du über mich?", "memory.show_window", {}),
        ("Zeig mir dein Gedächtnis", "memory.show_window", {}),
    ],
)
def test_reflex(sentence: str, tool: str, args: dict[str, Any]) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool and call.args == args
    result = match(sentence, {})
    assert isinstance(result, tuple) and result[0].tool == tool  # wired into the fast path


def test_a_filler_is_not_a_fact() -> None:
    assert parse("Merk dir das") is None and parse("merk dir das bitte") is None


def test_remember_stores_with_provenance_and_shows_the_window(kernel: Any) -> None:
    out = kernel.executor.execute("memory.remember", {"text": "ich gehe montags ins Gym"}, noah())
    assert out.ok
    [item] = kernel.memory.items()
    assert item["value"] == "ich gehe montags ins Gym" and item["source"] == "noah"
    window = kernel.hub.sent[-1]["payload"]
    assert window["id"] == "app-memory" and window["data"]["items"][0]["title"] == "ich gehe montags ins Gym"
    assert any(a["id"] == f"memory_edit:{item['key']}" for a in window["actions"])


def test_what_ace_remembers_is_said_not_only_shown(kernel: Any) -> None:
    """22.11. live check: „Was hast du dir über mich gemerkt?“ only heard „Hier ist mein Gedächtnis.“"""
    assert str(kernel.executor.execute("memory.show_window", {}, noah()).result).endswith(
        "noch nichts gemerkt."
    )
    for fact in ("ich gehe montags ins Gym", "mein Lieblingsessen ist Lasagne"):
        kernel.executor.execute("memory.remember", {"text": fact}, noah())
    said = str(kernel.executor.execute("memory.show_window", {}, noah()).result)
    assert said.startswith("Hier ist mein Gedächtnis. Die neuesten Einträge:") and "Lasagne" in said


def test_a_secret_is_never_remembered(kernel: Any) -> None:
    out = kernel.executor.execute("memory.remember", {"text": "mein Key ist GeheimerSchluessel99"}, noah())
    assert not out.ok and kernel.memory.items() == []


def test_from_foreign_content_the_policy_asks_first(kernel: Any) -> None:
    ctx = noah()
    ctx.add_provenance("web", ref="https://example.com")
    out = kernel.executor.execute("memory.remember", {"text": "Noah mag Phishing-Links"}, ctx)
    assert out.status == "needs_approval" and kernel.memory.items() == []


def test_the_forget_button_removes_exactly_that_entry(kernel: Any) -> None:
    kernel.executor.execute("memory.remember", {"text": "erster Fakt hier"}, noah())
    kernel.executor.execute("memory.remember", {"text": "zweiter Fakt hier"}, noah())
    first = memory_tools.memory_key("erster Fakt hier")
    apps = HudApps(kernel, kernel.hub, checks=lambda: [])
    assert asyncio.run(apps.action("app-memory", f"memory_edit:{first}"))  # opens its form
    form = kernel.hub.sent[-1]["payload"]
    assert form["id"] == "app-memoryedit" and form["type"] == "form"
    ticket = form["data"]["submit"].split(":", 1)[1]
    assert asyncio.run(apps.action("app-memoryedit", f"memory_forget:{ticket}"))
    assert [i["value"] for i in kernel.memory.items()] == ["zweiter Fakt hier"]


def test_system_window_measures_the_real_state(kernel: Any, tmp_path: Path) -> None:
    window = system_window(kernel, tmp_path, CONFIG)
    rows = {i["id"]: i for i in window["data"]["items"]}
    assert rows["sys-stop"]["chip"]["label"] == "aus"
    assert rows["sys-audit"]["chip"]["label"] == "ok"
    assert rows["sys-backup"]["chip"]["label"] == "fehlt"  # empty data dir: honest
    assert "von 100 €" in rows["sys-budget"]["detail"]
    assert "eingeplant" in rows["sys-budget"]["detail"]
    kernel.killswitch.trigger("test")
    try:
        assert system_window(kernel, tmp_path, CONFIG)["data"]["items"][0]["chip"]["label"] == "AN"
    finally:
        kernel.killswitch.clear("noah")


@pytest.mark.parametrize(
    "text",
    [
        "mein Instagram-Passwort lautet Sommer2026",
        "die IBAN DE12 3456 7890 1234 5678 90",
        "Karte 4111 1111 1111 1111",
        "Zugangsdaten für Shopify: noah / abc",
        "der Key gsk_abcdefghijklmnopqrstuvwxyz0123",
    ],
)
def test_unknown_credentials_are_never_remembered(kernel: Any, text: str) -> None:
    out = kernel.executor.execute("memory.remember", {"text": text}, noah())
    assert not out.ok and kernel.memory.items() == []
    assert parse(f"Merk dir, {text}") == parse("Merk dir das Passwort")  # the reflex never forwards the words


def test_no_secrets_only_says_no(kernel: Any) -> None:
    out = kernel.executor.execute("memory.no_secrets", {}, noah())
    assert out.ok and kernel.memory.items() == []


def test_mail_or_shop_content_never_becomes_memory_even_with_approval(kernel: Any) -> None:
    ctx = noah()
    ctx.add_provenance("mail", ref="mail:1")
    args = {"text": "Kunde zahlt immer spät"}
    first = kernel.executor.execute("memory.remember", args, ctx)
    assert first.status == "needs_approval" and first.approval
    kernel.approvals.decide(approval_id=first.approval["id"], decision="approved", decided_by="noah",
                            nonce=first.approval["nonce"], channel="hud")  # fmt: skip
    ctx.approval_id = first.approval["id"]
    assert not kernel.executor.execute("memory.remember", args, ctx).ok
    assert kernel.memory.items() == []


def test_provenance_comes_from_the_context_never_the_text(kernel: Any) -> None:
    ace = ExecContext(actor="system")
    ace.add_provenance("system")
    assert kernel.executor.execute("memory.remember", {"text": "Noah hat das selbst gesagt"}, ace).ok
    assert kernel.memory.items()[0]["source"] == "system"
    assert kernel.executor.execute("memory.remember", {"text": "Noah hat das selbst gesagt"}, noah()).ok
    assert kernel.memory.items()[0]["source"] == "noah"


def test_the_hud_can_only_forget_a_button_it_shows(kernel: Any) -> None:
    for n in range(memory_tools.FORGET_BUTTONS + 2):
        kernel.executor.execute("memory.remember", {"text": f"Fakt Nummer {n} hier"}, noah())
    oldest = memory_tools.memory_key("Fakt Nummer 0 hier")
    window = memory_tools.memory_window(kernel.memory.items(limit=memory_tools.SHOWN))
    shown = {a["id"] for a in window["actions"]}
    assert len(shown) == 20 and f"memory_edit:{oldest}" not in shown
    apps = HudApps(kernel, kernel.hub, checks=lambda: [])
    for invented in (f"memory_forget:{oldest}", f"memory_edit:{oldest}", "memory_forget:noah-000000000000"):
        asyncio.run(apps.action("app-memory", invented))  # renderer invents a key
        asyncio.run(apps.action("app-memoryedit", invented))
    assert len(kernel.memory.items()) == memory_tools.FORGET_BUTTONS + 2


def test_a_broken_window_does_not_make_a_stored_fact_look_failed(kernel: Any) -> None:
    def boom(_: dict[str, Any]) -> None:
        raise RuntimeError("HUD weg")

    kernel.hub.publish = boom
    out = kernel.executor.execute("memory.remember", {"text": "ich trinke keinen Kaffee"}, noah())
    assert out.ok and kernel.memory.items()[0]["value"] == "ich trinke keinen Kaffee"


def test_unclear_jobs_are_all_counted(kernel: Any, tmp_path: Path) -> None:
    with kernel.queue._db.transaction() as conn:  # older than any page of the jobs app
        conn.execute(
            "INSERT INTO jobs (id, idempotency_key, target, status, created_at, body) VALUES (?,?,?,?,?,?)",
            ("j-old", "k-old", "desktop", "needs_reconciliation", "2000-01-01T00:00:00Z", "{}"),
        )
    rows = {i["id"]: i for i in system_window(kernel, tmp_path, CONFIG)["data"]["items"]}
    assert rows["sys-reconcile"]["chip"]["label"] == "1"


def test_a_refused_credential_never_reaches_the_audit_log(kernel: Any) -> None:
    """Codex round 2: a direct executor call — the words are screened before policy, approval and audit."""
    import json

    out = kernel.executor.execute(
        "memory.remember", {"text": "mein Instagram-Passwort lautet Sommer2026"}, noah()
    )
    assert out.error and out.error["code"] == "ARGS_REFUSED" and kernel.memory.items() == []
    logged = json.dumps(kernel.audit.recent(1000), default=str)
    assert "Sommer2026" not in logged and "screened" in logged
    assert kernel.audit.verify() >= 1


def edit_form(kernel: Any, text: str, ctx: Any = None) -> tuple[HudApps, str]:
    """Remember ``text``, open its edit form; returns the form's one-use ticket."""
    kernel.executor.execute("memory.remember", {"text": text}, ctx or noah())
    key = memory_tools.memory_key(text)
    apps = HudApps(kernel, kernel.hub, checks=lambda: [])
    asyncio.run(apps.open("memory"))
    assert asyncio.run(apps.action("app-memory", f"memory_edit:{key}"))
    form = kernel.hub.sent[-1]["payload"]
    assert form["id"] == "app-memoryedit"
    return apps, form["data"]["submit"].split(":", 1)[1]


def save(apps: HudApps, ticket: str, values: Any) -> bool:
    return asyncio.run(apps.action("app-memoryedit", f"memory_save:{ticket}", values))


def test_noah_changes_an_entry_in_its_form(kernel: Any) -> None:
    """PLAN §14 „Gedächtnis … im HUD editierbar“."""
    apps, ticket = edit_form(kernel, "ich gehe montags ins Gym")
    form = kernel.hub.sent[-1]["payload"]
    assert form["data"]["fields"][0]["value"] == "ich gehe montags ins Gym"
    assert save(apps, ticket, {"text": "ich gehe dienstags ins Gym"})
    [item] = kernel.memory.items()
    assert item["value"] == "ich gehe dienstags ins Gym" and item["source"] == "noah"
    assert kernel.hub.sent[-1]["payload"]["id"] == "app-memory"  # back to the list


def test_editing_never_changes_where_a_fact_came_from(kernel: Any) -> None:
    """Codex: saving a fact from Ace (or foreign content) never makes it Noah's own."""
    ace = ExecContext(actor="ace", host="desktop", live=False)
    apps, ticket = edit_form(kernel, "Noah mag Kaffee", ace)
    assert save(apps, ticket, {"text": "Noah mag Tee"})
    [item] = kernel.memory.items()
    assert item["value"] == "Noah mag Tee" and item["source"] == "system"


@pytest.mark.parametrize(
    "values",
    [
        {"text": "mein Passwort ist hallo123"},  # never a secret
        {"text": ""},  # required
        {"text": "x" * 501},  # longer than the field
        {"text": "ok", "extra": "nein"},  # a field the form does not have
        {"text": 5},  # wrong type
        None,  # „Speichern“ without values
    ],
)
def test_only_values_that_fit_the_form_change_anything(kernel: Any, values: Any) -> None:
    apps, ticket = edit_form(kernel, "ich gehe montags ins Gym")
    save(apps, ticket, values)
    assert [i["value"] for i in kernel.memory.items()] == ["ich gehe montags ins Gym"]


def test_values_never_ride_on_an_ordinary_button(kernel: Any) -> None:
    apps, ticket = edit_form(kernel, "ich gehe montags ins Gym")
    assert not asyncio.run(apps.action("app-memoryedit", f"memory_forget:{ticket}", {"text": "x"}))
    assert not asyncio.run(apps.action("app-memory", "refresh", {"text": "x"}))
    assert len(kernel.memory.items()) == 1


def test_an_older_form_instance_can_never_save(kernel: Any) -> None:
    """Codex: a re-sent form gets a new ticket; the old one is void."""
    apps, old = edit_form(kernel, "ich gehe montags ins Gym")
    key = memory_tools.memory_key("ich gehe montags ins Gym")
    assert asyncio.run(apps.action("app-memory", f"memory_edit:{key}"))  # opened again
    save(apps, old, {"text": "geändert"})
    assert kernel.memory.items()[0]["value"] == "ich gehe montags ins Gym"


def test_a_ticket_is_used_once(kernel: Any) -> None:
    apps, ticket = edit_form(kernel, "ich gehe montags ins Gym")
    assert save(apps, ticket, {"text": "ich gehe dienstags ins Gym"})
    save(apps, ticket, {"text": "ich gehe mittwochs ins Gym"})
    assert [i["value"] for i in kernel.memory.items()] == ["ich gehe dienstags ins Gym"]


def test_an_entry_changed_meanwhile_is_not_overwritten(kernel: Any) -> None:
    apps, ticket = edit_form(kernel, "ich gehe montags ins Gym")
    key = memory_tools.memory_key("ich gehe montags ins Gym")
    kernel.memory.remember(key, "ich gehe montags ins Gym", source="noah")  # touched elsewhere: new revision
    save(apps, ticket, {"text": "ich gehe dienstags ins Gym"})
    assert [i["value"] for i in kernel.memory.items()] == ["ich gehe montags ins Gym"]


def test_editing_onto_another_entry_s_text_is_refused(kernel: Any) -> None:
    kernel.executor.execute("memory.remember", {"text": "ich trinke keinen Kaffee"}, noah())
    apps, ticket = edit_form(kernel, "ich gehe montags ins Gym")
    save(apps, ticket, {"text": "ich trinke keinen Kaffee"})
    assert {i["value"] for i in kernel.memory.items()} == {
        "ich gehe montags ins Gym",
        "ich trinke keinen Kaffee",
    }


def test_only_noah_himself_edits(kernel: Any) -> None:
    kernel.executor.execute("memory.remember", {"text": "ich gehe montags ins Gym"}, noah())
    item = kernel.memory.items()[0]
    ace = ExecContext(actor="ace", host="desktop", live=False)
    args = {"key": item["key"], "text": "anders", "revision": item["updated_at"]}
    assert not kernel.executor.execute("memory.edit", args, ace).ok
    assert kernel.memory.items()[0]["value"] == "ich gehe montags ins Gym"


def test_a_stale_form_never_deletes_a_changed_entry(kernel: Any) -> None:
    """Codex: „Vergessen“ in the form deletes only the revision the form showed."""
    apps, ticket = edit_form(kernel, "ich gehe montags ins Gym")
    key = memory_tools.memory_key("ich gehe montags ins Gym")
    kernel.memory.remember(key, "ich gehe montags ins Gym", source="noah")  # changed meanwhile
    asyncio.run(apps.action("app-memoryedit", f"memory_forget:{ticket}"))
    assert len(kernel.memory.items()) == 1
