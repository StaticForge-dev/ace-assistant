"""The small CRM store (PLAN §8 Business, §14 „Website-Deals (kleines CRM im Core)“)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from ace_core.crm import CrmError, CrmStore, parse_value
from ace_kernel.db import Database


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def store() -> tuple[CrmStore, Clock]:
    clock = Clock()
    return CrmStore(Database(":memory:"), clock=clock), clock


def test_a_lead_walks_through_the_stages_and_a_won_one_is_a_website_deal() -> None:
    crm, clock = store()
    lead = crm.add("Friseur Müller", note="will eine Website")
    assert (lead["stage"], lead["rev"], lead["source"]) == ("neu", 1, "noah")
    crm.move("Müller", "kontaktiert")
    crm.move("friseur müller", "angebot", "1.200,50")
    clock.now += timedelta(days=2)
    won = crm.move(lead["id"], "gewonnen")
    assert (won["stage"], won["value"], won["won_day"], won["rev"]) == (
        "gewonnen",
        "1200.50",
        "2026-10-15",
        4,
    )
    assert [h["stage"] for h in crm.history(lead["id"])] == ["neu", "kontaktiert", "angebot", "gewonnen"]
    assert crm.won_since(date(2026, 10, 14)) == [("2026-10-15", Decimal("1200.50"))]
    assert crm.won_since(date(2026, 10, 16)) == []
    lost = crm.move(lead["id"], "verloren")  # changed his mind: no longer counted
    assert lost["won_day"] == "" and crm.won_since(date(2026, 1, 1)) == []


def test_an_older_form_never_overwrites_a_newer_change() -> None:
    crm, _ = store()
    lead = crm.add("Bäckerei Schmidt")
    crm.edit(lead["id"], lead["rev"], {"note": "Termin Freitag"})
    with pytest.raises(CrmError, match="inzwischen geändert"):
        crm.edit(lead["id"], lead["rev"], {"note": "alt"})
    assert crm.get(lead["id"])["note"] == "Termin Freitag"
    with pytest.raises(CrmError):
        crm.edit(lead["id"], "kaputt", {"note": "x"})


def test_same_clock_tick_still_changes_the_revision() -> None:
    crm, _ = store()  # the clock never moves here
    lead = crm.add("Autohaus Weber")
    one = crm.edit(lead["id"], 1, {"stage": "demo"})
    two = crm.edit(lead["id"], one["rev"], {"stage": "angebot"})
    assert two["rev"] == 3


def test_names_are_unique_among_open_leads_and_a_vague_name_asks() -> None:
    crm, _ = store()
    crm.add("Friseur Müller")
    with pytest.raises(CrmError, match="schon"):
        crm.add("friseur  müller.")
    crm.add("Müller Bau")
    with pytest.raises(CrmError, match="mehrere"):
        crm.find("Müller")
    assert crm.find("Müller Bau")["name"] == "Müller Bau"
    with pytest.raises(CrmError, match="kenne"):
        crm.find("Meier")
    crm.move("Friseur Müller", "verloren")
    assert crm.add("Friseur Müller")["stage"] == "neu"  # a closed one may come back as a new lead


def test_only_known_fields_stages_amounts_and_dates() -> None:
    crm, _ = store()
    lead = crm.add("Café Sonne")
    for bad in ({"stage": "fertig"}, {"value": "-5"}, {"value": "1e9"}, {"value": "abc"},
                {"next_day": "Freitag"}, {"secret": "x"}, {"name": " "}):  # fmt: skip
        with pytest.raises(CrmError):
            crm.edit(lead["id"], crm.get(lead["id"])["rev"], bad)
    assert parse_value("800") == "800.00" and parse_value("1.200,5") == "1200.50" and parse_value("") == ""
    assert parse_value("99,99 €") == "99.99"


def test_new_lead_with_all_form_fields_in_one_write() -> None:
    crm, _ = store()
    lead = crm.add("Kanzlei Roth", contact="info@roth.example", stage="gewonnen", value="900",
                   next_step="Rechnung", next_day="2026-10-20", note="", source="fremd")  # fmt: skip
    assert (lead["stage"], lead["value"], lead["won_day"], lead["source"]) == (
        "gewonnen",
        "900.00",
        "2026-10-13",
        "fremd",
    )
    assert crm.won_since(date(2026, 10, 13)) == [("2026-10-13", Decimal("900.00"))]


def test_open_leads_come_first_by_stage() -> None:
    crm, clock = store()
    for name in ("A-Firma", "B-Firma", "C-Firma"):
        crm.add(name)
        clock.now += timedelta(minutes=1)
    crm.move("A-Firma", "verloren")
    crm.move("B-Firma", "angebot")
    assert [r["name"] for r in crm.all()] == ["C-Firma", "B-Firma", "A-Firma"]


def test_codex_round_1_reopen_twin_and_strict_dates() -> None:
    crm, clock = store()
    old = crm.add("Friseur Müller")
    crm.move(old["id"], "verloren")
    crm.add("Friseur Müller")  # a new one with the same name
    with pytest.raises(CrmError, match="schon"):
        crm.move(old["id"], "neu")  # reopening would make two open leads with one name
    lead = crm.add("Café Sonne")
    with pytest.raises(CrmError, match="JJJJ-MM-TT"):
        crm.edit(lead["id"], lead["rev"], {"next_day": "20261001"})
    assert crm.edit(lead["id"], lead["rev"], {"next_day": "2026-10-01"})["next_day"] == "2026-10-01"
