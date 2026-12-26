"""The small CRM as kernel tools.

* ``crm.add`` — „Neuer Lead: Friseur Müller, will eine Website“ (name, then an optional note).
* ``crm.move`` — „Lead Friseur Müller ist gewonnen für 800 Euro“: the next stage, optionally the value.
* ``crm.show`` — the HUD window „Leads“ (open ones by stage, then closed ones).
* ``crm.build_demo`` — „Bau eine Demo-Website für Friseur Müller“ (``demo_desk``), ``crm.open_demo`` opens it.
* ``crm.edit`` — Noah's form in that window („Ändern: …“ / „Neuer Lead“): only for the revision it showed.

Lead data is business content (``sensitive``): none of these is offered to the voice brain, voice and Telegram
answer with generic words (never a name, contact or amount), the details live in the window. A lead taken from
foreign content (a job that read mail or the web) asks first, like every mutation, and is marked „fremd“.
"""

from __future__ import annotations

import threading
from typing import Any

from ace_core.crm import STAGE_DE, STAGES
from ace_kernel.executor import RUNNING_CONTEXT
from ace_kernel.taint import DEFAULT_TAINT_SOURCES
from ace_kernel.tools import ToolRegistry
from loguru import logger

from ..agents import should_stop, traced
from . import Spoken, ToolEnv

SHOWN = 60
EDIT_BUTTONS = 18  # a window carries at most 20 actions: „Aktualisieren“ + „Neuer Lead“ + 18
_TONES = {"neu": "neutral", "kontaktiert": "live", "demo": "live", "angebot": "warn", "gewonnen": "ok",
          "verloren": "error"}  # fmt: skip


def _euro(value: str) -> str:
    whole, _, cents = value.partition(".")
    grouped = f"{int(whole):,}".replace(",", ".")
    return f"{grouped},{cents or '00'} €"


def edit_buttons(rows: list[dict[str, Any]]) -> list[str]:
    """The leads that get an „Ändern“ button — the HUD may only ever open one of these."""
    return [str(r["id"]) for r in rows[:EDIT_BUTTONS]]


def crm_window(rows: list[dict[str, Any]]) -> dict[str, Any]:
    items = []
    for row in rows[:SHOWN]:
        detail = [STAGE_DE.get(row["stage"], row["stage"])]
        if row["value"]:
            detail.append(_euro(row["value"]))
        if row["next_step"] or row["next_day"]:
            detail.append(
                "Nächster Schritt: " + " ".join(p for p in (row["next_day"], row["next_step"]) if p)
            )
        if row["contact"]:
            detail.append(row["contact"])
        if row["note"]:
            detail.append(row["note"])
        if row["source"] == "fremd":
            detail.append("aus fremdem Inhalt")
        items.append(
            {
                "id": f"lead-{row['id']}",
                "title": row["name"][:200],
                "detail": " · ".join(detail)[:500],
                "chip": {
                    "label": STAGE_DE.get(row["stage"], row["stage"]),
                    "tone": _TONES.get(row["stage"], "neutral"),
                },
            }
        )
    names = {str(r["id"]): r["name"] for r in rows}
    actions = [
        {"id": "refresh", "label_de": "Aktualisieren"},
        {"id": "crm_edit:new", "label_de": "Neuer Lead"},
    ] + [{"id": f"crm_edit:{key}", "label_de": f"Ändern: {names[key]}"[:80]} for key in edit_buttons(rows)]
    open_count = sum(1 for r in rows if r["stage"] in STAGES[:4])
    return {
        "id": "app-crm",
        "type": "list",
        "title": f"Leads — {open_count} offen" if rows else "Leads",
        "workspace": "business",
        "monitor": "os",
        "data": {
            "items": items,
            "empty_text": "Noch keine Leads. Sag „Neuer Lead: Name“ oder drück „Neuer Lead“.",
        },
        "actions": actions,
    }


