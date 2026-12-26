"""M5d / PLAN §14 „Briefings 10:00 + 18:30 (HUD, wenn PC an, sonst Telegram)“: the core is the one place that
decides who delivers a briefing. The PC asks first; the core takes a slot only when no PC was connected since
its time, after a grace period, and sends it by Telegram. Nothing twice, nothing silently lost."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.briefing import BriefingLog, ScheduleConfig, Slot
from ace_core.duties import ANSWER, ASK, CONFLICT, TOOL, Duties
from ace_core.serve import CoreInbox
from ace_core.server_briefing import GRACE, SERVER_NOTE, ServerBriefings
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox, make_envelope

PC = "desktop-noah"
BERLIN_10 = datetime(2026, 10, 20, 8, 0, tzinfo=UTC)  # 10:00 in Berlin (summer time)
JOB = "morgen:2026-10-20"
NONCE = "0123456789abcdef0123456789abcdef"
SCHEDULE = ScheduleConfig(slots=(Slot("morgen", time(10, 0)),), catch_up=timedelta(minutes=120))


class World:
    def __init__(self, tmp: Path, *, started: datetime | None = None) -> None:
        self.now = started or BERLIN_10 - timedelta(hours=1)  # the system started before the slot
        self.db = Database()
        registry = DeviceRegistry(self.db)
        registry.enroll(registry.issue_enrollment(PC, "node-pc"), "node-pc")
        self.outbox = Outbox(self.db, sender="core")
        self.inbox = CoreInbox(self.db)
        self.online = False
        self.duties = Duties(self.db, self.outbox, connected=lambda d: self.online, clock=lambda: self.now)
        self.kill = KillSwitch(tmp / "STOP")
        self.sent: list[str] = []
        self.fail = False
        self.calendar = Calendar(self.db)
        self.log = BriefingLog(self.db)
        self.n = 0

        async def send(text: str) -> bool:
            if self.fail:
                return False
            self.sent.append(text)
            return True

        self.clock = ServerBriefings(
            SCHEDULE, self.log, self.duties, self.calendar, send, clock=lambda: self.now, killswitch=self.kill
        )

    def tick(self) -> int:
        return asyncio.run(self.clock.tick())

    def at(self, minutes: float) -> None:
        self.now = BERLIN_10 + timedelta(minutes=minutes)

    def to_pc(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT payload FROM outbox WHERE recipient=? ORDER BY rowid", (PC,))
        return [json.loads(r["payload"]) for r in rows]

    def from_pc(self, tool: str, args: dict[str, Any]) -> None:
        self.n += 1
        payload = {
            "id": f"pc-{self.n}", "tool": tool, "args": args, "target": "core", "job_id": None,
            "idempotency_key": f"pc-{self.n}",
            "provenance": [{"source": "system", "ref": "pc", "ts": "2026-10-20T08:00:00.000Z"}],
        }  # fmt: skip
        envelope = make_envelope(
            kind="command", payload=payload, sender=PC, recipient="core", session_id="s1", seq=self.n,
            envelope_id=f"e{self.n}",
        )  # fmt: skip
        asyncio.run(self.inbox.dispatch(PC, envelope))

    def ask(self, nonce: str = NONCE) -> str:
        self.from_pc(ASK, {"kind": "briefing", "key": JOB, "nonce": nonce})
        self.duties.handle_pc()
        answers = [c["args"] for c in self.to_pc() if c["tool"] == ANSWER and c["args"]["nonce"] == nonce]
        return answers[-1]["owner"]


@pytest.fixture
def w(tmp_path: Path) -> World:
    return World(tmp_path)


def test_no_pc_since_the_slot_the_core_sends_once_after_the_grace_period(w: World) -> None:
    w.calendar.add_reminder("Zahnarzt", BERLIN_10 + timedelta(hours=5))
    w.at(GRACE.total_seconds() / 60 - 1)
    assert w.tick() == 0 and w.sent == []  # the PC gets its chance first
    w.at(GRACE.total_seconds() / 60)
    assert w.tick() == 1
    assert len(w.sent) == 1 and "Morgen-Briefing" in w.sent[0] and "Zahnarzt" in w.sent[0]
    assert w.sent[0].endswith(SERVER_NOTE)  # honest: what the PC knows is missing
    assert w.duties.state("briefing", JOB) == "sent"
    w.at(30)
    assert w.tick() == 0 and len(w.sent) == 1  # once per day and slot


def test_the_pc_asks_first_and_then_owns_it(w: World) -> None:
    w.at(0)
    assert w.ask() == "pc"  # nobody had it
    w.at(30)
    assert w.tick() == 0 and w.sent == []  # the core never takes the PC's job
    w.at(130)
    assert w.tick() == 0 and w.sent == []  # and sends no notice for it either


def test_a_pc_asking_after_the_core_took_it_hears_core(w: World) -> None:
    w.at(10)
    assert w.tick() == 1
    assert w.ask() == "core"  # the PC starts later: it must not repeat it


def test_malformed_questions_get_no_answer_and_change_nothing(w: World) -> None:
    w.at(0)
    w.from_pc(ASK, {"kind": "briefing", "key": JOB, "nonce": "zu-kurz"})
    w.from_pc(ASK, {"kind": "briefing", "key": "x; DROP", "nonce": NONCE})
    w.duties.handle_pc()
    assert [c for c in w.to_pc() if c["tool"] == ANSWER] == []
    assert w.duties.state("briefing", JOB) is None


def test_a_pc_connected_now_or_since_the_slot_does_it_itself(w: World) -> None:
    w.online = True
    w.at(30)
    assert w.tick() == 0
    w.online = False
    w.at(-1)
    w.duties.disconnected(PC)  # was there before the slot only: does not count
    w.at(31)
    assert w.tick() == 1  # no PC since 10:00


def test_a_pc_that_was_there_after_the_slot_and_left_keeps_the_job(w: World) -> None:
    w.at(1)
    w.duties.disconnected(PC)  # it was there at 10:01: its clock delivers, also late
    w.at(20)
    assert w.tick() == 0 and w.sent == []


def test_a_session_open_when_the_core_crashed_counts_as_present(w: World) -> None:
    w.at(-10)
    w.duties.connected(PC)  # open, never closed: the core dies at 10:01
    w.at(20)
    again = Duties(w.db, w.outbox, connected=lambda d: False, clock=lambda: w.now)  # the core restarts
    assert again.pc_since(BERLIN_10)
    w.clock._duties = again  # noqa: SLF001
    assert w.tick() == 0 and w.sent == []


def test_a_question_waiting_in_the_inbox_wins_over_the_core_s_take(w: World) -> None:
    w.at(0)
    w.from_pc(ASK, {"kind": "briefing", "key": JOB, "nonce": NONCE})  # stored, not yet handled
    assert not w.duties.take("briefing", JOB, BERLIN_10)  # take answers the questions first
    assert w.duties.state("briefing", JOB) == "pc"


def test_a_pc_connecting_right_before_the_take_wins(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = w.duties.take

    def connect_first(kind: str, key: str, due: datetime) -> bool:
        w.duties.connected(PC)
        return real(kind, key, due)

    monkeypatch.setattr(w.duties, "take", connect_first)
    w.at(10)
    assert w.tick() == 0 and w.sent == [] and w.duties.state("briefing", JOB) is None


def test_a_pc_report_marks_its_job_done_but_never_overrides_the_core(w: World) -> None:
    w.at(0)
    w.ask()
    w.from_pc(TOOL, {"kind": "briefing", "key": JOB})
    assert w.duties.state("briefing", JOB) == "pc_done"
    other = "abend:2026-10-20"
    w.duties._set("briefing", other, "core", "sent")  # noqa: SLF001
    w.from_pc(TOOL, {"kind": "briefing", "key": other})
    assert w.duties.state("briefing", other) == "sent"


def test_the_not_aus_holds_it_until_lifted_within_the_window(w: World) -> None:
    w.kill.trigger("test")
    w.at(30)
    assert w.tick() == 0
    w.kill.clear("noah")
    assert w.tick() == 1


def test_a_stop_between_take_and_send_sends_nothing(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = w.duties.take

    def stop_after(kind: str, key: str, due: datetime) -> bool:
        taken = real(kind, key, due)
        w.kill.trigger("test")
        return taken

    monkeypatch.setattr(w.duties, "take", stop_after)
    w.at(10)
    assert w.tick() == 0 and w.sent == []


def test_a_failed_send_is_retried_after_the_claim_ran_out(w: World) -> None:
    w.fail = True
    w.at(10)
    assert w.tick() == 0
    w.fail = False
    assert w.tick() == 0  # the claim still holds (another round may be sending)
    w.at(13)
    assert w.tick() == 1 and len(w.sent) == 1


def test_a_job_the_core_took_stays_the_core_s_when_a_pc_comes_later(w: World) -> None:
    w.fail = True
    w.at(10)
    assert w.tick() == 0 and w.duties.state("briefing", JOB) == "taken"
    w.online = True
    assert w.ask() == "core"  # the PC hears it is the core's
    w.fail = False
    w.at(13)
    assert w.tick() == 1


def test_a_pc_that_connects_while_the_briefing_is_built_takes_over(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = w.clock.build

    def slow(slot: Slot, *, late: bool) -> Any:
        w.online = True
        return real(slot, late=late)

    monkeypatch.setattr(w.clock, "build", slow)
    w.at(10)
    assert w.tick() == 0 and w.sent == []


def test_the_window_is_checked_again_right_before_sending(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    real = w.clock.build

    def slow(slot: Slot, *, late: bool) -> Any:
        w.at(121)  # building (news) took until after the window
        return real(slot, late=late)

    monkeypatch.setattr(w.clock, "build", slow)
    w.at(119)
    assert w.tick() == 0 and w.sent == [] and w.duties.state("briefing", JOB) is None


@pytest.mark.parametrize("how", ["taken", "never_built"])
def test_the_core_s_briefing_that_never_went_out_is_reported_once(
    w: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    if how == "taken":
        w.fail = True
    else:

        def broken(slot: Slot, *, late: bool) -> Any:
            raise RuntimeError("kaputt")

        monkeypatch.setattr(w.clock, "build", broken)
    w.at(10)
    w.tick()
    w.fail = False
    w.at(125)  # the window is over
    w.tick()
    assert len(w.sent) == 1 and "Nicht zugestellt" in w.sent[0] and "20.10. 10:00" in w.sent[0]
    assert w.duties.state("briefing", JOB) == "missed"
    w.tick()
    assert len(w.sent) == 1  # said once


def test_no_notice_for_slots_before_the_system_ever_started(tmp_path: Path) -> None:
    w = World(tmp_path, started=BERLIN_10 + timedelta(hours=3))  # first start 13:00: 10:00 was never its job
    w.at(3 * 60)
    w.tick()
    assert w.sent == []


def test_after_the_catch_up_window_nothing_new_is_sent(w: World) -> None:
    w.at(1)
    w.duties.disconnected(PC)  # a PC was there: its job
    w.at(121)
    assert w.tick() == 0 and w.sent == []


def test_late_briefings_say_so(w: World) -> None:
    w.at(45)
    w.tick()
    assert "verspätet" in w.sent[0]


def test_the_core_wires_it_only_with_a_bot(tmp_path: Path) -> None:
    from ace_core.serve import build

    async def nobody(ip: str | None) -> str | None:
        return None

    plain = build(tmp_path / "a", nobody)
    assert plain.briefings is None and plain.duties is not None
    with_bot = build(tmp_path / "b", nobody, telegram_token="123:abc")
    assert with_bot.briefings is not None


def test_a_long_outage_ends_in_one_message_for_all_missed_briefings(w: World) -> None:
    w.fail = True  # Telegram down for three days
    for day in range(3):
        w.at(day * 24 * 60 + 10)
        w.tick()
    w.fail = False
    w.at(3 * 24 * 60)
    w.tick()
    notices = [t for t in w.sent if "Nicht zugestellt" in t]
    assert len(notices) == 1
    assert all(d in notices[0] for d in ("20.10.", "21.10.", "22.10."))
    w.tick()
    assert len([t for t in w.sent if "Nicht zugestellt" in t]) == 1


def test_a_pc_question_right_before_the_notice_keeps_the_slot_the_pc_s(w: World) -> None:
    w.at(125)  # never taken, no PC so far — but the PC asks now (clocks slightly apart)
    w.from_pc(ASK, {"kind": "briefing", "key": JOB, "nonce": NONCE})
    w.tick()
    assert w.sent == [] and w.duties.state("briefing", JOB) == "pc"


@pytest.mark.parametrize("cause", ["telegram", "not_aus"])
def test_every_missed_briefing_of_a_long_outage_is_named_once(w: World, cause: str) -> None:
    """Codex r6: also after more than a week (core, Telegram or the Not-Aus away the whole time)."""
    if cause == "telegram":
        w.fail = True
        for day in range(12):
            w.at(day * 24 * 60 + 10)
            w.tick()
        w.fail = False
    else:
        w.kill.trigger("test")
        w.at(11 * 24 * 60 + 10)
        w.tick()
        w.kill.clear("noah")
    w.at(12 * 24 * 60)
    w.tick()
    notices = [t for t in w.sent if "Nicht zugestellt" in t]
    assert len(notices) == 1 and "20.10." in notices[0] and "und 2 weitere" in notices[0]
    w.tick()
    assert len([t for t in w.sent if "Nicht zugestellt" in t]) == 1


def test_a_core_started_after_the_slot_still_delivers_it_in_its_window(tmp_path: Path) -> None:
    """Codex r7: the core's very first start at 10:01, PC off — the 10:00 briefing still comes."""
    w = World(tmp_path, started=BERLIN_10 + timedelta(minutes=1))
    w.at(GRACE.total_seconds() / 60)
    assert w.tick() == 1 and "Morgen-Briefing" in w.sent[0]


