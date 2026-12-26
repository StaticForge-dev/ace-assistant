"""M5d Telegram on the core: relay to the PC, „gemerkt“ while it is off, the core's own
/stop /weiter /status, the PC's messages sent in order and only marked done once Telegram took them."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from ace_core.serve import CoreInbox, credential
from ace_core.telegram import TelegramError
from ace_core.telegram_relay import DECISION_PC_OFF, NO_PC, PC_OFF, TelegramRelay
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox, make_envelope

PC = "desktop-noah"


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail = False
        self.owner: int | None = 111

    async def send(self, http: Any, text: str) -> bool:
        if self.fail:
            raise TelegramError("Telegram nicht erreichbar (ClientError)")
        self.sent.append(("send", text))
        return True

    async def ask(self, http: Any, text: str, ref: str) -> bool:
        if self.fail:
            raise TelegramError("Telegram nicht erreichbar (ClientError)")
        self.sent.append(("ask", f"{text}|{ref}"))
        return True


class World:
    def __init__(self, tmp: Path, *, enrolled: bool = True) -> None:
        self.db = Database()
        self.registry = DeviceRegistry(self.db)
        if enrolled:
            code = self.registry.issue_enrollment(PC, "node-pc")
            self.registry.enroll(code, "node-pc")
        self.outbox = Outbox(self.db, sender="core")
        self.inbox = CoreInbox(self.db)
        self.kill = KillSwitch(tmp / "STOP")
        self.online = False
        self.relay = TelegramRelay(
            self.db, self.outbox, connected=lambda d: self.online, killswitch=self.kill
        )
        self.bot = FakeBot()
        self.relay.attach(self.bot)

    def to_pc(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT payload FROM outbox WHERE recipient=? ORDER BY rowid", (PC,))
        return [json.loads(r["payload"]) for r in rows]

    def from_pc(self, kind: str, payload: dict[str, Any], n: int) -> None:
        envelope = make_envelope(
            kind=kind,
            payload=payload,
            sender=PC,
            recipient="core",
            session_id="s1",
            seq=n,
            envelope_id=f"e{n}",
        )
        asyncio.run(self.inbox.dispatch(PC, envelope))


def command(tool: str, args: dict[str, Any], cid: str = "pc-1") -> dict[str, Any]:
    return {
        "id": cid, "tool": tool, "args": args, "target": "core", "job_id": None, "idempotency_key": cid,
        "provenance": [{"source": "system", "ref": "telegram", "ts": "2026-10-19T10:00:00.000Z"}],
    }  # fmt: skip


def test_with_the_pc_connected_the_text_goes_to_it_and_the_core_stays_quiet(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.online = True
    assert asyncio.run(w.relay.on_text("Wie spät ist es?")) is None
    sent = w.to_pc()
    assert [c["tool"] for c in sent] == ["telegram.text"] and sent[0]["args"] == {"text": "Wie spät ist es?"}
    assert sent[0]["id"].startswith("tg-") and sent[0]["provenance"][0]["source"] == "noah"


def test_with_the_pc_off_the_text_is_kept_and_noah_hears_gemerkt(tmp_path: Path) -> None:
    w = World(tmp_path)
    assert asyncio.run(w.relay.on_text("Schneid mir den Clip")) == PC_OFF
    assert [c["tool"] for c in w.to_pc()] == ["telegram.text"]  # runs when the PC connects
    assert asyncio.run(World(tmp_path, enrolled=False).relay.on_text("Hallo")) == NO_PC


def test_stop_release_and_status_work_on_the_core_itself(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.relay.on_stop("Telegram /stop")
    assert w.kill.is_set() and (tmp_path / "STOP").exists()
    assert "Not-Aus: AN" in w.relay.status() and "PC: aus" in w.relay.status()
    answer = w.relay.on_release()
    assert not w.kill.is_set() and "sobald er wieder verbunden" in answer
    assert [c["tool"] for c in w.to_pc()] == ["telegram.stop", "telegram.release"]  # in this order
    w.online = True
    assert "PC: verbunden" in w.relay.status() and "Not-Aus: aus" in w.relay.status()


def test_a_button_press_needs_the_pc_and_is_never_kept_for_later(tmp_path: Path) -> None:
    w = World(tmp_path)
    ref = "a" * 32
    assert asyncio.run(w.relay.on_decision(ref, "approved")) == DECISION_PC_OFF
    assert w.to_pc() == []
    w.online = True
    assert asyncio.run(w.relay.on_decision(ref, "denied")) == ""  # the PC answers itself
    assert w.to_pc()[0]["tool"] == "telegram.decision" and w.to_pc()[0]["args"] == {
        "ref": ref,
        "decision": "denied",
    }


def test_the_pc_s_messages_go_out_in_order_and_only_then_count_as_done(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.from_pc("command", command("telegram.send", {"text": "Erinnerung: Gym."}, "pc-1"), 0)
    w.from_pc("command", command("telegram.ask", {"text": "Freigeben?", "ref": "b" * 32}, "pc-2"), 1)
    w.from_pc(
        "command_result", {"command_id": "tg-1", "status": "ok", "result": {"answer": "Es ist 10 Uhr."}}, 2
    )
    w.from_pc(
        "command_result", {"command_id": "other-1", "status": "ok", "result": {"answer": "nicht für Noah"}}, 3
    )
    w.bot.fail = True
    assert asyncio.run(w.relay.deliver(None)) == 0  # Telegram down: nothing marked, order kept
    assert len(w.relay._pending()) == 3  # noqa: SLF001
    w.bot.fail = False
    assert asyncio.run(w.relay.deliver(None)) == 3
    assert w.bot.sent == [
        ("send", "Erinnerung: Gym."),
        ("ask", f"Freigeben?|{'b' * 32}"),
        ("send", "Es ist 10 Uhr."),
    ]
    assert asyncio.run(w.relay.deliver(None)) == 0  # never twice
    left = w.db.query("SELECT payload FROM core_inbox WHERE envelope_id='e0'")[0]["payload"]
    assert "Gym" not in left  # the text does not stay on the server once it went out


def test_during_not_aus_only_answers_go_out(tmp_path: Path) -> None:
    """Codex 19.10: a macro announcement or a question queued before /stop is not sent after it."""
    w = World(tmp_path)
    w.from_pc("command", command("telegram.send", {"text": "Makro in 60 min"}, "pc-1"), 0)
    w.from_pc("command", command("telegram.ask", {"text": "Freigeben?", "ref": "b" * 32}, "pc-2"), 1)
    w.from_pc(
        "command_result", {"command_id": "tg-1", "status": "ok", "result": {"answer": "Es ist 10 Uhr."}}, 2
    )
    w.kill.trigger("Telegram /stop")
    assert asyncio.run(w.relay.deliver(None)) == 1
    assert w.bot.sent == [("send", "Es ist 10 Uhr.")]
    assert w.relay._pending() == []  # noqa: SLF001 — nothing comes back after /weiter either


def test_a_plain_not_aus_left_in_the_inbox_holds_after_a_restart(tmp_path: Path) -> None:
    """Codex 19.14: hand_back ran /stop and /stopp, but not the plain „Not-Aus“ the bot also takes."""
    from ace_core.telegram import TelegramBot

    w = World(tmp_path)

    async def unused(text: str) -> None:
        return None

    TelegramBot("-", w.db, on_text=unused, on_stop=lambda r: None).set_owner(111)
    with w.db.transaction() as conn:
        message = json.dumps({"chat": {"id": 111, "type": "private"}, "text": "Ace, Not-Aus!"})
        conn.execute(
            "INSERT INTO telegram_inbox (update_id, message, status) VALUES (1, ?, 'new')", (message,)
        )
    w.relay.hand_back()
    assert w.kill.is_set()
    assert not any("Not-Aus" in json.dumps(c["args"]) for c in w.to_pc() if c["tool"] == "telegram.notice")


def test_without_a_bot_or_pairing_the_pc_s_messages_wait_and_go_out_later(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.relay.attach(None)
    w.from_pc("command", command("telegram.send", {"text": "Erinnerung"}), 0)
    assert asyncio.run(w.relay.deliver(None)) == 0
    assert len(w.relay._pending()) == 1  # noqa: SLF001 — kept, not dropped
    w.bot.owner = None
    w.relay.attach(w.bot)
    assert asyncio.run(w.relay.deliver(None)) == 0 and len(w.relay._pending()) == 1  # noqa: SLF001
    w.bot.owner = 111
    assert asyncio.run(w.relay.deliver(None)) == 1 and w.bot.sent == [("send", "Erinnerung")]


def test_the_core_polls_only_after_the_pc_handed_over_and_remembers_it(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.relay.announce(True)
    w.bot.owner = None  # also blocked messages never hold the handover back
    w.from_pc("command", command("telegram.send", {"text": "wartet"}, "pc-1"), 0)
    w.from_pc("command", command("telegram.handover", {"activation": 1}, "pc-2"), 1)
    assert not w.relay.handed_over()
    asyncio.run(w.relay.deliver(None))
    assert w.relay.handed_over()
    again = TelegramRelay(w.db, w.outbox, connected=lambda d: False, killswitch=w.kill)
    assert again.handed_over()  # after a core restart, too
    asyncio.run(asyncio.wait_for(again.until_handed_over(), 1))


def test_a_message_that_merely_mentions_the_handover_is_no_handover(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.from_pc("command", command("telegram.send", {"text": '"telegram.handover"'}), 0)
    asyncio.run(w.relay.deliver(None))
    assert not w.relay.handed_over()


def test_every_connecting_pc_hears_the_current_state(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.relay.announce(True)
    with w.db.transaction() as conn:  # sent in a dead session, never acked
        conn.execute("UPDATE outbox SET session_id='old', seq=0")
    w.relay.on_connected(PC)
    notices = [c for c in w.to_pc() if c["tool"] == "telegram.active"]
    assert len(notices) == 1 and notices[0]["args"] == {"on": True, "activation": 1}


def test_weiter_names_the_newest_local_pc_stop_the_core_heard_of(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.relay.on_release()
    w.from_pc("command", command("telegram.stop_seen", {"seen": "run1:2"}, "pc-1"), 0)
    w.from_pc("command", command("telegram.stop_seen", {"seen": "run1:3"}, "pc-2"), 1)
    asyncio.run(w.relay.deliver(None))
    w.relay.on_release()
    releases = [c["args"] for c in w.to_pc() if c["tool"] == "telegram.release"]
    assert releases == [{"seen": ""}, {"seen": "run1:3"}]


def test_the_handover_adopts_the_pc_s_reading_position(tmp_path: Path) -> None:
    w = World(tmp_path)
    adopted: list[int] = []
    w.bot.adopt_offset = adopted.append  # type: ignore[attr-defined]
    w.relay.announce(True)
    w.from_pc("command", command("telegram.handover", {"offset": 4711, "activation": 1}), 0)
    asyncio.run(w.relay.deliver(None))
    assert adopted == [4711] and w.relay.handed_over()


def test_without_its_bot_the_core_forgets_the_old_handover(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.relay.announce(True)
    w.from_pc("command", command("telegram.handover", {"activation": 1}, "pc-1"), 0)
    asyncio.run(w.relay.deliver(None))
    assert w.relay.handed_over()
    w.relay.announce(False)  # restarted without a token: the PC polls again
    assert not w.relay.handed_over()
    w.relay.announce(True)  # the token is back: an OLD handover (activation 1) must not count
    w.from_pc("command", command("telegram.handover", {"activation": 1}, "pc-2"), 1)
    asyncio.run(w.relay.deliver(None))
    assert not w.relay.handed_over()
    w.from_pc("command", command("telegram.handover", {"activation": 3}, "pc-3"), 2)
    asyncio.run(w.relay.deliver(None))
    assert w.relay.handed_over()


def test_without_a_bot_the_pc_is_told_where_the_core_stopped_reading(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.db.script("CREATE TABLE IF NOT EXISTS telegram_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    with w.db.transaction() as conn:
        conn.execute("INSERT INTO telegram_state (key, value) VALUES ('offset', '900')")
    w.relay.announce(False)
    notice = [c for c in w.to_pc() if c["tool"] == "telegram.active"][-1]
    assert notice["args"] == {"on": False, "activation": 1, "offset": 900}


def test_control_notices_are_never_stuck_behind_many_waiting_messages(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.bot.owner = None  # not paired: every message waits
    for n in range(60):
        w.from_pc("command", command("telegram.send", {"text": f"m{n}"}, f"pc-{n}"), n)
    w.relay.announce(True)
    w.from_pc("command", command("telegram.handover", {"activation": 1}, "pc-h"), 60)
    asyncio.run(w.relay.deliver(None))
    assert w.relay.handed_over()


def test_the_core_announces_its_bot_and_only_the_newest_notice_waits(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.relay.announce(False)
    w.relay.announce(True)
    notices = [c for c in w.to_pc() if c["tool"] == "telegram.active"]
    assert len(notices) == 1 and notices[0]["args"] == {"on": True, "activation": 2}


def test_the_bot_token_comes_only_from_systemd_s_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    assert credential("telegram_bot_token") is None
    (tmp_path / "telegram_bot_token").write_text("123:abc\n", "utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    assert credential("telegram_bot_token") == "123:abc"
    assert credential("groq_api_key") is None


def test_the_core_runs_a_bot_only_with_a_token(tmp_path: Path) -> None:
    from ace_core.serve import build

    async def nobody(ip: str | None) -> str | None:
        return None

    plain = build(tmp_path / "a", nobody)
    assert plain.telegram is None and plain.relay is not None
    with_bot = build(tmp_path / "b", nobody, telegram_token="123:abc")
    assert with_bot.telegram is not None


def test_ace_core_takes_over_noah_s_chat_or_pairs_anew(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ace_core.cli import main
    from ace_core.telegram import TelegramBot

    db_path = tmp_path / "core.db"
    assert main(["--db", str(db_path), "telegram", "owner", "4242"]) == 0
    assert main(["--db", str(db_path), "telegram", "owner", "-100"]) == 1  # a group, never

    async def unused(text: str) -> None:
        return None

    assert TelegramBot("-", Database(db_path), on_text=unused, on_stop=lambda r: None).owner == 4242
    assert main(["--db", str(db_path), "telegram", "pair"]) == 0
    assert "/pair " in capsys.readouterr().out


def test_a_core_restart_that_changes_nothing_keeps_the_handover(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.relay.announce(True)
    w.from_pc("command", command("telegram.handover", {"activation": 1}), 0)
    asyncio.run(w.relay.deliver(None))
    restarted = TelegramRelay(w.db, w.outbox, connected=lambda d: False, killswitch=w.kill)
    restarted.announce(True)  # the PC is off: Telegram must still work at once
    assert restarted.handed_over()


def test_a_core_without_its_bot_reports_fetched_messages_never_runs_them(tmp_path: Path) -> None:
    from ace_core.telegram import TelegramBot

    w = World(tmp_path)

    async def unused(text: str) -> None:
        return None

    bot = TelegramBot("-", w.db, on_text=unused, on_stop=lambda r: None)
    bot.set_owner(111)
    rows = [
        (1, {"chat": {"id": 111, "type": "private"}, "text": "Recherchier X"}, "new"),
        (2, {"chat": {"id": 111, "type": "private"}, "text": "Schick die Mail"}, "running"),
        (3, {"chat": {"id": 999, "type": "private"}, "text": "fremd"}, "new"),
        (4, {"chat": {"id": 111, "type": "private"}, "text": "/stop"}, "new"),
    ]
    with w.db.transaction() as conn:
        for uid, message, status in rows:
            conn.execute(
                "INSERT INTO telegram_inbox (update_id, message, status) VALUES (?,?,?)",
                (uid, json.dumps(message), status),
            )
    assert w.relay.hand_back() == 4
    sent = [(c["tool"], c["args"]) for c in w.to_pc()]
    assert [tool for tool, _ in sent if tool != "telegram.stop"] == ["telegram.notice", "telegram.notice"]
    assert "Recherchier X" in sent[-2][1]["text"] and "Schick die Mail" in sent[-1][1]["text"]
    assert not any("fremd" in json.dumps(a) for _, a in sent)  # a stranger is never passed on
    assert w.kill.is_set()  # /stop at once, before any notice
    assert w.db.query("SELECT COUNT(*) AS n FROM telegram_inbox")[0]["n"] == 0


def test_without_any_pc_the_leftovers_stay_until_one_is_enrolled(tmp_path: Path) -> None:
    from ace_core.telegram import TelegramBot

    w = World(tmp_path, enrolled=False)

    async def unused(text: str) -> None:
        return None

    TelegramBot("-", w.db, on_text=unused, on_stop=lambda r: None).set_owner(111)
    with w.db.transaction() as conn:
        message = json.dumps({"chat": {"id": 111, "type": "private"}, "text": "Hallo"})
        conn.execute(
            "INSERT INTO telegram_inbox (update_id, message, status) VALUES (1, ?, 'new')", (message,)
        )
    assert w.relay.hand_back() == 0
    assert w.db.query("SELECT COUNT(*) AS n FROM telegram_inbox")[0]["n"] == 1


def test_an_older_stop_report_never_overwrites_a_newer_one(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.from_pc("command", command("telegram.stop_seen", {"seen": "run1:3"}, "pc-1"), 0)
    w.from_pc("command", command("telegram.stop_seen", {"seen": "run1:2"}, "pc-2"), 1)
    asyncio.run(w.relay.deliver(None))
    w.relay.on_release()
    assert [c["args"] for c in w.to_pc() if c["tool"] == "telegram.release"] == [{"seen": "run1:3"}]
    w.from_pc("command", command("telegram.stop_seen", {"seen": "run2:1"}, "pc-3"), 2)  # PC restarted
    asyncio.run(w.relay.deliver(None))
    w.relay.on_release()
    assert [c["args"] for c in w.to_pc() if c["tool"] == "telegram.release"][-1] == {"seen": "run2:1"}


def test_a_forwarded_stop_left_in_the_inbox_never_stops_ace(tmp_path: Path) -> None:
    """Codex r19 fix review: someone else's „/stop“ or „Not-Aus“ that Noah forwarded is no stop."""
    from ace_core.telegram import TelegramBot

    w = World(tmp_path)

    async def unused(text: str) -> None:
        return None

    TelegramBot("-", w.db, on_text=unused, on_stop=lambda r: None).set_owner(111)
    with w.db.transaction() as conn:
        for uid, text in ((1, "/stop"), (2, "Not-Aus")):
            chat = {"id": 111, "type": "private"}
            message = {"chat": chat, "text": text, "forward_origin": {"type": "user"}}
            conn.execute(
                "INSERT INTO telegram_inbox (update_id, message, status) VALUES (?, ?, 'new')",
                (uid, json.dumps(message)),
            )
    w.relay.hand_back()
    assert not w.kill.is_set()