def crm_edit_window(
    lead: dict[str, Any] | None, ticket: str, history: list[dict[str, Any]] = ()
) -> dict[str, Any]:
    """The form for ONE lead (or a new one). ``ticket`` names THIS form instance — older forms never save."""
    from ..hud.forms import field

    lead = lead or {}
    trail = " → ".join(STAGE_DE.get(h["stage"], h["stage"]) + f" ({str(h['at'])[:10]})" for h in history[-6:])
    return {
        "id": "app-crmedit",
        "type": "form",
        "title": f"Lead ändern: {lead['name']}"[:200] if lead else "Neuer Lead",
        "workspace": "business",
        "monitor": "os",
        "data": {
            "fields": [
                field("name", "Name / Firma", value=lead.get("name", ""), max_length=120, required=True),
                field("contact", "Kontakt (Mail, Telefon, Website)", value=lead.get("contact", ""),
                      max_length=200, hint="Keine Passwörter oder Zugangsdaten."),
                field("stage", "Phase", "select", value=lead.get("stage", "neu"),
                      options=[(s, STAGE_DE[s]) for s in STAGES], required=True),
                field("value", "Wert in Euro", value=lead.get("value", ""), max_length=14,
                      hint="z. B. 800 oder 1.200,50 — bei „Gewonnen“ zählt er im Umsatz."),
                field("next_step", "Nächster Schritt", value=lead.get("next_step", ""), max_length=500),
                field("next_day", "Am (JJJJ-MM-TT)", value=lead.get("next_day", ""), max_length=10),
                field("note", "Notiz", "textarea", value=lead.get("note", ""), max_length=500),
            ],
            "submit": f"crm_save:{ticket}",
            "note": f"Verlauf: {trail}" if trail else "Neuer Lead — er startet in der Phase, die du wählst.",
        },
        "actions": [{"id": f"crm_save:{ticket}", "label_de": "Speichern"}],
    }  # fmt: skip


NO_SECRETS = "Zugangsdaten speichere ich nicht."


def _secret_values() -> list[str]:
    """Noah's known key values (never shown, only compared); none readable → the shape checks still run."""
    try:
        from .. import keys

        return list(keys.secret_values())
    except Exception:  # noqa: BLE001
        return []


