"""Job queue with leases and fencing (PLAN §13). The core's instance is the authority.

- Jobs are idempotent by key and leased per target with an expiry kept alive by heartbeats.
- Every lease carries a fence (the attempt number). Mutations of a queued job must present the
  current fence (``assert_fence``), so a stale worker whose lease expired or was cancelled can no
  longer change anything.
- An expired lease of a job that never started goes back to the queue; a job that was already
  running goes to ``needs_reconciliation`` — it may have half-happened, so a human looks first.
- Provenance is stored with the job, so taint survives retries on other workers.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import timedelta
from typing import Any
from uuid import uuid4

from ace_protocol import MODELS, canonical_json

from .clock import Clock, system_clock, to_wire
from .db import Database
from .redaction import redact_reference
from .taint import DEFAULT_TAINT_SOURCES, ExecContext, _known_secrets

MAX_ATTEMPTS = 3
DEFAULT_BUDGET = {"max_steps": 20, "max_seconds": 600}
TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled", "needs_reconciliation"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"leased", "cancelled"}),
    "leased": frozenset({"running", "queued", "cancelled", "failed"}),
    "running": TERMINAL,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id                 TEXT PRIMARY KEY,
    idempotency_key    TEXT NOT NULL UNIQUE,
    target             TEXT NOT NULL,
    status             TEXT NOT NULL,
    lease_owner        TEXT,
    lease_expires      TEXT,
    created_at         TEXT NOT NULL,
    body               TEXT NOT NULL,
    provenance         TEXT NOT NULL DEFAULT '[]',
    taint_cleared_upto INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_jobs_pick ON jobs(status, target, created_at);
"""


def _clean(entry: dict[str, Any]) -> dict[str, Any]:
    """A provenance ref (URL, path) with known secrets and token shapes masked — at the queue's own write
    boundary, whoever calls it (Codex 20.22)."""
    ref = entry.get("ref")
    return {**entry, "ref": redact_reference(ref, _known_secrets())} if isinstance(ref, str) else entry


def _fingerprint(
    agent: Any,
    goal: Any,
    target: Any,
    created_by: Any,
    budget: Any,
    tainted: Any,
    origin: list[dict[str, Any]],
) -> str:
    """The order as first asked, for idempotency; provenance without ``ts`` (a retry stamps a new time)."""
    return canonical_json(
        {
            "agent": agent,
            "goal": goal,
            "target": target,
            "created_by": created_by,
            "budget": budget,
            "tainted": tainted,
            "provenance": [[p.get("source"), p.get("ref")] for p in origin],
        }
    )


class QueueError(RuntimeError):
    pass


