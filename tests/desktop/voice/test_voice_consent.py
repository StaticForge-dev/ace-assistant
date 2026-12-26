"""Approvals by voice: Ace asks "Soll ich das für dich tun?", Noah says ja or nein."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.hud.approvals import HudApprovals
from ace_desktop.hud.hub import HudHub
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice import consent
from ace_kernel import Kernel, build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from pipecat.frames.frames import TTSSpeakFrame

CONFIG = Path(__file__).resolve().parents[3] / "config"


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("Ja.", "approved"),
        ("Ja, mach das, bitte.", "approved"),
        ("Ähm, ja bitte", "approved"),
        ("Auf jeden Fall.", "approved"),
        ("In Ordnung.", "approved"),
        ("Nein.", "denied"),
        ("Nein danke.", "denied"),
        ("Ja, nein, lieber nicht.", "denied"),  # NO before YES
        ("Ja, mach das nicht.", "denied"),
        ("Auf keinen Fall!", "denied"),
        ("Stopp", "denied"),
        ("Ja, aber öffne erst YouTube.", None),  # not a pure yes: no answer at all
        ("Wie spät ist es?", None),
        ("Bitte.", None),
        ("", None),
        ("Freigabe erteilt", "approved"),
        ("Freigabe ist erteilt.", "approved"),
        ("Freigabe nicht erteilt.", "denied"),
        ("Freigabe", None),  # no yes word: no answer
        ("Freigabe erteilt?", None),  # a question is no yes
        ("Ist das okay?", None),  # Codex r2: „ist“ is no filler
        ("Ist das in Ordnung?", None),
    ],
)
def test_no_before_yes_and_only_a_pure_yes_counts(text: str, answer: str | None) -> None:
    assert consent.parse(text) == answer


def test_the_question_reads_out_the_key_points() -> None:
    asked = consent.question(
        "Öffnet ein Programm oder eine Webseite (Name aus apps.yaml, Startmenü oder https-URL).",
        {"target": "https://www.example.com/news/"},
    )
    assert asked == "Öffnet ein Programm oder eine Webseite: example.com/news. Soll ich das für dich tun?"


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_str(self, data: str) -> None:
        self.sent.append(json.loads(data))


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls: int = 1):  # noqa: ANN202
    registry = ToolRegistry()
    kernel: Kernel = build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="voice-consent",
        registry=registry,
        home=tmp_path,
    )
    bought: list[str] = []

    @registry.tool(domain="payment", operation="purchase", mutating=True, name="payment.purchase")
    def purchase(item: str, shop: str = "amazon") -> str:
        """Kauft etwas (Testwerkzeug, policy.yaml: fragen)."""
        bought.append(item)
        return "gekauft"

    def handle_text(k: Any, text: str, ctx: ExecContext) -> Any:
        if "stopp" in text:  # like the real one: the kill switch, no tool call
            k.killswitch.trigger("Ace stopp")
            return []
        ctx.add_provenance("noah")
        return [k.executor.execute("payment.purchase", {"item": f"Mikro {i}"}, ctx) for i in range(calls)]

    monkeypatch.setattr(brain_mod.assistant, "handle_text", handle_text)
    hub, socket = HudHub(), FakeSocket()
    hub.add(socket)
    approvals = HudApprovals(kernel, hub)
    clock = Clock()

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel,
        llm_stream=None,
        on_sleep=on_sleep,
        on_approval=approvals.offer,
        decide=lambda i, n, d: approvals.decide(i, n, d, channel="voice"),
        targets=lambda: brain_mod.reflex.Targets({}, {"kauf": "x"}),
        clock=clock,
    )
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame):
            said.append(frame.text)

    brain.push_frame = capture
    return kernel, brain, bought, said, socket, clock


def _decision(kernel: Kernel) -> tuple[str | None, str | None]:
    with kernel.approvals._db.transaction() as conn:
        row = conn.execute("SELECT decision, channel FROM approvals").fetchone()
    return row["decision"], row["channel"]


async def _command(brain: Any) -> None:
    await brain._on_transcript("starte kauf")  # a reflex hit (target "kauf") → the patched handle_text
    await asyncio.gather(*brain._jobs)


def test_ja_runs_exactly_the_approved_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kernel, brain, bought, said, socket, _ = _setup(tmp_path, monkeypatch)

    async def scenario() -> None:
        await _command(brain)
        await brain._on_transcript("Ja, mach das, bitte.")
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert said[0] == "Kauft etwas: Mikro 0. Soll ich das für dich tun?"  # default "amazon" not read out
    assert bought == ["Mikro 0"] and said[1:] == ["Mache ich.", "Erledigt."]
    assert [m["kind"] for m in socket.sent][:2] == ["approval", "approval.closed"]  # the card goes away too
    assert _decision(kernel) == ("approved", "voice")


def test_nein_runs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, brain, bought, said, _, _ = _setup(tmp_path, monkeypatch)

    async def scenario() -> None:
        await _command(brain)
        await brain._on_transcript("Nein, lieber nicht.")
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert bought == [] and said[-1] == "In Ordnung — ich lasse es."


def test_only_the_very_next_sentence_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Something else in between → the question is gone; a later "ja" approves nothing (the card stays)."""
    _, brain, bought, _, socket, _ = _setup(tmp_path, monkeypatch)

    async def scenario() -> None:
        await _command(brain)
        await brain._on_transcript("Wie wird das Wetter?")  # no brain configured: answered, not an approval
        await brain._on_transcript("Ja.")
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert bought == [] and "approval.closed" not in [m["kind"] for m in socket.sent]


