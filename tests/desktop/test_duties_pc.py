"""M5d: the PC's half of „who delivers the briefing“ — it asks the core first, delivers only on „pc“, never on
„core“, and on its own when the core cannot be reached (in time for the window); reports what it delivered."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from datetime import time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from ace_core.briefing import Briefing, BriefingLog, ScheduleConfig, Slot
from ace_desktop import core_link, services
from ace_desktop.duties_pc import ASK_WAIT_S, MARGIN_S, PcDuties
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox, make_envelope
from ace_protocol import dump_json, parse_envelope

BERLIN = ZoneInfo("Europe/Berlin")
SCHEDULE = ScheduleConfig(slots=(Slot("morgen", clock_time(10, 0)),), tz=BERLIN)
JOB = "morgen:2026-10-20"


class FakeLink:
    def __init__(self, db: Database) -> None:
        self.outbox = Outbox(db, sender="desktop-noah")


def _to_core(db: Database) -> list[dict]:
    return [json.loads(r["payload"]) for r in db.query("SELECT payload FROM outbox WHERE recipient='core'")]


def _answer(args: dict) -> object:
    payload = {"id": "duty-1", "tool": "duty.answer", "args": args, "target": "desktop", "job_id": None,
               "idempotency_key": "duty-1",
               "provenance": [{"source": "system", "ref": "core", "ts": "2026-10-20T08:05:00.000Z"}],
               }  # fmt: skip
    raw = make_envelope(kind="command", payload=payload, sender="core", recipient="desktop-noah",
                        session_id="s1", seq=1)  # fmt: skip
    return parse_envelope(dump_json(raw))


def _linked(tmp_path: Path, now: list[float]) -> tuple[Database, PcDuties]:
    db = Database(tmp_path / "pc.db")
    duties = PcDuties(db, monotonic=lambda: now[0])
    duties.attach(FakeLink(db))
    return db, duties


def test_without_a_core_the_pc_just_delivers(tmp_path: Path) -> None:
    duties = PcDuties(Database(tmp_path / "pc.db"))
    assert duties.permit("briefing", JOB, 3600) is True
    duties.report("briefing", JOB)  # nobody to tell


def test_the_pc_asks_once_and_waits_for_the_answer(tmp_path: Path) -> None:
    now = [0.0]
    db, duties = _linked(tmp_path, now)
    assert duties.permit("briefing", JOB, 3600) is None
    assert duties.permit("briefing", JOB, 3600) is None  # asked again next round: no second question
    asks = [c for c in _to_core(db) if c["tool"] == "duty.ask"]
    assert len(asks) == 1 and asks[0]["args"]["kind"] == "briefing" and asks[0]["args"]["key"] == JOB
    nonce = asks[0]["args"]["nonce"]
    duties.from_core("duty.answer", {"kind": "briefing", "key": JOB, "nonce": nonce, "owner": "pc"})
    assert duties.permit("briefing", JOB, 3600) is True


def test_core_means_never_here_and_counts_as_delivered(tmp_path: Path) -> None:
    now = [0.0]
    db, duties = _linked(tmp_path, now)
    duties.permit("briefing", JOB, 3600)
    nonce = _to_core(db)[0]["args"]["nonce"]
    inbox = core_link.DesktopInbox(db, duties=duties)
    asyncio.run(inbox.dispatch(_answer({"kind": "briefing", "key": JOB, "nonce": nonce, "owner": "core"})))
    assert inbox.pending() == []  # handled at once, never stored as a task
    assert duties.permit("briefing", JOB, 3600) is False
    assert BriefingLog(db).status("morgen", "2026-10-20") == "delivered"


def test_only_an_answer_to_our_own_question_counts(tmp_path: Path) -> None:
    now = [0.0]
    db, duties = _linked(tmp_path, now)
    duties.permit("briefing", JOB, 3600)
    other = "f" * 32  # e.g. left over from an earlier question
    duties.from_core("duty.answer", {"kind": "briefing", "key": JOB, "nonce": other, "owner": "core"})
    duties.from_core("duty.answer", {"kind": "briefing", "key": JOB, "nonce": "kaputt", "owner": "pc"})
    assert duties.permit("briefing", JOB, 3600) is None
    assert BriefingLog(db).status("morgen", "2026-10-20") is None


def test_a_core_that_never_answers_does_not_cost_the_briefing(tmp_path: Path) -> None:
    now = [0.0]
    _, duties = _linked(tmp_path, now)
    assert duties.permit("briefing", JOB, 3600) is None
    now[0] = ASK_WAIT_S
    assert duties.permit("briefing", JOB, 3600) is True


def test_the_wait_never_eats_the_rest_of_the_window(tmp_path: Path) -> None:
    now = [0.0]
    _, duties = _linked(tmp_path, now)
    left = MARGIN_S + 30  # 11:58:30 for a window ending at 12:00
    assert duties.permit("briefing", JOB, left) is None
    now[0] = 30
    assert duties.permit("briefing", JOB, left - 30) is True  # delivers with a minute to spare


def test_the_pc_reports_a_delivered_briefing(tmp_path: Path) -> None:
    db, duties = _linked(tmp_path, [0.0])
    duties.report("briefing", JOB)
    duties.report("briefing", "bad key with spaces")  # never sent
    assert [(c["tool"], c["args"]) for c in _to_core(db)] == [("duty.done", {"kind": "briefing", "key": JOB})]


def _clock(tmp_path: Path, reported: list[tuple[str, str]], permit: object = None) -> services.BriefingClock:
    async def voice(text: str) -> None:
        return None

    def build(slot: str, late: bool) -> Briefing:
        return Briefing(spoken="x", markdown="x", telegram="x", title="t")

    return services.BriefingClock(
        build, BriefingLog(Database(tmp_path / "b.db")), SCHEDULE, [voice],
        clock=lambda: datetime(2026, 10, 20, 10, 1, tzinfo=BERLIN), killswitch=KillSwitch(),
        on_delivered=lambda slot, day: reported.append((slot, day)), permit=permit,  # type: ignore[arg-type]
    )  # fmt: skip


def test_the_briefing_clock_reports_each_delivery_once(tmp_path: Path) -> None:
    reported: list[tuple[str, str]] = []
    clock = _clock(tmp_path, reported)
    assert asyncio.run(clock.tick()) == 1
    assert asyncio.run(clock.tick()) == 0
    assert reported == [("morgen", "2026-10-20")]


def test_a_new_run_reports_today_s_deliveries_again(tmp_path: Path) -> None:
    """Crash between delivering and reporting — the next run reports it (the core ignores repeats)."""
    first: list[tuple[str, str]] = []
    assert asyncio.run(_clock(tmp_path, first).tick()) == 1
    again: list[tuple[str, str]] = []
    assert asyncio.run(_clock(tmp_path, again).tick()) == 0
    assert again == [("morgen", "2026-10-20")]


def test_the_clock_waits_for_the_core_s_answer_and_obeys_it(tmp_path: Path) -> None:
    answers: list[bool | None] = [None, None, True]
    seen: list[tuple[str, str, float]] = []

    def permit(slot: str, day: str, left: float) -> bool | None:
        seen.append((slot, day, left))
        return answers.pop(0)

    reported: list[tuple[str, str]] = []
    clock = _clock(tmp_path, reported, permit)
    assert asyncio.run(clock.tick()) == 0  # no answer: the claim is given back at once
    assert asyncio.run(clock.tick()) == 0
    assert asyncio.run(clock.tick()) == 1
    assert seen[0][:2] == ("morgen", "2026-10-20") and 7100 < seen[0][2] <= 7140  # 10:01 → window to 12:00


def test_the_clock_never_delivers_what_the_core_sent(tmp_path: Path) -> None:
    reported: list[tuple[str, str]] = []
    clock = _clock(tmp_path, reported, lambda slot, day, left: False)
    assert asyncio.run(clock.tick()) == 0
    assert asyncio.run(clock.tick()) == 0  # written down: not even asked again
    assert reported == []


def test_waiting_and_the_shrinking_window_are_counted_apart(tmp_path: Path) -> None:
    """Codex r4: 180 s left, 60 s waited → still 120 s left: keep waiting (not deliver early)."""
    now = [0.0]
    _, duties = _linked(tmp_path, now)
    assert duties.permit("briefing", JOB, 180) is None
    now[0] = 60
    assert duties.permit("briefing", JOB, 120) is None
    now[0] = 120
    assert duties.permit("briefing", JOB, 60) is True  # only the margin is left


def test_a_crash_between_asking_and_remembering_just_asks_again(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    now = [0.0]
    db, duties = _linked(tmp_path, now)
    real = db.transaction
    calls = {"n": 0}

    def crash_once():  # noqa: ANN202
        calls["n"] += 1
        if calls["n"] == 2:  # 1 = the question into the outbox, 2 = remembering it
            raise RuntimeError("Absturz")
        return real()

    monkeypatch.setattr(db, "transaction", crash_once)
    try:
        duties.permit("briefing", JOB, 3600)
    except RuntimeError:
        pass
    monkeypatch.setattr(db, "transaction", real)
    assert duties.permit("briefing", JOB, 3600) is None
    asks = [c for c in _to_core(db) if c["tool"] == "duty.ask"]
    assert len(asks) == 2  # the first question went out, the second is remembered
    duties.from_core("duty.answer", {**asks[0]["args"], "owner": "core"})  # answer to the forgotten one
    assert duties.permit("briefing", JOB, 3600) is None  # ignored: not the remembered nonce
    duties.from_core("duty.answer", {**asks[1]["args"], "owner": "core"})
    assert duties.permit("briefing", JOB, 3600) is False


def test_an_answer_that_comes_before_the_question_is_remembered_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex r5: the core answers between ``_put`` (question in the outbox) and remembering the nonce."""
    now = [0.0]
    db, duties = _linked(tmp_path, now)
    real_put = duties._put  # noqa: SLF001

    def put_and_answer_at_once(tool: str, args: dict) -> None:
        real_put(tool, args)
        if tool == "duty.ask":
            duties.from_core("duty.answer", {**args, "owner": "core"})

    monkeypatch.setattr(duties, "_put", put_and_answer_at_once)
    assert duties.permit("briefing", JOB, 3600) is False
    now[0] = ASK_WAIT_S * 2
    assert duties.permit("briefing", JOB, 3600) is False  # never falls back: the core has it
    assert BriefingLog(db).status("morgen", "2026-10-20") == "delivered"