# --- reconciling: the core wins, the PC hears the conflict (PLAN §13, plan-audit 1.67) ----------------------


def _conflicts(w: World) -> list[dict[str, Any]]:
    return [c["args"] for c in w.to_pc() if c["tool"] == CONFLICT]


def test_a_briefing_the_pc_delivered_while_cut_off_is_a_conflict_the_core_wins(w: World) -> None:
    """The PC could not reach the core and delivered after its wait — the core, seeing no PC, sent it too."""
    w.at(GRACE.total_seconds() / 60)
    assert w.tick() == 1  # the core sent it
    w.from_pc(TOOL, {"kind": "briefing", "key": JOB})  # the PC's report arrives once it is back
    w.duties.handle_pc()
    assert w.duties.state("briefing", JOB) == "sent"  # the core's record stands
    assert _conflicts(w) == [{"kind": "briefing", "key": JOB, "core_state": "sent"}]
    w.from_pc(TOOL, {"kind": "briefing", "key": JOB})  # a resent report
    w.duties.handle_pc()
    assert len(_conflicts(w)) == 1 and len(w.duties.conflicts()) == 1  # told once


@pytest.mark.parametrize("state", ["taken", "sending", "missed"])
def test_every_state_of_the_core_s_own_job_counts_as_a_conflict(w: World, state: str) -> None:
    w.duties._set("briefing", JOB, "core", state)  # noqa: SLF001
    w.from_pc(TOOL, {"kind": "briefing", "key": JOB})
    w.duties.handle_pc()
    assert w.duties.state("briefing", JOB) == state
    assert _conflicts(w) == [{"kind": "briefing", "key": JOB, "core_state": state}]


