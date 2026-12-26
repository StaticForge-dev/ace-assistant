"""Noah's Brain as the HUD galaxy."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from ace_desktop import brain_graph
from ace_desktop.brain_graph import GROUPS, OTHER, galaxy, layout, node_id, scan


def _vault(root: Path) -> Path:
    for rel, text in {
        "AI Brain/wiki/index.md": "[[Trading]] [[Hooks]] [[gibt es nicht]] [[Trading]]",
        "AI Brain/wiki/Hooks.md": "[[02 Ace/Ace#Abschnitt|Ace]]",
        "02 Ace/Ace.md": "nichts",
        "04 Trading/Trading.md": "[[index]]",
        "Lose.md": "",
        ".obsidian/workspace.md": "[[Ace]]",
    }.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def test_the_vault_becomes_nodes_groups_and_resolved_links(tmp_path: Path) -> None:
    ids, groups, links = scan(_vault(tmp_path))
    rels = [
        "02 Ace/Ace.md",
        "04 Trading/Trading.md",
        "AI Brain/wiki/Hooks.md",
        "AI Brain/wiki/index.md",
        "Lose.md",
    ]
    assert ids == [node_id(r) for r in rels]  # .obsidian is no note
    assert groups == [1, 6, 0, 0, len(GROUPS)]
    # a link resolves by name anywhere (with path, anchor or alias), twice = once, unknown = no link
    assert links == [(0, 2), (1, 3), (2, 3)]


def test_the_galaxy_grows_without_jumping(tmp_path: Path) -> None:
    vault, cache = _vault(tmp_path / "v"), tmp_path / "data" / "brain_galaxy.json"
    first = galaxy(vault, cache)
    assert first["groups"] == [c for _n, c in GROUPS] + [OTHER]
    assert first["links"] == [0, 2, 1, 3, 2, 3] and all(len(n) == 6 for n in first["nodes"])
    assert "Hooks" not in json.dumps(first) and "Trading" not in json.dumps(first)  # shape only, no names
    raw = json.loads(cache.read_text("utf-8"))["positions"]
    (vault / "AI Brain" / "wiki" / "Neu.md").write_text("[[Hooks]]", encoding="utf-8")  # the Brain grows
    second = galaxy(vault, cache)
    assert len(second["nodes"]) == len(first["nodes"]) + 1
    raw2 = json.loads(cache.read_text("utf-8"))["positions"]
    for nid, pos in raw.items():  # old notes stay (almost) where they were
        assert np.linalg.norm(np.subtract(raw2[nid], pos)) < 15, nid
    hooks, new = raw2[node_id("AI Brain/wiki/Hooks.md")], raw2[node_id("AI Brain/wiki/Neu.md")]
    spread = np.ptp(np.array(list(raw2.values())), axis=0).max()
    assert np.linalg.norm(np.subtract(new, hooks)) < spread  # the new note appears beside what it links to
    cache.write_text("kaputt", encoding="utf-8")
    assert len(galaxy(vault, cache)["nodes"]) == 6  # a broken cache is rebuilt, never an error


def test_layout_is_a_flat_disc_and_handles_tiny_vaults() -> None:
    n = 120
    ids, groups = [str(i) for i in range(n)], [i % 3 for i in range(n)]
    links = [(i, i + 1) for i in range(n - 1)]
    pos = layout(ids, groups, links, {})
    assert pos.shape == (n, 3) and np.isfinite(pos).all()
    assert pos[:, 1].std() < 0.5 * pos[:, [0, 2]].std(axis=0).min()  # a disc, not a ball
    assert layout([], [], [], {}).shape == (0, 3) and layout(["a"], [0], [], {}).shape == (1, 3)
    assert np.isfinite(galaxy_nodes := np.array(pos)).all() and galaxy_nodes.size


def test_noah_20_30_the_colour_groups_are_sorted_into_their_own_clouds() -> None:
    # two big groups, linked across as much as within: each note still sits nearest its own group's centre
    n = 160
    ids, groups = [str(i) for i in range(n)], [i % 2 for i in range(n)]
    links = [(i, i + 1) for i in range(n - 1)] + [(i, i + 2) for i in range(0, n - 2, 3)]
    pos = layout(ids, groups, links, {})[:, [0, 2]]
    g = np.array(groups)
    centre = [pos[g == k].mean(0) for k in (0, 1)]
    own = [
        np.linalg.norm(p - centre[k]) < np.linalg.norm(p - centre[1 - k]) for p, k in zip(pos, g, strict=True)
    ]
    assert np.mean(own) > 0.9  # 23:50: pushed apart as wholes, not squeezed — the real vault: 100 %


def test_a_big_vault_stays_under_the_bridge_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(brain_graph, "MAX_NODES", 50)
    for i in range(80):
        (tmp_path / f"N{i}.md").write_text(f"[[N{(i + 1) % 80}]]", encoding="utf-8")
    payload = galaxy(tmp_path, tmp_path / "c.json")
    assert len(payload["nodes"]) == 50 and len(json.dumps(payload)) < 1_000_000


def test_twice_the_notes_make_twice_the_area(tmp_path: Path, monkeypatch) -> None:
    """Noah 17.11.: „600 statt 300 Dateien → doppelt so groß“ — the disc's area grows with the notes."""
    monkeypatch.setattr(brain_graph, "NOTES_PER_AREA", 20)

    def radius(n: int) -> float:
        root = tmp_path / str(n)
        root.mkdir()
        for i in range(n):
            (root / f"N{i}.md").write_text(f"[[N{(i + 1) % n}]] [[N{(i * 7) % n}]]", encoding="utf-8")
        pos = np.array([node[3:] for node in galaxy(root, root / "c.json")["nodes"]])
        return float(np.percentile(np.linalg.norm(pos[:, [0, 2]], axis=1), 95))

    small, big = radius(40), radius(160)
    assert 1.6 < big / small < 2.4  # 4x the notes → 2x the radius → 4x the area