# --- reconciling: the core's „you delivered something that was mine“ (PLAN §13, plan-audit 1.67) ------------


def _conflict(args: dict, envelope_id: str = "c1") -> object:
    payload = {"id": f"duty-{envelope_id}", "tool": "duty.conflict", "args": args, "target": "desktop",
               "job_id": None, "idempotency_key": f"duty-{envelope_id}",
               "provenance": [{"source": "system", "ref": "core", "ts": "2026-10-20T08:05:00.000Z"}],
               }  # fmt: skip
    raw = make_envelope(kind="command", payload=payload, sender="core", recipient="desktop-noah",
                        session_id="s1", seq=1, envelope_id=envelope_id)  # fmt: skip
    return parse_envelope(dump_json(raw))


def test_a_conflict_is_kept_once_and_told_once(tmp_path: Path) -> None:
    from ace_desktop.duties_pc import recent_conflicts

    db, duties = _linked(tmp_path, [0.0])
    told: list[tuple[str, dict]] = []
    duties.on_conflict.append(lambda text, data: told.append((text, data)))
    inbox = core_link.DesktopInbox(db, duties=duties)
    args = {"kind": "briefing", "key": JOB, "core_state": "sent"}
    asyncio.run(inbox.dispatch(_conflict(args, "c1")))
    asyncio.run(inbox.dispatch(_conflict(args, "c2")))  # the core told it again (crash on its side)
    assert len(told) == 1
    text, data = told[0]
    assert data == args and "Morgen-Briefing 2026-10-20" in text and "doppelt" in text
    assert len(recent_conflicts(db, datetime.now().astimezone())) == 1


