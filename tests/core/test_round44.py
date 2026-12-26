"""Codex round 44 — Telegram + server takeover (docs/plan-audit-gaps-44.md)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from ace_core.duties import ASK
from ace_core.serve import _optional, _sender
from ace_core.telegram import TelegramBot, TelegramError
from ace_core.telegram_relay import mark_solo
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.link import make_envelope

from .test_server_briefing import JOB
from .test_server_briefing import World as BriefingWorld
from .test_telegram import NOAH, STRANGER, World, run


def _running(bot: TelegramBot, update_id: int, message: dict[str, Any]) -> None:
    with bot._db.transaction() as conn:  # noqa: SLF001 — Ace died while this one ran
        conn.execute(
            "INSERT INTO telegram_inbox (update_id, message, status) VALUES (?, ?, 'running')",
            (update_id, json.dumps(message)),
        )


def _noah(text: str) -> dict[str, Any]:
    return {"text": text, "chat": {"id": NOAH, "type": "private"}}


def test_44_03_a_stop_cut_off_by_a_crash_is_carried_out_at_start() -> None:
    world = World()

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot.set_owner(NOAH)
        _running(bot, 700, _noah("/stop"))
        restarted = world.bot(bot._base.rsplit("/bot", 1)[0])  # noqa: SLF001
        await restarted.poll_once(http, timeout_s=0)

    run(world, scenario)
    assert world.stopped == ["Telegram /stop (nach Neustart)"]
    assert any("Not-Aus ist jetzt gesetzt" in text for _, text in world.telegram.sent)


def test_44_04_a_notice_that_cannot_go_out_never_blocks_polling() -> None:
    world = World()

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot.set_owner(NOAH)
        _running(bot, 701, _noah("Stell einen Timer"))
        _running(bot, 702, _noah("/stop"))
        world.telegram.fail = True  # Telegram refuses every send right now
        await bot._report_interrupted(http)  # noqa: SLF001 — must not raise
        assert bot._get("failed_notice") is not None  # noqa: SLF001 — kept for the next poll
        world.telegram.fail = False
        await bot.poll_once(http, timeout_s=0)

    run(world, scenario)
    assert world.stopped == ["Telegram /stop (nach Neustart)"]  # the stop held although Telegram failed
    texts = [text for _, text in world.telegram.sent]
    assert any("Stell einen Timer" in text for text in texts)


def test_44_05_a_message_cut_off_by_a_shutdown_stays_for_the_next_start() -> None:
    async def slow(text: str) -> str:
        raise asyncio.CancelledError

    world = World(on_text=slow)

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot.set_owner(NOAH)
        world.telegram.say(NOAH, "Recherchiere das bitte")
        with pytest.raises(asyncio.CancelledError):
            await bot.poll_once(http, timeout_s=0)
        rows = bot._db.query("SELECT status FROM telegram_inbox")  # noqa: SLF001
        assert [r["status"] for r in rows] == ["running"]  # reported at the next start, never silently gone

    run(world, scenario)


def test_44_02_a_stop_in_the_batch_runs_before_an_earlier_question() -> None:
    order: list[str] = []

    async def question(text: str) -> str:
        order.append(f"text:{text}")
        return "ok"

    world = World(on_text=question)
    world.stopped = order  # type: ignore[assignment]

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot.set_owner(NOAH)
        world.telegram.say(NOAH, "Was gibt es Neues?")
        world.telegram.say(NOAH, "/stop")
        await bot.poll_once(http, timeout_s=0)

    run(world, scenario)
    assert order == ["Telegram /stop", "text:Was gibt es Neues?"]


def test_44_01_a_forwarded_pairing_code_never_pairs() -> None:
    world = World()

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        code = bot.start_pairing()
        world.telegram.updates.append(
            {
                "update_id": 1,
                "message": {
                    "chat": {"id": STRANGER, "type": "private"},
                    "text": f"/pair {code}",
                    "forward_origin": {"type": "user"},
                },
            }
        )
        await bot.poll_once(http, timeout_s=0)
        assert bot.owner is None

    run(world, scenario)
    assert world.telegram.sent == []


def test_44_14_the_stop_answer_says_only_what_the_stop_proved() -> None:
    world = World()

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot._on_stop = lambda reason: "Not-Aus auf dem Server gesetzt. Kein PC angemeldet."  # noqa: SLF001
        bot.set_owner(NOAH)
        world.telegram.say(NOAH, "/stop")
        await bot.poll_once(http, timeout_s=0)

    run(world, scenario)
    texts = [text for _, text in world.telegram.sent]
    assert texts == ["Not-Aus auf dem Server gesetzt. Kein PC angemeldet."]
    assert not any("Alles steht" in text for text in texts)


def test_44_08_a_send_that_may_have_gone_out_is_never_called_unsent() -> None:
    async def unsure(text: str) -> None:
        raise TelegramError("Telegram nicht erreichbar (TimeoutError)", maybe_sent=True)

    async def refused(text: str) -> None:
        raise TelegramError("Telegram nicht erreichbar (ClientConnectorError)")

    with pytest.raises(TelegramError):
        asyncio.run(_sender(unsure)("Erinnerung"))
    assert asyncio.run(_sender(refused)("Erinnerung")) is False


def test_44_13_a_broken_optional_part_is_off_never_fatal() -> None:
    def broken() -> Any:
        raise ValueError("kaputte Konfiguration")

    assert _optional("Shop", broken) is None
    assert _optional("Shop", lambda: 7) == 7


def test_44_11_solo_lets_a_fresh_server_bot_poll() -> None:
    from ace_core.telegram_relay import TelegramRelay

    db = Database()
    mark_solo(db)
    relay = TelegramRelay.__new__(TelegramRelay)
    relay._db = db  # noqa: SLF001 — only the durable flag is read
    assert relay.handed_over()


def _from(world: BriefingWorld, device: str, nonce: str) -> str:
    world.n += 1
    payload = {
        "id": f"pc-{world.n}", "tool": ASK, "args": {"kind": "briefing", "key": JOB, "nonce": nonce},
        "target": "core", "job_id": None, "idempotency_key": f"pc-{world.n}",
        "provenance": [{"source": "system", "ref": "pc", "ts": "2026-10-20T08:00:00.000Z"}],
    }  # fmt: skip
    envelope = make_envelope(
        kind="command", payload=payload, sender=device, recipient="core", session_id="s1", seq=world.n,
        envelope_id=f"e{world.n}",
    )  # fmt: skip
    asyncio.run(world.inbox.dispatch(device, envelope))
    world.duties.handle_pc()
    rows = world.db.query("SELECT payload FROM outbox WHERE recipient=? ORDER BY rowid", (device,))
    answers = [json.loads(r["payload"])["args"] for r in rows]
    return [a for a in answers if a.get("nonce") == nonce][-1]["owner"]


def test_44_09_only_the_pc_that_claimed_a_briefing_delivers_it(tmp_path: Path) -> None:
    w = BriefingWorld(tmp_path)
    registry = DeviceRegistry(w.db)
    registry.enroll(registry.issue_enrollment("laptop-noah", "node-laptop"), "node-laptop")
    w.at(0)
    assert w.ask() == "pc"  # the desktop claims it
    assert _from(w, "laptop-noah", "f" * 32) == "core"  # a second PC: not yours
    assert w.ask(nonce="e" * 32) == "pc"  # the claimant asking again keeps it


def test_44_06_a_reclaimed_pc_job_belongs_to_the_core(tmp_path: Path) -> None:
    w = BriefingWorld(tmp_path)
    w.at(0)
    assert w.ask() == "pc"
    w.at(60 * 24)  # the PC went and never delivered
    due = w.now - timedelta(hours=24)
    assert w.duties.take("briefing", JOB, due, timedelta(minutes=30))
    assert w.duties.jobs_in("briefing", "taken") == [JOB]  # found as the core's own job
    row = w.db.query("SELECT by FROM duties_done WHERE key = ?", (JOB,))[0]
    assert row["by"] == "core"


def test_44_02_a_stop_sent_while_an_answer_runs_acts_at_once() -> None:
    order: list[str] = []
    world: World

    async def slow(text: str) -> str:
        world.telegram.say(NOAH, "/stop")
        for _ in range(200):
            if order:
                break
            await asyncio.sleep(0.01)
        order.append("answer done")
        return "ok"

    world = World(on_text=slow)
    world.stopped = order  # type: ignore[assignment]

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot.set_owner(NOAH)
        world.telegram.say(NOAH, "Recherchiere lange")
        await bot.poll_once(http, timeout_s=0)

    run(world, scenario)
    assert order[:2] == ["Telegram /stop", "answer done"]  # the stop did not wait for the answer


def test_44_r1_a_release_older_than_the_stop_never_undoes_it() -> None:
    released: list[str] = []
    world = World()

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot._on_release = lambda: released.append("weiter") or "aufgehoben"  # noqa: SLF001
        bot.set_owner(NOAH)
        world.telegram.say(NOAH, "/weiter")
        world.telegram.say(NOAH, "/stop")
        world.telegram.say(NOAH, "/weiter")  # a release AFTER the stop still counts
        await bot.poll_once(http, timeout_s=0)

    run(world, scenario)
    assert world.stopped == ["Telegram /stop"]
    assert released == ["weiter"]  # only the later one
    assert any("der Not-Aus bleibt" in text for _, text in world.telegram.sent)


def test_44_08_r1_an_answer_without_ok_may_have_gone_out() -> None:
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    async def odd(request: web.Request) -> web.Response:
        return web.json_response({})  # delivered, but the answer says neither ok nor "no"

    async def scenario() -> None:
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", odd)
        server = TestServer(app)
        await server.start_server()
        try:
            bot = World().bot(str(server.make_url("")))
            bot.set_owner(NOAH)
            async with aiohttp.ClientSession() as http:
                with pytest.raises(TelegramError) as caught:
                    await bot.send(http, "Erinnerung")
            assert caught.value.maybe_sent
        finally:
            await server.close()

    asyncio.run(scenario())


def test_44_r2_a_stop_the_watcher_saw_beats_an_older_release_in_the_batch() -> None:
    released: list[str] = []
    world: World

    async def slow(text: str) -> str:
        world.telegram.say(NOAH, "/stop")  # #3 arrives while #1 runs; #2 (/weiter) is already stored
        for _ in range(200):
            if world.stopped:
                break
            await asyncio.sleep(0.01)
        return "ok"

    world = World(on_text=slow)

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot._on_release = lambda: released.append("weiter") or "aufgehoben"  # noqa: SLF001
        bot.set_owner(NOAH)
        world.telegram.say(NOAH, "Recherchiere lange")
        world.telegram.say(NOAH, "/weiter")
        await bot.poll_once(http, timeout_s=0)
        await bot.poll_once(http, timeout_s=0)  # the stored /stop is handled in order

    run(world, scenario)
    assert released == []  # the older /weiter never cleared the newer stop
    assert world.stopped and all(reason == "Telegram /stop" for reason in world.stopped)


def test_44_r3_a_recovered_stop_beats_an_older_stored_release() -> None:
    released: list[str] = []
    world = World()

    async def scenario(bot: TelegramBot, http: aiohttp.ClientSession) -> None:
        bot._on_release = lambda: released.append("weiter") or "aufgehoben"  # noqa: SLF001
        bot.set_owner(NOAH)
        with bot._db.transaction() as conn:  # noqa: SLF001 — /weiter #2 waits, /stop #3 was running
            conn.execute(
                "INSERT INTO telegram_inbox (update_id, message, status) VALUES (2, ?, 'new')",
                (json.dumps(_noah("/weiter")),),
            )
        _running(bot, 3, _noah("/stop"))
        restarted = world.bot(bot._base.rsplit("/bot", 1)[0])  # noqa: SLF001
        restarted._on_release = lambda: released.append("weiter") or "aufgehoben"  # noqa: SLF001
        await restarted.poll_once(http, timeout_s=0)

    run(world, scenario)
    assert world.stopped == ["Telegram /stop (nach Neustart)"]
    assert released == []
