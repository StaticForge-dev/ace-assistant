"""PLAN §8 „meldet Ergebnisse in Sprechpausen“ (Codex audit 8.06): news waits for Noah's pause."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from ace_desktop.voice import server


class Brain:
    def __init__(self, awake: bool = True) -> None:
        self._speaking = True
        self.said: list[tuple[str, bool]] = []
        self.awake, self.missed = awake, []

    def _is_awake(self) -> bool:
        return self.awake

    async def _say(self, text: str) -> None:
        self.said.append((text, self._speaking))


def test_asleep_ace_says_nothing_and_keeps_the_news_for_later() -> None:
    """Noah 19.11.: „Ace soll nicht reden, wenn er schläft … sobald er wach ist, frag ich ihn“."""
    brain = Brain(awake=False)
    fake = SimpleNamespace(_brain=brain, _session=object())
    asyncio.run(server.VoiceServer._announce_by_voice(fake, "Der Auftrag ist fertig."))  # type: ignore[arg-type]
    assert brain.said == [] and brain.missed == ["Der Auftrag ist fertig."]  # no raise: no voice retry


def test_falling_asleep_while_waiting_for_noahs_pause_keeps_the_news_silent(monkeypatch) -> None:  # noqa: ANN001
    """Codex r1: the wake state is checked right before speaking, not only before the wait."""
    monkeypatch.setattr(server, "ANNOUNCE_POLL_S", 0.01)
    brain = Brain()

    async def run() -> None:
        fake = SimpleNamespace(_brain=brain, _session=object())
        task = asyncio.create_task(server.VoiceServer._announce_by_voice(fake, "Wecker"))  # type: ignore[arg-type]
        await asyncio.sleep(0.03)
        brain.awake = False  # „Gute Nacht“ during the wait
        await task

    asyncio.run(run())
    assert brain.said == [] and brain.missed == ["Wecker"]


def test_a_result_waits_while_noah_speaks_and_comes_once_in_his_pause(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(server, "ANNOUNCE_POLL_S", 0.01)
    brain = Brain()
    fake = SimpleNamespace(_brain=brain, _session=object())

    async def run() -> None:
        task = asyncio.create_task(server.VoiceServer._announce_by_voice(fake, "Der Auftrag ist fertig."))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        assert brain.said == []
        brain._speaking = False  # his pause
        await task

    asyncio.run(run())
    assert brain.said == [("Der Auftrag ist fertig.", False)]  # exactly once, in the pause


def test_a_very_long_talk_is_never_interrupted_the_voice_channel_reports_nothing_sent(monkeypatch) -> None:  # noqa: ANN001
    """Codex audit 9.03: after the cap the news is NOT said over Noah — the channel raises, so the clocks
    keep it for a retry and the HUD channel beside it still shows it."""
    monkeypatch.setattr(server, "ANNOUNCE_POLL_S", 0.01)
    monkeypatch.setattr(server, "ANNOUNCE_WAIT_S", 0.03)
    brain = Brain()
    with pytest.raises(RuntimeError, match="spricht noch"):
        fake = SimpleNamespace(_brain=brain, _session=object())
        asyncio.run(server.VoiceServer._announce_by_voice(fake, "Wecker"))  # type: ignore[arg-type]
    assert brain.said == []  # never over his words
