"""Assemble the kernel for one host from the protected config directory."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from .approvals import ApprovalStore
from .audit import AuditLog, SecretValues
from .clock import Clock, system_clock
from .config import ProvidersConfig, load_models, load_policy, load_providers
from .db import Database
from .events import EventBus
from .evidence import FILE_NAME, KEY_BYTES, EvidenceStore
from .executor import Executor
from .killswitch import KillSwitch
from .memory import MemoryStore
from .policy import Policy
from .queue import JobQueue
from .router import Router
from .sync import SessionLedger
from .taint import use_secret_values
from .tools import ToolRegistry


@dataclass
class Kernel:
    host: str
    policy: Policy
    providers: ProvidersConfig
    router: Router
    db: Database
    bus: EventBus
    audit: AuditLog
    approvals: ApprovalStore
    queue: JobQueue
    ledger: SessionLedger
    memory: MemoryStore
    killswitch: KillSwitch
    registry: ToolRegistry
    executor: Executor


def _evidence(
    data_dir: Path | None, key: Callable[[], bytes] | None, clock: Clock, audit: AuditLog
) -> EvidenceStore | None:
    """In memory ONLY when everything is (``data_dir=None``: tests, HUD E2E). A real data folder without a
    key, or a key that cannot be had → no store: sensitive changes are refused (Codex 1.60 r1)."""
    if data_dir is None:
        return EvidenceStore(
            Database(":memory:"), os.urandom(KEY_BYTES), clock=clock, redact=audit.mask_secrets
        )
    if key is None:
        logger.error("Beleg-Speicher ohne Schlüssel — sensible Änderungen gesperrt")
        return None
    try:
        return EvidenceStore(Database(data_dir / FILE_NAME), key(), clock=clock, redact=audit.mask_secrets)
    except Exception as exc:  # noqa: BLE001 — no evidence store: sensitive changes are refused, nothing else
        logger.error(f"Beleg-Speicher nicht verfügbar ({type(exc).__name__}) — sensible Änderungen gesperrt")
        return None


def build_kernel(
    *,
    config_dir: Path,
    data_dir: Path | None,
    host: str,
    chain: str,
    registry: ToolRegistry | None = None,
    clock: Clock = system_clock,
    home: Path | None = None,
    secret_values: SecretValues | None = None,
    evidence_key: Callable[[], bytes] | None = None,
) -> Kernel:
    """``data_dir=None`` keeps everything in memory (tests; the evidence too, with a key of this run).
    ``evidence_key`` gives the 32-byte key of the encrypted evidence (PLAN §12, ``data/evidence.db``); a data
    folder without it, or a key that cannot be had → no store: sensitive changes are refused."""
    policy = Policy(load_policy(config_dir / "policy.yaml"), home=home, repo_root=config_dir.resolve().parent)
    providers = load_providers(config_dir / "providers.yaml")
    router = Router(providers, load_models(config_dir / "models.yaml"), host=host, clock=clock)
    if secret_values is not None:
        use_secret_values(secret_values)  # provenance refs everywhere are redacted with them (Codex M8)
    db = Database(data_dir / "kernel.db" if data_dir is not None else ":memory:")
    bus = EventBus()
    audit = AuditLog(
        db,
        chain=chain,
        clock=clock,
        bus=bus,
        head_path=data_dir / "audit_head.json" if data_dir is not None else None,
        secret_values=secret_values,
    )
    ttl = int(policy.config.limits.get("approvals", {}).get("ttl_seconds", 300))
    approvals = ApprovalStore(db, clock=clock, ttl_seconds=ttl)
    queue = JobQueue(db, clock=clock)
    killswitch = KillSwitch(data_dir / "STOP" if data_dir is not None else None)
    registry = registry or ToolRegistry()
    executor = Executor(
        registry=registry, policy=policy, approvals=approvals, audit=audit, killswitch=killswitch, queue=queue
    )
    executor.evidence = _evidence(data_dir, evidence_key, clock, audit)
    if executor.evidence is not None:  # approvals keep a keyed argument hash (Codex 1.60 r8)
        approvals.bind = executor.evidence.binding
    return Kernel(
        host=host,
        policy=policy,
        providers=providers,
        router=router,
        db=db,
        bus=bus,
        audit=audit,
        approvals=approvals,
        queue=queue,
        ledger=SessionLedger(db),
        memory=MemoryStore(db, clock=clock),
        killswitch=killswitch,
        registry=registry,
        executor=executor,
    )
