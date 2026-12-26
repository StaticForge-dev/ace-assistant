"""The evidence key (PLAN §12): made once in the Credential Manager under a lock all of Ace's processes share,
read back before it counts, never from ``.env``; a broken, empty or unreadable entry is an error and is never
replaced (the kernel then refuses sensitive changes). The evidence file is in no backup."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ace_desktop import backup, keys


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    store: dict[str, str] = {}
    monkeypatch.setattr(keys, "_keyring_read", lambda name: store.get(name))
    monkeypatch.setattr(keys, "_keyring_get", lambda name: store.get(name))
    monkeypatch.setattr(keys, "_keyring_set", lambda name, value: store.__setitem__(name, value))
    return store


def test_the_key_is_made_once_and_then_always_the_same(vault: dict[str, str], tmp_path: Path) -> None:
    first = keys.evidence_key(tmp_path / "evidence.lock")
    assert len(first) == 32 and list(vault) == [keys.EVIDENCE_KEY]
    assert keys.evidence_key(tmp_path / "evidence.lock") == first


@pytest.mark.parametrize("stored", ["", "zz", "ab" * 16])  # empty / not hex / 16 bytes only
def test_a_broken_entry_is_an_error_never_a_new_key(
    vault: dict[str, str], tmp_path: Path, stored: str
) -> None:
    vault[keys.EVIDENCE_KEY] = stored
    with pytest.raises(ValueError, match="Beleg-Schlüssel"):
        keys.evidence_key(tmp_path / "evidence.lock")
    assert vault[keys.EVIDENCE_KEY] == stored  # old evidence keeps its key: nothing is overwritten


def test_an_unreadable_store_is_an_error_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A locked Credential Manager must not look like „no key yet“ — that would replace the real one."""
    written: list[str] = []

    def locked(name: str) -> str:
        raise RuntimeError("Tresor gesperrt")

    monkeypatch.setattr(keys, "_keyring_read", locked)
    monkeypatch.setattr(keys, "_keyring_set", lambda name, value: written.append(name))
    with pytest.raises(RuntimeError):
        keys.evidence_key(tmp_path / "evidence.lock")
    assert written == []


def test_a_store_that_does_not_keep_it_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(keys, "_keyring_read", lambda name: None)
    monkeypatch.setattr(keys, "_keyring_set", lambda name, value: None)
    with pytest.raises(ValueError):
        keys.evidence_key(tmp_path / "evidence.lock")


def test_two_at_once_make_one_key(
    vault: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both look before either writes — the lock makes the second see the first one's key (Codex 1.60)."""
    looked = threading.Barrier(2, timeout=5)
    real_read = keys._keyring_read  # noqa: SLF001
    first_look: set[int] = set()

    def slow_read(name: str) -> str | None:
        me = threading.get_ident()
        if me not in first_look:
            first_look.add(me)
            try:
                looked.wait(timeout=0.5)  # without the lock both would get here together
            except threading.BrokenBarrierError:
                pass
        return real_read(name)

    monkeypatch.setattr(keys, "_keyring_read", slow_read)
    got: list[bytes] = []
    workers = [
        threading.Thread(target=lambda: got.append(keys.evidence_key(tmp_path / "evidence.lock")))
        for _ in range(2)
    ]
    for w in workers:
        w.start()
    for w in workers:
        w.join(10)
    assert len(got) == 2 and got[0] == got[1]


def test_the_key_is_masked_like_every_secret(vault: dict[str, str], tmp_path: Path) -> None:
    keys.invalidate_cache()
    value = keys.evidence_key(tmp_path / "evidence.lock").hex()
    keys.invalidate_cache()
    assert value in keys.secret_values()


def _db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()


def test_the_evidence_file_is_never_in_a_backup_nor_moved_by_a_restore(tmp_path: Path) -> None:
    _db(tmp_path / "desktop.db")
    _db(tmp_path / "evidence.db")
    snapshot = backup.create(tmp_path, now=lambda: datetime(2026, 10, 23, 12, 0, tzinfo=UTC))
    assert sorted(p.name for p in snapshot.iterdir()) == ["desktop.db"]
    kept = backup.restore(tmp_path, snapshot.name, now=lambda: datetime(2026, 10, 23, 12, 5, tzinfo=UTC))
    assert (tmp_path / "evidence.db").exists() and not (kept / "evidence.db").exists()