def test_the_system_window_lists_conflicts_of_the_last_week(tmp_path: Path) -> None:
    from datetime import UTC, timedelta

    from ace_desktop.duties_pc import system_item

    db = Database(tmp_path / "desktop.db")
    now = datetime(2026, 10, 23, 12, 0, tzinfo=UTC)
    assert system_item(tmp_path, now)["chip"] == {"label": "0", "tone": "ok"}
    duties = PcDuties(db, clock=lambda: now - timedelta(days=8))
    duties.from_core("duty.conflict", {"kind": "makro", "key": "20261015T1230Z", "core_state": "sent"})
    assert system_item(tmp_path, now)["chip"]["label"] == "0"  # older than a week
    duties = PcDuties(db, clock=lambda: now - timedelta(hours=1))
    duties.from_core("duty.conflict", {"kind": "erinnerung", "key": "abc-1", "core_state": "missed"})
    item = system_item(tmp_path, now)
    assert item["chip"] == {"label": "1", "tone": "warn"}
    assert "nicht zugestellt" in item["detail"] and item["title"] == "Abgleich mit dem Server"


@pytest.mark.parametrize(
    "args",
    [
        {"kind": "briefing", "key": JOB, "core_state": "pc_done"},  # not a state of the core
        {"kind": "briefing", "key": JOB},
        {"kind": "alles", "key": JOB, "core_state": "sent"},
        {"kind": "briefing", "key": "bad key with spaces", "core_state": "sent"},
        {"kind": "briefing", "key": JOB, "core_state": "sent <script>"},
    ],
)
def test_a_malformed_conflict_shows_nothing(tmp_path: Path, args: dict) -> None:
    from ace_desktop.duties_pc import recent_conflicts

    db, duties = _linked(tmp_path, [0.0])
    told: list[str] = []
    duties.on_conflict.append(lambda text, data: told.append(text))
    duties.from_core("duty.conflict", args)
    assert told == [] and recent_conflicts(db, datetime.now().astimezone()) == []


