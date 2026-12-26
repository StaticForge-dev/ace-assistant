"""files.*: everything via the policy; protected/secret paths blocked; recycle bin, never a hard delete."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import files as files_mod
from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry


@pytest.fixture
def call_files(registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome]) -> Callable[..., Outcome]:
    files_mod.register(registry, env)
    return call


def test_write_read_roundtrip_keeps_umlauts_and_line_endings(
    call_files: Callable[..., Outcome], tmp_path: Path, ctx: ExecContext
) -> None:
    target = tmp_path / "sub" / "notiz.txt"
    assert call_files("files.write", path=str(target), text="Grüße\nZeile 2\n").ok
    assert target.read_bytes() == "Grüße\nZeile 2\n".encode()
    read = call_files("files.read", path=str(target))
    assert read.ok and read.result == "Grüße\nZeile 2\n"
    # File content is foreign content (PLAN §12): the kernel taints the job, the next write asks.
    assert call_files("files.write", path=str(target), text="neu").status == "needs_approval"
    ctx.clear_taint(confirmed_by="noah")
    assert call_files("files.write", path=str(target), text="neu").ok
    assert target.read_text("utf-8") == "neu"  # overwritten, not appended


def test_append_creates_and_appends(call_files: Callable[..., Outcome], tmp_path: Path) -> None:
    target = tmp_path / "log.md"
    assert call_files("files.append", path=str(target), text="a\n").ok
    assert call_files("files.append", path=str(target), text="b\n").ok
    assert target.read_text("utf-8") == "a\nb\n"


def test_home_relative_paths_work(call_files: Callable[..., Outcome], tmp_path: Path) -> None:
    (tmp_path / "home.txt").write_text("hallo", "utf-8")  # kernel fixture: home = tmp_path
    outcome = call_files("files.read", path="~\\home.txt")
    assert outcome.ok and outcome.result == "hallo"


def test_read_is_capped_at_one_megabyte(call_files: Callable[..., Outcome], tmp_path: Path) -> None:
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * 1_200_000)
    outcome = call_files("files.read", path=str(big))
    assert outcome.ok and outcome.result.startswith("x" * 1000) and "gekürzt" in outcome.result
    assert len(outcome.result) < 1_000_100


def test_binary_and_directories_are_refused(call_files: Callable[..., Outcome], tmp_path: Path) -> None:
    (tmp_path / "bild.png").write_bytes(b"\x89PNG\x00\x00\x01")
    assert "keine Textdatei" in call_files("files.read", path=str(tmp_path / "bild.png")).error["message_de"]
    assert "Ordner" in call_files("files.read", path=str(tmp_path)).error["message_de"]


def test_relative_paths_are_refused(
    call_files: Callable[..., Outcome], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # from the checkout itself the policy refuses earlier (the repo is protected)
    outcome = call_files("files.write", path="notiz.txt", text="x")
    assert outcome.status == "error" and "vollständigen Pfad" in outcome.error["message_de"]


def test_list_shows_folders_first(call_files: Callable[..., Outcome], tmp_path: Path) -> None:
    (tmp_path / "b.txt").write_text("1", "utf-8")
    (tmp_path / "A-Ordner").mkdir()
    outcome = call_files("files.list", path=str(tmp_path))
    assert outcome.ok
    names = [(e["name"], e["type"]) for e in outcome.result["entries"]]
    assert names[0] == ("A-Ordner", "ordner") and ("b.txt", "datei") in names
    assert outcome.result["truncated"] is False


def test_protected_path_write_is_blocked_by_policy(
    call_files: Callable[..., Outcome], tmp_path: Path
) -> None:
    target = tmp_path / ".ssh" / "authorized_keys"  # ~\.ssh is protected (home = tmp_path)
    outcome = call_files("files.write", path=str(target), text="ssh-ed25519 AAAA")
    assert outcome.error["code"] == "POLICY_BLOCKED"
    assert not target.exists()


def test_secret_files_cannot_even_be_read(call_files: Callable[..., Outcome], tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("TOKEN=geheim", "utf-8")
    outcome = call_files("files.read", path=str(tmp_path / ".env"))
    assert outcome.error["code"] == "POLICY_BLOCKED" and "geheim" not in str(outcome)


def test_trash_asks_then_uses_the_recycle_bin(
    call_files: Callable[..., Outcome],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kernel: Any,
    ctx: ExecContext,
) -> None:
    moved: list[str] = []
    monkeypatch.setattr(files_mod, "_trash", moved.append)
    doomed = tmp_path / "alt.txt"
    doomed.write_text("weg", "utf-8")
    asked = call_files("files.trash", path=str(doomed))
    assert asked.status == "needs_approval" and moved == []
    request = asked.approval
    kernel.approvals.decide(
        approval_id=request["id"],
        decision="approved",
        decided_by="noah",
        nonce=request["nonce"],
        channel="hud",
    )
    ctx.approval_id = request["id"]
    outcome = call_files("files.trash", path=str(doomed))
    assert outcome.ok and moved == [str(doomed.resolve())]
    ctx.approval_id = None  # one approval = one deletion
    missing = call_files("files.trash", path=str(tmp_path / "gibtsnicht.txt"))
    assert missing.status == "needs_approval" and len(moved) == 1


def test_trash_of_a_protected_path_is_blocked(
    call_files: Callable[..., Outcome], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved: list[str] = []
    monkeypatch.setattr(files_mod, "_trash", moved.append)
    (tmp_path / ".ssh").mkdir()
    outcome = call_files("files.trash", path=str(tmp_path / ".ssh"))
    assert outcome.error["code"] == "POLICY_BLOCKED" and moved == []


def test_kill_switch_stops_writes(call_files: Callable[..., Outcome], env: ToolEnv, tmp_path: Path) -> None:
    env.killswitch.trigger("test")
    outcome = call_files("files.write", path=str(tmp_path / "x.txt"), text="x")
    assert outcome.error["code"] == "KILL_SWITCH" and not (tmp_path / "x.txt").exists()
    assert call_files("files.list", path=str(tmp_path)).ok  # reading is not a mutation


def test_undo_restores_the_before_value_of_a_write_an_append_and_a_new_file(
    call_files: Callable[..., Outcome], tmp_path: Path
) -> None:
    """PLAN §12 undo journal (1.61b): each change keeps its before-value; undo walks back step by step."""
    target = tmp_path / "notiz.txt"
    target.write_bytes(b"Noahs Text\r\n")
    assert call_files("files.write", path=str(target), text="neu").ok
    assert call_files("files.append", path=str(target), text="+mehr").ok
    assert target.read_bytes() == b"neu+mehr"
    assert call_files("files.undo", path=str(target)).ok
    assert target.read_bytes() == b"neu"
    assert call_files("files.undo", path=str(target)).ok
    assert target.read_bytes() == b"Noahs Text\r\n"  # exactly, line endings too
    assert "keinen Vorher-Stand" in call_files("files.undo", path=str(target)).error["message_de"]
    assert not list((tmp_path / "undo" / "files").glob("*.bak"))  # used copies are gone

    trashed: list[str] = []
    files_mod._trash = trashed.append  # type: ignore[assignment]
    try:
        fresh = tmp_path / "frisch.txt"
        assert call_files("files.write", path=str(fresh), text="x").ok
        assert call_files("files.undo", path=str(fresh)).ok
        assert trashed == [str(fresh)]  # a file Ace created goes to the recycle bin, never a hard delete
    finally:
        files_mod._trash = files_mod.send2trash


def test_undo_refuses_when_noah_changed_the_file_since(
    call_files: Callable[..., Outcome], tmp_path: Path
) -> None:
    target = tmp_path / "plan.md"
    target.write_text("alt", "utf-8")
    assert call_files("files.write", path=str(target), text="von Ace").ok
    target.write_text("Noah hat weitergeschrieben", "utf-8")
    outcome = call_files("files.undo", path=str(target))
    assert outcome.status == "error" and "verändert" in outcome.error["message_de"]
    assert target.read_text("utf-8") == "Noah hat weitergeschrieben"


def test_old_before_values_are_pruned_after_30_days(tmp_path: Path) -> None:
    from datetime import datetime, timedelta

    now = [datetime(2026, 10, 1, 12, 0)]
    journal = files_mod.UndoJournal(tmp_path, lambda: now[0])
    journal.record({"path": "a", "after": "h", "kind": "copy"}, b"alt")
    old_copy = journal.latest("a")["copy"]
    now[0] += timedelta(days=31)
    journal.record({"path": "b", "after": "h", "kind": "new"}, None)
    assert journal.latest("a") is None and not (tmp_path / old_copy).exists()
    assert journal.latest("b") is not None


def test_a_huge_file_is_not_overwritten_without_a_before_value(
    call_files: Callable[..., Outcome], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(files_mod, "UNDO_COPY_CAP", 10)
    target = tmp_path / "gross.log"
    target.write_bytes(b"x" * 11)
    outcome = call_files("files.write", path=str(target), text="weg")
    assert outcome.status == "error" and "Vorher-Kopie" in outcome.error["message_de"]
    assert target.read_bytes() == b"x" * 11


def test_a_tampered_journal_never_points_outside_its_folder(tmp_path: Path) -> None:
    journal = files_mod.UndoJournal(tmp_path / "undo", lambda: datetime(2026, 10, 29, 12, 0))
    (tmp_path / "undo").mkdir()
    entry = {"path": "a", "at": "2026-10-29T11:00:00", "kind": "copy", "after": "h"}
    for name in ("..\\geheim.txt", "C:\\geheim.bak", "20261029T110000000000-0.bak\\..\\x"):
        lines = [json.dumps(entry | {"copy": name}), "kaputte Zeile"]
        (tmp_path / "undo" / "journal.jsonl").write_text("\n".join(lines) + "\n", "utf-8")
        assert journal.latest("a") is None  # a copy name is only ever a bare name in the journal folder
    lines = [json.dumps(entry | {"copy": "20261029T110000000000-0.bak"})]  # the first format still counts
    (tmp_path / "undo" / "journal.jsonl").write_text("\n".join(lines) + "\n", "utf-8")
    assert journal.latest("a") is not None


def test_a_failed_write_puts_noahs_bytes_back(
    call_files: Callable[..., Outcome], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "wichtig.txt"
    target.write_bytes(b"Noahs Stand")
    real = files_mod._replace
    calls = []

    def flaky(fh: Any, data: bytes) -> None:
        calls.append(data)
        if len(calls) == 1:
            fh.seek(0)
            fh.write(b"hal")  # half written, then the disk is full
            raise OSError("Datenträger voll")
        real(fh, data)

    monkeypatch.setattr(files_mod, "_replace", flaky)
    assert call_files("files.write", path=str(target), text="neuer Text").status == "error"
    assert target.read_bytes() == b"Noahs Stand"
    assert "keinen Vorher-Stand" in call_files("files.undo", path=str(target)).error["message_de"]
