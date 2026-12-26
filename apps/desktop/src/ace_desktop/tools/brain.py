"""The Brain-Keeper as a kernel tool (M6f, PLAN §14).

* ``brain.maintain`` — start today's vault run now (Markt-Puls + Video-Trends) instead of waiting for 10:00.
  It runs in the background (research takes minutes); the HUD hears when it is done.
* ``content.ideas`` — the Ideen-Backlog (PLAN §14): the clip ideas of the Video-Trends pages, newest first.
* ``brain.read`` (22.11.) — one whole page of Noah's Brain for the Claude voice brain (a READ: after it no
  tool runs in that sentence, since a page may hold clipped web text).
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from ace_kernel.tools import ToolRegistry

from ..agents import should_stop, traced
from . import Spoken, ToolEnv

READ_MAX = 12_000  # characters of one page the brain gets (voice/brain.py READ_MAX)
_SKIP = {".obsidian", ".trash", ".git"}


def _key(text: str) -> str:
    folded = text.casefold().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return re.sub(r"[^a-z0-9]+", " ", folded).strip()


def find_page(root: Path, wanted: str) -> Path | None:
    """The Brain page whose name fits ``wanted`` best: same name, then name contains it, then all its words —
    the shortest name wins a tie. Only Markdown files inside ``root`` (never a path from the model)."""
    want = _key(wanted)
    if not want:
        return None
    base = root.resolve()
    best: tuple[int, int, str] | None = None
    found: Path | None = None
    for path in root.rglob("*.md"):
        if _SKIP & set(path.relative_to(root).parts) or not path.resolve().is_relative_to(base):
            continue
        name = _key(path.stem)
        rank = (
            0 if name == want else 1 if want in name else 2 if set(want.split()) <= set(name.split()) else 9
        )
        if rank < 9 and (best is None or (rank, len(name), name) < best):
            best, found = (rank, len(name), name), path
    return found


def _closest(root: Path, topic: str) -> Path | None:
    """No page has that name („Hooks für Shorts“): the page of the Brain search's best section (M10b index,
    the same filter as every Brain lookup) — None while the index is off."""
    from .. import vault_search

    index = vault_search.ACTIVE
    for hit in index.relevant(topic, 3) if index is not None else []:
        path = root / str(hit["rel"])
        if path.is_file() and path.resolve().is_relative_to(root.resolve()):
            return path
    return None


def page_text(path: Path) -> str:
    text = path.read_text("utf-8", errors="replace")
    if text.startswith("---"):
        end = text.find("\n---", 3)
        text = text[end + 4 :] if end > 0 else text
    return f"Brain-Seite „{path.stem}“:\n{text.strip()}"[:READ_MAX]


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    from ..paths import local_paths

    @registry.tool(
        domain="brain", operation="read", mutating=False, data_class_out="personal", taint_source="tool",
        name="brain.read",
    )  # fmt: skip
    def read(seite: str) -> str:
        """Liest eine Seite aus Noahs Brain (Obsidian-Vault) ganz, damit Ace erklären kann, was dort steht.
        ``seite``: der Seitenname oder Wörter daraus (wie in den Brain-Auszügen)."""
        root = local_paths().get("brain")
        if root is None or not root.is_dir():
            raise LookupError("Das Brain ist gerade nicht erreichbar.")
        path = find_page(root, seite) or _closest(root, seite)
        if path is None:
            raise LookupError(f"Eine Brain-Seite „{seite[:60]}“ finde ich nicht.")
        return page_text(path)  # plain text: the brain reads it and explains (brain_tools.READS)

    keeper: Any = env.brain
    if keeper is None:
        return

    @registry.tool(domain="brain", operation="maintain", mutating=True, data_class_out="public")
    def maintain() -> str:
        """Startet den täglichen Brain-Lauf jetzt (Markt-Puls + Video-Trends in Noahs Vault)."""
        env.killswitch.ensure_allowed()
        threading.Thread(
            target=traced("brain_keeper", "Brain-Lauf (auf Zuruf)", keeper.run_day),
            args=(lambda: not env.killswitch.is_set() and not should_stop(),),
            name="brain-keeper",
            daemon=True,
        ).start()
        return Spoken("Der Brain-Lauf läuft — das dauert ein paar Minuten.")

    @registry.tool(domain="brain", operation="maintain", mutating=True, data_class_out="personal")
    def write(text: str) -> str:
        """Schreibt Noahs Satz als neue Seite in sein Brain (Obsidian-Vault) — „Schreib ins Brain, dass …“."""
        from ..brain_ingest import write_note
        from ..brain_keeper import BrainError

        env.killswitch.ensure_allowed()
        try:
            name = write_note(keeper._vault, text, keeper.today().isoformat())  # noqa: SLF001 — its own vault
        except BrainError as exc:
            return Spoken(str(exc))
        if env.hud is not None and env.hud.connected:  # the new star appears in the HUD galaxy right away
            env.hud.post({"kind": "brain.changed", "payload": {}})
        return Spoken(f"Steht im Brain: „{name}“.")

    @registry.tool(domain="brain", operation="maintain", mutating=True, data_class_out="personal")
    def plan(runs_per_day: int = 0, add_topic: str = "", remove_topic: str = "") -> str:
        """Lernplan des Brains (M10c): Läufe pro Tag (1–6), Thema dazu/weg; ohne Angaben: nennt den Plan."""
        from ..brain_keeper import MAX_TOPICS, PLAN_LOCK, SLOTS, _line, save_brain_plan, topic_slug

        env.killswitch.ensure_allowed()
        with PLAN_LOCK:
            runs, topics = keeper.plan()
            changed = False
            if runs_per_day:
                if int(runs_per_day) not in SLOTS:
                    return Spoken("Ich kann 1 bis 6 Lern-Läufe am Tag machen.")
                runs, changed = int(runs_per_day), True
            if add := _line(add_topic, 80):
                if topic_slug(add).lower() not in {topic_slug(t).lower() for t in topics}:
                    if len(topics) >= MAX_TOPICS:
                        return Spoken(
                            f"Ich lerne schon {MAX_TOPICS} Themen — sag mir erst, welches weg soll."
                        )
                    topics, changed = (*topics, add), True
            if gone := _line(remove_topic, 80).lower():
                keep = tuple(t for t in topics if gone not in t.lower() and gone not in topic_slug(t).lower())
                if not keep:
                    return Spoken("Ein Thema muss bleiben.")
                topics, changed = keep, changed or keep != topics
            if changed:
                env.killswitch.ensure_allowed()  # the kill switch may have fired while the plan was read
                save_brain_plan(keeper._plan, runs, topics)  # noqa: SLF001 — the keeper's own plan file
        hours = ", ".join(f"{h} Uhr" for h in SLOTS[runs])
        # one topic per run and day: fewer topics than runs → fewer runs (the keeper never repeats a topic)
        n = len(topics)
        extra = (
            "" if n >= runs else " Mit 1 Thema ist das 1 Lauf am Tag." if n == 1
            else f" Mit {n} Themen sind das {n} Läufe am Tag."
        )  # fmt: skip
        return Spoken(
            f"Ich lerne {runs}× am Tag ({hours}) über: "
            + "; ".join(t.split(":")[0] for t in topics)
            + "."
            + extra
        )

    @registry.tool(domain="content", operation="read", mutating=False, data_class_out="public")
    def ideas() -> str:
        """Zeigt den Ideen-Backlog: die Clip-Ideen der letzten Video-Trends-Seiten (neueste zuerst)."""
        found = keeper.ideas()
        hub = env.hud
        if hub is not None and hub.connected:
            env.killswitch.ensure_allowed()
            hub.publish({"kind": "window", "payload": ideas_window(found)})
        if not found:
            return Spoken("Noch keine Clip-Ideen — die kommen mit dem täglichen Brain-Lauf (Video-Trends).")
        return Spoken(
            f"{len(found)} Clip-Ideen im Backlog, die neueste vom {found[0][0][8:]}.{found[0][0][5:7]}."
        )


def ideas_window(found: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "id": "app-ideas",
        "type": "table",
        "title": "Ideen-Backlog (aus den Video-Trends)",
        "workspace": "content",
        "monitor": "os",
        "data": {
            "columns": [{"key": "day", "label": "Tag"}, {"key": "idea", "label": "Clip-Idee"}],
            "rows": [[day, idea] for day, idea in found],
            "empty_text": "Noch keine Clip-Ideen — die kommen mit dem täglichen Brain-Lauf.",
        },
    }
