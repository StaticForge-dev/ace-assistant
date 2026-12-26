"""M5d Telegram through the core, the PC's half: one poller only, the PC's messages through the link, the
core's hand-overs answered like before, Not-Aus at once, at most once across a restart."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from ace_desktop.assistant import KEPT_STOP
from ace_desktop.core_link import DesktopInbox
from ace_desktop.telegram_remote import INTERRUPTED_PRESS, TelegramRemote, TelegramRoute
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox, make_envelope

PC = "desktop-noah"


class FakeLink:
    def __init__(self, db: Database) -> None:
        self.outbox = Outbox(db, sender=PC)


class LocalBot:
    owner = 111

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.stopped = False

    async def send(self, http: Any, text: str) -> bool:
        self.sent.append(text)
        return True

    async def ask(self, http: Any, text: str, ref: str) -> bool:
        self.sent.append(f"?{text}")
        return True

    def stop(self) -> None:
        self.stopped = True


class World:
    def __init__(self) -> None:
        self.db = Database()
        self.link = FakeLink(self.db)
        self.local = LocalBot()
        self.route = TelegramRoute(self.db, self.link, self.local)
        self.heard: list[str] = []
        self.stops: list[str] = []
        self.active: list[bool] = []
        self.decided: list[tuple[str, str]] = []
        self.kill = KillSwitch()
        self.remote = TelegramRemote(
            self.db, self.route, answer=self.answer, decide=self.decide, stop=self.stop,
            release=self.release, on_active=self.on_active, killswitch=self.kill,
        )  # fmt: skip
        self.inbox = DesktopInbox(self.db, telegram=self.remote)
        self.n = 0

    def stop(self, reason: str) -> None:
        self.stops.append(reason)
        self.kill.trigger(reason, relayed=True)

    def release(self, known_local: str) -> str:  # like assistant.release_stop(known_local=…)
        return "Not-Aus aufgehoben." if self.kill.clear_if_known("noah", known_local) else KEPT_STOP

    async def on_active(self, on: bool) -> None:
        self.active.append(on)

    async def answer(self, text: str, research: str | None = None) -> str:
        self.heard.append(text if research is None else f"{text} | {research}")
        return f"Ace: {text}"

    async def decide(self, ref: str, decision: str) -> str:
        self.decided.append((ref, decision))
        return "Freigegeben und ausgeführt."

    def from_core(self, tool: str, args: dict[str, Any], cid: str | None = None) -> None:
        self.n += 1
        payload = {
            "id": cid or f"tg-{self.n}", "tool": tool, "args": args, "target": "desktop", "job_id": None,
            "idempotency_key": cid or f"tg-{self.n}",
            "provenance": [{"source": "noah", "ref": "telegram", "ts": "2026-10-19T10:00:00.000Z"}],
        }  # fmt: skip
        envelope = make_envelope(
            kind="command", payload=payload, sender="core", recipient=PC, session_id="s", seq=self.n,
            envelope_id=f"e{self.n}",
        )  # fmt: skip

        async def go() -> None:
            await self.inbox.dispatch(envelope)
            task = self.remote._switching  # noqa: SLF001 — the handover runs beside the dispatch
            if task is not None:
                await task

        asyncio.run(go())

    def to_core(self) -> list[tuple[str, dict[str, Any]]]:
        rows = self.db.query("SELECT kind, payload FROM outbox WHERE recipient='core' ORDER BY rowid")
        return [(r["kind"], json.loads(r["payload"])) for r in rows]


def test_until_the_core_announces_its_bot_the_pc_s_own_bot_sends() -> None:
    w = World()
    assert asyncio.run(w.route.send(None, "Erinnerung: Gym.")) is True
    assert w.local.sent == ["Erinnerung: Gym."] and w.to_core() == []
    assert w.route.owner == 111


def test_once_the_core_s_bot_runs_the_pc_stops_polling_and_sends_through_the_link() -> None:
    w = World()
    w.from_core("telegram.active", {"on": True})
    assert w.active == [True] and w.route.on_core
    handover = [p for k, p in w.to_core() if k == "command" and p["tool"] == "telegram.handover"]
    assert len(handover) == 1  # only after the PC's bot stopped: then the core may poll
    with w.db.transaction() as conn:
        conn.execute("DELETE FROM outbox")
    assert asyncio.run(w.route.send(None, "Erinnerung: Gym.")) is True
    assert asyncio.run(w.route.ask(None, "Freigeben?", "c" * 32)) is True
    assert asyncio.run(w.route.ask(None, "Freigeben?", "kaputt")) is False  # never a broken button
    sent = [(p["tool"], p["args"]) for k, p in w.to_core() if k == "command"]
    assert sent == [
        ("telegram.send", {"text": "Erinnerung: Gym."}),
        ("telegram.ask", {"text": "Freigeben?", "ref": "c" * 32}),
    ]
    assert w.local.sent == []
    w.from_core("telegram.active", {"on": False})  # the server bot is gone: the PC may poll again
    assert w.active == [True, False] and not w.route.on_core


def test_once_the_core_polls_a_lost_link_never_brings_back_a_second_poller() -> None:
    w = World()
    w.route.set_on_core(True)
    alone = TelegramRoute(w.db, None, w.local)  # link config/token missing after a restart
    assert alone.on_core  # the core still polls: the PC must not
    assert asyncio.run(alone.send(None, "x")) is False and w.local.sent == []
    alone.set_on_core(False)  # only the core's own „off“ hands polling back
    assert asyncio.run(alone.send(None, "x")) is True and w.local.sent == ["x"]


def test_the_server_s_research_rides_along_to_the_pc_answer() -> None:
    """19.16: „recherchiere X und schneid den Clip“ — the PC does the rest with the research in view."""
    w = World()
    w.route.set_on_core(True)
    w.from_core("telegram.text", {"text": "Recherchiere Haie und schneid den Clip", "research": "Haie: …"})
    w.from_core("telegram.text", {"text": "Hallo", "research": "  "})  # empty research = none
    asyncio.run(w.remote.drain())
    assert w.heard == ["Recherchiere Haie und schneid den Clip | Haie: …", "Hallo"]


def test_noah_s_text_is_answered_like_before_and_the_answer_goes_back() -> None:
    w = World()
    w.route.set_on_core(True)
    w.from_core("telegram.text", {"text": "Wie spät ist es?"}, "tg-abc")
    asyncio.run(w.remote.drain())
    assert w.heard == ["Wie spät ist es?"]
    results = [p for k, p in w.to_core() if k == "command_result"]
    assert results == [
        {"command_id": "tg-abc", "status": "ok", "result": {"answer": "Ace: Wie spät ist es?"}}
    ]
    asyncio.run(w.remote.drain())
    assert w.heard == ["Wie spät ist es?"]  # never twice
    stored = w.db.query("SELECT payload FROM core_inbox")[0]["payload"]
    assert "spät" not in stored  # handled: the text is gone from the PC's inbox too


def test_a_press_goes_to_the_bound_approval() -> None:
    w = World()
    w.route.set_on_core(True)
    w.from_core("telegram.decision", {"ref": "d" * 32, "decision": "approved"}, "tg-p")
    w.from_core("telegram.decision", {"ref": "nope", "decision": "approved"}, "tg-q")
    asyncio.run(w.remote.drain())
    assert w.decided == [("d" * 32, "approved")]
    answers = [p["result"]["answer"] for k, p in w.to_core() if k == "command_result"]
    assert answers == ["Freigegeben und ausgeführt.", "Diese Freigabe kenne ich nicht (mehr)."]


def test_not_aus_and_its_release_happen_at_once_never_behind_a_queued_text() -> None:
    w = World()
    w.from_core("telegram.text", {"text": "lange Frage"})
    w.from_core("telegram.stop", {})
    assert w.stops == ["Telegram /stop"] and w.heard == [] and w.kill.is_set()  # before the text ran
    w.from_core("telegram.release", {"at": "2099-01-01T00:00:00.000Z"}, "tg-r")
    assert not w.kill.is_set()
    assert [p["result"]["answer"] for k, p in w.to_core() if k == "command_result"] == ["Not-Aus aufgehoben."]
    assert w.db.query("SELECT COUNT(*) AS n FROM core_inbox")[0]["n"] == 1  # only the text is stored


def test_a_message_running_when_ace_stopped_is_reported_never_repeated() -> None:
    w = World()
    w.from_core("telegram.text", {"text": "Schick die Mail"})
    w.from_core("telegram.decision", {"ref": "e" * 32, "decision": "approved"})

    async def crash(text: str) -> str:
        raise asyncio.CancelledError

    w.remote._answer = crash  # noqa: SLF001 — Ace stops in the middle of the answer
    try:
        asyncio.run(w.remote.drain())
    except BaseException:  # noqa: BLE001
        pass
    restarted = TelegramRemote(
        w.db, w.route, answer=w.answer, decide=w.decide, stop=w.stops.append, release=lambda: "",
    )  # fmt: skip
    asyncio.run(restarted.recover())
    asyncio.run(restarted.drain())
    assert w.heard == []  # the half-run message is not run again
    assert any("Schick die Mail" in s for s in w.local.sent)
    assert w.decided == [("e" * 32, "approved")]  # the next one still runs
    assert INTERRUPTED_PRESS not in w.local.sent


def test_an_old_weiter_never_lifts_a_stop_triggered_on_the_pc_after_it() -> None:
    w = World()
    w.kill.trigger("Ace, Not-Aus")
    w.from_core("telegram.release", {"seen": ""}, "tg-old")
    assert w.kill.is_set()
    assert [p["result"]["answer"] for k, p in w.to_core() if k == "command_result"] == [KEPT_STOP]


def test_a_weiter_lifts_the_local_stops_the_core_had_heard_of() -> None:
    w = World()
    w.from_core("telegram.active", {"on": True})
    w.kill.trigger("Ace, Not-Aus")  # reported to the core at once
    seen = [p["args"]["seen"] for k, p in w.to_core() if k == "command" and p["tool"] == "telegram.stop_seen"]
    assert seen[-1] == w.kill.last_local_stop
    w.from_core("telegram.release", {"seen": seen[-1]}, "tg-ok")
    assert not w.kill.is_set()
    w.kill.trigger("nochmal, Hotkey")  # a newer local stop than the one named
    w.from_core("telegram.release", {"seen": seen[-1]}, "tg-late")
    assert w.kill.is_set()


def test_a_relayed_stop_is_not_a_local_one() -> None:
    w = World()
    w.from_core("telegram.stop", {})
    w.from_core("telegram.release", {"seen": ""}, "tg-r")
    assert not w.kill.is_set()  # /stop and /weiter from the phone, delivered late together: lifted


def test_the_handover_carries_where_the_pc_s_bot_stopped_reading() -> None:
    w = World()
    w.db.script("CREATE TABLE IF NOT EXISTS telegram_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    with w.db.transaction() as conn:
        conn.execute("INSERT INTO telegram_state (key, value) VALUES ('offset', '4711')")
    w.from_core("telegram.active", {"on": True, "activation": 3})
    handover = [p for k, p in w.to_core() if k == "command" and p["tool"] == "telegram.handover"]
    assert handover[-1]["args"] == {"activation": 3, "offset": 4711}


def test_back_to_the_pc_its_bot_starts_where_the_core_stopped_reading() -> None:
    w = World()
    w.from_core("telegram.active", {"on": True, "activation": 1})
    w.from_core("telegram.active", {"on": False, "activation": 2, "offset": 900})
    rows = w.db.query("SELECT value FROM telegram_state WHERE key='offset'")
    assert rows[0]["value"] == "900" and w.active == [True, False]


def test_the_interruption_notice_is_kept_until_it_really_went_out() -> None:
    w = World()
    with w.db.transaction() as conn:
        conn.execute("INSERT INTO telegram_running (envelope_id, text) VALUES ('e9', 'Schick die Mail')")
    w.route.local = None  # no way out right now
    asyncio.run(w.remote.recover())
    assert w.db.query("SELECT COUNT(*) AS n FROM telegram_running")[0]["n"] == 1
    w.route.local = w.local
    asyncio.run(w.remote.recover())
    assert w.db.query("SELECT COUNT(*) AS n FROM telegram_running")[0]["n"] == 0
    assert any("Schick die Mail" in m for m in w.local.sent)


def test_what_the_pc_s_old_bot_left_behind_is_never_run_only_reported() -> None:
    w = World()
    w.route.set_on_core(True)
    w.route.local = None  # the PC's bot will never poll again
    w.db.script(
        "CREATE TABLE IF NOT EXISTS telegram_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS telegram_inbox"
        " (update_id INTEGER PRIMARY KEY, message TEXT, status TEXT);"
    )
    with w.db.transaction() as conn:
        conn.execute("INSERT INTO telegram_state (key, value) VALUES ('owner_chat_id', '111')")
        for uid, chat, text in (
            (1, 111, "Wie spät?"),
            (2, 111, "/weiter"),
            (3, 999, "fremd"),
            (4, 111, "/stop"),
        ):
            message = json.dumps({"chat": {"id": chat, "type": "private"}, "text": text})
            conn.execute("INSERT INTO telegram_inbox VALUES (?,?,'new')", (uid, message))
    asyncio.run(w.remote.recover())
    assert w.heard == [] and w.stops == ["Telegram /stop"]  # nothing runs; /stop holds, first
    assert w.kill.is_set()  # and the /weiter before it was NOT applied
    sent = [p["args"]["text"] for k, p in w.to_core() if k == "command" and p["tool"] == "telegram.send"]
    assert len(sent) == 2 and "Wie spät?" in sent[0] and "/weiter" in sent[1]  # the stranger never
    assert w.db.query("SELECT COUNT(*) AS n FROM telegram_inbox")[0]["n"] == 0


def test_answers_for_the_pc_s_own_bot_wait_until_they_went_out() -> None:
    w = World()  # not on the core: a core without its bot handed a message back
    w.route.local = None
    w.from_core("telegram.text", {"text": "Hallo"})
    asyncio.run(w.remote.drain())
    assert w.heard == ["Hallo"]
    assert w.db.query("SELECT COUNT(*) AS n FROM telegram_replies")[0]["n"] == 1  # kept, not lost
    w.route.local = w.local
    asyncio.run(w.remote.drain())
    assert w.local.sent == ["Ace: Hallo"] and w.heard == ["Hallo"]  # sent, never run again


def test_a_notice_from_the_core_waits_until_it_can_go_out() -> None:
    w = World()
    w.route.local = None
    w.from_core("telegram.notice", {"text": "Hinweis"})
    asyncio.run(w.remote.drain())
    assert w.db.query("SELECT COUNT(*) AS n FROM core_inbox WHERE handled_at IS NULL")[0]["n"] == 1
    w.route.local = w.local
    asyncio.run(w.remote.drain())
    assert w.local.sent == ["Hinweis"]
