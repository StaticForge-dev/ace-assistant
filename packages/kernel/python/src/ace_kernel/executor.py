"""The one execution path for every tool call (port of Ace 1 ``safety/guard.py``, PLAN §12).

    unknown tool / bad args → policy → kill switch + lease fence → bound approval
    → audit BEFORE execution → kill switch + lease fence again (directly before the mutation)
    → run → audit result

The model can ask for anything; only this code decides. Refusals are audited like actions, and
every error text that leaves the executor is redacted.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from loguru import logger

from .approvals import ApprovalError, ApprovalStore
from .audit import AuditLog
from .clock import system_clock, to_wire
from .killswitch import KillSwitch, KillSwitchActive
from .policy import Policy, Verdict
from .queue import JobQueue, QueueError
from .taint import CLASS_REF, ExecContext, strictest_class
from .tools import ArgumentError, ToolRegistry, ToolSpec

RUNNING_DECISION: ContextVar[str | None] = ContextVar("ace_running_decision", default=None)
#: The context of the running tool call (its correlation id identifies one request — retries keep it).
RUNNING_CONTEXT: ContextVar[ExecContext | None] = ContextVar("ace_running_context", default=None)


#: error code of a mutating tool stopped half-way — the job engine records needs_reconciliation
RECONCILE = "NEEDS_RECONCILIATION"


KILL_HINT = "Not-Aus aktiv — aufheben: „Not-Aus aufheben“ sagen, Knopf in Ace-OS oder /weiter in Telegram"


def _error(code: str, message: str, retryable: bool = False) -> dict[str, Any]:
    return {"code": code, "message_de": message[:500] or code, "retryable": retryable}


@dataclass(frozen=True)
class Outcome:
    status: str  # ok | error | needs_approval
    result: Any = None
    error: dict[str, Any] | None = None
    approval: dict[str, Any] | None = None
    approval_args: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_command_result(self, command_id: str) -> dict[str, Any]:
        """Wire ``CommandResult`` (protocol §6)."""
        out: dict[str, Any] = {"command_id": command_id, "status": self.status}
        if self.status == "ok":
            out["result"] = self.result
        elif self.status == "needs_approval":
            out["result"] = {"approval": self.approval}
        if self.error is not None:
            out["error"] = self.error
        return out


class NeedsApproval(Exception):
    """A tool's nested call waits for Noah: its caller gets that very card, as if it had asked itself."""

    def __init__(self, outcome: Outcome) -> None:
        super().__init__("Freigabe nötig")
        self.outcome = outcome


