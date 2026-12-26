"""PLAN §12 „sensible Belege verschlüsselt getrennt (Aufbewahrung 90 Tage)“ (plan-audit 1.60): the arguments
of sensitive tools never reach the audit in clear — the audit keeps names + a reference, the values live in an
encrypted evidence store for 90 days."""

from __future__ import annotations

import hashlib
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.evidence import EvidenceError, EvidenceStore, canonical
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

from .conftest import CONFIG, FakeClock

SECRET_TEXT = "Angebot für Friseur Müller: 1.490 € netto"


def _registry(calls: list) -> ToolRegistry:
    reg = ToolRegistry()

    @reg.tool(
        domain="files", operation="write", mutating=True, path_args=("path",), data_class_out="sensitive"
    )
    def write(path: str, text: str) -> str:
        calls.append(("write", path))
        Path(path).write_text(text, "utf-8")
        return "geschrieben"

    @reg.tool(
        domain="files", operation="read", mutating=False, path_args=("path",), data_class_out="sensitive"
    )
    def read(path: str) -> str:
        calls.append(("read", path))
        return "gelesen"

    @reg.tool(domain="files", operation="read", mutating=False, path_args=("path",))
    def listing(path: str) -> str:
        calls.append(("list", path))
        return "liste"

    return reg


def _kernel(tmp_path: Path, calls: list, clock: FakeClock, **kw: Any) -> Any:
    kw.setdefault("data_dir", None)
    return build_kernel(
        config_dir=CONFIG, host="desktop", chain="desktop", registry=_registry(calls), clock=clock, **kw
    )


def _bodies(kernel: Any) -> str:
    return " ".join(str(r["body"]) for r in kernel.db.query("SELECT body FROM events"))


@pytest.fixture
def ctx() -> ExecContext:
    return ExecContext(actor="noah", live=True)


# --- the store ----------------------------------------------------------------------------------------------


def test_a_record_opens_again_and_its_hash_is_the_canonical_one(clock: FakeClock) -> None:
    store = EvidenceStore(Database(), os.urandom(32), clock=clock)
    record = {"tool": "mail.reply", "args": {"text": SECRET_TEXT}}
    ref = store.put(record)
    assert ref["hmac"] == store.commitment(canonical(record))
    assert store.get(ref["evidence"]) == record


def test_a_file_from_before_the_hmac_rename_still_takes_records(tmp_path: Path, clock: FakeClock) -> None:
    """Noah's real ``evidence.db`` was made 23.10. with a ``sha256`` column; since 25.10. every write failed
    (no column ``mac``) and Ace refused all mail/shop/CRM tools for two weeks (found 6.11.)."""
    db = Database(tmp_path / "evidence.db")
    db.script(
        "CREATE TABLE evidence (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,"
        " sha256 TEXT NOT NULL, nonce BLOB NOT NULL, sealed BLOB NOT NULL);"
    )
    store = EvidenceStore(db, os.urandom(32), clock=clock)
    record = {"tool": "mail.inbox", "args": {"limit": 5}}
    assert store.get(store.put(record)["evidence"]) == record


def test_a_wrong_key_a_moved_or_a_changed_record_never_opens(clock: FakeClock) -> None:
    """Since Codex 1.60 r5 a record that does not open is purged first — so every case reads „not found“."""
    db = Database()
    wrong = EvidenceStore(db, os.urandom(32), clock=clock).put({"a": 0})["evidence"]
    with pytest.raises(EvidenceError, match="nicht gefunden"):
        EvidenceStore(db, os.urandom(32), clock=clock).get(wrong)
    store = EvidenceStore(db, os.urandom(32), clock=clock)
    first, second = store.put({"a": 1}), store.put({"b": 2})
    with db.transaction() as conn:  # second's ciphertext under first's id: bound to its id (AAD)
        sealed = conn.execute(
            "SELECT nonce, sealed FROM evidence WHERE id=?", (second["evidence"],)
        ).fetchone()
        conn.execute(
            "UPDATE evidence SET nonce=?, sealed=? WHERE id=?",
            (sealed["nonce"], sealed["sealed"], first["evidence"]),
        )
    with pytest.raises(EvidenceError):
        store.get(first["evidence"])
    with db.transaction() as conn:
        conn.execute("UPDATE evidence SET sealed=? WHERE id=?", (b"x" * 40, second["evidence"]))
    with pytest.raises(EvidenceError):
        store.get(second["evidence"])
    with pytest.raises(EvidenceError, match="nicht gefunden"):
        store.get("bel-unknown")