def test_a_failing_hint_never_breaks_the_link(tmp_path: Path) -> None:
    from ace_desktop.duties_pc import recent_conflicts

    db, duties = _linked(tmp_path, [0.0])

    def broken(text: str, data: dict) -> None:
        raise RuntimeError("HUD weg")

    duties.on_conflict.append(broken)
    duties.from_core("duty.conflict", {"kind": "briefing", "key": JOB, "core_state": "taken"})
    assert len(recent_conflicts(db, datetime.now().astimezone())) == 1  # kept for the System window


@pytest.mark.parametrize(
    ("kind", "key", "state", "words"),
    [
        ("briefing", "abend:2026-10-20", "sent", ["Abend-Briefing 2026-10-20", "doppelt"]),
        ("makro", "20261020T1230Z", "taken", ["Makro-Warnung (20261020T1230Z)", "evtl. noch"]),
        ("briefing", "morgen:2026-10-20", "sending", ["evtl. noch"]),  # Codex: not confirmed → not „doppelt“
        ("erinnerung", "abc-1", "missed", ["„Erinnerung“", "nicht zugestellt"]),
    ],
)
def test_the_hint_names_what_happened(kind: str, key: str, state: str, words: list[str]) -> None:
    from ace_desktop.duties_pc import conflict_text

    text = conflict_text(kind, key, state)
    assert all(w in text for w in words) and text.startswith("Abgleich mit dem Server")


class BootingLink(FakeLink):
    """The link client as it starts before Tailscale: ``online`` stays False until the core answers."""

    def __init__(self, db: Database) -> None:
        super().__init__(db)
        self.online = False


