"""Lead research (PLAN §8 Business, plan-audit 1.17): web suggestions, Noah takes them into the CRM."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ace_core.crm import CrmStore
from ace_desktop.brain_keeper import Researcher
from ace_desktop.lead_scout import MAX_FOUND, SYSTEM, LeadError, LeadScout, parse_leads, suggestions_window
from ace_desktop.reflex.crm import parse
from ace_kernel.db import Database
from ace_protocol.models import Window


class Router:
    def allowed(self, provider: str, data_class: str) -> bool:
        return provider == "claude_cli" and data_class == "public"


def reply(leads: list[dict[str, Any]]) -> str:
    return json.dumps({"type": "result", "is_error": False, "result": json.dumps({"leads": leads})})


LEADS = [
    {"name": "Friseur Müller, Köln", "contact": "0221 123456", "why": "keine Website",
     "source": "https://maps.example/a"},
    {"name": "Salon Schnitt", "contact": "info@schnitt.example", "why": "Seite von 2009",
     "source": "https://www.branchen.example/salon"},
    {"name": "Ohne Quelle GmbH", "why": "erfunden?", "source": "javascript:alert(1)"},
    {"name": "Leere Adresse", "why": "x", "source": "https://"},
]  # fmt: skip


def scout(tmp_path: Path, answer: str | None = None) -> tuple[LeadScout, CrmStore, list[Any]]:
    db = Database(tmp_path / "d.db")
    crm = CrmStore(db)
    seen: list[Any] = []

    def runner(argv: list[str], stdin: str, timeout: float) -> str:
        seen.append((argv, stdin))
        return answer if answer is not None else reply(LEADS)

    return LeadScout(db, crm, Researcher(router=Router(), runner=runner)), crm, seen


def test_suggestions_are_stored_never_leads_by_themselves(tmp_path: Path) -> None:
    made, crm, seen = scout(tmp_path)
    found = made.research("Friseure in Köln ohne Website")
    assert [f["name"] for f in found] == ["Friseur Müller, Köln", "Salon Schnitt"]
    assert crm.all() == []
    argv, stdin = seen[0]
    assert argv[argv.index("--system-prompt") + 1] == SYSTEM  # the lead brief, not the vault's
    assert argv[argv.index("--tools") + 1] == "WebSearch,WebFetch"
    assert "Friseure in Köln ohne Website" in stdin
    # Codex r1: no real https page = no provenance = not suggested at all
    assert all(f["source"].startswith("https://") for f in found)


def test_known_names_are_not_suggested_twice(tmp_path: Path) -> None:
    made, crm, _ = scout(tmp_path)
    crm.add("Salon Schnitt")
    assert [f["name"] for f in made.research("Friseure in Köln")] == ["Friseur Müller, Köln"]
    assert made.research("Friseure in Köln") == []  # already suggested and still open
    made.take(made.open()[0]["id"])
    crm_twin = made.research("FRISEUR  müller, köln")  # taken once: never suggested again, any spelling
    assert crm_twin == []


def test_taking_a_suggestion_makes_a_foreign_lead_once(tmp_path: Path) -> None:
    made, crm, _ = scout(tmp_path)
    first = made.research("Friseure in Köln")[0]
    lead = made.take(first["id"])
    assert (lead["name"], lead["source"], lead["stage"]) == ("Friseur Müller, Köln", "fremd", "neu")
    assert lead["contact"] == "0221 123456" and "https://maps.example/a" in lead["note"]
    with pytest.raises(LeadError):
        made.take(first["id"])
    with pytest.raises(LeadError):
        made.take("nope")
    assert [r["name"] for r in made.open()] == ["Salon Schnitt"]


def test_a_refused_take_is_open_again_and_a_stop_writes_nothing(tmp_path: Path) -> None:
    """Codex r1: claimed atomically; a CRM refusal (twin) gives it back, the Not-Aus stops before writing."""
    made, crm, _ = scout(tmp_path)
    found = made.research("Friseure in Köln")
    crm.add("Salon Schnitt")
    with pytest.raises(Exception):  # noqa: B017 — the CRM's own twin message
        made.take(found[1]["id"])
    assert "Salon Schnitt" in [r["name"] for r in made.open()]
    with pytest.raises(LeadError, match="Abgebrochen"):
        made.take(found[0]["id"], go=lambda: False)
    assert [r["name"] for r in crm.all()] == ["Salon Schnitt"] and len(made.open()) == 2


def test_the_source_always_survives_in_the_note(tmp_path: Path) -> None:
    long = [{"name": "Firma Lang", "why": "w" * 300, "source": "https://x.example/" + "p" * 270}]
    made, _, _ = scout(tmp_path, answer=reply(long))
    lead = made.take(made.research("Firmen")[0]["id"])
    assert lead["note"].endswith("p" * 270) and len(lead["note"]) <= 500


def test_web_answers_are_cleaned_and_capped() -> None:
    many = [
        {"name": f"Firma {i}", "why": "<b>alt</b> [x](file:///c:/secret)", "source": "https://a.example/"}
        for i in range(30)
    ]
    found = parse_leads(json.dumps({"leads": [{"name": 5}, {"name": "A"}, *many]}))
    assert len(found) == MAX_FOUND and found[0]["name"] == "Firma 0"
    assert "file:" not in found[0]["why"] and "<b>" not in found[0]["why"]
    for broken in ("kein json", json.dumps({"leads": "x"}), json.dumps([1, 2])):
        with pytest.raises(LeadError):
            parse_leads(broken)


def test_a_failed_or_stopped_run_stores_nothing(tmp_path: Path) -> None:
    made, _, _ = scout(
        tmp_path, answer=json.dumps({"type": "result", "is_error": True, "result": "usage limit"})
    )
    with pytest.raises(LeadError, match="Nutzungslimit"):
        made.research("Friseure in Köln")
    made, _, _ = scout(tmp_path / "b")
    with pytest.raises(LeadError, match="Abgebrochen"):
        made.research("Friseure in Köln", go=lambda: False)
    assert made.open() == []
    with pytest.raises(LeadError):
        made.research("x")


def test_the_window_validates_and_names_each_button(tmp_path: Path) -> None:
    made, _, _ = scout(tmp_path)
    made.research("Friseure in Köln")
    window = suggestions_window(made.open())
    Window.model_validate(window)
    assert [a["id"].split(":")[0] for a in window["actions"]] == ["lead_take", "lead_take", "refresh"]
    assert all(len(a["label_de"]) <= 80 for a in window["actions"])
    Window.model_validate(suggestions_window([]))


@pytest.mark.parametrize(
    ("sentence", "target"),
    [
        ("Recherchiere Leads: Friseure in Köln ohne Website", "Friseure in Köln ohne Website"),
        ("Ace, such mir Leads für Restaurants in Bonn.", "Restaurants in Bonn"),
        ("Finde neue Website-Kunden: Handwerker in Essen", "Handwerker in Essen"),
    ],
)
def test_sentences(sentence: str, target: str) -> None:
    from ace_desktop.reflex.fastpath import match

    call = parse(sentence)
    assert call is not None and (call.tool, call.args) == ("crm.research_leads", {"target": target})
    assert match(sentence, {})[0].tool == "crm.research_leads"


def test_through_the_kernel_and_the_hud_button(tmp_path: Path) -> None:
    import asyncio
    import time

    from ace_desktop.hud.apps import HudApps
    from ace_desktop.tools import ToolEnv
    from ace_desktop.tools import crm as crm_tools
    from ace_kernel import build_kernel
    from ace_kernel.taint import ExecContext
    from ace_kernel.tools import ToolRegistry
    from test_demo_desk import Hub

    config = Path(__file__).resolve().parents[2] / "config"
    kernel = build_kernel(config_dir=config, data_dir=None, host="desktop", chain="leads",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    made, crm, _ = scout(tmp_path)
    hub = Hub()
    env = ToolEnv(
        policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, hud=hub, crm=crm, scout=made
    )
    crm_tools.register(kernel.registry, env)
    ctx = ExecContext(actor="noah", host="desktop", live=True)
    ctx.add_provenance("noah")
    assert kernel.executor.execute("crm.research_leads", {"target": "Friseure in Köln"}, ctx).ok
    end = time.monotonic() + 10
    while not any(m["payload"].get("id") == "app-leadscout" for m in hub.sent):
        assert time.monotonic() < end
        time.sleep(0.02)
    window = next(m["payload"] for m in hub.sent if m["payload"].get("id") == "app-leadscout")
    apps = HudApps(kernel, hub, checks=lambda: [])
    apps.use_leadscout(made)
    assert asyncio.run(apps.action("app-leadscout", window["actions"][0]["id"]))
    assert [(r["name"], r["source"]) for r in crm.all()] == [("Friseur Müller, Köln", "fremd")]
    assert not asyncio.run(apps.action("app-leadscout", "lead_take:0123456789"))  # never issued


@pytest.mark.parametrize("bad", [False, 0, [], {}])
def test_a_wrongly_typed_field_drops_the_suggestion(bad: Any) -> None:
    """Codex r2: only null counts as empty."""
    ok = {"name": "Firma A", "contact": None, "source": "https://a.example/"}
    found = parse_leads(
        json.dumps({"leads": [ok, {"name": "Firma B", "contact": bad, "source": "https://b.example/"}]})
    )
    assert [f["name"] for f in found] == ["Firma A"] and found[0]["contact"] == ""