def test_a_late_ja_approves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, brain, bought, _, _, clock = _setup(tmp_path, monkeypatch)

    async def scenario() -> None:
        await _command(brain)
        clock.now += consent.ANSWER_WINDOW_S + 1
        await brain._on_transcript("Ja.")
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert bought == []


def test_a_stop_never_approves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kernel, brain, bought, _, _, _ = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(brain, "broadcast_interruption", lambda: asyncio.sleep(0))

    async def scenario() -> None:
        await _command(brain)
        await brain._on_transcript("Ace stopp")
        await brain._on_transcript("Ja.")
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert bought == []
    assert _decision(kernel) == (None, None)


def test_several_approvals_at_once_are_never_answered_by_one_ja(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, brain, bought, said, _, _ = _setup(tmp_path, monkeypatch, calls=2)

    async def scenario() -> None:
        await _command(brain)
        await brain._on_transcript("Ja.")
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert bought == [] and "Karte" in said[0]  # cards only


def test_a_window_handle_is_only_left_out_for_the_bound_window_with_its_title() -> None:
    bound = {"goal": "klick OK", "window": "hwnd:7", "title": "Rechner"}
    assert consent.question("Erledigt einen Auftrag: …", bound) == (
        "Erledigt einen Auftrag: klick OK, Rechner. Soll ich das für dich tun?"
    )
    assert consent.question("Erledigt einen Auftrag", {"goal": "x", "window": "hwnd:7"}) is None  # no title
    assert consent.question("Tippt Text", {"text": "hwnd:7", "window": "Rechner"}) is None  # another field


def test_a_blank_title_never_stands_in_for_the_window() -> None:
    assert consent.question("Erledigt", {"goal": "klick OK", "window": "hwnd:7", "title": " "}) is None


def test_mikro_aus_mutes_the_hud_microphone_and_says_how_to_undo_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noah 2026-09-27: "ich will die Möglichkeit haben, mein Mikro für Ace zu muten"."""
    from pipecat.frames.frames import OutputTransportMessageUrgentFrame

    _kernel, brain, bought, said, _socket, _clock = _setup(tmp_path, monkeypatch)
    sent: list[dict[str, Any]] = []
    speak = brain.push_frame

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, OutputTransportMessageUrgentFrame):
            sent.append(frame.message)
        await speak(frame, direction)

    brain.push_frame = capture
    asyncio.run(brain._on_transcript("Mach dein Mikro aus."))
    assert {"type": "mic", "on": False} in sent
    assert any("Alt M" in s for s in said)  # how to get it back without the voice
    assert bought == []  # never a tool call, never the brain
    sent.clear()
    asyncio.run(brain._on_transcript("Mikro an"))
    assert not any(m.get("type") == "mic" for m in sent)  # heard = it is on; nothing to switch


def test_the_mic_goes_off_even_when_the_voice_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex review 2026-09-27: OFF first — a hanging or failing TTS must never keep the mic on."""
    from pipecat.frames.frames import OutputTransportMessageUrgentFrame

    _kernel, brain, _bought, _said, _socket, _clock = _setup(tmp_path, monkeypatch)
    sent: list[dict[str, Any]] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, OutputTransportMessageUrgentFrame):
            sent.append(frame.message)
        elif isinstance(frame, TTSSpeakFrame):
            raise RuntimeError("TTS kaputt")

    brain.push_frame = capture
    with pytest.raises(RuntimeError):
        asyncio.run(brain._on_transcript("Mikro aus"))
    assert {"type": "mic", "on": False} in sent
