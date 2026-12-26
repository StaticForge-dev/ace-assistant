"""M5c artifact store: resumable chunks, SHA-256 verification, quota with reservations, retention."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_core.artifacts import MAGIC, ArtifactError, ArtifactStore, StoreFull, WrongOffset, artifact_key
from ace_kernel.db import Database

KEY = artifact_key("test-db-key")
_MODE: list[bytes | None] = [None]


@pytest.fixture(autouse=True, params=[None, KEY], ids=["clear", "encrypted"])
def _mode(request: pytest.FixtureRequest) -> None:
    """Every store test runs without and with the server's encryption (plan-audit 3.24)."""
    _MODE[0] = request.param


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


CLIP = b"clip-bytes " * 1000


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _store(
    tmp_path: Path, clock: FakeClock, quota: int = 10**9, max_file: int = 10**8, db: Database | None = None
) -> ArtifactStore:
    return ArtifactStore(
        db or Database(),
        tmp_path / "store",
        quota=quota,
        max_file=max_file,
        clock=clock,
        key=_MODE[0],
        min_footprint=0,  # these tests count bytes exactly; the floor has its own test (round 36)
    )


def _read(store: ArtifactStore, artifact_id: str = "clip-1") -> bytes:
    return b"".join(store.chunks(artifact_id))


