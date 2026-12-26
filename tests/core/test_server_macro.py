"""M5d / PLAN §14 Makro-Radar: T-60 warnings by Telegram from the core when no PC is there — the same rule as
the briefings (the PC asks first, the core decides), at most once, never after the release time."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from ace_core.duties import ANSWER, ASK, Duties
from ace_core.macro import MacroConfig, MacroService, MacroStore
from ace_core.serve import CoreInbox
from ace_core.server_macro import GRACE, SERVER_NOTE, ServerMacro, macro_key
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox, make_envelope

from .test_macro import PCE_AT, FakeFetch, week

PC = "desktop-noah"
WARN_AT = PCE_AT - timedelta(minutes=60)  # 11:30 UTC
JOB = "20260930T1230Z"
NONCE = "0123456789abcdef0123456789abcdef"


class World:
    def __init__(self, tmp: Path) -> None:
        self.now = WARN_AT - timedelta(hours=2)
        self.db = Database()
        registry = DeviceRegistry(self.db)
        registry.enroll(registry.issue_enrollment(PC, "node-pc"), "node-pc")
        self.outbox = Outbox(self.db, sender="core")
        self.inbox = CoreInbox(self.db)
        self.online = False
        self.duties = Duties(self.db, self.outbox, connected=lambda d: self.online, clock=lambda: self.now)
        self.service = MacroService(
            MacroConfig(), MacroStore(self.db), clock=lambda: self.now, fetch=FakeFetch(week())
        )
        self.kill = KillSwitch(tmp / "STOP")
        self.sent: list[str] = []
        self.mode = "ok"  # ok | fail (nothing went out) | raise (may have gone out)
        self.n = 0

        async def send(text: str) -> bool:
            if self.mode == "raise":
                raise TimeoutError("Telegram antwortet nicht")
            if self.mode == "fail":
                return False
            self.sent.append(text)
            return True

        self.clock = ServerMacro(
            self.service, self.duties, send, clock=lambda: self.now, killswitch=self.kill
        )

    def tick(self) -> int:
        return asyncio.run(self.clock.tick())

    def at(self, minutes: float) -> None:
        self.now = WARN_AT + timedelta(minutes=minutes)

    def ask(self) -> str:
        self.n += 1
        payload = {
            "id": f"pc-{self.n}", "tool": ASK, "args": {"kind": "makro", "key": JOB, "nonce": NONCE},
            "target": "core", "job_id": None, "idempotency_key": f"pc-{self.n}",
            "provenance": [{"source": "system", "ref": "pc", "ts": "2026-09-30T11:30:00.000Z"}],
        }  # fmt: skip
        envelope = make_envelope(
            kind="command", payload=payload, sender=PC, recipient="core", session_id="s1", seq=self.n,
            envelope_id=f"e{self.n}",
        )  # fmt: skip
        asyncio.run(self.inbox.dispatch(PC, envelope))
        self.duties.handle_pc()
        rows = self.db.query("SELECT payload FROM outbox WHERE recipient=? ORDER BY rowid", (PC,))
        answers = [
            json.loads(r["payload"])["args"] for r in rows if json.loads(r["payload"])["tool"] == ANSWER
        ]
        return answers[-1]["owner"]


@pytest.fixture
def w(tmp_path: Path) -> World:
    return World(tmp_path)


def test_the_key_is_the_release_time_in_utc() -> None:
    assert macro_key(PCE_AT) == JOB
    assert macro_key(PCE_AT.astimezone(datetime.now().astimezone().tzinfo)) == JOB


def test_no_pc_since_the_warning_time_the_core_warns_once(w: World) -> None:
    w.at(GRACE.total_seconds() / 60 - 1)
    assert w.tick() == 0 and w.sent == []  # the PC's chance first
    w.at(GRACE.total_seconds() / 60)
    assert w.tick() == 1
    assert "Core PCE" in w.sent[0] and "Forex Factory" in w.sent[0] and w.sent[0].endswith(SERVER_NOTE)
    assert w.duties.state("makro", JOB) == "sent"
    w.at(10)
    assert w.tick() == 0 and len(w.sent) == 1


def test_the_pc_that_asked_first_warns_itself(w: World) -> None:
    w.at(0)
    assert w.ask() == "pc"
    w.at(10)
    assert w.tick() == 0 and w.sent == []
    w.at(20)
    assert w.tick() == 0 and w.sent == []  # the group is finished on the core: never claimed again


def test_a_pc_there_since_the_warning_time_keeps_it(w: World) -> None:
    w.at(1)
    w.duties.disconnected(PC)
    w.at(10)
    assert w.tick() == 0 and w.sent == []


def test_a_pc_asking_after_the_core_warned_hears_core(w: World) -> None:
    w.at(5)
    w.tick()
    assert w.ask() == "core"


def test_an_unclear_send_is_never_repeated(w: World) -> None:
    w.mode = "raise"
    w.at(5)
    assert w.tick() == 0
    w.mode = "ok"
    w.at(10)
    assert w.tick() == 0 and w.sent == []
    assert w.duties.state("makro", JOB) == "sent"  # counted as out: rather once unsure than twice


def test_a_send_that_surely_failed_is_retried_until_the_release(w: World) -> None:
    w.mode = "fail"
    w.at(5)
    assert w.tick() == 0
    w.mode = "ok"
    w.at(6)
    assert w.tick() == 1


def test_never_after_the_release_time(w: World) -> None:
    w.mode = "fail"
    w.at(5)
    w.tick()  # taken, nothing went out
    w.mode = "ok"
    w.at(60)  # 12:30 — the data are out
    assert w.tick() == 0 and w.sent == []
    assert w.duties.state("makro", JOB) == "missed"


def test_the_not_aus_holds_it_and_a_lift_in_time_sends_it(w: World) -> None:
    w.kill.trigger("test")
    w.at(10)
    assert w.tick() == 0
    w.kill.clear("noah")
    w.at(11)
    assert w.tick() == 1


def test_a_stop_right_before_sending_sends_nothing(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = w.duties.take

    def stop_after(kind: str, key: str, due: datetime) -> bool:
        taken = real(kind, key, due)
        w.kill.trigger("test")
        return taken

    monkeypatch.setattr(w.duties, "take", stop_after)
    w.at(5)
    assert w.tick() == 0 and w.sent == []


def test_the_core_runs_it_only_with_a_bot(tmp_path: Path) -> None:
    from ace_core.serve import build

    async def nobody(ip: str | None) -> str | None:
        return None

    assert build(tmp_path / "a", nobody).macro is None
    assert build(tmp_path / "b", nobody, telegram_token="123:abc").macro is not None


def test_a_group_the_pc_had_never_comes_back_as_a_follow_up(w: World) -> None:
    w.at(0)
    w.ask()
    for minute in (5, 6, 7):  # several rounds: no new group for the same events, ever
        w.at(minute)
        w.tick()
    rows = w.db.query("SELECT key, status FROM macro_groups")
    assert [(r["key"], r["status"]) for r in rows] == [("2026-09-30T12:30:00.000Z", "elsewhere")]


def test_a_send_cut_off_mid_way_is_never_repeated(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex B r1: cancelled (or the core dies) while Telegram is being asked — it may have gone out."""
    w.at(5)

    async def cut(text: str) -> bool:
        raise asyncio.CancelledError

    monkeypatch.setattr(w.clock, "_send", cut)
    with pytest.raises(asyncio.CancelledError):
        w.tick()
    assert w.duties.state("makro", JOB) == "sending"
    monkeypatch.undo()
    w.at(6)
    assert w.tick() == 0 and w.sent == []  # counted as out, never sent again
    assert w.duties.state("makro", JOB) == "sent"


def test_bookkeeping_failing_after_a_send_does_not_send_again(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = w.service.record
    calls = {"n": 0}

    def broken_once(*args: object, **kwargs: object) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Platte voll")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(w.service, "record", broken_once)
    w.at(5)
    with pytest.raises(RuntimeError):
        w.tick()
    w.at(6)
    w.tick()
    assert len(w.sent) == 1


@pytest.mark.parametrize("what", ["release", "stop"])
def test_the_last_check_is_right_before_telegram(
    w: World, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """Codex B r2: writing the „sending“ mark took until the release time (or a stop came meanwhile)."""
    real = w.duties.finish

    def slow(kind: str, key: str, state: str) -> None:
        real(kind, key, state)
        if state == "sending":
            if what == "release":
                w.at(60)
            else:
                w.kill.trigger("test")

    monkeypatch.setattr(w.duties, "finish", slow)
    w.at(5)
    assert w.tick() == 0 and w.sent == []
    assert w.duties.state("makro", JOB) == ("missed" if what == "release" else "taken")
