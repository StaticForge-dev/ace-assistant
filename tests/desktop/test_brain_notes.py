"""PLAN §13 / plan audit 6.28: a core agent's note → the core's durable outbox → the PC's inbox → the
Brain-Keeper writes it into the vault. Delivery, resume after a crash, no duplicates — with a test vault."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from ace_core import brain_notes
from ace_desktop.core_link import DesktopInbox
from ace_kernel.db import Database
from ace_kernel.link import Outbox
from test_brain_keeper import Runner, keeper, vault  # noqa: F401 — the fixture is used by name

NOTE = {
    "slug": "Kunden-Feedback",
    "day": "2026-11-08",
    "title": "Kunden-Feedback",
    "summary": "3 Kunden fragen nach Wartung",
    "body": "## Was auffiel\n- Wartung ist gefragt.",
}
PAGE = "Server-Kunden-Feedback-2026-11-08"


def _deliver(core_db: Database, pc_db: Database, session: str = "s1") -> int:
    """The link in miniature: what the core's outbox sends for the PC lands in the PC's inbox."""
    batch = Outbox(core_db, "core").next_batch("desktop-noah", session, 1)
    inbox = DesktopInbox(pc_db)
    for envelope in batch:
        asyncio.run(inbox.dispatch(envelope))
    return len(batch)


def _setup(root: Path, tmp_path: Path) -> tuple[Any, Database, Database]:
    k, _, _ = keeper(root, Runner(), tmp_path)
    return k, Database(tmp_path / "core.db"), k._db


def test_a_core_note_lands_in_the_vault_with_index_and_log(vault: Path, tmp_path: Path) -> None:  # noqa: F811
    k, core_db, pc_db = _setup(vault, tmp_path)
    assert brain_notes.queue(Outbox(core_db, "core"), ["desktop-noah"], **NOTE) == 1
    assert _deliver(core_db, pc_db) == 1
    assert k._server_notes(lambda: True) == ["Server-Notiz: neue Seite im Vault"]
    page = (vault / f"wiki/sources/{PAGE}.md").read_text("utf-8")
    assert page.startswith("---\ntype: source\n") and "Wartung ist gefragt" in page and "ungeprüft" in page
    index = (vault / "wiki/index.md").read_text("utf-8")
    assert f"[[{PAGE}]] — 3 Kunden fragen nach Wartung" in index
    assert f"[[{PAGE}]]" in (vault / "wiki/log.md").read_text("utf-8")
    assert k._server_notes(lambda: True) == []  # handled: nothing again


def test_a_resend_and_a_crash_before_marking_file_nothing_twice(vault: Path, tmp_path: Path) -> None:  # noqa: F811
    k, core_db, pc_db = _setup(vault, tmp_path)
    brain_notes.queue(Outbox(core_db, "core"), ["desktop-noah"], **NOTE)
    _deliver(core_db, pc_db, "s1")
    _deliver(core_db, pc_db, "s2")  # never acknowledged: the next session sends it again, new envelope id
    k._handled = lambda _id: None  # crash after writing, before the row is marked
    k._server_notes(lambda: True)
    del k._handled
    k._server_notes(lambda: True)  # resume: page „ours“, index/log lines already there
    assert (vault / "wiki/index.md").read_text("utf-8").count(f"[[{PAGE}]]") == 1
    assert (vault / "wiki/log.md").read_text("utf-8").count(f"[[{PAGE}]]") == 1
    assert pc_db.query("SELECT COUNT(*) AS n FROM core_inbox WHERE handled_at IS NULL")[0]["n"] == 0


def test_a_stop_leaves_the_note_for_the_next_run(vault: Path, tmp_path: Path) -> None:  # noqa: F811
    k, core_db, pc_db = _setup(vault, tmp_path)
    brain_notes.queue(Outbox(core_db, "core"), ["desktop-noah"], **NOTE)
    _deliver(core_db, pc_db)
    assert k._server_notes(lambda: False) == []
    assert not (vault / f"wiki/sources/{PAGE}.md").exists()
    assert k._server_notes(lambda: True) == ["Server-Notiz: neue Seite im Vault"]


@pytest.mark.parametrize(
    "change", [{"slug": "../index"}, {"day": "2026-13-40"}, {"title": ""}, {"body": "---\n"}, {"slug": "a b"}]
)
def test_the_pc_checks_the_note_again_and_drops_a_bad_one(
    vault: Path,  # noqa: F811
    tmp_path: Path,
    change: dict[str, Any],
) -> None:
    k, _, pc_db = _setup(vault, tmp_path)
    DesktopInbox(pc_db)  # the table
    payload = {"tool": "brain.note", "args": {**NOTE, **change}}
    with pc_db.transaction() as conn:
        conn.execute(
            "INSERT INTO core_inbox (envelope_id, kind, payload, received_at) VALUES (?,?,?,?)",
            ("e1", "command", json.dumps(payload), "2026-11-08T10:00:00.000Z"),
        )
    assert k._server_notes(lambda: True) == ["Server-Notiz: unlesbar, verworfen"]
    assert not list((vault / "wiki/sources").glob("Server-*"))


@pytest.mark.parametrize("change", [{"slug": "../x"}, {"day": "2026-13-40"}, {"body": " "}])
def test_the_core_refuses_what_the_pc_would_refuse(tmp_path: Path, change: dict[str, Any]) -> None:
    outbox = Outbox(Database(tmp_path / "core.db"), "core")
    with pytest.raises(ValueError):
        brain_notes.queue(outbox, ["desktop-noah"], **{**NOTE, **change})
    assert outbox.pending("desktop-noah") == 0


def test_a_title_with_a_colon_or_quotes_keeps_the_frontmatter_valid(vault: Path, tmp_path: Path) -> None:  # noqa: F811
    import yaml

    k, core_db, pc_db = _setup(vault, tmp_path)
    brain_notes.queue(Outbox(core_db, "core"), ["desktop-noah"], **{**NOTE, "title": 'Feedback: "Wartung"'})
    _deliver(core_db, pc_db)
    k._server_notes(lambda: True)
    page = (vault / f"wiki/sources/{PAGE}.md").read_text("utf-8")
    front = yaml.safe_load(page.split("---\n")[1])
    assert front["title"] == 'Feedback: "Wartung"' and front["type"] == "source"
