"""Noah's Brain as a galaxy for the HUD (Noah 2026-11-17: „das Ace HUD soll das AI Brain darstellen …
wenn mein AI Brain wächst, wächst es auch im HUD“ — like his Obsidian Galaxy View, only cooler).

* One node per note in the vault (``config/paths.yaml`` → ``brain``), one link per ``[[wikilink]]``
  that resolves to a note (by name, anywhere in the vault — as Obsidian does). Colour group = the first
  folder rule that matches, the same rules and colours as Noah's Galaxy View settings.
* The HUD gets NO names and no text: a node is an opaque id (hash of its path), its colour group, its link
  count and a position — a screen others may see shows the shape of the Brain, never what is in it.
* Positions come from a small force layout (links pull, nodes repel, each colour group gathers, the whole
  is flattened to a disc and twisted into a spiral). They are kept in ``data/brain_galaxy.json``: notes that
  exist stay where they were, a new note starts next to the notes it links to — the galaxy grows, it does not
  jump around. A derived cache: rebuilt from the vault when lost, never backed up.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from pathlib import Path
from typing import Any

import numpy as np
from loguru import logger

GROUPS: tuple[tuple[str, str], ...] = (
    ("AI Brain", "#c13584"),
    ("02 Ace", "#515bd4"),
    ("05 Content & Viral", "#dd2a7b"),
    ("03 Claude & KI", "#8134af"),
    ("01 Noah & Ziele", "#5fa8f5"),  # was orange
    ("06 Business", "#a77bf3"),  # was yellow
    ("04 Trading", "#e1306c"),
)
OTHER = "#9aa3c7"
MAX_NODES = 10_000
MAX_LINKS = 40_000
NOTES_PER_AREA = 300
MAX_OUT = 1.15  # outliers are pulled in to 1.15x the 95th-percentile radius: 10 000 notes stay within ±10
MAX_FILE = 200_000
PHYS = {
    "repel": 400.0,
    "reach": 800.0,
    "link_distance": 200.0,
    "link_strength": 0.1,
    "centre": 0.07,
    "flatten": 0.34,
    "core": -0.1,
    "spiral": 0.02,
    "velocity_decay": 0.6,
}
GROUP_PUSH = 15.0  # measured: pink/blue gap 1.06 → 1.24 × radii, neighbour distance 0.058 (squeezed: 0.048)
#: where each group starts (degrees, GROUPS order + other): AI Brain and Ace opposite, the small ones between
_SEED_ANGLE = (0, 180, 50, 230, 120, 300, 20, 270)
SEED_R = 350.0
TICKS = 300
LAYOUT = 8  # bump when the physics changes: cached positions are then laid out anew once
REPEL_SAMPLE = 800  # shortcut: repulsion against a sample above this many notes; upgrade: Barnes-Hut
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
_LINK = re.compile(r"\[\[([^\[\]|#\n]+)(?:[#|][^\[\]\n]*)?\]\]")  # only a closed [[link]] (Codex r4/r5)


def _group(rel: str) -> int:
    for index, (needle, _colour) in enumerate(GROUPS):
        if needle in rel:
            return index
    return len(GROUPS)


def node_id(rel: str) -> str:
    return hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]  # 48 bits: no collision in 10 000 notes


def scan(root: Path) -> tuple[list[str], list[int], list[tuple[int, int]]]:
    """(ids, groups, links) of the vault — unreadable pages are nodes without links."""
    pages = sorted(
        p
        for p in root.rglob("*.md")
        if not any(part.startswith(".") for part in p.relative_to(root).parts)  # .obsidian, .trash
    )[:MAX_NODES]
    rels = [p.relative_to(root).as_posix() for p in pages]
    by_name: dict[str, int] = {}
    # exact vault paths first (Codex r3: [[B/Plan]] is B/Plan.md even when A/B/Plan.md exists), then every
    # trailing part of a path: [[wiki/Hooks]] finds „AI Brain/wiki/Hooks“
    by_path = {rel.lower().removesuffix(".md"): index for index, rel in enumerate(rels)}
    for index, rel in enumerate(rels):
        parts = rel.lower().removesuffix(".md").split("/")
        for start in range(1, len(parts)):
            by_path.setdefault("/".join(parts[start:]), index)
    for index, page in enumerate(pages):
        by_name.setdefault(page.stem.lower(), index)
    links: set[tuple[int, int]] = set()
    for index, page in enumerate(pages):
        if len(links) >= MAX_LINKS:  # Codex r1: bounded while scanning, never a huge set first
            break
        try:
            with page.open("rb") as handle:
                text = handle.read(MAX_FILE).decode("utf-8", errors="replace")
        except OSError:
            continue
        for name in _LINK.findall(_CODE.sub("", text)):  # a [[link]] in a code example is no link (Codex r6)
            target = name.strip().replace("\\", "/").lower().removesuffix(".md")
            # [[Ordner/Notiz]]: exactly that note or none (Codex r2); a bare name: the first note of that name
            other = by_path.get(target.lstrip("./")) if "/" in target else by_name.get(target)
            if other is not None and other != index:
                links.add((min(index, other), max(index, other)))
                if len(links) >= MAX_LINKS:
                    break
    return [node_id(r) for r in rels], [_group(r) for r in rels], sorted(links)


def _cached(value: object) -> list[float] | None:
    """A cache entry as three sane floats, else None (huge JSON integers overflow float(): caught)."""
    if not isinstance(value, list) or len(value) != 3:
        return None
    try:
        p = [float(v) for v in value if isinstance(v, (int, float)) and not isinstance(v, bool)]
    except OverflowError:
        return None
    return p if len(p) == 3 and all(math.isfinite(v) and abs(v) < 1e6 for v in p) else None


def layout(
    ids: list[str],
    groups: list[int],
    links: list[tuple[int, int]],
    known: dict[str, list[float]],
    *,
    seed: int = 0xACE2,
) -> np.ndarray:
    """Raw 3-D positions (before scale): the physics of Noah's Obsidian Galaxy View (its d3-force-3d
    simulation with his settings ``PHYS``) — many-body repulsion, links weighted by degree, a weak pull to the
    centre but a strong one in height (the flat lens), core gravity pushing hubs outwards, a light spiral.
    ``known``: last positions by id — those stay put, only new notes settle in."""
    n = len(ids)
    rng = np.random.default_rng(seed)
    pos = np.zeros((n, 3))
    fixed = np.zeros(n, dtype=bool)
    for i, nid in enumerate(ids):
        if (p := _cached(known.get(nid))) is not None:  # a broken entry is laid out anew (Codex r1/r2)
            pos[i], fixed[i] = p, True
    neighbours: list[list[int]] = [[] for _ in range(n)]
    for a, b in links:
        neighbours[a].append(b)
        neighbours[b].append(a)
    for i in np.flatnonzero(
        ~fixed
    ):  # a new note starts beside its known neighbours, else somewhere in the disc
        near = [j for j in neighbours[i] if fixed[j]]
        if near:
            pos[i] = pos[near].mean(axis=0) + rng.normal(0, 10, 3)
        else:
            a = math.radians(_SEED_ANGLE[min(groups[i], len(GROUPS))])
            centre = (SEED_R * math.cos(a), SEED_R * math.sin(a))
            pos[i] = [centre[0] + rng.normal(0, 150.0), rng.normal(0, 8), centre[1] + rng.normal(0, 150.0)]
    if n < 2:
        return pos
    edges = np.array(links, dtype=int).reshape(-1, 2)
    count = np.bincount(edges.ravel(), minlength=n).astype(float)
    deg = np.maximum(count, 1.0)
    if len(edges):
        s, t = edges[:, 0], edges[:, 1]
        bias = (count[s] / np.maximum(count[s] + count[t], 1.0))[:, None]  # d3: the busier end moves less
        strength = np.minimum(PHYS["link_strength"] / np.minimum(deg[s], deg[t]), 1.0)[:, None]
    core_u = np.clip(deg / deg.mean(), 0.3, 3.0)  # core gravity weighs a note by its links (hubs most)
    group_of = np.minimum(np.asarray(groups, dtype=int), len(GROUPS))
    group_size = np.bincount(group_of, minlength=len(GROUPS) + 1).astype(float)
    grow = bool(fixed.any())  # Codex r4: a known note never moves again, however much is new
    moving = np.flatnonzero(~fixed) if grow else np.arange(n)
    if not len(moving):
        return pos
    alpha, ticks = (0.3, 150) if grow else (1.0, TICKS)
    decay = 1 - 0.001 ** (1 / TICKS)
    vel = np.zeros_like(pos)
    repel, reach2 = PHYS["repel"], PHYS["reach"] ** 2
    for _ in range(ticks):
        alpha -= alpha * decay
        if len(edges):  # links toward their rest length, on the predicted positions (as d3)
            d = (pos[t] + vel[t]) - (pos[s] + vel[s])
            length = np.maximum(np.linalg.norm(d, axis=1, keepdims=True), 1e-6)
            d = d * ((length - PHYS["link_distance"]) / length * alpha * strength)
            np.add.at(vel, t, -d * bias)
            np.add.at(vel, s, d * (1 - bias))
        sample = np.arange(n) if n <= REPEL_SAMPLE else rng.choice(n, REPEL_SAMPLE, replace=False)
        weight = n / len(sample)
        for start in range(0, len(moving), 500):  # many-body repulsion (d3: Δv = Δx · strength·α / d²)
            rows = moving[start : start + 500]
            delta = pos[None, sample, :] - pos[rows, None, :]
            dist2 = (delta**2).sum(-1)
            w = np.where(dist2 < reach2, -repel * alpha * weight / np.maximum(dist2, 1.0), 0.0)
            vel[rows] += (delta * w[..., None]).sum(1)
        vel[:, [0, 2]] -= pos[:, [0, 2]] * PHYS["centre"] * alpha
        vel[:, 1] -= pos[:, 1] * (PHYS["centre"] + PHYS["flatten"]) * alpha  # the flat lens
        flat = np.maximum(np.hypot(pos[:, 0], pos[:, 2]), 1e-4)
        push = PHYS["core"] * core_u * alpha * flat / 200.0  # negative core gravity: hubs drift outwards
        vel[:, 0] -= pos[:, 0] / flat * push
        vel[:, 2] -= pos[:, 2] / flat * push
        swirl = PHYS["spiral"] * alpha / (1 + flat / 160.0)  # the spiral: a slow turn round the core
        vel[:, 0] += -pos[:, 2] * swirl
        vel[:, 2] += pos[:, 0] * swirl
        if GROUP_PUSH:  # each colour group drifts as a WHOLE away from the middle: apart, never squeezed
            centre = np.zeros((len(GROUPS) + 1, 3))
            np.add.at(centre, group_of, pos)
            centre /= np.maximum(group_size, 1.0)[:, None]
            out = centre[:, [0, 2]] - pos[:, [0, 2]].mean(axis=0)
            out /= np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-6)
            vel[:, [0, 2]] += out[group_of] * GROUP_PUSH * alpha
        vel[fixed] = 0.0
        vel *= 1 - PHYS["velocity_decay"]
        pos += vel
    return pos


_LOCK = threading.Lock()  # one layout at a time: two refreshes must not race on the cache file


def galaxy(root: Path, cache: Path) -> dict[str, Any]:
    with _LOCK:
        return _galaxy(root, cache)


def _galaxy(root: Path, cache: Path) -> dict[str, Any]:
    """The payload for the HUD: ``groups`` (colours), ``nodes`` [id, group, links, x, y, z], ``links`` flat
    index pairs. Positions are twisted into a spiral; the radius grows with the square root of the notes."""
    ids, groups, links = scan(root)
    try:
        saved = json.loads(cache.read_text("utf-8")) if cache.exists() else {}
        known = (
            saved.get("positions", {}) if isinstance(saved, dict) and saved.get("layout") == LAYOUT else {}
        )
        known = known if isinstance(known, dict) else {}
    except (OSError, ValueError):
        known = {}
    pos = layout(ids, groups, links, known)
    if not np.isfinite(pos).all():  # never save or send a broken picture: lay out from scratch
        pos = layout(ids, groups, links, {})
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "layout": LAYOUT,
                    "positions": {
                        i: [round(v, 2) for v in p] for i, p in zip(ids, pos.tolist(), strict=True)
                    },
                }
            ),
            "utf-8",
        )
        tmp.replace(cache)
    except OSError as exc:  # the picture still comes, only the next one may move a little
        logger.warning(f"Galaxie-Positionen nicht gespeichert: {exc}")
    shown = pos - pos.mean(axis=0) if len(pos) else pos
    radius = float(np.percentile(np.linalg.norm(shown[:, [0, 2]], axis=1), 95)) if len(shown) else 1.0
    shown = shown / max(radius, 1e-6)
    # Codex r1: a stray note far out would push the camera away (or past the HUD's coordinate check)
    r = np.linalg.norm(shown[:, [0, 2]], axis=1, keepdims=True)
    shown[:, [0, 2]] *= np.minimum(1.0, MAX_OUT / np.maximum(r, 1e-9))
    shown[:, 1] = np.clip(shown[:, 1], -1.0, 1.0)  # an oval, but an outlier never towers above it
    shown = shown * math.sqrt(max(len(ids), 1) / NOTES_PER_AREA)
    degree = [0] * len(ids)
    for a, b in links:
        degree[a] += 1
        degree[b] += 1
    return {
        "groups": [colour for _needle, colour in GROUPS] + [OTHER],
        "nodes": [
            [nid, g, d, *(round(float(v), 3) for v in p)]
            for nid, g, d, p in zip(ids, groups, degree, shown, strict=True)
        ],
        "links": [i for pair in links for i in pair],
    }
