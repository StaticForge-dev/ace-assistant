"""Codex round 29 (Brain-Keeper, M6f): durable and serialised vault edits, Obsidian's own Clippings, no key to
the model or the wiki, nothing skipped quietly, recovery past the attempt limit, forgotten facts stay gone."""

from __future__ import annotations

import os
import threading
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import brain_keeper, vault_search
from ace_desktop.brain_ingest import MAX_FILE, MAX_SOURCE
from ace_desktop.brain_keeper import Vault, file_log
from test_brain_ingest import DAY, Runner, answer, gate, make, vault  # noqa: F401 — fixture by name


def test_vault_edits_are_flushed_and_never_interleave(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    synced: list[int] = []
    real = os.fsync
    monkeypatch.setattr(brain_keeper.os, "fsync", lambda fd: (synced.append(fd), real(fd))[1])
    v = Vault(vault)
    inside = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def slow(text: str) -> str:
        order.append("a-read")
        inside.set()
        release.wait(5)
        return text + "a\n"

    def fast(text: str) -> str:
        order.append("b-read")
        return text + "b\n"

    first = threading.Thread(target=v.edit, args=("log.md", slow))
    first.start()
    inside.wait(5)
    second = threading.Thread(target=v.edit, args=("log.md", fast))
    second.start()
    second.join(0.2)
    assert second.is_alive()  # waits for the first edit instead of reading the same old text (29.01)
    release.set()
    first.join(5)
    second.join(5)
    text = (vault / "wiki" / "log.md").read_text("utf-8")
    assert text.endswith("a\nb\n") and order == ["a-read", "b-read"]
    assert len(synced) == 2  # 29.02


def test_obsidian_clippings_one_level_up_are_found(vault: Path) -> None:  # noqa: F811
    (vault.parent / ".obsidian").mkdir()
    (vault.parent / "Clippings").mkdir()
    (vault.parent / "Clippings" / "Neu.md").write_text("Ein Artikel", "utf-8")
    found = dict(Vault(vault).inbox())
    assert "../Clippings/Neu.md" in found and "Clippings/Orderflow Guide.md" in found


def test_no_obsidian_one_level_up_reads_nothing_there(vault: Path) -> None:  # noqa: F811
    (vault.parent / "Clippings").mkdir()
    (vault.parent / "Clippings" / "Fremd.md").write_text("x", "utf-8")
    assert not [rel for rel, _ in Vault(vault).inbox() if rel.startswith("../")]


def test_a_key_in_a_source_never_reaches_the_model_nor_the_page(vault: Path, tmp_path: Path) -> None:  # noqa: F811
    key = "sk-ant-api03-" + "A1b2C3d4" * 5
    (vault / "Clippings" / "Orderflow Guide.md").write_text(
        f"Setup: ANTHROPIC_KEY={key}\nOrderflow.", "utf-8"
    )
    runner = Runner(answer(body=f"Der Schlüssel lautet {key}.\n\n" + answer()["body"]))
    ingest, _ = make(vault, runner, tmp_path)
    ingest.run(DAY, lambda: True, gate)
    assert key not in runner.calls[0][1]
    page = (vault / "wiki" / "sources" / "Orderflow-Guide.md").read_text("utf-8")
    assert key not in page and "***" in page


def test_a_long_source_says_so_on_its_page(vault: Path, tmp_path: Path) -> None:  # noqa: F811
    (vault / "Clippings" / "Orderflow Guide.md").write_text("Orderflow. " * (MAX_SOURCE // 10), "utf-8")
    ingest, _ = make(vault, Runner(), tmp_path)
    ingest.run(DAY, lambda: True, gate)
    page = (vault / "wiki" / "sources" / "Orderflow-Guide.md").read_text("utf-8")
    assert "nur die ersten 60.000 Zeichen" in page


def test_a_too_big_source_is_said_once(vault: Path, tmp_path: Path) -> None:  # noqa: F811
    (vault / "raw" / "riesig.md").write_bytes(b"x" * (MAX_FILE + 10))
    ingest, clock = make(vault, Runner(), tmp_path)
    first = ingest.run(DAY, lambda: True, gate)
    assert any("riesig" in n and "zu groß" in n for n in first)
    again = ingest.run(DAY, lambda: True, gate)
    assert not any("riesig" in n for n in again)


def test_an_unreadable_source_is_said(vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    real_open = Path.open

    def locked(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "Orderflow Guide.md":
            raise PermissionError(13, "Zugriff verweigert")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", locked)
    ingest, _ = make(vault, Runner(), tmp_path)
    notes = ingest.run(DAY, lambda: True, gate)
    assert any("Orderflow Guide" in n and "nicht lesbar" in n for n in notes)


def test_only_a_maintain_heading_proves_the_log_entry() -> None:  # 29.13
    log = "# Log\n\n## [2026-12-01] lint | Ace\n- Im Index nachgetragen: [[Markt-Puls-2026-12-01]]\n\n"
    done = file_log(log, "2026-12-01", ["Markt-Puls-2026-12-01"], "- neu")
    assert done is not None and "maintain | Ace Brain-Keeper: [[Markt-Puls-2026-12-01]]" in done
    assert file_log(done, "2026-12-01", ["Markt-Puls-2026-12-01"], "- neu") is None


def test_index_and_log_never_reach_the_voice_search() -> None:  # 29.14
    assert not vault_search.searchable("index.md") and not vault_search.searchable("log.md")
    assert not vault_search.searchable("AI Brain/wiki/log.md")
    assert vault_search.searchable("wiki/concepts/Kochen.md")


def test_a_linked_lesson_page_is_never_read(tmp_path: Path) -> None:  # 29.06
    sources = tmp_path / "sources"
    sources.mkdir()
    outside = tmp_path / "geheim.md"
    outside.write_text("## Fix fürs nächste Mal\nGEHEIM\n", "utf-8")
    try:
        (sources / "Fehler-Analyse-2026-12-01.md").symlink_to(outside)
    except OSError:
        pytest.skip("no symlink rights on this Windows account")
    assert vault_search.lesson_lines(sources, date(2026, 12, 2)) == ""


def test_a_key_in_title_summary_or_log_never_lands_either(vault: Path, tmp_path: Path) -> None:  # noqa: F811
    key = "gsk_" + "Z9y8X7w6" * 5
    runner = Runner(answer(title=f"Setup {key}", summary=f"Key {key}", log=f"Log {key}"))
    ingest, _ = make(vault, runner, tmp_path)
    ingest.run(DAY, lambda: True, gate)
    for rel in ("index.md", "log.md", "sources/Orderflow-Guide.md"):
        assert key not in (vault / "wiki" / rel).read_text("utf-8")


def test_pages_from_noahs_own_files_stay_out_of_the_voice_search() -> None:  # 29.05
    from ace_desktop.brain_ingest import page_text

    found = answer(title="Pasta kochen", body="## Worum es geht\nNudeln al dente kochen.\n", tags=["kochen"])
    own = page_text("2026-12-02", "raw/kunden.md", found)
    clip = page_text("2026-12-02", "Clippings/Artikel.md", found)
    assert "data_class: sensitive" in own and "data_class" not in clip
    assert vault_search.sections(own, "x") == [] and vault_search.sections(clip, "x")
    assert "data_class: sensitive" in page_text("2026-12-02", "raw/Clippings/kunden.md", found)  # r2
    assert "data_class" not in page_text("2026-12-02", "../Clippings/Artikel.md", found)
    legacy = own.replace("data_class: sensitive\n", "")  # a page from before the marker (r2)
    assert vault_search.sections(legacy, "x") == []


def test_a_hard_linked_lesson_page_is_never_read(tmp_path: Path) -> None:  # 29.06 r1
    sources = tmp_path / "sources"
    sources.mkdir()
    outside = tmp_path / "geheim.md"
    outside.write_text("## Fix fürs nächste Mal\nGEHEIM\n", "utf-8")
    os.link(outside, sources / "Fehler-Analyse-2026-12-01.md")
    assert vault_search.lesson_lines(sources, date(2026, 12, 2)) == ""