class JobQueue:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)
        columns = {row["name"] for row in db.query("PRAGMA table_info(jobs)")}
        for column, ddl in (
            ("provenance", "TEXT NOT NULL DEFAULT '[]'"),
            ("taint_cleared_upto", "INTEGER NOT NULL DEFAULT 0"),
            ("request", "TEXT NOT NULL DEFAULT ''"),  # the original order, for idempotency (Codex r3.04)
        ):
            if column not in columns:  # databases created before these columns existed
                db.script(f"ALTER TABLE jobs ADD COLUMN {column} {ddl}")

    # --- helpers -----------------------------------------------------------------------

    @staticmethod
    def _load(row: Any) -> dict[str, Any]:
        return json.loads(row["body"])

    def _save(self, conn: Any, job: dict[str, Any]) -> None:
        MODELS["Job"].model_validate(job, strict=True)
        lease = job["lease"]
        conn.execute(
            "UPDATE jobs SET status=?, lease_owner=?, lease_expires=?, body=? WHERE id=?",
            (
                job["status"],
                lease["owner"] if lease else None,
                lease["expires"] if lease else None,
                canonical_json(job),
                job["id"],
            ),
        )

    @staticmethod
    def _move(job: dict[str, Any], status: str) -> None:
        if status not in TRANSITIONS.get(job["status"], frozenset()):
            raise QueueError(f"Job {job['id']}: {job['status']} → {status} ist nicht erlaubt")
        job["status"] = status

    def _fetch(self, conn: Any, job_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT body FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise QueueError(f"Job {job_id} unbekannt")
        return self._load(row)

    def _owned(self, job: dict[str, Any], owner: str, fence: int) -> None:
        lease = job["lease"]
        if lease is None or lease["owner"] != owner:
            raise QueueError(f"Job {job['id']} gehört nicht {owner}")
        if job["attempts"] != fence:  # fence required (Codex 36.01): an older run never touches a newer one
            raise QueueError(f"Job {job['id']} wurde neu vergeben — dieser Lauf ist veraltet")
        if lease["expires"] <= to_wire(self._clock()):
            raise QueueError(f"Lease von Job {job['id']} ist abgelaufen")

    # --- API -----------------------------------------------------------------------------

    def enqueue(
        self,
        *,
        agent: str,
        goal: str,
        target: str,
        created_by: str,
        idempotency_key: str,
        budget: dict[str, int] | None = None,
        tainted: bool = False,
        correlation_id: str | None = None,
        provenance: Iterable[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        """Idempotent: the same key returns the existing job instead of creating a duplicate."""
        origin = [_clean(p) for p in provenance]
        budget = dict(budget or DEFAULT_BUDGET)
        tainted = tainted or any(p["source"] in DEFAULT_TAINT_SOURCES for p in origin)
        # budget and initial taint/provenance belong to the order too: a resend with a smaller budget or a
        # newly tainted source must not get the old job's limits (r3.04); provenance without ``ts`` (a retry
        # stamps a new time)
        request = _fingerprint(agent, goal, target, created_by, budget, tainted, origin)
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT body, request, provenance FROM jobs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                found = self._load(existing)
                # rows from before r3.04 (r4.01): rebuilt from what the row holds now — a later taint or
                # added provenance makes them differ, and then a reuse is refused rather than swallowed
                stored = existing["request"] or _fingerprint(
                    found.get("agent"),
                    found.get("goal"),
                    found.get("target"),
                    found.get("created_by"),
                    found.get("budget"),
                    found.get("tainted"),
                    json.loads(existing["provenance"] or "[]"),
                )
                if stored != request:  # never swallow a different order (36.02)
                    raise ValueError("Idempotenz-Schlüssel gehört schon zu einem anderen Auftrag")
                if not existing["request"] and not found.get("tainted"):
                    raise ValueError(
                        "Idempotenz-Schlüssel stammt von vor dem Update — Auftrag nicht eindeutig"
                    )
                return found
            job: dict[str, Any] = {
                "id": f"job-{uuid4().hex[:16]}",
                "agent": agent,
                "goal": goal,
                "target": target,
                "status": "queued",
                "lease": None,
                "attempts": 0,
                "budget": budget,
                "created_by": created_by,
                "correlation_id": correlation_id,
                "idempotency_key": idempotency_key,
                "tainted": tainted,
                "error": None,
            }
            MODELS["Job"].model_validate(job, strict=True)
            for entry in origin:
                MODELS["Provenance"].model_validate(entry, strict=True)
            conn.execute(
                "INSERT INTO jobs (id, idempotency_key, target, status, created_at, body, provenance,"
                " request) VALUES (?,?,?,?,?,?,?,?)",
                (
                    job["id"],
                    idempotency_key,
                    target,
                    "queued",
                    to_wire(self._clock()),
                    canonical_json(job),
                    canonical_json(origin),
                    request,
                ),
            )
        return job

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        """Newest jobs first, each with its ``created_at`` (for the HUD jobs app)."""
        rows = self._db.query(
            "SELECT body, created_at FROM jobs ORDER BY created_at DESC LIMIT ?", (max(0, limit),)
        )
        return [{**self._load(row), "created_at": row["created_at"]} for row in rows]

    def count(self, status: str) -> int:
        """All jobs in one state — not just the newest page (HUD „System“: unclear jobs, Codex)."""
        return int(self._db.query("SELECT COUNT(*) AS n FROM jobs WHERE status=?", (status,))[0]["n"])

    def get(self, job_id: str) -> dict[str, Any] | None:
        rows = self._db.query("SELECT body FROM jobs WHERE id=?", (job_id,))
        return self._load(rows[0]) if rows else None

    def context_for(self, job: dict[str, Any], owner: str) -> ExecContext:
        """The only way a worker gets an execution context for a queued job: provenance, taint and
        the lease fence come from the queue, not from the worker or the model."""
        rows = self._db.query("SELECT provenance, taint_cleared_upto FROM jobs WHERE id=?", (job["id"],))
        if not rows:
            raise QueueError(f"Job {job['id']} unbekannt")
        provenance = json.loads(rows[0]["provenance"])
        ctx = ExecContext(
            actor=job["created_by"],
            job_id=job["id"],
            correlation_id=job["correlation_id"],
            live=False,
            lease_owner=owner,
            fence=job["attempts"],
            provenance=provenance,
            _cleared_upto=int(rows[0]["taint_cleared_upto"]),
        )
        if job["tainted"] and not ctx.is_tainted(DEFAULT_TAINT_SOURCES):
            ctx.provenance.append({"source": "tool", "ref": "job-taint", "ts": to_wire(self._clock())})
        return ctx

    def clear_taint(self, job_id: str, confirmed_by: str) -> dict[str, Any]:
        if confirmed_by != "noah":
            raise PermissionError("Nur Noah kann den Taint aufheben.")
        with self._db.transaction() as conn:
            row = conn.execute("SELECT body, provenance FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise QueueError(f"Job {job_id} unbekannt")
            job = self._load(row)
            job["tainted"] = False
            self._save(conn, job)
            conn.execute(
                "UPDATE jobs SET taint_cleared_upto=? WHERE id=?",
                (len(json.loads(row["provenance"])), job_id),
            )
        return job

    def add_provenance(self, job_id: str, owner: str, fence: int, entry: dict[str, Any]) -> None:
        """Persist provenance gathered while a job runs (fenced), so taint survives any later run."""
        MODELS["Provenance"].model_validate(entry, strict=True)
        entry = _clean(entry)
        with self._db.transaction() as conn:
            row = conn.execute("SELECT body, provenance FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise QueueError(f"Job {job_id} unbekannt")
            job = self._load(row)
            if job["status"] != "running":
                raise QueueError(f"Job {job_id} läuft nicht mehr ({job['status']})")
            self._owned(job, owner, fence)
            if entry["source"] in DEFAULT_TAINT_SOURCES and not job["tainted"]:
                job["tainted"] = True
                self._save(conn, job)
            provenance = json.loads(row["provenance"]) + [entry]
            conn.execute("UPDATE jobs SET provenance=? WHERE id=?", (canonical_json(provenance), job_id))

    def assert_fence(self, job_id: str, owner: str, fence: int) -> None:
        """Raise unless ``owner`` still holds the current, unexpired lease of a running job."""
        rows = self._db.query("SELECT body FROM jobs WHERE id=?", (job_id,))
        if not rows:
            raise QueueError(f"Job {job_id} unbekannt")
        job = self._load(rows[0])
        if job["status"] != "running":
            raise QueueError(f"Job {job_id} läuft nicht mehr ({job['status']})")
        self._owned(job, owner, fence)

    def lease(self, *, owner: str, target: str, ttl_seconds: int = 60) -> dict[str, Any] | None:
        """Atomically hand the oldest queued job for ``target`` to ``owner``."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT body FROM jobs WHERE status='queued' AND target=? ORDER BY created_at, rowid LIMIT 1",
                (target,),
            ).fetchone()
            if row is None:
                return None
            job = self._load(row)
            self._move(job, "leased")
            job["lease"] = {
                "owner": owner,
                "expires": to_wire(self._clock() + timedelta(seconds=ttl_seconds)),
            }
            job["attempts"] += 1
            self._save(conn, job)
        return job

    def heartbeat(self, job_id: str, owner: str, ttl_seconds: int = 60, *, fence: int) -> dict[str, Any]:
        with self._db.transaction() as conn:
            job = self._fetch(conn, job_id)
            self._owned(job, owner, fence)
            job["lease"] = {
                "owner": owner,
                "expires": to_wire(self._clock() + timedelta(seconds=ttl_seconds)),
            }
            self._save(conn, job)
        return job

    def start(self, job_id: str, owner: str, *, fence: int) -> dict[str, Any]:
        with self._db.transaction() as conn:
            job = self._fetch(conn, job_id)
            self._owned(job, owner, fence)
            self._move(job, "running")
            self._save(conn, job)
        return job

    def finish(
        self,
        job_id: str,
        owner: str,
        status: str,
        result: Any = None,
        error: dict[str, Any] | None = None,
        *,
        fence: int,
    ) -> dict[str, Any]:
        if status not in TERMINAL:
            raise QueueError(f"{status} ist kein Endzustand")
        with self._db.transaction() as conn:
            job = self._fetch(conn, job_id)
            self._owned(job, owner, fence)
            self._move(job, status)
            job["lease"] = None
            if result is not None:
                job["result"] = result
            job["error"] = error
            self._save(conn, job)
        return job

    def cancel(self, job_id: str) -> dict[str, Any]:
        """Cancelling also revokes the lease: a still-running worker fails its next fence check."""
        with self._db.transaction() as conn:
            job = self._fetch(conn, job_id)
            if job["status"] in TERMINAL:
                return job
            self._move(job, "cancelled")
            job["lease"] = None
            self._save(conn, job)
        return job

    def requeue_expired(self) -> list[str]:
        now = to_wire(self._clock())
        moved: list[str] = []
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT body FROM jobs WHERE status IN ('leased','running') AND lease_expires <= ?", (now,)
            ).fetchall()
            for row in rows:
                job = self._load(row)
                job["lease"] = None
                if job["status"] == "running":
                    self._move(job, "needs_reconciliation")
                    job["error"] = {
                        "code": "LEASE_LOST",
                        "message_de": (
                            "Verbindung zum Ausführenden verloren — bitte prüfen, was schon passiert ist."
                        ),
                        "retryable": False,
                    }
                elif job["attempts"] >= MAX_ATTEMPTS:
                    self._move(job, "failed")
                    job["error"] = {
                        "code": "LEASE_EXPIRED",
                        "message_de": f"Auftrag {MAX_ATTEMPTS}× ohne Rückmeldung abgebrochen.",
                        "retryable": False,
                    }
                else:
                    self._move(job, "queued")
                self._save(conn, job)
                moved.append(job["id"])
        return moved