def test_the_pc_s_own_job_is_no_conflict(w: World) -> None:
    w.at(0)
    assert w.ask() == "pc"
    w.from_pc(TOOL, {"kind": "briefing", "key": JOB})
    w.duties.handle_pc()
    assert w.duties.state("briefing", JOB) == "pc_done" and _conflicts(w) == []
    assert w.duties.conflicts() == []


def test_a_revoked_pc_hears_no_conflict_but_it_is_written_down(w: World) -> None:
    w.duties._set("briefing", JOB, "core", "sent")  # noqa: SLF001
    w.from_pc(TOOL, {"kind": "briefing", "key": JOB})
    DeviceRegistry(w.db).revoke(PC)
    w.duties.handle_pc()
    assert _conflicts(w) == [] and len(w.duties.conflicts()) == 1


def test_a_crash_before_the_conflict_is_written_down_only_tells_it_again(w: World) -> None:
    """The message goes into the durable outbox first: a crash before the row means a second message (the PC
    keeps it once), never none."""
    w.duties._set("briefing", JOB, "core", "sent")  # noqa: SLF001
    w.from_pc(TOOL, {"kind": "briefing", "key": JOB})
    w.duties.handle_pc()
    with w.db.transaction() as conn:  # as if the core died between the outbox and the row
        conn.execute("DELETE FROM duties_conflicts")
    w.from_pc(TOOL, {"kind": "briefing", "key": JOB})
    w.duties.handle_pc()
    assert len(_conflicts(w)) == 2 and len(w.duties.conflicts()) == 1