def test_records_go_after_90_days_and_the_listing_has_no_content(clock: FakeClock) -> None:
    store = EvidenceStore(Database(), os.urandom(32), clock=clock)
    old = store.put({"text": SECRET_TEXT})
    clock.advance(days=89)
    assert store.purge() == 0
    young = store.put({"text": "neu"})
    clock.advance(days=1)
    assert store.purge() == 1
    assert [r["id"] for r in store.listing()] == [young["evidence"]]
    assert SECRET_TEXT not in str(store.listing())
    with pytest.raises(EvidenceError):
        store.get(old["evidence"])


def test_deleted_records_are_zeroed_and_the_file_holds_no_clear_text(
    tmp_path: Path, clock: FakeClock
) -> None:
    db = Database(tmp_path / "evidence.db")
    store = EvidenceStore(db, os.urandom(32), clock=clock)
    assert db.query("PRAGMA secure_delete")[0][0] == 1
    store.put({"text": SECRET_TEXT})
    assert SECRET_TEXT.encode() not in (tmp_path / "evidence.db").read_bytes()


def test_a_bad_key_or_a_huge_record_is_refused(clock: FakeClock) -> None:
    with pytest.raises(EvidenceError):
        EvidenceStore(Database(), b"short", clock=clock)
    with pytest.raises(EvidenceError, match="groß"):
        EvidenceStore(Database(), os.urandom(32), clock=clock).put({"x": "y" * (1024 * 1024 + 1)})


# --- the executor -------------------------------------------------------------------------------------------


def test_a_sensitive_call_leaves_only_names_and_a_reference_in_the_audit(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext
) -> None:
    calls: list = []
    kernel = _kernel(tmp_path, calls, clock)
    target = str(tmp_path / "angebot.txt")
    assert kernel.executor.execute("files.write", {"path": target, "text": SECRET_TEXT}, ctx).ok
    assert calls == [("write", target)]
    started = kernel.audit.events("tool.started")[0]["payload_redacted"]["args"]
    assert started["names"] == ["path", "text"] and started["evidence"].startswith("bel-")
    assert SECRET_TEXT not in _bodies(kernel) and target not in _bodies(kernel)
    record = kernel.executor.evidence.get(started["evidence"])
    assert record == {"tool": "files.write", "args": {"path": target, "text": SECRET_TEXT}}
    assert started["hmac"] == kernel.executor.evidence.commitment(canonical(record))  # the chain covers it


def test_an_ordinary_call_keeps_its_arguments_in_the_audit(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext
) -> None:
    kernel = _kernel(tmp_path, [], clock)
    assert kernel.executor.execute("files.listing", {"path": str(tmp_path)}, ctx).ok
    assert kernel.audit.events("tool.started")[0]["payload_redacted"]["args"] == {"path": str(tmp_path)}


def test_without_evidence_every_sensitive_call_is_refused_reads_too(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext
) -> None:
    """Codex 1.60 r2: a read is evidence too — no store, no sensitive call; ordinary tools run on."""
    calls: list = []
    kernel = _kernel(tmp_path, calls, clock)
    kernel.executor.evidence = None
    target = str(tmp_path / "angebot.txt")
    for tool, args in (
        ("files.write", {"path": target, "text": SECRET_TEXT}),
        ("files.read", {"path": target}),
    ):
        outcome = kernel.executor.execute(tool, args, ctx)
        assert outcome.error and outcome.error["code"] == "EVIDENCE_UNAVAILABLE"
    assert calls == [] and kernel.audit.events("tool.started") == []
    assert kernel.executor.execute("files.listing", {"path": str(tmp_path)}, ctx).ok
    assert SECRET_TEXT not in _bodies(kernel) and target not in _bodies(kernel)


