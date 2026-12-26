"""M5 / PLAN §13: Brain-Snapshot — the PC builds it from the allowlist, the core stores it and enforces the
data class of every page when a page or a prompt block is handed out (sensitive: never a free model)."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from ace_core.brain_snapshot import BrainSnapshotStore, SnapshotRefused
from ace_desktop.brain_snapshot import build
from ace_kernel.brain_rules import SnapshotConfigError, SnapshotRules, load_rules
from ace_kernel.config import load_models, load_providers
from ace_kernel.db import Database
from ace_kernel.router import Router

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 17, 10, 0, tzinfo=UTC)
TRADING = "wiki/concepts/Trading-Plan-Vorlage.md"
HOOKS = "wiki/concepts/Hook-Bibliothek.md"
WEEK = "wiki/concepts/Wochenstruktur.md"


def _vault(tmp: Path) -> Path:
    wiki = tmp / "vault" / "wiki"
    for folder in ("concepts", "domains", "sources"):
        (wiki / folder).mkdir(parents=True)
    (tmp / "vault" / "raw").mkdir()
    (wiki / "concepts" / "Trading-Plan-Vorlage.md").write_text("Max 1 % Risiko je Trade.", "utf-8")
    (wiki / "concepts" / "Hook-Bibliothek.md").write_text("Hook: Warte bis zum Ende.", "utf-8")
    (wiki / "concepts" / "Wochenstruktur.md").write_text("Mo-Mi Trading.", "utf-8")
    for day in ("2026-10-12", "2026-10-14", "2026-10-15", "2026-10-16"):
        (wiki / "sources" / f"Video-Trends-{day}.md").write_text(f"Trends {day}", "utf-8")
    (tmp / "vault" / "raw" / "geheim.md").write_text("nie", "utf-8")
    return tmp / "vault"


CONFIG = """
  - { glob: "wiki/concepts/Trading-Plan-Vorlage.md", class: sensitive }
  - { glob: "wiki/concepts/Hook-Bibliothek.md", class: public }
  - { glob: "wiki/concepts/Wochenstruktur.md", class: personal }
  - { glob: "wiki/concepts/*.md", class: public }
  - { glob: "wiki/sources/Video-Trends-*.md", class: public, latest: 2 }
"""


def _rules(tmp: Path, body: str = "", *, max_bytes: int = 1000) -> SnapshotRules:
    path = tmp / "brain_snapshot.yaml"
    head = f"version: 1\nmax_page_bytes: {max_bytes}\nmax_pages: 20\npages:\n"
    path.write_text(head + (body or CONFIG), "utf-8")
    return load_rules(path)


def _router(host: str = "core") -> Router:
    config = REPO / "config"
    day = datetime.combine(date(2026, 10, 17), datetime.min.time(), UTC)
    providers, models = load_providers(config / "providers.yaml"), load_models(config / "models.yaml")
    return Router(providers, models, host=host, clock=lambda: day)


def test_the_real_allowlist_loads_and_stays_inside_wiki() -> None:
    rules = load_rules(REPO / "config" / "brain_snapshot.yaml")
    assert rules.classify("concepts/Trading-Plan-Vorlage.md") == "sensitive"
    assert rules.classify("concepts/Hook-Bibliothek.md") == "public"
    assert rules.classify("sources/Video-Trends-2026-10-16.md") == "public"
    assert rules.classify("concepts/Unbekannt.md") is None


def test_the_snapshot_takes_the_strictest_class_and_the_newest_pages(tmp_path: Path) -> None:
    snapshot = build(_vault(tmp_path), _rules(tmp_path), clock=lambda: NOW)
    got = {p["name"]: p["data_class"] for p in snapshot.pages}
    assert got == {
        HOOKS: "public",
        TRADING: "sensitive",  # the wildcard "public" does not weaken it
        WEEK: "personal",
        "wiki/sources/Video-Trends-2026-10-15.md": "public",
        "wiki/sources/Video-Trends-2026-10-16.md": "public",
    }


def test_latest_limits_the_pick_never_the_class(tmp_path: Path) -> None:
    """Codex review: an older page outside a sensitive rule's `latest` must not come in as public."""
    body = """
  - { glob: "wiki/sources/Video-Trends-*.md", class: sensitive, latest: 1 }
  - { glob: "wiki/sources/Video-Trends-*.md", class: public }
"""
    snapshot = build(_vault(tmp_path), _rules(tmp_path, body), clock=lambda: NOW)
    assert len(snapshot.pages) == 4 and {p["data_class"] for p in snapshot.pages} == {"sensitive"}


