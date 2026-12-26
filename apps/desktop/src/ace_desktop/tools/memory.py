"""Ace's long-term memory as tools (PLAN §14 „Gedächtnis … im HUD editierbar, mit Herkunft“).

* ``memory.remember`` — „Merk dir, dass ich montags ins Gym gehe“: one fact, stored with WHERE it came from
  (Noah himself, or — from a job that read foreign content — the policy asks first and it is stored as
  ``fremd``). Never a secret: Noah's keys, token shapes and anything that names a credential are refused.
* ``memory.forget`` — removes one entry („Vergessen“ in the entry's edit form).
* ``memory.edit`` — Noah changes an entry's words in the HUD form („Ändern: …“ → „Speichern“); the new text
  is checked like a new fact (no secrets). Its origin stays as it was — editing a fact from foreign content
  never makes it Noah's own (Codex review 2026-10-12).
* ``memory.show_window`` — the HUD window „Gedächtnis“.
* ``memory.no_secrets`` — what the reflex calls for „Merk dir mein Passwort …“: the words never reach a tool
  argument (and so never the audit log), Ace only says no.

Memory is ``personal``: Noah's own facts. A job that has seen mail/shop/trading content (``sensitive``) can
never write here, not even with an approval.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Iterable
from typing import Any

from ace_kernel.executor import RUNNING_CONTEXT
from ace_kernel.redaction import MIN_SECRET_LENGTH, redact_text
from ace_kernel.taint import DEFAULT_TAINT_SOURCES
from loguru import logger

from . import Spoken

MAX_TEXT = 500
SHOWN = 60
FORGET_BUTTONS = 19  # a window carries at most 20 actions (protocol) — „Aktualisieren“ + 19
_KIND_DE = {"fact": "Fakt", "preference": "Vorliebe", "routine": "Ablauf", "correction": "Korrektur"}
_SOURCE_DE = {"noah": "von dir", "fremd": "aus fremdem Inhalt (bestätigt)", "system": "von Ace"}
NO_SECRETS = "Zugangsdaten merke ich mir nicht."
#: words that name a credential — a sentence with one of them is never stored, whatever follows
_CREDENTIAL = re.compile(
    r"\b(?:pass(?:wort|wörter|word|words|wd)\w*|kennw(?:o|ö)rt\w*|zugangsdaten|anmeldedaten|login-?daten"
    r"|pin|puk|tan|2fa|otp|einmalcode|sicherheitscode|bestätigungscode|wiederherstellungs\w*|recovery"
    r"|iban|bic|kreditkart\w*|kartennummer\w*|cvc|cvv|prüfziffer|geheimzahl|api[- ]?(?:key|schlüssel)\w*"
    r"|token\w*|secret\w*|seed|private[rn]?\s+schlüssel)\b",
    re.I,
)
_CARD_DIGITS = re.compile(r"(?:\d[ -]?){13,19}")


class MemoryError_(RuntimeError):
    pass


def looks_like_credential(text: str, secrets: Iterable[str] = ()) -> bool:
    """True for anything that may be a secret: one of Noah's known values, a token shape, a credential word
    or a card-like run of digits. Errs on the side of not remembering."""
    if any(v and len(v) >= MIN_SECRET_LENGTH and v in text for v in secrets):
        return True
    return redact_text(text) != text or bool(_CREDENTIAL.search(text) or _CARD_DIGITS.search(text))


def memory_key(text: str) -> str:
    return "noah-" + hashlib.sha256(" ".join(text.lower().split()).encode("utf-8")).hexdigest()[:12]


def forget_buttons(items: list[dict[str, Any]]) -> list[str]:
    """The entries that get an „Ändern“ button — the HUD may only ever edit or forget one of these."""
    return [str(item["key"]) for item in items[:FORGET_BUTTONS]]


def memory_edit_window(item: dict[str, Any], ticket: str) -> dict[str, Any]:
    """The form for ONE entry (PLAN §14 „im HUD editierbar“): its text, „Speichern“, „Vergessen“. ``ticket``
    names THIS form instance — a re-sent or older form can never save (Codex)."""
    from ..hud.forms import field

    origin = _SOURCE_DE.get(item["source"], item["source"])
    return {
        "id": "app-memoryedit",
        "type": "form",
        "title": "Erinnerung ändern",
        "workspace": "system",
        "monitor": "os",
        "data": {
            "fields": [
                field("text", "Was Ace sich merkt", "textarea", value=str(item["value"]),
                      max_length=MAX_TEXT, required=True,
                      hint="Keine Passwörter, PINs oder Kontonummern — die speichert Ace nie."),
            ],
            "submit": f"memory_save:{ticket}",
            "note": f"Herkunft: {origin} (bleibt beim Ändern) · zuletzt {str(item['updated_at'])[:10]}",
        },
        "actions": [
            {"id": f"memory_save:{ticket}", "label_de": "Speichern"},
            {"id": f"memory_forget:{ticket}", "label_de": "Vergessen"},
        ],
    }  # fmt: skip


def memory_window(items: list[dict[str, Any]]) -> dict[str, Any]:
    rows = [
        {
            "id": f"mem-{item['key']}"[:120],
            "title": str(item["value"])[:200],
            "detail": " · ".join(
                (
                    _KIND_DE.get(item["kind"], item["kind"]),
                    _SOURCE_DE.get(item["source"], item["source"]),
                    str(item["updated_at"])[:10],
                )
            ),
            "chip": {"label": _KIND_DE.get(item["kind"], item["kind"]), "tone": "neutral"},
        }
        for item in items[:SHOWN]
    ]
    values = {str(item["key"]): str(item["value"]) for item in items}
    actions = [{"id": "refresh", "label_de": "Aktualisieren"}] + [
        {"id": f"memory_edit:{key}", "label_de": f"Ändern: {values[key][:40]}"[:80]}
        for key in forget_buttons(items)
    ]
    return {
        "id": "app-memory",
        "type": "list",
        "title": "Gedächtnis",
        "workspace": "system",
        "monitor": "os",
        "data": {"items": rows, "empty_text": "Noch nichts gemerkt — sag „Merk dir, dass …“."},
        "actions": actions,
    }


def _origin(ctx: Any) -> str:
    """Where this fact comes from — from the running context, never from the text. Only an untainted
    call from Noah himself is „noah“; foreign content is „fremd“ (the policy asked first); else „system“."""
    if ctx is None:
        return "system"
    if ctx.is_tainted(DEFAULT_TAINT_SOURCES):
        return "fremd"
    return "noah" if ctx.actor == "noah" else "system"


def register(kernel: Any, hud: Any, secret_values: Callable[[], Iterable[str]], brain: Any = None) -> None:
    store = kernel.memory
    registry = kernel.registry
    brain_lock = threading.RLock()

    def into_brain(fact: str) -> bool:
        """Noah 17.11.: „das Gehirn soll dafür benutzt werden, dass er sich alles merken kann“ — a new fact of
        Noah's also becomes a note in his vault (a new star in the HUD). Never fails the memory itself."""
        from ..brain_ingest import write_note

        vault = getattr(brain, "_vault", None)
        if vault is None:
            return False
        try:
            write_note(vault, fact, brain.today().isoformat())
        except Exception as exc:  # noqa: BLE001 — remembered already; the vault note is the visible copy
            logger.warning(f"Fakt nicht ins Brain geschrieben: {type(exc).__name__}")
            return False
        try:  # Codex high r1: a HUD that fails right now never makes the remembering look failed
            if hud is not None and hud.connected:
                hud.post({"kind": "brain.changed", "payload": {}})
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Galaxie nicht benachrichtigt: {type(exc).__name__}")
        return True

    def retire(old: dict[str, Any], why: str) -> None:
        """Noah forgot or changed a fact: its vault note gets marked (never deleted), out of the search.
        Codex: runs BEFORE Ace's memory changes — a note that cannot be marked stops the change, so Noah can
        simply try again (else the entry is gone and the note stays searchable)."""
        from ..brain_ingest import retire_note

        vault = getattr(brain, "_vault", None)
        if vault is None:
            return
        try:
            retire_note(vault, str(old.get("value") or ""), brain.today().isoformat(), why)
        except Exception as exc:  # noqa: BLE001 — reported, nothing changed
            logger.warning(f"Brain-Notiz nicht markiert: {type(exc).__name__}")
            raise MemoryError_(
                "Die Notiz im Brain ist gerade gesperrt — nichts geändert, bitte nochmal."
            ) from None

    def show() -> bool:
        if hud is None or not hud.connected:
            return False
        kernel.killswitch.ensure_allowed()
        hud.publish({"kind": "window", "payload": memory_window(store.items(limit=SHOWN))})
        return True

    def refresh() -> None:
        """After a committed change: a failing window must not make the change look failed (Codex)."""
        try:
            show()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Gedächtnis-Fenster nicht aktualisiert: {type(exc).__name__}")

    def screen(args: dict[str, Any]) -> str | None:
        # before policy/approval/audit: a credential never becomes a logged argument (Codex)
        return NO_SECRETS if looks_like_credential(str(args.get("text") or ""), secret_values()) else None

    @registry.tool(
        domain="memory", operation="write", mutating=True, data_class_out="personal", screen=screen
    )
    def remember(text: str) -> str:
        """Merkt sich einen Fakt über Noah (mit Herkunft), z. B. „ich gehe montags ins Gym“."""
        clean = " ".join((text or "").split()).strip(" .")
        if not clean:
            raise MemoryError_("Was soll ich mir merken?")
        if len(clean) > MAX_TEXT:
            raise MemoryError_("Das ist zu lang für eine Erinnerung — bitte kürzer.")
        if looks_like_credential(clean, secret_values()):
            raise MemoryError_(NO_SECRETS)
        ctx = RUNNING_CONTEXT.get()
        if ctx is not None and ctx.derived_data_class() == "sensitive":
            raise MemoryError_("Aus Mail-, Shop- oder Trading-Inhalten merke ich mir nichts.")
        source = _origin(ctx)
        key = memory_key(clean)
        with brain_lock:  # Codex: remember/edit/forget never interleave between memory and vault (r2: the
            before = store.get(key)  # lookup too — a forget in between would leave the fact without a note)
            if before is not None and before["source"] == "noah":
                source = "noah"
            kernel.killswitch.ensure_allowed()
            store.remember(key, clean, kind="fact", source=source)
            refresh()
            if source == "noah" and before is None and into_brain(clean):
                return Spoken("Gemerkt — steht auch im Brain.")
        return Spoken("Gemerkt.")

    @registry.tool(
        domain="memory", operation="write", mutating=True, data_class_out="personal", screen=screen
    )
    def edit(key: str, text: str, revision: str) -> str:
        """Ändert den Text einer Erinnerung (Noahs eigene Änderung im Gedächtnis-Fenster)."""
        clean = " ".join((text or "").split()).strip(" .")
        if not clean:
            raise MemoryError_("Leer gespeichert wird nichts — „Vergessen“ löscht den Eintrag.")
        if len(clean) > MAX_TEXT:
            raise MemoryError_("Das ist zu lang für eine Erinnerung — bitte kürzer.")
        if looks_like_credential(clean, secret_values()):
            raise MemoryError_(NO_SECRETS)
        ctx = RUNNING_CONTEXT.get()
        if ctx is None or ctx.actor != "noah" or ctx.is_tainted(DEFAULT_TAINT_SOURCES):
            raise MemoryError_("Ändern darf nur Noah selbst.")
        errors = {
            "gone": "Diese Erinnerung gibt es nicht (mehr).",
            "changed": "Die Erinnerung wurde inzwischen geändert — bitte neu öffnen.",
            "exists": "Genau diesen Text gibt es schon als eigene Erinnerung.",
        }
        with brain_lock:
            kernel.killswitch.ensure_allowed()
            old, new_key = store.get(key), memory_key(clean)
            if old is None:
                raise MemoryError_(errors["gone"])
            if old["updated_at"] != revision:
                raise MemoryError_(errors["changed"])
            if new_key != key and store.get(new_key) is not None:
                raise MemoryError_(errors["exists"])
            retire(old, "überholt")  # first: a note that cannot be marked leaves everything as it was
            result = store.replace(key, revision, new_key, clean)  # origin stays, one transaction
            if result != "ok":
                raise MemoryError_(errors.get(result, "Ändern ging nicht."))
            refresh()
            written = into_brain(clean)
        return Spoken("Geändert — steht so auch im Brain." if written else "Geändert.")

    @registry.tool(domain="memory", operation="write", mutating=True, data_class_out="personal")
    def forget(key: str, revision: str = "") -> str:
        """Löscht eine Erinnerung (Schlüssel aus dem Gedächtnis-Fenster)."""
        stale = "Diese Erinnerung gibt es nicht (mehr) oder sie wurde inzwischen geändert."
        with brain_lock:
            kernel.killswitch.ensure_allowed()
            old = store.get(key)
            if old is None or (revision and old["updated_at"] != revision):
                raise MemoryError_(stale)
            retire(old, "vergessen")  # first: a note that cannot be marked leaves the memory as it was
            gone = store.forget_revision(key, revision) if revision else store.forget(key)
            if not gone:
                raise MemoryError_(stale)
            refresh()
        return Spoken("Vergessen.")

    @registry.tool(domain="memory", operation="read", mutating=False, data_class_out="personal")
    def show_window() -> str:
        """Zeigt das Gedächtnis-Fenster und sagt die neuesten Einträge: was Ace sich gemerkt hat."""
        newest = "; ".join(str(item["value"])[:120] for item in store.items(limit=3))  # newest first
        said = f"Die neuesten Einträge: {newest}." if newest else "Ich habe mir noch nichts gemerkt."
        return Spoken(f"Hier ist mein Gedächtnis. {said}" if show() else said)

    @registry.tool(domain="memory", operation="read", mutating=False, data_class_out="personal")
    def no_secrets() -> str:
        """Lehnt ab, Zugangsdaten zu speichern (der Satz selbst wird nie weitergegeben)."""
        return Spoken(NO_SECRETS)
