"""Codex round 26 (Desktop↔Core link, artifacts — M5): a resend is recognised, a dead sender closes the link,
the artifact store never loses or races a chunk."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ace_core.artifacts import ABANDONED_AFTER, ArtifactStore
from ace_kernel.db import Database
from ace_kernel.link import Outbox, close_when_failed


def _error(code: str) -> dict[str, object]:
    return {"code": code, "message_de": f"Test {code}", "retryable": True}


def test_a_resend_in_a_new_session_keeps_the_envelope_id() -> None:  # 26.01
    box = Outbox(Database(), sender="core")
    box.put("desktop-noah", "error", _error("A"))
    (first,) = box.next_batch("desktop-noah", "sess-1", next_seq=1)
    (again,) = box.next_batch("desktop-noah", "sess-2", next_seq=1)  # ack lost, the PC reconnected
    assert first.id == again.id  # the PC's inbox (INSERT OR IGNORE on the id) runs it once


def test_a_sender_that_died_closes_its_socket() -> None:  # 26.06
    class Socket:
        closed = False

        async def close(self) -> None:
            self.closed = True

    async def scenario() -> Socket:
        ws = Socket()

        async def broken() -> None:
            raise RuntimeError("database is locked")

        task = asyncio.create_task(broken())
        task.add_done_callback(close_when_failed(ws, "Test"))
        await asyncio.sleep(0.05)
        return ws

    assert asyncio.run(scenario()).closed


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def test_finishing_an_old_complete_upload_is_not_cleaned_up(tmp_path: Path) -> None:  # 26.04
    clock = Clock()
    store = ArtifactStore(Database(), tmp_path / "store", clock=clock)
    data = b"clip" * 100
    store.begin(
        "clip-1", sha256=hashlib.sha256(data).hexdigest(), mime="video/mp4", size=len(data), source="x"
    )
    store.write("clip-1", 0, data)
    clock.now += ABANDONED_AFTER + timedelta(minutes=1)  # the PC came back days later and finishes now
    store.finish("clip-1")
    assert store.cleanup() == []
    assert store.status("clip-1")["upload_state"] == "verified"


def test_a_failed_upload_starts_clean(tmp_path: Path) -> None:  # 26.05
    store = ArtifactStore(Database(), tmp_path / "store", clock=Clock())
    data = b"clip" * 100
    sha = hashlib.sha256(data).hexdigest()
    store.begin("clip-1", sha256=sha, mime="video/mp4", size=len(data), source="x")
    store.write("clip-1", 0, b"x" * len(data))
    assert store.finish("clip-1")["upload_state"] == "failed"
    store.begin("clip-1", sha256=sha, mime="video/mp4", size=len(data), source="x")
    assert store.write("clip-1", 0, data) == len(data)
    assert store.finish("clip-1")["upload_state"] == "verified"