def test_live_26_11_the_pc_never_gives_up_while_its_link_is_not_up_after_the_start(tmp_path: Path) -> None:
    """26.11.: Tailscale came ~2 min after Ace; after 15 s the PC told two paper results the core had sent
    by Telegram that morning. Until the link is up once, a question waits (BOOT_GRACE_S)."""
    from ace_desktop.duties_pc import BOOT_GRACE_S, REMIND_WAIT_S

    now = [0.0]
    db = Database(tmp_path / "pc.db")
    duties = PcDuties(db, monotonic=lambda: now[0])
    link = BootingLink(db)
    duties.attach(link)
    key = "paper:abc:2"
    assert duties.permit("paper", key, float("inf"), wait_s=REMIND_WAIT_S) is None
    now[0] = 120.0  # far past the 15 s: still booting, the link never came up
    assert duties.permit("paper", key, float("inf"), wait_s=REMIND_WAIT_S) is None
    # the link comes up at 4 min: the question only reaches the core now — it gets its full 15 s from here
    now[0], link.online = 240.0, True
    assert duties.permit("paper", key, float("inf"), wait_s=REMIND_WAIT_S) is None
    nonce = next(c for c in _to_core(db) if c["tool"] == "duty.ask")["args"]["nonce"]
    now[0] = 241.0
    duties.from_core("duty.answer", {"kind": "paper", "key": key, "nonce": nonce, "owner": "core"})
    assert duties.permit("paper", key, float("inf"), wait_s=REMIND_WAIT_S) is False  # sent once, by the core
    # a link that drops later is no boot any more: the normal wait applies
    link.online = False
    assert duties.permit("paper", "paper:def:1", float("inf"), wait_s=REMIND_WAIT_S) is None
    now[0] = 241.0 + REMIND_WAIT_S
    assert duties.permit("paper", "paper:def:1", float("inf"), wait_s=REMIND_WAIT_S) is True
    assert BOOT_GRACE_S >= 180


def test_the_boot_grace_ends_and_never_eats_a_window(tmp_path: Path) -> None:
    from ace_desktop.duties_pc import BOOT_GRACE_S

    now = [0.0]
    db = Database(tmp_path / "pc.db")
    duties = PcDuties(db, monotonic=lambda: now[0])
    duties.attach(BootingLink(db))
    assert duties.permit("briefing", JOB, MARGIN_S + 10) is None
    assert duties.permit("briefing", JOB, MARGIN_S) is True  # the end of the window wins over the grace
    assert duties.permit("erinnerung", "r1", float("inf"), wait_s=15.0) is None
    now[0] = BOOT_GRACE_S  # the core never came: after the grace the PC delivers (nothing is lost)
    assert duties.permit("erinnerung", "r1", float("inf"), wait_s=15.0) is True


def test_an_answer_before_the_next_poll_also_ends_the_boot(tmp_path: Path) -> None:
    """Codex 26.11.: the link comes up and the core answers before the PC asks again — a later drop is an
    outage (normal wait), not the boot."""
    from ace_desktop.duties_pc import REMIND_WAIT_S

    now = [0.0]
    db = Database(tmp_path / "pc.db")
    duties = PcDuties(db, monotonic=lambda: now[0])
    link = BootingLink(db)
    duties.attach(link)
    assert duties.permit("paper", "paper:a:2", float("inf"), wait_s=REMIND_WAIT_S) is None
    nonce = next(c for c in _to_core(db) if c["tool"] == "duty.ask")["args"]["nonce"]
    now[0] = 60.0
    duties.from_core("duty.answer", {"kind": "paper", "key": "paper:a:2", "nonce": nonce, "owner": "core"})
    assert duties.permit("paper", "paper:a:2", float("inf"), wait_s=REMIND_WAIT_S) is False  # link down again
    assert duties.permit("paper", "paper:b:1", float("inf"), wait_s=REMIND_WAIT_S) is None
    now[0] = 60.0 + REMIND_WAIT_S
    assert duties.permit("paper", "paper:b:1", float("inf"), wait_s=REMIND_WAIT_S) is True