def test_one_file_one_spelling_one_class(tmp_path: Path) -> None:
    """Codex review: on Windows CONCEPTS/x.md and concepts/X.md are the same file — never two classes."""
    body = """
  - { glob: "wiki/concepts/Trading-Plan-Vorlage.md", class: sensitive }
  - { glob: "wiki/CONCEPTS/trading-plan-vorlage.md", class: public }
"""
    snapshot = build(_vault(tmp_path), _rules(tmp_path, body), clock=lambda: NOW)
    assert [(p["name"].lower(), p["data_class"]) for p in snapshot.pages] == [(TRADING.lower(), "sensitive")]


@pytest.mark.parametrize(
    "body",
    ['  - { glob: "raw/geheim.md", class: public }\n',
     '  - { glob: "wiki/../raw/geheim.md", class: public }\n',
     '  - { glob: "wiki/**/x.md", class: public }\n',
     '  - { glob: "wiki/*/x.md", class: public }\n',
     '  - { glob: "wiki/concepts/x.md", class: geheim }\n',
     '  - { glob: "wiki/concepts/x.md", class: public, mehr: 1 }\n',
     '  - { glob: "wiki/concepts/x.md", class: public, latest: 0 }\n',
     '  - { glob: "wiki/concepts/x.md:stream", class: public }\n',
     '  - { glob: "C:/x.md", class: public }\n'],
)  # fmt: skip
def test_a_broken_allowlist_builds_nothing(tmp_path: Path, body: str) -> None:
    with pytest.raises(SnapshotConfigError):
        _rules(tmp_path, body)