def test_codex_r1_paths_extensions_bounds_and_a_broken_cache(tmp_path: Path, monkeypatch) -> None:
    for rel, text in {
        "A/Plan.md": "",
        "B/Plan.md": "",
        "Start.md": "[[B/Plan]] [[Ziel.md]]",
        "Ziel.md": "",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    ids, _groups, links = scan(tmp_path)
    assert links == [(1, 2), (2, 3)]  # [[B/Plan]] is B's plan, not A's; [[Ziel.md]] is Ziel
    monkeypatch.setattr(brain_graph, "MAX_LINKS", 1)
    assert len(scan(tmp_path)[2]) == 1  # bounded while scanning
    monkeypatch.setattr(brain_graph, "MAX_LINKS", 40_000)
    cache = tmp_path / "c.json"
    cache.write_text(
        json.dumps(
            {
                "layout": brain_graph.LAYOUT,
                "positions": {ids[0]: 7, ids[1]: ["x", 1, 2], ids[2]: [1e999, 0, 0]},
            }
        ),
        encoding="utf-8",
    )
    payload = galaxy(tmp_path, cache)  # broken entries are laid out anew, never an error
    assert len(payload["nodes"]) == 4
    assert all(abs(v) <= 10 for node in payload["nodes"] for v in node[3:])


def test_codex_r2_qualified_links_and_huge_cache_numbers(tmp_path: Path) -> None:
    for rel, text in {
        "A/Plan.md": "",
        "AI Brain/wiki/Hooks.md": "",
        "Start.md": "[[Missing/Plan]] [[wiki/Hooks]]",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    ids, _groups, links = scan(tmp_path)
    assert links == [(1, 2)]  # [[Missing/Plan]] links nowhere; [[wiki/Hooks]] finds the note by its path end
    cache = tmp_path / "c.json"
    cache.write_text(
        '{"layout": '
        + str(brain_graph.LAYOUT)
        + ', "positions": {"'
        + ids[0]
        + '": [1'
        + "0" * 400
        + ', 0, 0], "'
        + ids[1]
        + '": [true, 0, 0]}}',
        encoding="utf-8",
    )
    assert len(galaxy(tmp_path, cache)["nodes"]) == 3


def test_codex_r3_an_exact_path_beats_a_path_ending(tmp_path: Path) -> None:
    for rel, text in {"A/B/Plan.md": "", "B/Plan.md": "", "Start.md": "[[B/Plan]]"}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    assert scan(tmp_path)[2] == [(1, 2)]  # B/Plan.md (index 1), not A/B/Plan.md (index 0)


def test_codex_r4_open_links_and_known_notes_never_move(tmp_path: Path) -> None:
    for rel, text in {
        "Plan.md": "",
        "Start.md": "kein Link: [[Plan",
        "Neu.md": "[[halb offen [[Plan]]",
    }.items():
        (tmp_path / rel).write_text(text, encoding="utf-8")
    assert scan(tmp_path)[2] == [(0, 1)]  # an unclosed [[ is no link and never hides the next one
    known = {"a": [10.0, 0.0, 0.0], "b": [-10.0, 0.0, 5.0]}
    pos = layout(["a", "b", "c", "d", "e"], [0, 0, 1, 1, 1], [(0, 2), (1, 3), (2, 4)], known)
    assert pos[0].tolist() == [10.0, 0.0, 0.0] and pos[1].tolist() == [-10.0, 0.0, 5.0]


def test_codex_r6_links_in_code_examples_are_no_links(tmp_path: Path) -> None:
    for rel, text in {"Plan.md": "", "Start.md": "`[[Plan]]`\n```\n[[Plan]]\n```\n"}.items():
        (tmp_path / rel).write_text(text, encoding="utf-8")
    assert scan(tmp_path)[2] == []


def test_a_new_layout_tuning_lays_the_galaxy_out_anew_once(tmp_path: Path, monkeypatch) -> None:
    """Noah tunes the look: positions of an older tuning are not kept, the new ones are from then on."""
    vault, cache = _vault(tmp_path / "v"), tmp_path / "c.json"
    first = galaxy(vault, cache)
    monkeypatch.setitem(brain_graph.PHYS, "spiral", 0.5)
    assert galaxy(vault, cache)["nodes"] == first["nodes"]  # same tuning version: nothing moves
    monkeypatch.setattr(brain_graph, "LAYOUT", brain_graph.LAYOUT + 1)
    assert galaxy(vault, cache)["nodes"] != first["nodes"]  # new version: laid out anew
    assert json.loads(cache.read_text("utf-8"))["layout"] == brain_graph.LAYOUT


def test_noah_23_50_groups_are_pushed_apart_not_squeezed(monkeypatch) -> None:
    """„Weiter auseinander, nicht so gestopft“: the push moves each group as a whole — the notes keep their
    spacing (a pull towards each group's own centre squeezed the pink cloud: Codex r1 wants this guarded)."""
    n = 200
    ids, groups = [str(i) for i in range(n)], [i % 2 for i in range(n)]
    links = [(i, i + 2) for i in range(n - 2)]

    def spread(push: float) -> float:
        monkeypatch.setattr(brain_graph, "GROUP_PUSH", push)
        pos = layout(ids, groups, links, {})[:, [0, 2]]
        d = np.linalg.norm(pos[:, None] - pos[None], axis=-1)
        np.fill_diagonal(d, np.inf)
        return float(d.min(1).mean() / np.linalg.norm(pos - pos.mean(0), axis=1).mean())

    assert brain_graph.GROUP_PUSH > 0
    assert spread(brain_graph.GROUP_PUSH) > 0.85 * spread(0.0)  # spacing kept, relative to the whole