class Executor:
    def __init__(
        self,
        *,
        registry: ToolRegistry,
        policy: Policy,
        approvals: ApprovalStore,
        audit: AuditLog,
        killswitch: KillSwitch,
        queue: JobQueue | None = None,
        epoch: Any = None,
    ) -> None:
        #: ``ace_kernel.epoch.EpochGate`` once the PC is enrolled at a core (PLAN §13 Policy-Epoch), else None
        self.epoch = epoch
        #: ``ace_kernel.evidence.EvidenceStore`` — the arguments of sensitive tools go there, never into the
        #: audit (PLAN §12). None = no store could be opened: sensitive changes are refused (fail-closed).
        self.evidence: Any = None
        self._registry = registry
        self._policy = policy
        self._approvals = approvals
        self._audit = audit
        self._killswitch = killswitch
        self._queue = queue

    def redact_reference(self, text: str) -> str:
        """Known secrets and token shapes out of a provenance ref — before it is cut or stored."""
        return self._audit.redact_reference(text)

    def _log(
        self,
        kind: str,
        name: str,
        spec: ToolSpec | None,
        ctx: ExecContext,
        risk: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return self._audit.append(
            kind=kind,
            domain=spec.domain if spec else "unknown",
            actor=ctx.actor,
            risk=risk,
            # the stricter of the tool's output and what the job has already seen (Codex 20.09)
            data_class=strictest_class(spec.data_class_out if spec else "personal", ctx.derived_data_class()),
            payload={"tool": name, "job_id": ctx.job_id, **payload},
            provenance=ctx.provenance,
            correlation_id=ctx.correlation_id,
        )

    @staticmethod
    def _plain(spec: ToolSpec, ctx: ExecContext, text: str) -> str:
        """A result/error text for the audit: masked whole when the tool or the job is ``sensitive`` — the
        content could be a mail's, and the audit is not encrypted (Codex 20.09 r2)."""
        return (
            "***" if strictest_class(spec.data_class_out, ctx.derived_data_class()) == "sensitive" else text
        )

    def _logged_args(
        self, spec: ToolSpec, args: dict[str, Any], ctx: ExecContext | None = None
    ) -> dict[str, Any] | None:
        """What the audit gets for ``args``: the values for ordinary tools; for a ``sensitive`` tool only the
        argument names + a reference to the encrypted evidence (PLAN §12). None = a sensitive call whose
        evidence could not be written — the caller refuses it, read or change (Codex 1.60 r2)."""
        if spec.data_class_out != "sensitive":
            if ctx is None or ctx.derived_data_class() != "sensitive":
                return args
            # a job that has seen sensitive data (a mail) hands it on in the args: never in clear text in
            # the audit (Codex 20.09) — the evidence if it can be written, else the names only
            try:
                if self.evidence is None:
                    raise RuntimeError("kein Beleg-Speicher")
                return {"names": sorted(args), **self.evidence.put({"tool": spec.name, "args": args})}
            except Exception:  # noqa: BLE001 — this tool itself is not sensitive: it may still run
                return {"names": sorted(args), "args": "***"}
        try:
            if self.evidence is None:
                raise RuntimeError("kein Beleg-Speicher")
            return {"names": sorted(args), **self.evidence.put({"tool": spec.name, "args": args})}
        except Exception as exc:  # noqa: BLE001 — never the values in the audit instead
            logger.warning(f"Beleg für {spec.name} nicht geschrieben: {type(exc).__name__}")
            return None

    def _deny(
        self, name: str, spec: ToolSpec | None, ctx: ExecContext, verdict: Verdict, code: str
    ) -> Outcome:
        self._log(
            "tool.denied", name, spec, ctx, verdict.decision, {"reason": verdict.reason, "rule": verdict.rule}
        )
        return Outcome(
            "error", error=_error(code, self._audit.redact(f"Nicht ausgeführt: {verdict.reason}."))
        )

    def _mutation_stop(self, spec: ToolSpec, ctx: ExecContext) -> tuple[Verdict, str] | None:
        """Kill switch and lease fence — checked before approval and again right before the mutation."""
        if not spec.mutating:
            return None
        if self._killswitch.is_set():
            return Verdict("blocked", KILL_HINT, "kill_switch"), "KILL_SWITCH"
        if self.epoch is not None and (
            paused := self.epoch.blocks(live=ctx.live, actor=ctx.actor, mutating=spec.mutating)
        ):
            return Verdict("blocked", paused, "policy_epoch"), "CORE_OFFLINE"
        if ctx.job_id is not None:
            if self._queue is None:
                return Verdict("blocked", "kein Auftragsspeicher für diesen Job", "lease_fence"), "LEASE_LOST"
            try:
                self._queue.assert_fence(
                    ctx.job_id, ctx.lease_owner or "", -1 if ctx.fence is None else ctx.fence
                )
            except QueueError as exc:
                return Verdict("blocked", str(exc), "lease_fence"), "LEASE_LOST"
        return None

    def execute(self, name: str, args: dict[str, Any], ctx: ExecContext) -> Outcome:
        # the context is known to the tool's own checks (risk_for) as well as to the tool itself
        running_ctx = RUNNING_CONTEXT.set(ctx)
        try:
            return self._execute(name, args, ctx)
        finally:
            RUNNING_CONTEXT.reset(running_ctx)

    def _execute(self, name: str, args: dict[str, Any], ctx: ExecContext) -> Outcome:
        spec = self._registry.get(name)
        if spec is None:
            return self._deny(name, None, ctx, self._policy.decide(None, args, ctx), "TOOL_UNKNOWN")
        try:
            args = self._registry.validate_args(spec, args)
        except ArgumentError as exc:
            reason = self._audit.redact(str(exc))  # a parameter name could carry a secret (Codex 20.20)
            self._log("tool.rejected", name, spec, ctx, "auto", {"reason": self._plain(spec, ctx, reason)})
            return Outcome(
                "error", error=_error("ARGS_INVALID", f"Falsche Argumente: {reason}", retryable=True)
            )
        if spec.screen is not None:
            try:
                refused = spec.screen(args)
            except Exception:  # noqa: BLE001 — a broken screen refuses; it never waves a call through
                refused = "Prüfung der Argumente fehlgeschlagen"
            if refused:
                self._log("tool.rejected", name, spec, ctx, "auto", {"reason": "screened", "args": "***"})
                return Outcome("error", error=_error("ARGS_REFUSED", self._audit.redact(refused)))

        verdict = self._policy.decide(spec, args, ctx)
        if verdict.decision == "blocked":
            return self._deny(name, spec, ctx, verdict, "POLICY_BLOCKED")
        if stop := self._mutation_stop(spec, ctx):
            return self._deny(name, spec, ctx, *stop)

        if verdict.decision == "ask":
            if ctx.approval_id is None:
                shown = self._logged_args(spec, args, ctx)
                if shown is None:  # no evidence: no approval either — it could never run (Codex 1.60 r8)
                    return self._deny(
                        name, spec, ctx,
                        Verdict("blocked", "der verschlüsselte Beleg ließ sich nicht schreiben", "evidence"),
                        "EVIDENCE_UNAVAILABLE",
                    )  # fmt: skip
                try:
                    request = self._approvals.request(
                        tool=spec.name,
                        target=spec.target,
                        args=args,
                        actor=ctx.actor,
                        risk_text=verdict.reason,
                        preview_args=self._audit.mask_secrets(args),
                    )
                except ApprovalError as exc:
                    return self._deny(
                        name, spec, ctx, Verdict("ask", str(exc), "approval"), "APPROVAL_UNREADABLE"
                    )
                self._log(
                    "approval.requested",
                    name,
                    spec,
                    ctx,
                    "ask",
                    {"approval_id": request["id"], "args": shown},
                )
                return Outcome("needs_approval", approval=request, approval_args=dict(args))
            try:
                self._approvals.consume(
                    approval_id=ctx.approval_id, tool=spec.name, target=spec.target, args=args
                )
            except ApprovalError as exc:
                return self._deny(name, spec, ctx, Verdict("ask", str(exc), "approval"), "APPROVAL_INVALID")

        logged = self._logged_args(spec, args, ctx)
        if logged is None:  # a sensitive call without its evidence: refused, never run unrecorded
            return self._deny(
                name, spec, ctx,
                Verdict("blocked", "der verschlüsselte Beleg ließ sich nicht schreiben", "evidence"),
                "EVIDENCE_UNAVAILABLE",
            )  # fmt: skip
        self._log("tool.started", name, spec, ctx, verdict.decision, {"args": logged})  # BEFORE execution
        if stop := self._mutation_stop(spec, ctx):  # stop pressed / lease lost while we were checking
            return self._deny(name, spec, ctx, *stop)
        running = RUNNING_DECISION.set(verdict.decision)
        try:
            result = spec.fn(**args)
        except NeedsApproval as exc:
            self._log("tool.finished", name, spec, ctx, verdict.decision, {"result": "wartet auf Freigabe"})
            return exc.outcome
        except Exception as exc:  # noqa: BLE001 — a failing tool is a readable result, not a crash
            message = self._audit.redact(str(exc))
            if spec.mutating and (isinstance(exc, KillSwitchActive) or self._killswitch.is_set()):
                # stopped half-way: something may have changed — never an automatic retry (Codex M8)
                self._log(
                    "tool.interrupted",
                    name,
                    spec,
                    ctx,
                    verdict.decision,
                    {"error": self._plain(spec, ctx, message)},
                )
                if (lost := self._mark_seen(spec, args, ctx)) is not None:  # tainted here too (20.07 r2)
                    return lost
                return Outcome(
                    "error",
                    error=_error(
                        RECONCILE, f"{spec.name} durch Not-Aus unterbrochen — bitte prüfen: {message}"
                    ),
                )
            self._log(
                "tool.failed", name, spec, ctx, verdict.decision, {"error": self._plain(spec, ctx, message)}
            )
            # the error text can carry the foreign content too (a page's own message): tainted all the same
            if (lost := self._mark_seen(spec, args, ctx)) is not None:  # Codex 20.07
                return lost
            # a changing tool that is not idempotent may have acted before it failed: no blind retry (20.10)
            retry = not spec.mutating or spec.idempotent
            return Outcome(
                "error", error=_error("TOOL_FAILED", f"{spec.name} ist fehlgeschlagen: {message}", retry)
            )
        finally:
            RUNNING_DECISION.reset(running)
        if (lost := self._mark_seen(spec, args, ctx)) is not None:
            return lost
        self._log(
            "tool.finished",
            name,
            spec,
            ctx,
            verdict.decision,
            {"result": self._plain(spec, ctx, self._audit.redact(str(result))[:500])},
        )
        return Outcome("ok", result=result)

    def _mark_seen(self, spec: ToolSpec, args: dict[str, Any], ctx: ExecContext) -> Outcome | None:
        """Taint and data class of what the tool handed back, recorded before the caller sees it — on success
        and on failure. An ``Outcome`` = the job's lease was lost, nothing may be handed out."""
        entries: list[tuple[str, str | None]] = []
        if spec.taint_source:  # foreign content now flows back to the caller: the job is tainted from here on
            ref = next((str(args[a]) for a in (*spec.path_args, "url") if a in args), None)
            entries.append((spec.taint_source, self._audit.redact_reference(ref) if ref else None))
        seen = ctx.derived_data_class()
        if strictest_class(seen, spec.data_class_out) != seen:  # the output's class sticks (router, Codex M8)
            entries.append(("system", CLASS_REF + spec.data_class_out))
        for source, ref in entries:
            if ctx.job_id is not None:  # queued job: persisted (fenced) BEFORE the result is handed out
                if self._queue is None:
                    return Outcome(
                        "error", error=_error("LEASE_LOST", "kein Auftragsspeicher für diesen Job")
                    )
                entry: dict[str, Any] = {"source": source, "ts": to_wire(system_clock())}
                if ref:
                    entry["ref"] = ref[:2048]
                try:
                    self._queue.add_provenance(
                        ctx.job_id, ctx.lease_owner or "", -1 if ctx.fence is None else ctx.fence, entry
                    )
                except QueueError as exc:
                    return Outcome("error", error=_error("LEASE_LOST", str(exc)))
                ctx.provenance.append(entry)
            else:
                ctx.add_provenance(source, ref=ref)
        return None