def _source() -> str:
    ctx = RUNNING_CONTEXT.get()
    return "fremd" if ctx is not None and ctx.is_tainted(DEFAULT_TAINT_SOURCES) else "noah"


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    store: Any = env.crm
    if store is None:
        return

    def show() -> bool:
        hub = env.hud
        if hub is None or not hub.connected:
            return False
        env.killswitch.ensure_allowed()
        hub.publish({"kind": "window", "payload": crm_window(store.all())})
        return True

    def screen(args: dict[str, Any]) -> str | None:
        """Before policy, approval and audit: a credential never becomes a logged argument (like memory)."""
        from .memory import looks_like_credential

        text = " ".join(str(v) for v in args.values() if isinstance(v, str))
        return NO_SECRETS if looks_like_credential(text, _secret_values()) else None

    def refresh() -> None:
        try:
            show()
        except Exception:  # noqa: BLE001 — the change is stored; a window that did not update is no failure
            pass

    @registry.tool(domain="crm", operation="write", mutating=True, data_class_out="sensitive", screen=screen)
    def add(name: str, note: str = "") -> str:
        """Legt einen neuen Lead (Website-Kunde) an: Name, optional eine Notiz."""
        env.killswitch.ensure_allowed()
        store.add(name, note=note, source=_source())
        refresh()
        return Spoken("Lead angelegt — im Fenster „Leads“.")

    @registry.tool(domain="crm", operation="write", mutating=True, data_class_out="sensitive", screen=screen)
    def move(lead: str, stage: str, amount: str = "") -> str:
        """Setzt einen Lead in die nächste Phase (neu, kontaktiert, demo, angebot, gewonnen, verloren)."""
        env.killswitch.ensure_allowed()
        store.move(lead, stage, amount, source=_source())
        refresh()
        return Spoken("Erledigt — Details im Fenster „Leads“.")  # never the stage/amount (Codex)

    @registry.tool(domain="crm", operation="write", mutating=True, data_class_out="sensitive", screen=screen)
    def edit(
        lead: str,
        revision: str,
        name: str,
        stage: str,
        contact: str = "",
        value: str = "",
        next_step: str = "",
        next_day: str = "",
        note: str = "",
    ) -> str:
        """Ändert einen Lead aus Noahs Formular (nur die Fassung, die das Formular gezeigt hat); ohne lead =
        neuer Lead."""
        env.killswitch.ensure_allowed()
        fields = {"name": name, "contact": contact, "stage": stage, "value": value, "next_step": next_step,
                  "next_day": next_day, "note": note}  # fmt: skip
        if lead:
            store.edit(lead, revision, fields, source=_source())
        else:
            store.add(**fields, source=_source())
        refresh()
        return Spoken("Gespeichert.")

    @registry.tool(domain="crm", operation="read", mutating=False, data_class_out="sensitive")
    def show_window() -> str:
        """Zeigt das Fenster „Leads“ (Website-Kunden nach Phase)."""
        return Spoken("Die Leads sind offen." if show() else "Ace-OS ist nicht verbunden.")

    scout: Any = env.scout
    if scout is not None:
        from ..lead_scout import suggestions_window

        def show_suggestions() -> None:
            hub = env.hud
            if hub is not None and hub.connected and not env.killswitch.is_set():
                hub.publish({"kind": "window", "payload": suggestions_window(scout.open())})

        @registry.tool(
            domain="crm",
            operation="research",
            mutating=True,  # spends the subscription and stores suggestions
            data_class_out="sensitive",
            screen=screen,
            taint_source="web",
        )
        def research_leads(target: str) -> str:
            """Recherchiert mögliche Website-Kunden im Web (z. B. „Friseure in Köln ohne Website“) — nur
            Vorschläge; Noah übernimmt sie selbst ins CRM."""
            env.killswitch.ensure_allowed()
            go = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731

            def run() -> None:
                try:
                    found = scout.research(target, go)
                    logger.info(f"Lead-Recherche: {len(found)} neue Vorschläge")
                    show_suggestions()
                except Exception as exc:  # noqa: BLE001 — show the reason, never a crash
                    logger.warning(f"Lead-Recherche: {type(exc).__name__}")
                    hub = env.hud
                    if hub is not None and hub.connected and not env.killswitch.is_set():
                        hub.publish({"kind": "toast", "payload": {"tone": "warn",
                                     "text": f"Lead-Recherche: {str(exc)[:200]}"}})  # fmt: skip

            threading.Thread(
                target=traced("business", "Lead-Recherche", run), name="leads", daemon=True
            ).start()
            return Spoken(
                "Ich suche passende Firmen — das dauert ein paar Minuten. Die Vorschläge erscheinen im HUD."
            )

        @registry.tool(domain="crm", operation="write", mutating=True, data_class_out="sensitive")
        def take_lead(suggestion: str) -> str:
            """Übernimmt einen Lead-Vorschlag ins CRM (Herkunft „fremd“, Phase „neu“)."""
            env.killswitch.ensure_allowed()
            scout.take(suggestion, go=lambda: not env.killswitch.is_set())
            refresh()
            return Spoken("Übernommen — im Fenster „Leads“.")

    demo: Any = env.demo
    if demo is None:
        return

    @registry.tool(domain="crm", operation="demo", mutating=True, data_class_out="sensitive", screen=screen)
    def build_demo(lead: str) -> str:
        """Baut für einen Lead eine Demo-Website (eine sichere HTML-Seite) + Angebots-Entwurf ohne Preise."""
        env.killswitch.ensure_allowed()
        go = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731

        def run() -> None:
            try:
                window, _said = demo.build(lead, go)
            except Exception as exc:  # noqa: BLE001 — show the reason, never a crash
                window = {"id": "app-demo", "type": "markdown", "title": "Demo-Website",
                          "workspace": "business",
                          "monitor": "os", "data": {"text": f"**Nicht geklappt:** {str(exc)[:300]}"},
                          "actions": []}  # fmt: skip
                logger.warning(f"Demo-Website: {type(exc).__name__}")
            hub = env.hud
            if hub is not None and hub.connected and not env.killswitch.is_set():
                hub.publish({"kind": "window", "payload": window})
            refresh()

        threading.Thread(target=traced("business", "Demo-Website", run), name="demo", daemon=True).start()
        return Spoken("Ich baue die Demo-Seite — das dauert ein, zwei Minuten. Sie erscheint im HUD.")

    @registry.tool(domain="crm", operation="demo_open", mutating=False, data_class_out="sensitive")
    def open_demo(demo_id: str) -> str:
        """Öffnet eine von Ace gebaute Demo-Seite im Standardbrowser."""
        demo.open(demo_id)
        return Spoken("Die Demo ist offen.")