def test_expired_records_go_without_the_key(tmp_path: Path, clock: FakeClock) -> None:
    """Codex 1.60 r2: the Credential Manager locked → no store, but the watchdog still deletes old records."""
    from ace_kernel.evidence import purge_file

    path = tmp_path / "evidence.db"
    store = EvidenceStore(Database(path), os.urandom(32), clock=clock)
    old = store.put({"text": SECRET_TEXT})["evidence"]
    clock.advance(days=60)
    young = store.put({"text": "neu"})["evidence"]
    clock.advance(days=31)
    assert purge_file(path, clock()) == 1  # no key needed
    assert [r["id"] for r in Database(path).query("SELECT id FROM evidence")] == [young]
    assert old not in path.read_bytes().decode("latin-1")
    assert purge_file(tmp_path / "missing.db") == 0


def test_a_secret_used_as_a_key_is_masked_too(tmp_path: Path, clock: FakeClock, ctx: ExecContext) -> None:
    """Codex 1.60 r2: the masking covers mapping keys, and two keys that mask alike both stay."""
    from ace_kernel.audit import redact_fields

    token, other = "gsk_" + "Z9y8X7w6" * 6, "gsk_" + "Q1w2E3r4" * 6
    masked = redact_fields({token: 1, "a": {token + "x": 2, other + "x": 3}}, [token, other], cut=False)
    assert token not in str(masked) and other not in str(masked)
    assert len(masked) == 2 and sorted(masked["a"].values()) == [2, 3]


