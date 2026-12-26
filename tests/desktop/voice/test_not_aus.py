"""Not-Aus after Noah's live test 2026-10-14: a plain „Stopp“ froze Ace for good, nothing lifted it, and the
brain claimed it was off. Now: „Stopp“ only silences, „Not-Aus“ is the kill switch, Noah lifts it by voice,
button or Telegram — audited, never from Ace's own echo, and the brain knows the true state."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from ace_desktop import assistant
from ace_desktop.hud.apps import HudApps
from ace_desktop.hud.hub import HudHub
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice.context import brain_context
from pipecat.frames.frames import TTSSpeakFrame


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_str(self, data: str) -> None:
        self.sent.append(json.loads(data))


def _brain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, list[str], Clock]:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    clock = Clock()

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(kernel=kernel, llm_stream=None, on_sleep=on_sleep, clock=clock)
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame):
            said.append(frame.text)

    brain.push_frame = capture
    monkeypatch.setattr(brain, "broadcast_interruption", lambda: asyncio.sleep(0))
    return kernel, brain, said, clock


def test_a_plain_stopp_silences_but_never_pulls_the_kill_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kernel, brain, said, _ = _brain(tmp_path, monkeypatch)
    asyncio.run(brain._on_transcript("Stopp, stopp, stopp."))
    assert not kernel.killswitch.is_set() and not (tmp_path / "STOP").exists()
    assert said == []  # nothing ran on the screen: Ace just falls silent
    assert kernel.audit.events("killswitch") == []


def test_a_plain_stopp_drops_the_screen_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ace_desktop import agents

    kernel, brain, said, _ = _brain(tmp_path, monkeypatch)
    cancelled: list[str] = []
    monkeypatch.setattr(agents, "cancel_running", lambda agent: cancelled.append(agent) or ["Auftrag"])
    asyncio.run(brain._on_transcript("Ace, stopp!"))
    assert cancelled == ["operator"] and said == ["Abgebrochen."]
    assert not kernel.killswitch.is_set()


def test_not_aus_holds_and_noah_lifts_it_by_voice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kernel, brain, said, clock = _brain(tmp_path, monkeypatch)
    asyncio.run(brain._on_transcript("Ace, Not-Aus!"))
    assert kernel.killswitch.is_set() and (tmp_path / "STOP").exists()
    assert said[-1] == assistant.STOPPED_TEXT
    clock.now += 5
    brain._turn_began = (clock.now, False)
    asyncio.run(brain._on_transcript("Not-Aus aufheben"))
    assert not kernel.killswitch.is_set() and not (tmp_path / "STOP").exists()
    assert "aufgehoben" in said[-1]
    events = kernel.audit.events("killswitch")
    assert [e["kind"] for e in events] == ["killswitch.triggered", "killswitch.cleared"]
    assert [e["payload_redacted"]["channel"] for e in events] == ["voice", "voice"]


@pytest.mark.parametrize("speaking", [True, False])
def test_aces_own_voice_never_lifts_the_not_aus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, speaking: bool
) -> None:
    """Ace may name the phrase himself; through the speakers it must never count as Noah's."""
    kernel, brain, _, clock = _brain(tmp_path, monkeypatch)
    kernel.killswitch.trigger("Not-Aus (Stimme)")
    brain._bot_speaking = speaking
    brain._bot_quiet_since = clock.now - 0.4  # just stopped talking
    brain._turn_began = (clock.now, False)
    asyncio.run(brain._on_transcript("Not-Aus aufheben"))
    assert kernel.killswitch.is_set()


def test_a_late_transcript_of_aces_own_words_never_lifts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 2026-10-14: the speech began while Ace talked; its text only arrives 3 s after he stopped."""
    kernel, brain, _, clock = _brain(tmp_path, monkeypatch)
    kernel.killswitch.trigger("Not-Aus (Stimme)")
    brain._turn_began = (clock.now, True)  # captured while Ace was audible
    brain._bot_quiet_since = clock.now + 1
    clock.now += 4
    asyncio.run(brain._on_transcript("Not-Aus aufheben"))
    assert kernel.killswitch.is_set()


def test_without_a_measured_speech_start_voice_never_lifts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kernel, brain, _, clock = _brain(tmp_path, monkeypatch)
    kernel.killswitch.trigger("Not-Aus (Stimme)")
    clock.now += 60
    asyncio.run(brain._on_transcript("Not-Aus aufheben"))
    assert kernel.killswitch.is_set()


def test_a_failing_audit_keeps_the_not_aus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex 2026-10-14: a release nobody can trace must not happen."""
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    kernel.killswitch.trigger("Not-Aus-Taste")

    def broken(**_: Any) -> None:
        raise OSError("Platte voll")

    monkeypatch.setattr(kernel.audit, "append", broken)
    assert "bleibt aktiv" in assistant.release_stop(kernel, channel="hud")
    assert kernel.killswitch.is_set() and (tmp_path / "STOP").exists()


