"""Job engine (PLAN §8, §10): run leased jobs with hard step/time budgets and clear end states.

Work functions never see the executor or build their own context: every tool call of a queued
job goes through ``JobRun.execute`` with the queue-issued, fenced context, and everything the job
reads is recorded through ``JobRun.add_provenance`` — persisted, so taint survives any later run.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .clock import Clock, system_clock, to_wire
from .killswitch import KillSwitchActive
from .queue import JobQueue, QueueError
from .redaction import redact_reference, redact_text
from .taint import ExecContext, _known_secrets

if TYPE_CHECKING:
    from .executor import Executor, Outcome


class BudgetExceeded(RuntimeError):
    pass


class JobRun:
    def __init__(
        self,
        job: dict[str, Any],
        context: ExecContext,
        clock: Clock = system_clock,
        queue: JobQueue | None = None,
        executor: Executor | None = None,
    ) -> None:
        self.job = job
        self.context = context
        self._clock = clock
        self._queue = queue
        self._executor = executor
        self._started = clock()
        self.steps = 0

    def step(self) -> int:
        self.steps += 1
        budget = self.job["budget"]
        if self.steps > budget["max_steps"]:
            raise BudgetExceeded(f"Schritt-Budget ({budget['max_steps']}) überschritten")
        if (self._clock() - self._started).total_seconds() > budget["max_seconds"]:
            raise BudgetExceeded(f"Zeit-Budget ({budget['max_seconds']} s) überschritten")
        return self.steps

    def add_provenance(self, source: str, ref: str | None = None) -> None:
        entry: dict[str, Any] = {"source": source, "ts": to_wire(self._clock())}
        if ref:  # known secrets + token shapes out BEFORE the cut and before it is stored (Codex M8)
            clean = (
                self._executor.redact_reference(ref) if self._executor is not None else redact_reference(ref)
            )
            entry["ref"] = clean[:2048]
        if self._queue is not None:
            fence = -1 if self.context.fence is None else self.context.fence
            self._queue.add_provenance(self.job["id"], self.context.lease_owner or "", fence, entry)
        self.context.provenance.append(entry)

    def execute(self, name: str, args: dict[str, Any]) -> Outcome:
        """A tool call of this job: counts as a step and always carries the fenced job context."""
        if self._executor is None:
            raise RuntimeError("Für diesen Job ist kein Executor verbunden")
        from .executor import RECONCILE

        self.step()
        outcome = self._executor.execute(name, args, self.context)
        if outcome.error and outcome.error.get("code") == RECONCILE:  # stopped half-way → a human looks
            raise KillSwitchActive(str(outcome.error.get("message_de") or "Not-Aus während einer Änderung"))
        return outcome


def _error(code: str, message: str, retryable: bool = False) -> dict[str, Any]:
    # masked BEFORE the cut and before it is stored: an exception text may carry a key (Codex 20.21)
    return {
        "code": code,
        "message_de": redact_text(message, _known_secrets())[:500] or code,
        "retryable": retryable,
    }


def _finish(queue: JobQueue, job_id: str, owner: str, status: str, **extra: Any) -> dict[str, Any]:
    try:
        return queue.finish(job_id, owner, status, **extra)
    except QueueError:
        # The lease was lost (expired/cancelled): the queue already decided the end state.
        current = queue.get(job_id)
        assert current is not None
        return current


def run_job(
    queue: JobQueue,
    job: dict[str, Any],
    owner: str,
    work: Callable[[JobRun], Any],
    clock: Clock = system_clock,
    executor: Executor | None = None,
) -> dict[str, Any]:
    """Start a leased job, run ``work`` and record exactly one end state."""
    fence = job["attempts"]  # this lease's generation: an older run never starts or ends a newer one
    running = queue.start(job["id"], owner, fence=fence)
    run = JobRun(running, queue.context_for(running, owner), clock, queue=queue, executor=executor)
    try:
        result = work(run)
    except BudgetExceeded as exc:
        return _finish(
            queue, job["id"], owner, "timed_out", fence=fence, error=_error("BUDGET_EXCEEDED", str(exc))
        )
    except KillSwitchActive as exc:
        # Something may have changed half-way: a human has to look (HUD shows needs_reconciliation).
        return _finish(
            queue,
            job["id"],
            owner,
            "needs_reconciliation",
            fence=fence,
            error=_error("KILL_SWITCH", str(exc)),
        )
    except Exception as exc:  # noqa: BLE001 — any failure becomes a readable end state
        return _finish(
            queue,
            job["id"],
            owner,
            "failed",
            fence=fence,
            error=_error("JOB_FAILED", str(exc), retryable=True),
        )
    # the time budget holds to the END: work that overran in its last step (or without one) never counts
    # as succeeded (38.01). shortcut: ``work`` runs in this thread and is not interrupted mid-call — tools
    # stay bounded by their own timeouts; upgrade to a supervised worker if a job may hang without a step
    if (clock() - run._started).total_seconds() > running["budget"]["max_seconds"]:
        return _finish(
            queue,
            job["id"],
            owner,
            "timed_out",
            fence=fence,
            error=_error(
                "BUDGET_EXCEEDED", f"Zeit-Budget ({running['budget']['max_seconds']} s) überschritten"
            ),
        )
    return _finish(queue, job["id"], owner, "succeeded", fence=fence, result=result)