def test_big_or_broken_pages_are_left_out_and_named(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    (vault / "wiki" / "concepts" / "Hook-Bibliothek.md").write_text("x" * 2000, "utf-8")
    (vault / "wiki" / "concepts" / "Wochenstruktur.md").write_bytes(b"\xff\xfe kaputt")
    snapshot = build(vault, _rules(tmp_path), clock=lambda: NOW)
    names = {p["name"] for p in snapshot.pages}
    assert HOOKS not in names and WEEK not in names
    assert any("Hook-Bibliothek" in s and "größer" in s for s in snapshot.skipped)
    assert any("Wochenstruktur" in s and "UTF-8" in s for s in snapshot.skipped)


def _stored(tmp_path: Path) -> BrainSnapshotStore:
    rules = _rules(tmp_path)
    snapshot = build(_vault(tmp_path), rules, clock=lambda: NOW)
    store = BrainSnapshotStore(Database(tmp_path / "core.db"), rules)
    assert store.replace(snapshot.wire()) is True
    assert store.replace(snapshot.wire()) is False  # same digest: nothing to do
    return store


def test_sensitive_pages_never_reach_a_free_model(tmp_path: Path) -> None:
    store, router = _stored(tmp_path), _router()
    free = {p.name for p in store.pages_for("groq", router.allowed)}
    assert TRADING not in free and WEEK in free  # personal is fine for Groq (providers.yaml)
    assert "Max 1 % Risiko" not in store.prompt_context("groq", router.allowed)
    with pytest.raises(SnapshotRefused, match="sensitive"):
        store.page(TRADING, "groq", router.allowed)
    assert WEEK not in {p.name for p in store.pages_for("omniroute_free", router.allowed)}
    # ADR 0002: no subscription on the core — there even Claude gets no sensitive page (deferred to the PC)
    assert "Max 1 % Risiko" not in store.prompt_context("claude_cli", router.allowed)
    assert "Max 1 % Risiko" in store.prompt_context("claude_cli", _router("desktop").allowed)


def test_an_unknown_provider_gets_nothing(tmp_path: Path) -> None:
    store, router = _stored(tmp_path), _router()
    assert store.pages_for("erfunden", router.allowed) == []
    assert store.prompt_context("erfunden", router.allowed) == ""


def _redigest(wire: dict) -> None:
    """What a tampering PC would do: make the digest fit its changes."""
    pages = sorted(wire["pages"], key=lambda p: p["name"].lower())
    body = json.dumps([[p["name"], p["data_class"], p["sha256"]] for p in pages], ensure_ascii=False)
    wire["digest"] = hashlib.sha256(body.encode("utf-8")).hexdigest()


def _page(wire: dict, name: str) -> dict:
    return next(p for p in wire["pages"] if p["name"] == name)


def _twin(wire: dict) -> None:
    wire["pages"].append({**_page(wire, HOOKS), "name": "wiki/CONCEPTS/hook-bibliothek.md"})


@pytest.mark.parametrize(
    "tamper",
    [lambda s: _page(s, TRADING).update(data_class="public"),  # Codex: a downgrade with a fitting digest
     lambda s: _page(s, HOOKS).update(data_class="sensitive"),  # disagreement with the rule
     lambda s: s["pages"].append({**s["pages"][0], "name": "wiki/domains/Nicht-gelistet.md"}),
     _twin,  # a case twin
     lambda s: s["pages"][0].update(text="anders"),
     lambda s: s["pages"][0].update(name="raw/geheim.md"),
     lambda s: s["pages"][0].update(name="wiki/../raw/x.md"),
     lambda s: s["pages"][0].update(name="wiki/concepts/x.md:zone"),
     lambda s: s.update(created_at="x" * 500),
     lambda s: s.update(version=2)],
)  # fmt: skip
def test_the_core_classifies_every_page_itself(tmp_path: Path, tamper) -> None:  # noqa: ANN001
    rules = _rules(tmp_path)
    good = build(_vault(tmp_path), rules, clock=lambda: NOW).wire()
    store = BrainSnapshotStore(Database(tmp_path / "core.db"), rules)
    store.replace(good)
    before = [p.name for p in store.pages_for("claude_cli", _router("desktop").allowed)]
    bad = copy.deepcopy(good)
    tamper(bad)
    _redigest(bad)  # even with a fitting digest
    with pytest.raises(SnapshotRefused):
        store.replace(bad)
    assert [p.name for p in store.pages_for("claude_cli", _router("desktop").allowed)] == before


def test_a_wrong_digest_is_refused(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    wire = build(_vault(tmp_path), rules, clock=lambda: NOW).wire()
    wire["digest"] = "0" * 64
    with pytest.raises(SnapshotRefused, match="Prüfsumme"):
        BrainSnapshotStore(Database(tmp_path / "core.db"), rules).replace(wire)


def test_a_handle_that_is_another_wiki_page_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 2: a public page swapped for a link to the Trading-Plan (also inside wiki/) must not be
    exported under the public name — the open handle has to be exactly the checked file."""
    from ace_desktop import brain_snapshot as module

    vault = _vault(tmp_path)
    trading = str(vault / "wiki" / "concepts" / "Trading-Plan-Vorlage.md")
    real_final = module.final_path

    def swapped(fd: int) -> str | None:
        path = real_final(fd)
        return trading if path and path.endswith("Hook-Bibliothek.md") else path

    monkeypatch.setattr(module, "final_path", swapped)
    snapshot = build(vault, _rules(tmp_path), clock=lambda: NOW)
    assert HOOKS not in {p["name"] for p in snapshot.pages}
    assert any("Hook-Bibliothek" in s and "umgeleitet" in s for s in snapshot.skipped)
    assert all("Max 1 % Risiko" not in p["text"] for p in snapshot.pages if p["data_class"] == "public")


def test_stored_pages_follow_the_rules_of_now(tmp_path: Path) -> None:
    """Codex round 2: a rule made stricter (or removed) after the snapshot arrived — the old page is no
    longer handed out under its old class."""
    store = _stored(tmp_path)
    stricter = _rules(
        tmp_path,
        CONFIG.replace('Hook-Bibliothek.md", class: public', 'Hook-Bibliothek.md", class: sensitive'),
    )
    later = BrainSnapshotStore(Database(tmp_path / "core.db"), stricter)
    desktop = _router("desktop").allowed
    assert HOOKS in {p.name for p in store.pages_for("groq", desktop)}
    assert HOOKS not in {p.name for p in later.pages_for("groq", desktop)}
    assert HOOKS not in {p.name for p in later.pages_for("claude_cli", desktop)}  # until a fresh snapshot
    with pytest.raises(SnapshotRefused):
        later.page(HOOKS, "claude_cli", desktop)


def test_broken_unicode_is_refused_not_crashed(tmp_path: Path) -> None:
    rules = _rules(tmp_path)
    wire = build(_vault(tmp_path), rules, clock=lambda: NOW).wire()
    _page(wire, HOOKS)["text"] = "kaputt \ud800"
    _redigest(wire)
    with pytest.raises(SnapshotRefused, match="gültiger Text"):
        BrainSnapshotStore(Database(tmp_path / "core.db"), rules).replace(wire)


def test_a_hard_link_to_another_page_is_refused(tmp_path: Path) -> None:
    """Codex round 3: a hard link is the Trading-Plan under a public name — Windows reports the name it was
    opened by, so only the link count of the open file can tell (real NTFS hard link)."""
    vault = _vault(tmp_path)
    hooks = vault / "wiki" / "concepts" / "Hook-Bibliothek.md"
    hooks.unlink()
    try:
        import os

        os.link(vault / "wiki" / "concepts" / "Trading-Plan-Vorlage.md", hooks)
    except OSError:
        pytest.skip("Dateisystem ohne harte Links")
    snapshot = build(vault, _rules(tmp_path), clock=lambda: NOW)
    names = {p["name"] for p in snapshot.pages}
    assert HOOKS not in names and TRADING not in names  # both names of the linked file are refused
    assert all("Max 1 % Risiko" not in p["text"] for p in snapshot.pages)
    assert any("harter Link" in s for s in snapshot.skipped)


def test_a_surrogate_in_the_time_is_refused_and_the_old_snapshot_stays(tmp_path: Path) -> None:
    store = _stored(tmp_path)
    rules = _rules(tmp_path)
    wire = build(tmp_path / "vault", rules, clock=lambda: NOW).wire()
    wire["created_at"] = "2026-10-17\ud80012:00:00"
    _page(wire, HOOKS)["text"] = "neu"
    _page(wire, HOOKS)["sha256"] = hashlib.sha256(b"neu").hexdigest()
    _redigest(wire)
    with pytest.raises(SnapshotRefused, match="Zeit"):
        store.replace(wire)
    assert store.page(HOOKS, "groq", _router("desktop").allowed).text == "Hook: Warte bis zum Ende."


def test_pick_can_only_choose_among_the_allowed_pages(tmp_path: Path) -> None:
    from ace_core.brain_snapshot import Page

    store, router = _stored(tmp_path), _router()
    forged = Page(TRADING, "public", "x", "Max 1 % Risiko je Trade.")  # a selector that smuggles a page in
    context = store.prompt_context("groq", router.allowed, pick=lambda pages: [forged, *pages])
    assert "Max 1 % Risiko" not in context and "Hook: Warte" in context