def test_lifting_when_nothing_is_stopped_says_so(tmp_path: Path) -> None:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    outcomes = assistant.handle_text(kernel, "Not-Aus aufheben")
    assert outcomes is not None and "nicht aktiv" in str(outcomes[0].result)
    assert kernel.audit.events("killswitch") == []


def test_every_refusal_under_the_not_aus_says_how_to_lift_it(tmp_path: Path) -> None:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    assistant.handle_text(kernel, "Not-Aus")
    outcomes = assistant.handle_text(kernel, "Notiz: Test")
    assert outcomes is not None and outcomes[0].error is not None
    assert "Not-Aus aufheben" in outcomes[0].error["message_de"]


def test_the_system_window_offers_the_button_only_while_stopped(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("ace_desktop.paths.data_dir", lambda: tmp_path)
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    hub, socket = HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])

    def buttons() -> list[str]:
        return [a["id"] for a in apps.build("system")["actions"]]

    assert buttons() == ["show:latency", "refresh"]
    kernel.killswitch.trigger("Not-Aus-Taste")
    assert buttons()[0] == "release_stop"

    async def press() -> bool:
        assert await apps.open("system")  # the desktop issued the button on this window
        return await apps.action("app-system", "release_stop")

    assert asyncio.run(press())
    assert not kernel.killswitch.is_set()
    assert kernel.audit.events("killswitch.cleared")[0]["payload_redacted"]["channel"] == "hud"
    toasts = [m["payload"]["text"] for m in socket.sent if m.get("kind") == "toast"]
    assert any("aufgehoben" in t for t in toasts)


def test_a_button_the_window_did_not_show_lifts_nothing(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("ace_desktop.paths.data_dir", lambda: tmp_path)
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    hub, socket = HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])

    async def press() -> bool:
        await apps.open("system")  # shown while NOT stopped: no release button issued
        kernel.killswitch.trigger("Telegram /stop")
        return await apps.action("app-system", "release_stop")

    assert not asyncio.run(press())
    assert kernel.killswitch.is_set()


def test_the_brain_knows_whether_the_not_aus_holds() -> None:
    class Memory:
        def items(self, limit: int) -> list[dict[str, Any]]:
            return []

    assert "NOT-AUS AKTIV" in brain_context(Memory(), stopped=lambda: True)
    assert "Not-Aus: aus" in brain_context(Memory(), stopped=lambda: False)


def test_telegram_weiter_lifts_the_not_aus() -> None:
    from ace_core.telegram import TelegramBot
    from ace_kernel.db import Database
    from aiohttp import web

    sent: list[str] = []
    released: list[bool] = []
    updates: list[dict[str, Any]] = []

    async def handle(request: web.Request) -> web.Response:
        body = await request.json()
        method = request.match_info["method"]
        if method == "getUpdates":
            fresh = [u for u in updates if u["update_id"] >= body.get("offset", 0)]
            return web.json_response({"ok": True, "result": fresh})
        if method == "sendMessage":
            sent.append(body["text"])
        return web.json_response({"ok": True, "result": {}})

    def say(text: str) -> None:
        updates.append(
            {"update_id": len(updates) + 1, "message": {"chat": {"id": 7, "type": "private"}, "text": text}}
        )

    async def on_text(text: str) -> str:
        return "?"

    def release() -> str:
        released.append(True)
        return "Not-Aus aufgehoben."

    async def scenario() -> None:
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        bot = TelegramBot(
            "T", Database(), on_text=on_text, on_stop=lambda r: None, on_release=release,
            api=f"http://127.0.0.1:{port}",
        )  # fmt: skip
        say(f"/pair {bot.start_pairing()}")
        say("/weiter")
        async with aiohttp.ClientSession() as http:
            await bot.poll_once(http, timeout_s=0)
        await runner.cleanup()

    asyncio.run(scenario())
    assert released == [True] and sent[-1] == "Not-Aus aufgehoben."