def test_a_failing_store_counts_as_no_evidence(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list = []
    kernel = _kernel(tmp_path, calls, clock)

    def broken(record: dict) -> dict:
        raise OSError("Platte voll")

    monkeypatch.setattr(kernel.executor.evidence, "put", broken)
    outcome = kernel.executor.execute(
        "files.write", {"path": str(tmp_path / "a.txt"), "text": SECRET_TEXT}, ctx
    )
    assert outcome.error["code"] == "EVIDENCE_UNAVAILABLE" and calls == []
    assert SECRET_TEXT not in _bodies(kernel)


def test_an_approval_request_for_a_sensitive_call_shows_no_values(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext
) -> None:
    kernel = _kernel(tmp_path, [], clock)
    ctx.add_provenance("web", ref="https://example.com")  # tainted → asks
    outcome = kernel.executor.execute(
        "files.write", {"path": str(tmp_path / "a.txt"), "text": SECRET_TEXT}, ctx
    )
    assert outcome.status == "needs_approval"
    asked = kernel.audit.events("approval.requested")[0]["payload_redacted"]["args"]
    assert asked["names"] == ["path", "text"] and asked["evidence"].startswith("bel-")
    assert SECRET_TEXT not in _bodies(kernel)


# --- the kernel's store -------------------------------------------------------------------------------------


def test_the_pc_keeps_its_evidence_in_its_own_encrypted_file(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext
) -> None:
    key = os.urandom(32)
    kernel = _kernel(tmp_path, [], clock, data_dir=tmp_path / "data", evidence_key=lambda: key)
    (tmp_path / "data").mkdir(exist_ok=True)
    assert kernel.executor.execute(
        "files.write", {"path": str(tmp_path / "a.txt"), "text": SECRET_TEXT}, ctx
    ).ok
    raw = (tmp_path / "data" / "evidence.db").read_bytes()
    assert SECRET_TEXT.encode() not in raw
    again = EvidenceStore(Database(tmp_path / "data" / "evidence.db"), key, clock=clock)
    assert again.listing() and again.get(again.listing()[0]["id"])["args"]["text"] == SECRET_TEXT


def test_a_key_that_cannot_be_had_means_no_store(tmp_path: Path, clock: FakeClock, ctx: ExecContext) -> None:
    def no_key() -> bytes:
        raise ValueError("Tresor gesperrt")

    calls: list = []
    kernel = _kernel(tmp_path, calls, clock, data_dir=tmp_path / "data", evidence_key=no_key)
    assert kernel.executor.evidence is None
    outcome = kernel.executor.execute(
        "files.write", {"path": str(tmp_path / "a.txt"), "text": SECRET_TEXT}, ctx
    )
    assert outcome.error["code"] == "EVIDENCE_UNAVAILABLE" and calls == []


# --- Codex 1.60 round 1 -------------------------------------------------------------------------------------


def test_a_data_folder_without_a_key_has_no_store(tmp_path: Path, clock: FakeClock, ctx: ExecContext) -> None:
    """Never a silent in-memory store for a real folder: its evidence would vanish at the next start."""
    calls: list = []
    kernel = _kernel(tmp_path, calls, clock, data_dir=tmp_path / "data")
    assert kernel.executor.evidence is None
    outcome = kernel.executor.execute(
        "files.write", {"path": str(tmp_path / "a.txt"), "text": SECRET_TEXT}, ctx
    )
    assert outcome.error["code"] == "EVIDENCE_UNAVAILABLE" and calls == []


def test_secrets_never_reach_the_evidence_either(tmp_path: Path, clock: FakeClock, ctx: ExecContext) -> None:
    token = "gsk_" + "A1b2C3d4" * 6  # a configured key, as the PC's redaction knows it
    kernel = _kernel(tmp_path, [], clock, secret_values=lambda: [token])
    text = f"{SECRET_TEXT} — Schlüssel {token}"
    assert kernel.executor.execute("files.write", {"path": str(tmp_path / "a.txt"), "text": text}, ctx).ok
    ref = kernel.audit.events("tool.started")[0]["payload_redacted"]["args"]["evidence"]
    stored = kernel.executor.evidence.get(ref)["args"]["text"]
    assert token not in stored and SECRET_TEXT in stored  # masked, but the content is whole


def test_a_long_text_is_kept_whole(tmp_path: Path, clock: FakeClock, ctx: ExecContext) -> None:
    kernel = _kernel(tmp_path, [], clock)
    text = "Liebe Frau Müller, " + "danke für Ihre Anfrage. " * 400  # far beyond the audit's cut
    assert kernel.executor.execute("files.write", {"path": str(tmp_path / "a.txt"), "text": text}, ctx).ok
    ref = kernel.audit.events("tool.started")[0]["payload_redacted"]["args"]["evidence"]
    assert kernel.executor.evidence.get(ref)["args"]["text"] == text


def test_the_audit_fingerprint_is_keyed_so_a_guess_cannot_be_confirmed(clock: FakeClock) -> None:
    record = {"tool": "trading.paper", "args": {"symbol": "BTC", "side": "long"}}
    one = EvidenceStore(Database(), os.urandom(32), clock=clock).put(record)["hmac"]
    two = EvidenceStore(Database(), os.urandom(32), clock=clock).put(record)["hmac"]
    plain = hashlib.sha256(canonical(record)).hexdigest()
    assert one != two and plain not in one.replace(":", "")


def test_an_expired_record_is_never_shown_even_without_a_purge_call(clock: FakeClock) -> None:
    store = EvidenceStore(Database(), os.urandom(32), clock=clock)
    ref = store.put({"text": SECRET_TEXT})
    clock.advance(days=90)
    assert store.listing() == []
    with pytest.raises(EvidenceError, match="nicht gefunden"):
        store.get(ref["evidence"])


def test_the_references_survive_the_audit_masking(tmp_path: Path, clock: FakeClock, ctx: ExecContext) -> None:
    kernel = _kernel(tmp_path, [], clock)
    assert kernel.executor.execute("files.write", {"path": str(tmp_path / "a.txt"), "text": "x"}, ctx).ok
    args = kernel.audit.events("tool.started")[0]["payload_redacted"]["args"]
    assert "***" not in args["evidence"] and "***" not in args["hmac"]
    assert len(args["hmac"].split(":")) == 4


# --- Codex 1.60 round 3 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("column", ["expires_at", "created_at"])
def test_a_date_changed_in_the_file_does_not_open(clock: FakeClock, column: str) -> None:
    """Moving ``expires_at`` (or ``created_at``) out without re-encrypting must not keep a record readable."""
    from ace_kernel.clock import to_wire

    db = Database()
    store = EvidenceStore(db, os.urandom(32), clock=clock)
    ref = store.put({"text": SECRET_TEXT})["evidence"]
    with db.transaction() as conn:
        conn.execute(f"UPDATE evidence SET {column}=? WHERE id=?", (to_wire(clock().replace(year=2099)), ref))
    with pytest.raises(EvidenceError):
        store.get(ref)


def test_a_moved_out_expiry_keeps_nothing_alive_even_without_the_key(
    tmp_path: Path, clock: FakeClock
) -> None:
    from ace_kernel.clock import to_wire
    from ace_kernel.evidence import purge_file

    path = tmp_path / "evidence.db"
    store = EvidenceStore(Database(path), os.urandom(32), clock=clock)
    ref = store.put({"text": SECRET_TEXT})["evidence"]
    with Database(path).transaction() as conn:
        later = to_wire(clock().replace(year=2099))
        conn.execute("UPDATE evidence SET expires_at=? WHERE id=?", (later, ref))
    clock.advance(days=89)
    assert purge_file(path, clock()) == 0
    clock.advance(days=1)
    assert purge_file(path, clock()) == 1  # created_at + 90 days, whatever expires_at says
    assert Database(path).query("SELECT id FROM evidence") == []


@pytest.mark.parametrize("created_at", ["2099-01-01T00:00:00.000Z", "kaputt"])
def test_a_future_or_broken_creation_date_counts_as_expired(
    tmp_path: Path, clock: FakeClock, created_at: str
) -> None:
    from ace_kernel.evidence import purge_file

    path = tmp_path / "evidence.db"
    store = EvidenceStore(Database(path), os.urandom(32), clock=clock)
    ref = store.put({"text": SECRET_TEXT})["evidence"]
    with Database(path).transaction() as conn:
        conn.execute("UPDATE evidence SET created_at=? WHERE id=?", (created_at, ref))
    assert purge_file(path, clock()) == 1


def test_a_date_at_the_end_of_time_goes_and_the_purge_goes_on(tmp_path: Path, clock: FakeClock) -> None:
    """Codex 1.60 r4: year 9999 + 90 days overflows — that row counts as expired, the others still go."""
    from ace_kernel.evidence import purge_file

    path = tmp_path / "evidence.db"
    store = EvidenceStore(Database(path), os.urandom(32), clock=clock)
    old = store.put({"text": "alt"})["evidence"]
    clock.advance(days=60)
    odd = store.put({"text": SECRET_TEXT})["evidence"]
    clock.advance(days=31)  # old is past its 90 days, odd is not
    with Database(path).transaction() as conn:
        conn.execute("UPDATE evidence SET created_at=? WHERE id=?", ("9999-12-31T00:00:00.000Z", odd))
    assert purge_file(path, clock()) == 2
    assert old and Database(path).query("SELECT id FROM evidence") == []


def test_both_dates_moved_together_do_not_keep_a_record(clock: FakeClock) -> None:
    """Codex 1.60 r5: at day 89 both dates are set to „today“ — the next purge with the key removes the
    record (it no longer opens), so it cannot outlive its 90 days by moving dates."""
    from ace_kernel.clock import to_wire

    db = Database()
    store = EvidenceStore(db, os.urandom(32), clock=clock)
    moved = store.put({"text": SECRET_TEXT})["evidence"]
    clock.advance(days=89)
    kept = store.put({"text": "neu"})["evidence"]
    with db.transaction() as conn:
        now = clock()
        conn.execute(
            "UPDATE evidence SET created_at=?, expires_at=? WHERE id=?",
            (to_wire(now), to_wire(now + timedelta(days=90)), moved),
        )
    assert store.purge() == 1
    assert [r["id"] for r in db.query("SELECT id FROM evidence")] == [kept]


def test_records_of_another_key_or_with_a_changed_fingerprint_go(clock: FakeClock) -> None:
    db = Database()
    other = EvidenceStore(db, os.urandom(32), clock=clock).put({"text": "anderer Schlüssel"})["evidence"]
    store = EvidenceStore(db, os.urandom(32), clock=clock)  # opening with this key purges the other's
    assert other and db.query("SELECT id FROM evidence") == []
    ref = store.put({"text": SECRET_TEXT})["evidence"]
    with db.transaction() as conn:
        conn.execute("UPDATE evidence SET mac=? WHERE id=?", ("0" * 67, ref))
    assert store.purge() == 1 and db.query("SELECT id FROM evidence") == []


def test_long_mapping_keys_are_cut_only_for_the_audit() -> None:
    from ace_kernel.audit import redact_fields

    key = "Kunde Müller, " * 250  # long, but nothing key-like to mask
    assert list(redact_fields({key: 1}, cut=False)) == [key]
    assert len(next(iter(redact_fields({key: 1})))) == 2000


def test_a_non_ascii_fingerprint_goes_and_the_purge_goes_on(clock: FakeClock) -> None:
    """Codex 1.60 r6: compare_digest raises on non-ASCII text — that row is removed, the others too."""
    db = Database()
    store = EvidenceStore(db, os.urandom(32), clock=clock)
    odd, other = store.put({"a": 1})["evidence"], store.put({"b": 2})["evidence"]
    with db.transaction() as conn:
        conn.execute("UPDATE evidence SET mac=? WHERE id=?", ("äöü", odd))
        conn.execute("UPDATE evidence SET sealed=? WHERE id=?", (b"x" * 40, other))
    assert store.purge() == 2 and db.query("SELECT id FROM evidence") == []


# --- Codex 1.60 round 7 -------------------------------------------------------------------------------------


def test_an_approval_keeps_no_argument_values_on_disk(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext
) -> None:
    """kernel.db is kept for good and backed up: the stored approval holds the hash, never the text — the
    preview only lives in the returned request (the HUD card shows it)."""
    kernel = _kernel(tmp_path, [], clock)
    ctx.add_provenance("web", ref="https://example.com")  # tainted → asks
    outcome = kernel.executor.execute(
        "files.write", {"path": str(tmp_path / "a.txt"), "text": SECRET_TEXT}, ctx
    )
    assert outcome.status == "needs_approval" and SECRET_TEXT in outcome.approval["args_preview"]
    stored = " ".join(str(tuple(r)) for r in kernel.db.query("SELECT * FROM approvals"))
    plain = outcome.approval["canonical_args_hash"]
    assert SECRET_TEXT not in stored and plain not in stored  # Codex 1.60 r8: the hash is keyed
    assert kernel.db.query("SELECT args_hash FROM approvals")[0][0] == kernel.executor.evidence.binding(plain)


def test_a_keyed_approval_still_runs_exactly_what_was_approved(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext
) -> None:
    calls: list = []
    kernel = _kernel(tmp_path, calls, clock)
    ctx.add_provenance("web", ref="https://example.com")
    target = str(tmp_path / "a.txt")
    asked = kernel.executor.execute("files.write", {"path": target, "text": SECRET_TEXT}, ctx)
    request = asked.approval
    kernel.approvals.decide(
        approval_id=request["id"],
        decision="approved",
        decided_by="noah",
        nonce=request["nonce"],
        channel="hud",
    )
    ctx.approval_id = request["id"]
    changed = kernel.executor.execute("files.write", {"path": target, "text": "anders"}, ctx)
    assert changed.error and changed.error["code"] == "APPROVAL_INVALID" and calls == []
    assert kernel.executor.execute("files.write", asked.approval_args, ctx).ok
    assert calls == [("write", target)]


def test_the_preview_masks_secrets_but_the_call_keeps_them(
    tmp_path: Path, clock: FakeClock, ctx: ExecContext
) -> None:
    token = "gsk_" + "P0o9I8u7" * 6
    kernel = _kernel(tmp_path, [], clock, secret_values=lambda: [token])
    ctx.add_provenance("web", ref="https://example.com")
    text = f"{SECRET_TEXT} {token}"
    outcome = kernel.executor.execute("files.write", {"path": str(tmp_path / "a.txt"), "text": text}, ctx)
    assert outcome.status == "needs_approval"
    assert token not in outcome.approval["args_preview"] and SECRET_TEXT in outcome.approval["args_preview"]
    assert outcome.approval_args["text"] == text  # what runs is what was asked for


def test_expired_approvals_keep_no_hash(tmp_path: Path, clock: FakeClock, ctx: ExecContext) -> None:
    from ace_kernel.approvals import ApprovalStore

    kernel = _kernel(tmp_path, [], clock)
    ctx.add_provenance("web", ref="https://example.com")
    kernel.executor.execute("files.write", {"path": str(tmp_path / "a.txt"), "text": SECRET_TEXT}, ctx)
    clock.advance(seconds=301)
    ApprovalStore(kernel.db, clock)
    assert kernel.db.query("SELECT args_hash FROM approvals")[0][0] == ""


def test_older_approval_rows_are_scrubbed_when_the_store_opens(tmp_path: Path, clock: FakeClock) -> None:
    import json

    from ace_kernel.approvals import ApprovalStore

    db = Database(tmp_path / "kernel.db")
    ApprovalStore(db, clock)
    old = {"id": "apr-1", "args_preview": SECRET_TEXT, "tool": "files.write"}
    with db.transaction() as conn:
        for row_id, request in (("apr-1", json.dumps(old)), ("apr-2", '{"args_preview": "' + SECRET_TEXT)):
            conn.execute(
                "INSERT INTO approvals (id, tool, target, args_hash, nonce, request, expires_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (row_id, "files.write", "desktop", "h", "n", request, "2026-01-01T00:00:00.000Z"),
            )
    ApprovalStore(db, clock)
    rows = {r["id"]: r["request"] for r in db.query("SELECT id, request FROM approvals")}
    assert json.loads(rows["apr-1"]) == {"id": "apr-1", "tool": "files.write"} and rows["apr-2"] == "{}"
    assert SECRET_TEXT.encode() not in (tmp_path / "kernel.db").read_bytes()


def test_an_unexpired_legacy_approval_loses_its_plain_hash(tmp_path: Path, clock: FakeClock) -> None:
    """Codex 1.60 r9: upgraded within the 5 minutes — the old row's unkeyed hash goes anyway, and the
    approval can no longer be used (Noah approves again)."""
    import json

    from ace_kernel.approvals import ApprovalError, ApprovalStore
    from ace_kernel.clock import to_wire
    from ace_protocol import args_hash

    db = Database()
    ApprovalStore(db, clock)
    args = {"path": "a.txt", "text": SECRET_TEXT}
    plain = args_hash("files.write", "desktop", args)
    legacy = {"id": "apr-1", "args_preview": json.dumps(args), "canonical_args_hash": plain}
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO approvals (id, tool, target, args_hash, nonce, request, expires_at, decision)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("apr-1", "files.write", "desktop", plain, "n", json.dumps(legacy),
             to_wire(clock() + timedelta(minutes=4)), "approved"),
        )  # fmt: skip
    store = ApprovalStore(db, clock)
    stored = " ".join(str(tuple(r)) for r in db.query("SELECT * FROM approvals"))
    assert plain not in stored and SECRET_TEXT not in stored
    with pytest.raises(ApprovalError):
        store.consume(approval_id="apr-1", tool="files.write", target="desktop", args=args)
