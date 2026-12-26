"""Codex M1 re-review fixes: fenced job execution, handle-verified opens, redaction before
truncation, persisted run-time provenance, prefix head anchor, ingress gate."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from ace_kernel import Kernel
from ace_kernel.audit import AuditLog, redact_fields
from ace_kernel.config import PolicyConfig
from ace_kernel.db import Database
from ace_kernel.jobs import JobRun, run_job
from ace_kernel.policy import Policy
from ace_kernel.redaction import redact_text
from ace_kernel.sync import SessionLedger
from ace_kernel.taint import DEFAULT_TAINT_SOURCES
from ace_protocol import ChainError

from .conftest import REPO

# --- fenced job execution ----------------------------------------------------------------------


def _leased(kernel: Kernel, key: str) -> dict:
    kernel.queue.enqueue(agent="operator", goal="g", target="desktop", created_by="noah", idempotency_key=key)
    job = kernel.queue.lease(owner="w", target="desktop", ttl_seconds=60)
    assert job
    return job


def test_job_tools_always_run_with_the_fenced_context(
    kernel: Kernel, calls: list, clock: Any, tmp_path: Path
) -> None:
    job = _leased(kernel, "j1")
    outcomes = []

    def work(run: JobRun) -> None:
        outcomes.append(run.execute("files.write", {"path": str(tmp_path / "1.txt"), "text": "1"}))
        clock.advance(seconds=61)
        kernel.queue.requeue_expired()  # lease lost while the worker is still busy
        outcomes.append(run.execute("files.write", {"path": str(tmp_path / "2.txt"), "text": "2"}))

    final = run_job(kernel.queue, job, "w", work, clock, executor=kernel.executor)
    assert outcomes[0].ok and outcomes[1].error["code"] == "LEASE_LOST"
    assert final["status"] == "needs_reconciliation"
    assert calls == [("files.write", str(tmp_path / "1.txt"))]


def test_provenance_gathered_during_a_run_is_persisted(kernel: Kernel, clock: Any) -> None:
    job = _leased(kernel, "j2")

    def work(run: JobRun) -> None:
        run.add_provenance("web", ref="https://example.com/trend")
        raise RuntimeError("Absturz nach dem Lesen")

    failed = run_job(kernel.queue, job, "w", work, clock, executor=kernel.executor)
    assert failed["status"] == "failed" and failed["tainted"] is True
    assert kernel.queue.context_for(failed, "other").is_tainted(DEFAULT_TAINT_SOURCES)


# --- handle-verified opens ------------------------------------------------------------------------


def test_open_guarded_reads_and_writes_normal_files(kernel: Kernel, tmp_path: Path) -> None:
    target = tmp_path / "notiz.txt"
    with kernel.policy.open_guarded(str(target), "w") as fh:
        fh.write("hallo")
    with kernel.policy.open_guarded(str(target), "a") as fh:
        fh.write(" welt")
    with kernel.policy.open_guarded(str(target)) as fh:
        assert fh.read() == "hallo welt"


def test_open_guarded_refuses_secret_files(kernel: Kernel) -> None:
    with pytest.raises(PermissionError):
        kernel.policy.open_guarded(str(REPO / ".env"))


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_handle_check_catches_a_link_swapped_in_after_the_path_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import _winapi

    # A throw-away protected directory — never the real config.
    guarded = tmp_path / "guarded"
    guarded.mkdir()
    target = guarded / "policy.yaml"
    target.write_text("original", "utf-8")
    policy = Policy(PolicyConfig(rules={}, protected_paths=(str(guarded),)), home=tmp_path)

    link = tmp_path / "harmlos"
    _winapi.CreateJunction(str(guarded), str(link))
    # Simulate the race: the path check saw a harmless path, the junction appeared afterwards.
    monkeypatch.setattr(policy, "guard_path", lambda raw, mutating: Path(raw))
    try:
        with pytest.raises(PermissionError):
            policy.open_guarded(str(link / "policy.yaml"), "w")
    finally:
        os.rmdir(link)  # removes the junction only
    assert target.read_text("utf-8") == "original"  # not even truncated


# --- redaction before truncation --------------------------------------------------------------------


def test_secret_at_the_length_limit_is_never_stored_in_part() -> None:
    secret = "plain-looking-secret-42"
    text = "wort " * 399 + secret  # the secret straddles the 2000-character limit
    stored = redact_fields({"text": text}, [secret])["text"]
    assert "plain" not in stored and len(stored) <= 2000


def test_short_secrets_are_masked_from_four_characters() -> None:
    assert redact_text("pin abcd ok", ["abcd"]) == "pin *** ok"
    assert redact_text("abc bleibt", ["abc"]) == "abc bleibt"


# --- prefix head anchor ------------------------------------------------------------------------------


def test_head_anchor_is_a_prefix_guarantee(tmp_path: Path) -> None:
    db = Database()
    log = AuditLog(db, chain="c", head_path=tmp_path / "audit_head.json")
    for index in range(3):
        log.append(kind="tool.finished", domain="apps", actor="noah", payload={"i": index})
    AuditLog(db, chain="c").append(kind="tool.finished", domain="apps", actor="noah")  # anchor lags behind
    assert log.verify() == 4
    with db.transaction() as conn:
        conn.execute("DELETE FROM events WHERE idx >= 2")
    with pytest.raises(ChainError):
        log.verify()


# --- ingress gate ------------------------------------------------------------------------------------


def test_ingress_gate_dispatches_each_envelope_once() -> None:
    raw = (REPO / "packages" / "protocol" / "fixtures" / "valid" / "handshake.json").read_text("utf-8")
    ledger = SessionLedger(Database())
    status, envelope = ledger.accept(raw, recipient="core")
    assert status == "accepted" and envelope is not None and envelope.kind == "handshake"
    assert ledger.accept(raw, recipient="core") == ("duplicate", None)
    assert ledger.accept(raw, recipient="hud") == ("misrouted", None)
    with pytest.raises(ValueError):
        ledger.accept("{}", recipient="core")


def test_repo_relative_protection_follows_the_checkout(tmp_path: Path) -> None:
    """{repo} entries protect the config of whatever checkout runs — a worktree included."""
    config = PolicyConfig(rules={}, protected_paths=("{repo}\\config\\policy.yaml",))
    policy = Policy(config, home=tmp_path, repo_root=tmp_path / "checkout")
    assert policy.is_protected(str(tmp_path / "checkout" / "config" / "policy.yaml"))
    with pytest.raises(ValueError):
        Policy(config, home=tmp_path)  # fail-closed without a repo root
