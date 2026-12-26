"""Queue + leases + job engine (PLAN §13): idempotent, atomic, expiring, budgeted."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from ace_kernel.db import Database
from ace_kernel.jobs import JobRun, run_job
from ace_kernel.killswitch import KillSwitchActive
from ace_kernel.queue import MAX_ATTEMPTS, JobQueue, QueueError


@pytest.fixture
def queue(clock: Any) -> JobQueue:
    return JobQueue(Database(), clock=clock)


def _enqueue(queue: JobQueue, key: str = "idem-1", target: str = "desktop", **extra: Any) -> dict:
    return queue.enqueue(
        agent="operator", goal="Öffne YouTube", target=target, created_by="noah", idempotency_key=key, **extra
    )


def test_enqueue_is_idempotent(queue: JobQueue) -> None:
    first = _enqueue(queue)
    assert _enqueue(queue)["id"] == first["id"]
    assert first["status"] == "queued" and first["attempts"] == 0


def test_lease_hands_out_each_job_once_and_per_target(queue: JobQueue) -> None:
    desktop = _enqueue(queue, "a")
    _enqueue(queue, "b", target="core")
    leased = queue.lease(owner="desktop-noah", target="desktop")
    assert leased and leased["id"] == desktop["id"] and leased["attempts"] == 1
    assert queue.lease(owner="desktop-noah", target="desktop") is None
    assert queue.lease(owner="core", target="core") is not None


def test_heartbeat_needs_the_lease_owner(queue: JobQueue, clock: Any) -> None:
    job = _enqueue(queue)
    queue.lease(owner="desktop-noah", target="desktop", ttl_seconds=60)
    clock.advance(seconds=50)
    queue.heartbeat(job["id"], "desktop-noah", ttl_seconds=60, fence=1)
    clock.advance(seconds=50)
    assert queue.requeue_expired() == []  # the heartbeat kept it alive
    with pytest.raises(QueueError):
        queue.heartbeat(job["id"], "someone-else", fence=1)


def test_expired_leases_return_to_the_queue_then_fail(queue: JobQueue, clock: Any) -> None:
    job = _enqueue(queue)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        leased = queue.lease(owner="desktop-noah", target="desktop", ttl_seconds=60)
        assert leased and leased["attempts"] == attempt
        clock.advance(seconds=61)
        assert queue.requeue_expired() == [job["id"]]
    final = queue.get(job["id"])
    assert final["status"] == "failed" and final["error"]["code"] == "LEASE_EXPIRED"
    assert final["idempotency_key"] == "idem-1"


def test_invalid_transitions_are_refused(queue: JobQueue) -> None:
    job = _enqueue(queue)
    queue.lease(owner="desktop-noah", target="desktop")
    with pytest.raises(QueueError):
        queue.finish(job["id"], "desktop-noah", "succeeded", fence=1)  # never started
    with pytest.raises(QueueError):
        queue.finish(job["id"], "desktop-noah", "leased", fence=1)  # not an end state


def test_cancel_is_final(queue: JobQueue) -> None:
    job = _enqueue(queue)
    assert queue.cancel(job["id"])["status"] == "cancelled"
    assert queue.lease(owner="desktop-noah", target="desktop") is None


def _leased(queue: JobQueue, **extra: Any) -> dict:
    _enqueue(queue, **extra)
    job = queue.lease(owner="desktop-noah", target="desktop")
    assert job
    return job


def test_job_engine_records_success(queue: JobQueue, clock: Any) -> None:
    job = _leased(queue)
    done = run_job(queue, job, "desktop-noah", lambda run: {"opened": ["YouTube"]}, clock)
    assert (
        done["status"] == "succeeded" and done["result"] == {"opened": ["YouTube"]} and done["lease"] is None
    )


def test_job_engine_enforces_the_step_budget(queue: JobQueue, clock: Any) -> None:
    job = _leased(queue, budget={"max_steps": 3, "max_seconds": 60})

    def work(run: JobRun) -> None:
        for _ in range(5):
            run.step()

    done = run_job(queue, job, "desktop-noah", work, clock)
    assert done["status"] == "timed_out" and done["error"]["code"] == "BUDGET_EXCEEDED"


def test_job_engine_enforces_the_time_budget(queue: JobQueue, clock: Any) -> None:
    job = _leased(queue, budget={"max_steps": 100, "max_seconds": 10})

    def work(run: JobRun) -> None:
        clock.advance(seconds=11)
        run.step()

    assert run_job(queue, job, "desktop-noah", work, clock)["status"] == "timed_out"


def test_job_engine_failure_and_kill_switch(queue: JobQueue, clock: Any) -> None:
    def boom(run: JobRun) -> None:
        raise RuntimeError("Fenster nicht gefunden")

    def stopped(run: JobRun) -> None:
        raise KillSwitchActive("Not-Aus")

    failed = run_job(queue, _leased(queue, key="f"), "desktop-noah", boom, clock)
    assert failed["status"] == "failed" and "Fenster" in failed["error"]["message_de"]
    halted = run_job(queue, _leased(queue, key="k"), "desktop-noah", stopped, clock)
    assert halted["status"] == "needs_reconciliation"


def test_parallel_workers_never_lease_the_same_job(tmp_path: Path) -> None:
    path = tmp_path / "queue.db"
    producer = JobQueue(Database(path))
    for index in range(20):
        _enqueue(producer, f"job-{index}")

    leased: list[str] = []
    lock = threading.Lock()

    def worker(name: str) -> None:
        own = JobQueue(Database(path))
        while (job := own.lease(owner=name, target="desktop")) is not None:
            with lock:
                leased.append(job["id"])

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(leased) == 20 and len(set(leased)) == 20


def test_codex_38_01_work_that_overran_its_time_budget_never_counts_as_succeeded(
    queue: JobQueue, clock: Any
) -> None:
    job = _leased(queue, budget={"max_steps": 100, "max_seconds": 10})

    def work(run: JobRun) -> str:
        run.step()
        clock.advance(seconds=30)  # the last call overran the 10 s, no step after it
        return "fertig"

    done = run_job(queue, job, "desktop-noah", work, clock)
    assert done["status"] == "timed_out" and done["error"]["code"] == "BUDGET_EXCEEDED"
