"""M5d (upgrade 2026-10-19 „Stimm-Erinnerungen auf den Server spiegeln“): a reminder Noah set on the PC by
voice comes by Telegram from the core while the PC is off — the PC mirrors its pending entries, the core keeps
the newest list, and the same rule as the briefings decides who announces (the PC asks first; the core only
when no PC was there since the entry's time). Nothing twice, nothing silently lost."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.briefing import BriefingLog, ScheduleConfig, Slot
from ace_core.duties import ASK, TOOL, Duties
from ace_core.serve import CoreInbox
from ace_core.server_briefing import SERVER_NOTE, ServerBriefings
from ace_core.server_reminders import (
    GRACE,
    LATE,
    PC_RECLAIM,
    RETRY,
    PcReminders,
    ServerReminders,
    mirror_args,
)
from ace_core.server_reminders import (
    SERVER_NOTE as REMINDER_NOTE,
)
from ace_core.server_reminders import TOOL as MIRROR
from ace_core.telegram_answers import FROM_PC_TOO, TelegramAnswers
from ace_kernel.calendar import Calendar, Entry
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox, make_envelope

PC = "desktop-noah"
DUE = datetime(2026, 10, 20, 13, 0, tzinfo=UTC)  # 15:00 in Berlin
ID = "cal-0123456789ab"
NONCE = "0123456789abcdef0123456789abcdef"
SERIES = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def entry(entry_id: str = ID, title: str = "Gym", at: datetime = DUE, kind: str = "reminder") -> Entry:
    return Entry(id=entry_id, kind=kind, title=title, starts_at=at, remind_at=at)  # type: ignore[arg-type]


class World:
    def __init__(self, tmp: Path) -> None:
        self.now = DUE - timedelta(hours=2)
        self.db = Database()
        self.registry = DeviceRegistry(self.db)
        self.registry.enroll(self.registry.issue_enrollment(PC, "node-pc"), "node-pc")
        self.outbox = Outbox(self.db, sender="core")
        self.inbox = CoreInbox(self.db)
        self.online = False
        self.duties = Duties(self.db, self.outbox, connected=lambda d: self.online, clock=lambda: self.now)
        self.kill = KillSwitch(tmp / "STOP")
        self.store = PcReminders(self.db, self.duties.devices, killswitch=self.kill)
        self.sent: list[str] = []
        self.fail: BaseException | bool = False
        self.n = 0
        self.rev = 0  # the PC's list revision

        async def send(text: str) -> bool:
            if isinstance(self.fail, BaseException):
                raise self.fail
            if self.fail:
                return False
            self.sent.append(text)
            return True

        self.send = send
        self.clock = ServerReminders(
            self.store, self.duties, send, clock=lambda: self.now, killswitch=self.kill
        )

    def tick(self) -> int:
        return asyncio.run(self.clock.tick())

    def at(self, minutes: float) -> None:
        self.now = DUE + timedelta(minutes=minutes)

    def from_pc(self, tool: str, args: dict[str, Any], device: str = PC) -> None:
        self.n += 1
        payload = {
            "id": f"pc-{self.n}", "tool": tool, "args": args, "target": "core", "job_id": None,
            "idempotency_key": f"pc-{self.n}",
            "provenance": [{"source": "system", "ref": "pc", "ts": "2026-10-20T08:00:00.000Z"}],
        }  # fmt: skip
        envelope = make_envelope(
            kind="command", payload=payload, sender=device, recipient="core", session_id="s1", seq=self.n,
            envelope_id=f"e{self.n}",
        )  # fmt: skip
        asyncio.run(self.inbox.dispatch(device, envelope))

    def mirror(
        self,
        *entries: Entry,
        as_of: datetime | None = None,
        device: str = PC,
        rev: int | None = None,
        series: str = SERIES,
        cancelled: list[str] | None = None,
    ) -> None:
        if rev is None:
            self.rev += 1
            rev = self.rev
        args = mirror_args(list(entries), as_of or self.now, cancelled, series=series, rev=rev)
        self.from_pc(MIRROR, args, device)

    def ask(self, key: str = ID, nonce: str = NONCE) -> str:
        self.from_pc(ASK, {"kind": "erinnerung", "key": key, "nonce": nonce})
        self.duties.handle_pc()
        rows = self.db.query("SELECT payload FROM outbox WHERE recipient=? ORDER BY rowid", (PC,))
        answers = [json.loads(r["payload"])["args"] for r in rows]
        return [a for a in answers if a.get("nonce") == nonce][-1]["owner"]


@pytest.fixture
def w(tmp_path: Path) -> World:
    return World(tmp_path)


def test_pc_off_the_core_sends_a_mirrored_reminder_once_after_the_grace(w: World) -> None:
    w.mirror(entry())
    w.at(GRACE.total_seconds() / 60 - 0.5)
    assert w.tick() == 0 and w.sent == []  # the PC gets its chance first
    w.at(GRACE.total_seconds() / 60)
    assert w.tick() == 1
    assert w.sent == [f"Erinnerung: Gym.\n\n{REMINDER_NOTE}"]
    assert w.duties.state("erinnerung", ID) == "sent"
    w.at(30)
    assert w.tick() == 0 and len(w.sent) == 1  # once


def test_a_pc_connected_at_its_time_announces_it_itself(w: World) -> None:
    w.mirror(entry())
    w.online = True
    w.at(1)
    w.duties.connected(PC)
    assert w.tick() == 0 and w.sent == []  # a PC is there: its job
    w.at(10)
    w.online = False
    w.duties.disconnected(PC)
    w.at(12)
    assert w.tick() == 0 and w.sent == []  # it just left: it may still be delivering


def test_a_pc_that_came_and_went_without_delivering_hands_it_back(w: World) -> None:
    """Codex 19.19: a PC that was only briefly there and never asked must not block the reminder for ever."""
    w.mirror(entry())
    w.online = True
    w.at(1)
    w.duties.connected(PC)
    w.at(2)
    w.online = False
    w.duties.disconnected(PC)
    w.at(2 + PC_RECLAIM.total_seconds() / 60 + 1)
    assert w.tick() == 1 and len(w.sent) == 1


def test_a_pc_that_claimed_and_crashed_hands_it_back_but_a_delivered_one_stays(w: World) -> None:
    """Codex 19.20: a claim without „done“ and no PC for a while → the core tells it; „done“ → never twice."""
    w.mirror(entry(), entry(entry_id="cal-0123456789ac"))
    w.at(0)
    assert w.ask() == "pc" and w.ask(key="cal-0123456789ac", nonce="f" * 32) == "pc"
    w.from_pc(TOOL, {"kind": "erinnerung", "key": "cal-0123456789ac"})  # the second was delivered by the PC
    w.at(PC_RECLAIM.total_seconds() / 60 - 1)
    assert w.tick() == 0  # the PC may still be at it
    w.at(PC_RECLAIM.total_seconds() / 60 + 1)
    assert w.tick() == 1 and len(w.sent) == 1  # only the undelivered one
    assert (
        w.duties.state("erinnerung", ID) == "sent"
        and w.duties.state("erinnerung", "cal-0123456789ac") == "pc_done"
    )


def test_the_pc_asks_first_and_then_owns_it(w: World) -> None:
    w.mirror(entry())
    w.at(0)
    w.online = True  # the PC stays: its job, however long it takes
    w.duties.connected(PC)
    assert w.ask() == "pc"
    w.at(30)
    assert w.tick() == 0 and w.sent == []


def test_a_pc_that_comes_back_after_the_core_sent_it_hears_core(w: World) -> None:
    w.mirror(entry())
    w.at(5)
    assert w.tick() == 1
    assert w.ask() == "core"  # the PC must not say it again
    w.from_pc(TOOL, {"kind": "erinnerung", "key": ID})  # a stray report never takes it from the core
    w.duties.handle_pc()
    assert w.duties.state("erinnerung", ID) == "sent"


def test_a_newer_list_wins_and_an_older_one_arriving_late_is_ignored(w: World) -> None:
    w.mirror(entry(), rev=1)
    w.mirror(rev=3)
    w.mirror(entry(), rev=2)  # an old list, delivered late
    w.mirror(entry(), rev=3)  # the same revision again: ignored
    w.at(10)
    assert w.tick() == 0 and w.sent == []


def test_the_order_is_the_pc_s_revision_never_its_clock(w: World) -> None:
    w.mirror(as_of=w.now, rev=1)
    w.mirror(entry(), as_of=w.now - timedelta(hours=1), rev=2)  # the PC's clock was set back
    w.store.handle()
    assert [e.id for e in w.store.due(DUE)] == [ID]
    w.mirror(rev=1, series="b" * 32)  # the PC's database was reset: a new series starts afresh
    w.store.handle()
    assert w.store.due(DUE) == []
    w.mirror(entry(), rev=9)  # a late list of the old series: never back to it …
    w.mirror(rev=10, cancelled=["cal-eeeeeeeeeeee"])  # … but its cancellations still count
    w.store.handle()
    assert w.store.due(DUE) == [] and w.store.cancelled("cal-eeeeeeeeeeee")


def test_a_list_without_series_or_revision_is_dropped(w: World) -> None:
    w.mirror(entry())
    args = mirror_args([], w.now, series=SERIES, rev=99)
    for broken in (
        {**args, "series": "kurz"},
        {**args, "rev": "99"},
        {**args, "rev": 0},
        {**args, "rev": True},
    ):
        w.from_pc(MIRROR, broken)
    w.store.handle()
    assert [e.id for e in w.store.due(DUE)] == [ID]


def test_a_broken_list_or_entry_never_replaces_a_good_one(w: World) -> None:
    w.mirror(entry())
    w.from_pc(MIRROR, {"as_of": "2026-10-20T11:00:00", "entries": []})  # no zone: dropped
    w.from_pc(MIRROR, {"as_of": "kaputt", "entries": []})
    w.from_pc(MIRROR, {"entries": "nein"})
    w.store.handle()
    assert [e.id for e in w.store.due(DUE)] == [ID]
    bad = mirror_args([entry()], w.now + timedelta(minutes=1), series=SERIES, rev=50)
    bad["entries"] += [
        {**bad["entries"][0], "id": "../etc"},
        {**bad["entries"][0], "id": "cal-aaaaaaaaaaaa", "remind_at": "2026-10-20T13:00:00"},
        {**bad["entries"][0], "id": "cal-bbbbbbbbbbbb", "kind": "shell"},
        {**bad["entries"][0], "id": "cal-cccccccccccc", "title": "x" * 301},
        {**bad["entries"][0], "id": "cal-dddddddddddd", "title": "   "},
    ]
    w.from_pc(MIRROR, bad)
    w.store.handle()
    assert [e.id for e in w.store.due(DUE)] == [ID]  # only the good entry of the newer list


def test_only_enrolled_devices_count(w: World) -> None:
    w.mirror(entry(), device="stranger")
    w.store.handle()
    assert w.store.due(DUE + timedelta(hours=1)) == []
    w.mirror(entry())
    w.store.handle()
    w.registry.revoke(PC)
    assert w.store.due(DUE + timedelta(hours=1)) == [] and w.store.as_of() is None


def test_nothing_during_a_not_aus_and_it_comes_afterwards(w: World) -> None:
    w.mirror(entry())
    w.kill.trigger("Not-Aus")
    w.at(5)
    assert w.tick() == 0 and w.sent == []
    w.kill.clear("noah")
    w.at(6)
    assert w.tick() == 1 and w.sent[0].startswith("Erinnerung: Gym.")


def test_a_failed_send_is_tried_again_after_the_pause(w: World) -> None:
    w.mirror(entry())
    w.fail = ConnectionError("Telegram weg")
    w.at(2)
    assert w.tick() == 0 and w.duties.state("erinnerung", ID) == "taken"
    w.fail = False
    w.at(2 + RETRY.total_seconds() / 60 - 0.5)
    assert w.tick() == 0  # not before the pause
    w.at(2 + RETRY.total_seconds() / 60)
    assert w.tick() == 1 and len(w.sent) == 1


def test_late_ones_say_so_and_timers_fire_too(w: World) -> None:
    w.mirror(entry(), entry("cal-ffffffffffff", "Timer", kind="timer"))
    w.at(LATE.total_seconds() / 60 + 1)
    assert w.tick() == 2
    assert sorted(t.split("\n")[0] for t in w.sent) == [
        "Dein Timer ist abgelaufen.",
        "Verspätete Erinnerung: Gym.",
    ]


def test_the_agenda_on_the_phone_names_the_pc_entries_with_their_time(w: World, tmp_path: Path) -> None:
    calendar = Calendar(w.db)
    calendar.add_reminder("Zahnarzt", DUE + timedelta(hours=2))
    answers = TelegramAnswers(calendar, killswitch=w.kill, clock=lambda: w.now)
    assert answers.own("Was steht heute an?", pc_known=True).text.endswith(FROM_PC_TOO)  # type: ignore[union-attr]
    w.mirror(entry())
    w.store.handle()
    answers = TelegramAnswers(calendar, killswitch=w.kill, clock=lambda: w.now, mirror=w.store)
    own = answers.own("Was steht heute an?", pc_known=True)
    assert own is not None
    assert own.text == "Heute: 15:00 Gym, 17:00 Zahnarzt. (Einträge vom PC: Stand heute 13:00.)"
    assert [e["title"] for e in own.agenda["entries"]] == ["Zahnarzt"]  # type: ignore[index]  # the PC adds its own


def test_the_server_briefing_lists_the_pc_entries(w: World) -> None:
    w.mirror(entry())
    w.store.handle()
    schedule = ScheduleConfig(slots=(Slot("morgen", time(10, 0)),), catch_up=timedelta(minutes=120))
    briefings = ServerBriefings(
        schedule, BriefingLog(w.db), w.duties, Calendar(w.db), w.send, clock=lambda: w.now,
        killswitch=w.kill, mirror=w.store,
    )  # fmt: skip
    w.now = datetime(2026, 10, 20, 8, 5, tzinfo=UTC)
    assert asyncio.run(briefings.tick()) == 1
    assert "Gym" in w.sent[0] and SERVER_NOTE not in w.sent[0]
    assert w.sent[0].endswith("(Vom Server — der PC ist aus. Deine Einträge vom PC: Stand heute 13:00.)")


def test_the_same_entry_from_two_lists_is_announced_once(w: World) -> None:
    w.registry.enroll(w.registry.issue_enrollment("laptop", "node-laptop"), "node-laptop")
    w.mirror(entry())
    w.mirror(entry(), device="laptop")
    w.at(5)
    assert w.tick() == 1 and len(w.sent) == 1


def test_a_failed_send_survives_the_pc_coming_back_and_mirroring_it_no_more(w: World) -> None:
    w.mirror(entry())
    w.fail = ConnectionError("Telegram weg")
    w.at(2)
    assert w.tick() == 0 and w.duties.state("erinnerung", ID) == "taken"
    assert w.ask() == "core"  # the PC comes back: it must not say it — so it marks it done locally …
    w.mirror(as_of=w.now + timedelta(minutes=1))  # … and mirrors it no more
    w.fail = False
    w.at(2 + RETRY.total_seconds() / 60)
    assert w.tick() == 1 and w.sent[0].startswith("Erinnerung: Gym.")  # the core kept its own copy


def test_a_cancellation_stops_even_a_retry_the_core_already_took(w: World) -> None:
    w.mirror(entry())
    w.fail = ConnectionError("Telegram weg")
    w.at(2)
    assert w.tick() == 0
    w.fail = False
    w.mirror(cancelled=[ID])
    w.at(10)
    assert w.tick() == 0 and w.sent == []
    assert w.duties.state("erinnerung", ID) == "missed"


def test_a_cancellation_that_comes_while_the_core_takes_it_holds_the_send(w: World) -> None:
    w.mirror(entry())
    w.store.handle()
    take = w.duties.take

    def take_then_cancel(*args: Any) -> bool:
        taken = take(*args)
        w.mirror(cancelled=[ID])
        w.store.handle()  # the PC's list arrives in this very moment (serve.py's fresh())
        return taken

    w.duties.take = take_then_cancel  # type: ignore[method-assign]
    w.at(5)
    assert w.tick() == 0 and w.sent == []


def test_during_a_not_aus_nothing_is_taken_in_or_taken(w: World) -> None:
    w.kill.trigger("Not-Aus")
    w.mirror(entry())
    assert w.store.handle() == 0 and w.store.due(DUE) == []  # the list waits in the inbox
    w.at(5)
    assert w.tick() == 0 and w.duties.state("erinnerung", ID) is None
    w.kill.clear("noah")
    w.at(6)
    assert w.tick() == 1


def test_the_calendar_refuses_more_than_it_can_mirror() -> None:
    from ace_kernel.calendar import MAX_PENDING

    calendar = Calendar(Database())
    for i in range(MAX_PENDING):
        calendar.add_reminder(f"R{i}", DUE + timedelta(minutes=i))
    with pytest.raises(ValueError, match="Zu viele offene Erinnerungen"):
        calendar.add_timer(5)
    calendar.add_event("Party", DUE)  # an event without a reminder announces nothing: still fine
    first = calendar.pending()[0]
    calendar.cancel(first.id)
    calendar.add_reminder("Neu", DUE)  # one place free again
    args = mirror_args(calendar.pending(), DUE)
    assert len(args["entries"]) == MAX_PENDING and len(json.dumps(args).encode()) < 500_000  # one message


def test_a_revoked_pc_s_retry_never_goes_out(w: World) -> None:
    w.mirror(entry())
    w.fail = ConnectionError("Telegram weg")
    w.at(2)
    assert w.tick() == 0 and w.duties.state("erinnerung", ID) == "taken"
    w.registry.revoke(PC)
    w.fail = False
    w.at(10)
    assert w.tick() == 0 and w.sent == []


def test_a_stop_while_the_copy_is_written_takes_nothing(w: World) -> None:
    w.mirror(entry())
    own = w.store.own

    def own_then_stop(e: Entry) -> bool:
        kept = own(e)
        w.kill.trigger("Not-Aus")
        return kept

    w.store.own = own_then_stop  # type: ignore[method-assign]
    w.at(5)
    assert w.tick() == 0 and w.sent == [] and w.duties.state("erinnerung", ID) is None


def test_a_stop_between_two_lists_leaves_the_second_in_the_inbox(w: World) -> None:
    w.mirror(entry())
    w.mirror(as_of=w.now + timedelta(minutes=1))
    write = w.store._write

    def write_then_stop(*args: Any) -> None:
        write(*args)
        w.kill.trigger("Not-Aus")

    w.store._write = write_then_stop  # type: ignore[method-assign]
    assert w.store.handle() == 1  # the first went in; the second waits for the stop to be lifted
    w.store._write = write  # type: ignore[method-assign]
    assert [e.id for e in w.store.due(DUE)] == [ID]
    w.kill.clear("noah")
    assert w.store.handle() == 1 and w.store.due(DUE) == []


def test_a_pc_revoked_while_the_core_takes_it_gets_nothing_sent(w: World) -> None:
    w.mirror(entry())
    take = w.duties.take

    def take_then_revoke(*args: Any) -> bool:
        taken = take(*args)
        w.registry.revoke(PC)
        return taken

    w.duties.take = take_then_revoke  # type: ignore[method-assign]
    w.at(5)
    assert w.tick() == 0 and w.sent == []


def test_a_huge_revision_is_used_up_and_the_next_message_still_counts(w: World) -> None:
    w.mirror(entry(), rev=2**63)
    w.mirror(rev=2**53 + 1)
    w.mirror(cancelled=[ID])
    assert w.store.handle() == 3  # none of them blocks the inbox
    assert w.store.cancelled(ID) and w.store.due(DUE) == []


def test_after_a_pc_reset_the_new_series_counts_whatever_the_clock_says(w: World) -> None:
    w.mirror(as_of=w.now, rev=7, series="a" * 32)
    # the PC's database was reset AND its clock is behind: the new series still replaces the old one at once
    w.mirror(entry(), as_of=w.now - timedelta(minutes=1), rev=1, series="b" * 32)
    w.mirror(entry(), as_of=w.now - timedelta(seconds=30), rev=2, series="b" * 32)  # and keeps counting
    w.store.handle()
    assert [e.id for e in w.store.due(DUE)] == [ID]
    w.at(5)
    assert w.tick() == 1 and w.sent[0].startswith("Erinnerung: Gym.")  # delivered while the PC is off
    w.mirror(as_of=w.now + timedelta(hours=1), rev=8, series="a" * 32)  # the old series again: never
    w.mirror(rev=3, series="b" * 32, cancelled=[])
    w.store.handle()
    assert w.store.due(DUE) == []  # B's newest list (empty) counts, A's was ignored


def test_a_stop_before_the_copy_is_written_copies_nothing(w: World) -> None:
    w.mirror(entry())
    w.store.handle()
    w.kill.trigger("Not-Aus")
    assert w.store.own(entry()) is False
    assert w.db.query("SELECT COUNT(*) AS n FROM pc_reminders_owned")[0]["n"] == 0


def test_a_cancellation_during_the_last_check_still_holds_the_send(w: World) -> None:
    w.mirror(entry())
    owned = w.store.owned

    def owned_then_cancel(ids: list[str]) -> list[Entry]:
        found = owned(ids)
        w.mirror(cancelled=[ID])
        w.store.handle()  # the PC's cancellation arrives in this very moment
        return found

    w.store.owned = owned_then_cancel  # type: ignore[method-assign]
    w.at(5)
    assert w.tick() == 0 and w.sent == []


def test_the_send_is_under_way_only_after_one_atomic_look_at_the_cancellations(w: World) -> None:
    w.mirror(entry())
    cancelled = w.store.cancelled

    def read_then_cancel(entry_id: str) -> bool:
        seen = cancelled(entry_id)  # the old answer …
        w.mirror(cancelled=[ID])
        w.store.handle()  # … and the cancellation committed right after it
        return seen

    w.store.cancelled = read_then_cancel  # type: ignore[method-assign]
    w.at(5)
    assert w.tick() == 0 and w.sent == []  # the decision is ``begin_send``'s, in one transaction


def test_a_cancellation_after_the_send_got_under_way_cannot_stop_it(w: World) -> None:
    w.mirror(entry())
    begin = w.store.begin_send

    def begin_then_cancel(entry_id: str) -> bool:
        started = begin(entry_id)
        w.mirror(cancelled=[ID])
        w.store.handle()
        return started

    w.store.begin_send = begin_then_cancel  # type: ignore[method-assign]
    w.at(5)
    assert w.tick() == 1  # the documented residual: it was already on its way


def test_a_revocation_right_after_the_last_owned_check_still_holds_the_send(w: World) -> None:
    w.mirror(entry())
    owned = w.store.owned
    calls = {"n": 0}

    def owned_then_revoke(ids: list[str]) -> list[Entry]:
        found = owned(ids)  # the (soon stale) answer …
        calls["n"] += 1
        if calls["n"] == 2:  # the final check right before the send (the first is the tick's candidates)
            w.registry.revoke(PC)  # … and the revocation committed right after it
        return found

    w.store.owned = owned_then_revoke  # type: ignore[method-assign]
    w.at(5)
    assert w.tick() == 0 and w.sent == []
    assert calls["n"] == 2


def test_a_stop_before_the_send_marker_is_written_marks_nothing(w: World) -> None:
    w.mirror(entry())
    w.store.handle()
    assert w.store.own(entry())
    w.kill.trigger("Not-Aus")
    assert w.store.begin_send(ID) is False
    assert w.db.query("SELECT COUNT(*) AS n FROM pc_reminders_sending")[0]["n"] == 0


def test_the_worst_full_list_fits_into_one_link_message() -> None:
    from ace_core.server_reminders import MAX_ENTRIES, MAX_TITLE, clean_title
    from ace_protocol import dump_json

    worst = "\U0001d11e" * MAX_TITLE  # 4 bytes each in UTF-8, the most a kept character can take
    entries = [entry(f"cal-{i:012x}", worst) for i in range(MAX_ENTRIES)]
    cancelled = [f"cal-{i + 10_000:012x}" for i in range(MAX_ENTRIES)]
    args = mirror_args(entries, DUE, cancelled, series=SERIES, rev=2**53)
    payload = {
        "id": "pc-" + "f" * 32, "tool": MIRROR, "args": args, "target": "core", "job_id": None,
        "idempotency_key": "pc-" + "f" * 32,
        "provenance": [{"source": "system", "ref": "pc", "ts": "2026-10-20T08:00:00.000Z"}],
    }  # fmt: skip
    envelope = make_envelope(
        kind="command", payload=payload, sender=PC, recipient="core", session_id="s" * 36, seq=2**31
    )
    assert len(dump_json(envelope).encode("utf-8")) < 1_000_000  # the link's max_msg_size
    # control characters (6 bytes each as \\uXXXX) never get that far
    assert clean_title("Gym\x00\x07\u200b\tum\n15") == "Gym um 15"


def test_after_a_core_restart_the_owned_retry_goes_out_exactly_once(w: World) -> None:
    w.mirror(entry())
    w.fail = ConnectionError("Telegram weg")
    w.at(2)
    assert w.tick() == 0
    w.mirror()  # the PC heard „core“ and mirrors it no more
    # the core restarts: new objects on the same database
    w.duties = Duties(w.db, w.outbox, connected=lambda d: w.online, clock=lambda: w.now)
    w.store = PcReminders(w.db, w.duties.devices, killswitch=w.kill)
    w.clock = ServerReminders(w.store, w.duties, w.send, clock=lambda: w.now, killswitch=w.kill)
    w.fail = False
    w.at(3)
    assert w.tick() == 1 and w.sent[0].startswith("Erinnerung: Gym.")
    w.at(30)
    assert w.tick() == 0 and len(w.sent) == 1


def test_a_partly_broken_list_keeps_the_last_good_one(w: World) -> None:
    """Codex 19.22: one unreadable entry must not drop the good ones of the list before."""
    w.mirror(entry())
    w.store.handle()
    args = mirror_args([entry(), entry(entry_id="cal-0123456789ac")], w.now, series=SERIES, rev=w.rev + 1)
    args["entries"][1]["remind_at"] = "kaputt"
    w.from_pc(MIRROR, args)
    w.store.handle()
    assert [e.id for e in w.store.due(DUE)] == [ID]


def test_a_reminder_moved_later_after_a_failed_send_waits_for_its_new_time(w: World) -> None:
    """Codex 19.23: the core's copy follows the PC's newer list; a retry never goes out at the old time."""
    w.mirror(entry())
    w.at(2)
    w.fail = True
    assert w.tick() == 0 and w.duties.state("erinnerung", ID) == "taken"
    w.fail = False
    w.mirror(entry(title="Gym später", at=DUE + timedelta(hours=1)))
    w.at(2 + RETRY.total_seconds() / 60 + 1)
    assert w.tick() == 0 and w.sent == []  # not before its new time
    w.at(61 + GRACE.total_seconds() / 60)
    assert w.tick() == 1 and "Gym später" in w.sent[0]


def test_a_reminder_moved_during_a_failed_send_takes_the_new_time(w: World) -> None:
    """Codex 19.23 r2: a newer list taken in while the send was under way still moves the core's copy."""
    w.mirror(entry())
    w.at(2)
    w.mirror(entry(title="Gym später", at=DUE + timedelta(hours=1)))  # waits in the inbox …

    async def moved_meanwhile(text: str) -> bool:
        w.store.handle()  # … and is taken in while the send is under way
        return False

    w.clock._send = moved_meanwhile  # noqa: SLF001
    assert w.tick() == 0
    w.clock._send = w.send  # noqa: SLF001
    w.at(2 + RETRY.total_seconds() / 60 + 1)
    assert w.tick() == 0 and w.sent == []  # not at the old time
    w.at(61 + GRACE.total_seconds() / 60)
    assert w.tick() == 1 and "Gym später" in w.sent[0]
