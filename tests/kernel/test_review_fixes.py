"""Codex M1 review fixes: links, stale workers, value redaction, persisted taint, derived data class,
audit head anchor, session ledger, readable approvals."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_kernel import Kernel, build_kernel
from ace_kernel.audit import AuditLog
from ace_kernel.config import load_models, load_providers
from ace_kernel.db import Database
from ace_kernel.router import DeferToDesktop, NoProviderError, Router
from ace_kernel.sync import SessionLedger
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from ace_protocol import ChainError

from .conftest import CONFIG

# --- CRITICAL: links must not bypass protected paths -------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_junction_to_protected_config_is_blocked(
    kernel: Kernel, ctx: ExecContext, calls: list, tmp_path: Path
) -> None:
    import _winapi

    link = tmp_path / "harmlos"
    _winapi.CreateJunction(str(CONFIG), str(link))
    try:
        outcome = kernel.executor.execute(
            "files.write", {"path": str(link / "policy.yaml"), "text": "rules: {}"}, ctx
        )
        assert outcome.error["code"] == "POLICY_BLOCKED" and calls == []
        with pytest.raises(PermissionError):
            kernel.policy.guard_path(str(link / "providers.yaml"), mutating=True)
    finally:
        os.rmdir(link)  # removes the junction only, never the target


def test_symlinked_secret_file_is_blocked(
    kernel: Kernel, ctx: ExecContext, calls: list, tmp_path: Path
) -> None:
    secret = tmp_path / ".env"
    secret.write_text("X=1", "utf-8")
    link = tmp_path / "notizen.txt"
    try:
        os.symlink(secret, link)
    except OSError:
        pytest.skip("creating symlinks needs Windows developer mode")
    assert kernel.executor.execute("files.read", {"path": str(link)}, ctx).error["code"] == "POLICY_BLOCKED"
    assert calls == []


# --- CRITICAL: a stale worker can no longer mutate -----------------------------------------


def _running_job(kernel: Kernel, owner: str = "desktop-noah", key: str = "k1", **extra: Any) -> tuple:
    kernel.queue.enqueue(
        agent="operator",
        goal="Datei schreiben",
        target="desktop",
        created_by="noah",
        idempotency_key=key,
        **extra,
    )
    job = kernel.queue.lease(owner=owner, target="desktop", ttl_seconds=60)
    running = kernel.queue.start(job["id"], owner, fence=job["attempts"])
    return running, kernel.queue.context_for(running, owner)


def test_stale_worker_cannot_mutate_after_lease_expiry(
    kernel: Kernel, calls: list, clock: Any, tmp_path: Path
) -> None:
    job, ctx = _running_job(kernel)
    target = tmp_path / "a.txt"
    assert kernel.executor.execute("files.write", {"path": str(target), "text": "1"}, ctx).ok

    clock.advance(seconds=61)
    assert kernel.queue.requeue_expired() == [job["id"]]
    assert kernel.queue.get(job["id"])["status"] == "needs_reconciliation"
    assert kernel.queue.lease(owner="other", target="desktop") is None  # never handed out twice

    outcome = kernel.executor.execute("files.write", {"path": str(target), "text": "2"}, ctx)
    assert outcome.error["code"] == "LEASE_LOST"
    assert target.read_text("utf-8") == "1"


def test_cancelled_job_stops_its_worker(kernel: Kernel, calls: list, tmp_path: Path) -> None:
    job, ctx = _running_job(kernel)
    kernel.queue.cancel(job["id"])
    outcome = kernel.executor.execute("files.write", {"path": str(tmp_path / "b.txt"), "text": "x"}, ctx)
    assert outcome.error["code"] == "LEASE_LOST" and calls == []


def test_forged_fence_is_rejected(kernel: Kernel, calls: list, tmp_path: Path) -> None:
    _, ctx = _running_job(kernel)
    ctx.fence = 99
    outcome = kernel.executor.execute("files.write", {"path": str(tmp_path / "c.txt"), "text": "x"}, ctx)
    assert outcome.error["code"] == "LEASE_LOST" and calls == []


# --- CRITICAL: secret values never reach the audit chain or error texts -------------------


def test_secret_values_are_redacted_everywhere(registry: ToolRegistry, clock: Any, tmp_path: Path) -> None:
    secret = "plain-looking-secret-42"
    kernel = build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="t",
        registry=registry,
        clock=clock,
        home=tmp_path,
        secret_values=lambda: [secret],
    )

    @registry.tool(domain="files", operation="write", mutating=True, name="files.explode")
    def explode(text: str) -> str:
        raise RuntimeError(f"upstream said {text} and gsk_abcdefghijklmnopqrstuv")

    ctx = ExecContext()
    ctx.add_provenance("noah")
    text = f"token {secret} ghp_abcdefghijklmnop123456"
    assert kernel.executor.execute("files.write", {"path": str(tmp_path / "s.txt"), "text": text}, ctx).ok
    failed = kernel.executor.execute("files.explode", {"text": secret}, ctx)

    stored = str(kernel.audit.events()) + failed.error["message_de"]
    for leaked in (secret, "ghp_abcdef", "gsk_abcdef"):
        assert leaked not in stored
    assert kernel.audit.verify() == 4


# --- MAJOR: taint travels with the job -------------------------------------------------------


def test_taint_survives_a_retry_on_another_worker(
    kernel: Kernel, calls: list, clock: Any, tmp_path: Path
) -> None:
    kernel.queue.enqueue(
        agent="researcher",
        goal="Trend verarbeiten",
        target="desktop",
        created_by="noah",
        idempotency_key="t1",
        provenance=[{"source": "web", "ref": "https://example.com", "ts": "2026-09-14T12:00:00.000Z"}],
    )
    kernel.queue.lease(owner="a", target="desktop")
    clock.advance(seconds=61)
    kernel.queue.requeue_expired()  # never started → back to the queue

    retry = kernel.queue.lease(owner="b", target="desktop")
    running = kernel.queue.start(retry["id"], "b", fence=retry["attempts"])
    outcome = kernel.executor.execute(
        "files.write", {"path": str(tmp_path / "t.txt"), "text": "x"}, kernel.queue.context_for(running, "b")
    )
    assert outcome.status == "needs_approval" and calls == []

    with pytest.raises(PermissionError):
        kernel.queue.clear_taint(retry["id"], "researcher")
    cleared = kernel.queue.clear_taint(retry["id"], "noah")
    ctx = kernel.queue.context_for(cleared, "b")
    assert kernel.executor.execute("files.write", {"path": str(tmp_path / "t.txt"), "text": "x"}, ctx).ok


# --- MAJOR: the router derives the data class from provenance ---------------------------------

PROVIDERS = load_providers(CONFIG / "providers.yaml")
STAGES = load_models(CONFIG / "models.yaml")
NOW = datetime(2026, 9, 14, 12, tzinfo=UTC)


def test_mislabelled_mail_content_never_reaches_a_free_model() -> None:
    desktop = Router(PROVIDERS, STAGES, host="desktop", clock=lambda: NOW)
    mail = ExecContext()
    mail.add_provenance("mail", ref="imap://inbox/7")
    with pytest.raises(NoProviderError):
        desktop.route("public_worker", "public", ctx=mail)  # declared public, but it is mail
    assert desktop.route("voice_brain", "public", ctx=mail).provider in (
        "anthropic_api_desktop",
        "claude_cli",
    )

    web = ExecContext()
    web.add_provenance("web")
    assert desktop.route("public_worker", "public", ctx=web).provider == "groq"

    with pytest.raises(DeferToDesktop):
        Router(PROVIDERS, STAGES, host="core", clock=lambda: NOW).route("voice_brain", "public", ctx=mail)


# --- MAJOR: a cut-off audit tail is detected ---------------------------------------------------


def _log_three(log: AuditLog) -> None:
    for index in range(3):
        log.append(kind="tool.finished", domain="apps", actor="noah", payload={"i": index})


def test_truncated_audit_tail_is_detected(tmp_path: Path) -> None:
    db = Database()
    log = AuditLog(db, chain="c", head_path=tmp_path / "audit_head.json")
    _log_three(log)
    with db.transaction() as conn:
        conn.execute("DELETE FROM events WHERE idx = 2")
    with pytest.raises(ChainError, match="Ende"):
        log.verify()


def test_missing_head_anchor_is_detected(tmp_path: Path) -> None:
    head = tmp_path / "audit_head.json"
    log = AuditLog(Database(), chain="c", head_path=head)
    _log_three(log)
    head.unlink()
    with pytest.raises(ChainError, match="Kopf-Anker"):
        log.verify()


def test_in_memory_head_detects_truncation() -> None:
    db = Database()
    log = AuditLog(db, chain="c")
    _log_three(log)
    with db.transaction() as conn:
        conn.execute("DELETE FROM events WHERE idx = 2")
    with pytest.raises(ChainError):
        log.verify()


# --- MAJOR: receiver side of seq/ack is implemented ------------------------------------------------


def test_session_ledger_tracks_duplicates_gaps_and_cumulative_acks() -> None:
    ledger = SessionLedger(Database())
    assert ledger.ack("core", "s1") is None
    results = [ledger.receive("core", "s1", seq) for seq in (0, 1, 1, 3, 2, 3)]
    assert results == ["accepted", "accepted", "duplicate", "gap", "accepted", "accepted"]
    assert ledger.ack("core", "s1") == {"session_id": "s1", "acked_seq": 3}
    assert ledger.receive("core", "s2", 0) == "accepted"  # a new session starts at 0
    assert ledger.receive("hud", "s1", 0) == "accepted"  # per sender


def test_oversized_approval_is_refused(kernel: Kernel, ctx: ExecContext, calls: list, tmp_path: Path) -> None:
    ctx.add_provenance("web")
    outcome = kernel.executor.execute(
        "files.write", {"path": str(tmp_path / "big.txt"), "text": "x" * 3000}, ctx
    )
    assert outcome.error["code"] == "APPROVAL_UNREADABLE" and calls == []