def _begin(store: ArtifactStore, artifact_id: str = "clip-1", data: bytes = CLIP) -> dict:
    return store.begin(artifact_id, sha256=_sha(data), mime="video/mp4", size=len(data), source="clipcutter")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def test_chunked_upload_is_verified_and_only_then_postable(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    assert _begin(store)["upload_state"] == "pending"
    with pytest.raises(ArtifactError, match="nicht geprüft"):
        _read(store)
    half = len(CLIP) // 2
    store.write("clip-1", 0, CLIP[:half])
    assert store.status("clip-1")["upload_state"] == "partial"
    store.write("clip-1", half, CLIP[half:])
    assert store.finish("clip-1")["upload_state"] == "verified"
    assert _read(store) == CLIP


def test_a_dropped_upload_resumes_at_the_stored_offset(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    _begin(store)
    store.write("clip-1", 0, CLIP[:4000])
    resumed = _begin(store)  # the PC reconnects and announces the same file again
    assert resumed["received"] == 4000
    with pytest.raises(WrongOffset) as wrong:
        store.write("clip-1", 0, CLIP[:4000])  # a resent first chunk is refused, not doubled
    assert wrong.value.expected == 4000
    store.write("clip-1", 4000, CLIP[4000:])
    assert store.finish("clip-1")["upload_state"] == "verified"


def test_a_corrupted_upload_fails_and_its_bytes_are_gone(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    _begin(store)
    store.write("clip-1", 0, b"X" * len(CLIP))
    assert store.finish("clip-1")["upload_state"] == "failed"
    with pytest.raises(ArtifactError):
        _read(store)
    assert list((tmp_path / "store").iterdir()) == []
    assert store.usage().used == 0  # a failed upload gives its reservation back
    assert _begin(store)["upload_state"] == "pending"  # and may be retried


def test_unfinished_or_oversized_uploads_are_refused(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock, max_file=1000)
    with pytest.raises(ArtifactError, match="zu groß"):
        _begin(store)
    small = b"a" * 100
    _begin(store, "tiny", small)
    with pytest.raises(ArtifactError, match="unvollständig"):
        store.finish("tiny")
    with pytest.raises(ArtifactError, match="Mehr Daten"):
        store.write("tiny", 0, small + b"extra")
    with pytest.raises(ArtifactError, match="anderem Inhalt"):
        store.begin("tiny", sha256=_sha(b"b" * 100), mime="video/mp4", size=100, source="x")


def test_reservations_stop_uploads_before_the_disk_is_90_percent_full(
    tmp_path: Path, clock: FakeClock
) -> None:
    store = _store(tmp_path, clock, quota=100_000)
    _begin(store, "a", b"a" * 50_000)  # reserved, not a byte written yet
    assert not store.usage().warn
    _begin(store, "b", b"b" * 30_000)
    assert store.usage().warn and store.usage().accepting  # 80 %: warning (Telegram in M5b)
    with pytest.raises(StoreFull):
        _begin(store, "c", b"c" * 15_000)  # would reach 95 % → refused although nothing is written yet


def test_posted_artifacts_are_kept_14_days_then_cleaned(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    _begin(store)
    store.write("clip-1", 0, CLIP)
    store.finish("clip-1")
    store.mark_posted("clip-1")
    clock.advance(days=13)
    assert store.cleanup() == []
    clock.advance(days=1, seconds=1)
    assert store.cleanup() == ["clip-1"]
    assert list((tmp_path / "store").iterdir()) == []


def test_abandoned_uploads_give_their_space_back(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    _begin(store)
    store.write("clip-1", 0, CLIP[:100])
    clock.advance(days=1)
    assert store.cleanup() == []  # still being uploaded
    clock.advance(days=1, seconds=1)
    assert store.cleanup() == ["clip-1"] and store.usage().used == 0


def test_ids_never_become_paths(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    data = b"x" * 10
    _begin(store, "clip:stream", data)  # ':' would be an NTFS alternate data stream on Windows
    store.write("clip:stream", 0, data)
    store.finish("clip:stream")
    names = [p.name for p in (tmp_path / "store").iterdir()]
    assert names == [hashlib.sha256(b"clip:stream").hexdigest()]


def test_bytes_a_crash_left_after_the_last_commit_are_cut_off(tmp_path: Path, clock: FakeClock) -> None:
    """The chunk hit the disk, the process died before the database counted it: resuming at the committed
    offset must not append behind those stray bytes."""
    store = _store(tmp_path, clock)
    _begin(store)
    store.write("clip-1", 0, CLIP[:4000])
    with open(store._part("clip-1"), "ab") as fh:  # noqa: SLF001 — the half-written chunk of the crash
        fh.write(b"STRAY-BYTES" * 50)
    store.write("clip-1", 4000, CLIP[4000:])  # the PC resumes where the database says
    assert store.finish("clip-1")["upload_state"] == "verified"
    assert _read(store) == CLIP


def test_a_crash_between_rename_and_commit_is_finished_on_the_next_call(
    tmp_path: Path, clock: FakeClock
) -> None:
    store = _store(tmp_path, clock)
    _begin(store)
    store.write("clip-1", 0, CLIP)
    store._part("clip-1").replace(store._file("clip-1"))  # noqa: SLF001 — renamed, then the process died
    assert store.status("clip-1")["upload_state"] == "partial"
    assert store.finish("clip-1")["upload_state"] == "verified"  # the uploader calls finish again
    assert _read(store) == CLIP  # the file was checked, not emptied


# --- plan-audit 3.24: clips encrypted at rest on the server -------------------------------------------


def _encrypted(store: ArtifactStore) -> None:
    if _MODE[0] is None:
        pytest.skip("only for the encrypted store")


def test_no_clear_byte_reaches_the_disk(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    _encrypted(store)
    _begin(store)
    store.write("clip-1", 0, CLIP[:4000])
    part = store._part("clip-1").read_bytes()  # noqa: SLF001 — what lies on disk WHILE uploading
    assert part.startswith(MAGIC) and b"clip-bytes" not in part
    store.write("clip-1", 4000, CLIP[4000:])
    store.finish("clip-1")
    final = store._file("clip-1").read_bytes()  # noqa: SLF001
    assert final.startswith(MAGIC) and b"clip-bytes" not in final
    assert _read(store) == CLIP


def test_a_changed_or_swapped_record_is_refused(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    _encrypted(store)
    _begin(store)
    store.write("clip-1", 0, CLIP[:5000])
    store.write("clip-1", 5000, CLIP[5000:])
    store.finish("clip-1")
    path = store._file("clip-1")  # noqa: SLF001
    raw = bytearray(path.read_bytes())
    raw[len(MAGIC) + 40] ^= 1  # one bit in the first record
    path.write_bytes(bytes(raw))
    with pytest.raises(ArtifactError, match="beschädigt"):
        _read(store)


def test_a_cut_file_is_noticed_while_reading(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    _encrypted(store)
    _begin(store)
    store.write("clip-1", 0, CLIP[:5000])
    store.write("clip-1", 5000, CLIP[5000:])
    store.finish("clip-1")
    path = store._file("clip-1")  # noqa: SLF001
    first = len(MAGIC) + 4 + 12 + 5000 + 16
    path.write_bytes(path.read_bytes()[:first])  # the second record is gone
    with pytest.raises(ArtifactError, match="Prüfsumme"):
        _read(store)


def test_without_the_key_nothing_is_read(tmp_path: Path, clock: FakeClock) -> None:
    store = _store(tmp_path, clock)
    _encrypted(store)
    db = store._db  # noqa: SLF001
    _begin(store)
    store.write("clip-1", 0, CLIP)
    store.finish("clip-1")
    clear = ArtifactStore(db, tmp_path / "store", clock=clock)
    with pytest.raises(ArtifactError, match="Schlüssel fehlt"):
        b"".join(clear.chunks("clip-1"))
    wrong = ArtifactStore(db, tmp_path / "store", clock=clock, key=artifact_key("anderer"))
    with pytest.raises(ArtifactError, match="beschädigt"):
        b"".join(wrong.chunks("clip-1"))


def test_tiny_chunks_cannot_blow_up_the_disk(tmp_path: Path, clock: FakeClock) -> None:
    """Codex 3.24: every record costs 32 bytes — one-byte chunks would make a clip 33 times bigger."""
    store = _store(tmp_path, clock)
    _encrypted(store)
    _begin(store)  # 11 000 bytes: at most 11000 // 4096 + 2 = 4 records
    for offset in range(3):
        store.write("clip-1", offset, CLIP[offset : offset + 1])
    with pytest.raises(ArtifactError, match="kleine Blöcke"):
        store.write("clip-1", 3, CLIP[3:4])  # the 4th record must carry the rest
    store.write("clip-1", 3, CLIP[3:])
    assert store.finish("clip-1")["upload_state"] == "verified" and _read(store) == CLIP
    assert store.usage().used > len(CLIP)  # the quota counts the record overhead


@pytest.mark.parametrize("cut", [1, 2, 3])
def test_a_file_cut_inside_a_record_length_fails_cleanly(tmp_path: Path, clock: FakeClock, cut: int) -> None:
    store = _store(tmp_path, clock)
    _encrypted(store)
    _begin(store)
    store.write("clip-1", 0, CLIP)
    part = store._part("clip-1")  # noqa: SLF001
    part.write_bytes(part.read_bytes() + b"\x00" * cut)  # a stray, half-written length behind the record
    store._db.script(f"UPDATE artifacts SET stored = stored + {cut};")  # noqa: SLF001 — as if counted
    assert store.finish("clip-1")["upload_state"] == "failed"
    assert not part.exists()


def test_a_clear_clip_left_by_a_crash_before_the_commit_is_removed(tmp_path: Path, clock: FakeClock) -> None:
    """Codex 3.24: renamed to its final name, then the process died — still 'partial', the file clear."""
    _encrypted(None)  # type: ignore[arg-type]
    db = Database()
    old = ArtifactStore(db, tmp_path / "store", clock=clock)
    _begin(old)
    old.write("clip-1", 0, CLIP)
    old._part("clip-1").replace(old._file("clip-1"))  # noqa: SLF001
    store = _store(tmp_path, clock, db=db)
    assert not store._file("clip-1").exists() and store.status("clip-1")["received"] == 0  # noqa: SLF001


def test_a_clear_clip_that_happens_to_start_like_an_encrypted_one_is_still_encrypted(
    tmp_path: Path, clock: FakeClock
) -> None:
    """Codex 3.24 round 2: the header proves nothing — the database says which format a file has."""
    _encrypted(None)  # type: ignore[arg-type]
    db = Database()
    tricky = MAGIC + b"looks sealed, is not" * 50
    old = ArtifactStore(db, tmp_path / "store", clock=clock)
    _begin(old, "clip-1", tricky)
    old.write("clip-1", 0, tricky)
    old.finish("clip-1")
    store = _store(tmp_path, clock, db=db)
    assert b"looks sealed" not in store._file("clip-1").read_bytes()  # noqa: SLF001
    assert _read(store) == tricky


def test_the_seal_mark_waits_for_the_directory_on_disk(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.24 rounds 3/6: if the directory cannot be synced, the store does not start and the row stays
    unsealed — the next start checks it again."""
    from ace_core import artifacts

    _encrypted(None)  # type: ignore[arg-type]
    db = Database()
    old = ArtifactStore(db, tmp_path / "store", clock=clock)
    _begin(old)
    old.write("clip-1", 0, CLIP)
    old.finish("clip-1")

    def broken(_folder: Path) -> None:
        raise OSError("no sync")

    _begin(old, "half", b"h" * 100)  # an unfinished clear upload too (round 4)
    old.write("half", 0, b"h" * 50)

    def sealed() -> dict[str, int]:
        return {r["artifact_id"]: r["sealed"] for r in db.query("SELECT artifact_id, sealed FROM artifacts")}

    monkeypatch.setattr(artifacts, "_sync_dir", broken)
    with pytest.raises(ArtifactError, match="Start abgebrochen"):
        _store(tmp_path, clock, db=db)
    assert sealed()["half"] == 0
    with pytest.raises(ArtifactError, match="Start abgebrochen"):
        _store(tmp_path, clock, db=db)  # every row on its own: the clip waits for the directory too
    assert sealed() == {"clip-1": 0, "half": 0}
    monkeypatch.undo()
    store = _store(tmp_path, clock, db=db)  # next start: the file decrypts to its SHA-256 → marked now
    assert sealed() == {"clip-1": 1, "half": 1} and _read(store) == CLIP


def test_a_failed_clear_clip_loses_its_file_even_after_a_power_cut(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.24 rounds 5/6: a clear clip that fails the migration stays sealed = 0 until its deletion is on
    disk (no sync → no start, so no retry can seal the row over it) — a power cut that brings the clear
    file back is cleaned up at the next start."""
    from ace_core import artifacts

    _encrypted(None)  # type: ignore[arg-type]
    db = Database()
    old = ArtifactStore(db, tmp_path / "store", clock=clock)
    _begin(old)
    old.write("clip-1", 0, CLIP)
    old.finish("clip-1")
    clear = old._file("clip-1")  # noqa: SLF001
    clear.write_bytes(b"x" * len(CLIP))  # no longer its SHA-256 → the migration fails it

    def broken(_folder: Path) -> None:
        raise OSError("no sync")

    def row() -> tuple[str, int]:
        found = db.query("SELECT upload_state, sealed FROM artifacts WHERE artifact_id='clip-1'")[0]
        return found["upload_state"], found["sealed"]

    monkeypatch.setattr(artifacts, "_sync_dir", broken)
    with pytest.raises(ArtifactError, match="Start abgebrochen"):
        _store(tmp_path, clock, db=db)
    assert row() == ("verified", 0) and not clear.exists()
    monkeypatch.undo()
    clear.write_bytes(b"x" * len(CLIP))  # the power cut undid the deletion
    _store(tmp_path, clock, db=db)
    assert row() == ("failed", 1) and not clear.exists()


def test_a_changed_record_length_is_refused_before_reading(tmp_path: Path, clock: FakeClock) -> None:
    """Codex 3.24 round 2: a length of 4 GB must not be read into memory first."""
    store = _store(tmp_path, clock)
    _encrypted(store)
    _begin(store)
    store.write("clip-1", 0, CLIP)
    store.finish("clip-1")
    path = store._file("clip-1")  # noqa: SLF001
    raw = path.read_bytes()
    path.write_bytes(MAGIC + (0xFFFFFFF0).to_bytes(4, "big") + raw[len(MAGIC) + 4 :])
    with pytest.raises(ArtifactError, match="beschädigt"):
        _read(store)


def test_the_server_core_always_encrypts_its_store(tmp_path: Path, clock: FakeClock) -> None:
    """build() with core.db's key (the VPS always passes one) gives an encrypted artifact store."""
    from ace_core.serve import build

    _encrypted(None)  # type: ignore[arg-type]

    async def whois(ip: str | None) -> str | None:
        return None

    core = build(tmp_path / "core", whois, db_key="ab" * 32)  # core.db keys are 64 hex characters
    _begin(core.store)
    core.store.write("clip-1", 0, CLIP)
    core.store.finish("clip-1")
    stored = core.store._file("clip-1").read_bytes()  # noqa: SLF001
    assert stored.startswith(MAGIC) and b"clip-bytes" not in stored
    assert b"".join(core.store.chunks("clip-1")) == CLIP


def test_clear_files_from_before_are_encrypted_once_at_start(tmp_path: Path, clock: FakeClock) -> None:
    """The two probe clips from 17.10. lie on the server unencrypted: the first start with the key seals
    them; an unfinished clear upload starts over."""
    _encrypted(None)  # type: ignore[arg-type]
    db = Database()
    old = ArtifactStore(db, tmp_path / "store", clock=clock)  # the store as it ran until now
    _begin(old)
    old.write("clip-1", 0, CLIP)
    old.finish("clip-1")
    _begin(old, "half", b"h" * 100)
    old.write("half", 0, b"h" * 50)
    store = _store(tmp_path, clock, db=db)
    assert store._file("clip-1").read_bytes().startswith(MAGIC)  # noqa: SLF001
    assert _read(store) == CLIP
    assert store.status("half")["received"] == 0  # the PC uploads it again, encrypted this time
    store.write("half", 0, b"h" * 100)
    assert store.finish("half")["upload_state"] == "verified"
    assert ArtifactStore(db, tmp_path / "store", clock=clock, key=KEY) is not None  # a second start: no-op
    assert _read(store) == CLIP
