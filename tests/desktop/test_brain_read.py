"""brain.read (22.11. live check: „Die Seite kann ich nicht direkt aufrufen“ — Ace saw only snippets)."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_desktop.tools.brain import READ_MAX, find_page, page_text
from ace_desktop.voice import brain_tools


def vault(tmp_path: Path) -> Path:
    root = tmp_path / "Vault"
    (root / "AI Brain" / "wiki").mkdir(parents=True)
    (root / ".obsidian").mkdir()
    (root / "AI Brain" / "wiki" / "Trading-Setups (Anfänger).md").write_text(
        "---\ntags: [trading]\n---\n# Setups\nTrend-Pullback: Einstieg am EMA20.", "utf-8"
    )
    (root / "AI Brain" / "wiki" / "Trading.md").write_text("Übersicht", "utf-8")
    (root / "AI Brain" / "wiki" / "Viral-Video-Playbook.md").write_text(
        "Hook in Sekunde 0–1,5. " * 2000, "utf-8"
    )
    (root / ".obsidian" / "Trading-Setups (Anfänger).md").write_text("Einstellungen", "utf-8")
    return root


def test_the_page_is_found_by_its_name_or_words(tmp_path: Path) -> None:
    root = vault(tmp_path)
    assert find_page(root, "Trading-Setups (Anfänger)").name == "Trading-Setups (Anfänger).md"  # type: ignore[union-attr]
    assert find_page(root, "trading setups anfaenger").name == "Trading-Setups (Anfänger).md"  # type: ignore[union-attr]
    assert find_page(root, "Trading").name == "Trading.md"  # type: ignore[union-attr]  # same name beats „contains“
    assert find_page(root, "playbook viral").name == "Viral-Video-Playbook.md"  # type: ignore[union-attr]
    assert find_page(root, "Rezepte") is None and find_page(root, "  ") is None


def test_the_text_comes_without_frontmatter_and_bounded(tmp_path: Path) -> None:
    root = vault(tmp_path)
    text = page_text(find_page(root, "Trading-Setups") or root)
    assert text.startswith("Brain-Seite „Trading-Setups (Anfänger)“:") and "tags:" not in text
    assert "Einstieg am EMA20" in text
    assert len(page_text(find_page(root, "Viral-Video-Playbook") or root)) == READ_MAX


def test_obsidian_settings_and_paths_outside_are_never_read(tmp_path: Path) -> None:
    root = vault(tmp_path)
    (tmp_path / "secret.md").write_text("geheim", "utf-8")
    assert find_page(root, "secret") is None and find_page(root, "../secret") is None
    assert ".obsidian" not in str(find_page(root, "Trading-Setups (Anfänger)"))


def test_only_the_claude_brain_gets_it_and_after_it_no_tool_runs() -> None:
    assert "brain.read" in brain_tools.READS and "brain.read" in brain_tools.WIDE_ONLY
    assert "brain_read" in brain_tools.TOOLS_NOTE


def test_a_topic_without_a_page_name_takes_the_brain_searchs_best_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """22.11. live: „Was steht im Brain über Hooks für Shorts?“ — no page has that name."""
    from ace_desktop import vault_search
    from ace_desktop.tools import brain as brain_tool

    root = vault(tmp_path)

    class Index:
        def relevant(self, text: str, k: int = 3) -> list[dict[str, str]]:
            return [{"rel": "../outside.md"}, {"rel": "AI Brain/wiki/Viral-Video-Playbook.md"}]

    (tmp_path / "outside.md").write_text("nie", "utf-8")
    monkeypatch.setattr(vault_search, "ACTIVE", Index())
    assert find_page(root, "Hooks für Shorts") is None
    assert brain_tool._closest(root, "Hooks für Shorts").name == "Viral-Video-Playbook.md"  # type: ignore[union-attr]
    monkeypatch.setattr(vault_search, "ACTIVE", None)
    assert brain_tool._closest(root, "Hooks für Shorts") is None  # index off: honest „finde ich nicht“
