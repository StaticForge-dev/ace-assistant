"""What must never fail quietly: twelve days of pause went unseen."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ace_desktop import health, services
from ace_desktop.voice import tts


class Kill:
    stopped = False

    def is_set(self) -> bool:
        return self.stopped


def make(found: dict[str, str | None], said: list[str]) -> tuple[services.HealthClock, list[float]]:
    now = [0.0]

    async def channel(text: str) -> None:
        said.append(text)

    checks = {name: (lambda n=name: found[n]) for name in found}
    return services.HealthClock(checks, [channel], killswitch=Kill(), clock=lambda: now[0]), now


def test_a_problem_is_told_on_the_second_round_only_once_then_daily() -> None:
    said: list[str] = []
    clock, now = make({"core": "Pause"}, said)
    asyncio.run(clock.round())
    assert said == []  # a restart's short gap stays silent
    asyncio.run(clock.round())
    asyncio.run(clock.round())
    assert said == ["Pause"]
    now[0] = 90_000.0
    asyncio.run(clock.round())
    assert said == ["Pause", "Pause"]


def test_a_logged_out_cli_is_told_in_the_first_round_and_only_once() -> None:
    said: list[str] = []

    async def channel(text: str) -> None:
        said.append(text)

    clock = services.HealthClock(
        {"claude": lambda: "Abgemeldet"}, [channel], killswitch=Kill(), at_once=("claude",)
    )
    asyncio.run(clock.round())
    asyncio.run(clock.round())
    assert said == ["Abgemeldet"]


def test_a_problem_that_went_away_counts_from_the_start_again() -> None:
    said: list[str] = []
    found: dict[str, str | None] = {"core": "Pause"}
    clock, _ = make(found, said)
    asyncio.run(clock.round())
    found["core"] = None
    asyncio.run(clock.round())
    found["core"] = "Pause"
    asyncio.run(clock.round())
    assert said == []
    asyncio.run(clock.round())
    assert said == ["Pause"]


def test_one_broken_check_or_channel_stops_nothing() -> None:
    said: list[str] = []

    async def down(text: str) -> None:
        raise OSError("Telegram weg")

    async def up(text: str) -> None:
        said.append(text)

    def broken() -> str | None:
        raise OSError("kaputt")

    clock = services.HealthClock({"x": broken, "y": lambda: "Pause"}, [down, up], killswitch=Kill())
    asyncio.run(clock.round())
    asyncio.run(clock.round())
    assert said == ["Pause"]


def test_a_hint_nobody_heard_comes_again_next_round() -> None:
    said: list[str] = []
    fail = [True]

    async def channel(text: str) -> None:
        if fail[0]:
            raise OSError("alle Wege weg")
        said.append(text)

    clock = services.HealthClock({"core": lambda: "Pause"}, [channel], killswitch=Kill())
    asyncio.run(clock.round())
    asyncio.run(clock.round())
    fail[0] = False
    asyncio.run(clock.round())
    assert said == ["Pause"]


def test_the_not_aus_keeps_it_quiet() -> None:
    said: list[str] = []
    clock, _ = make({"core": "Pause"}, said)
    asyncio.run(clock.round())
    clock._kill.stopped = True
    asyncio.run(clock.round())
    assert said == []


@pytest.mark.parametrize(
    ("stdout", "problem"),
    [('{"loggedIn": false}', True), ('{"loggedIn": true}', False), ("kein JSON", False), ("[]", False)],
)
def test_claude_login(stdout: str, problem: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "claude_path", lambda: "claude")
    text = health.claude_login(lambda *a, **k: SimpleNamespace(stdout=stdout))
    assert ("claude auth login" in (text or "")) is problem


def test_no_cli_is_a_problem_and_no_answer_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "claude_path", lambda: None)
    assert health.claude_login() is not None
    monkeypatch.setattr(health, "claude_path", lambda: "claude")

    def fails(*a: Any, **k: Any) -> Any:
        raise OSError("weg")

    assert health.claude_login(fails) is None


def test_core_pause() -> None:
    assert health.core_pause(None) is None
    fresh = SimpleNamespace(blocks=lambda **k: None)
    paused = SimpleNamespace(blocks=lambda **k: "Policy-Stand weicht ab")
    assert health.core_pause(fresh) is None and "weicht ab" in (health.core_pause(paused) or "")
    assert "ausrollen" in (health.core_pause(paused) or "")
    gone = SimpleNamespace(blocks=lambda **k: "Core nicht erreichbar")
    assert "ausrollen" not in (health.core_pause(gone) or "x")
    assert "Tailscale" in (health.core_pause(gone) or "")


def test_a_refused_voice_is_remembered_until_it_speaks_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tts, "REFUSED", set())
    assert health.voice_refused() is None
    tts.REFUSED.add("elevenlabs")
    assert "Schlüssel" in (health.voice_refused() or "")
    tts.REFUSED.discard("elevenlabs")
    assert health.voice_refused() is None


def test_low_elevenlabs_credits_are_told_before_videos_fall_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audit 7.02: a video costs ~3,600 credits; running out turns voice + sounds into the stand-in."""
    from ace_desktop import video_gen

    monkeypatch.setattr(video_gen, "eleven_ready", lambda: "key")
    monkeypatch.setattr(health, "_credits", {"at": None, "said": None})
    now, reads = [0.0], []

    def read(key: str) -> tuple[int, int, int]:
        reads.append(key)
        return (98_000, 100_000, 1_796_000_000)

    said = health.video_credits(now=lambda: now[0], read=read)
    assert said is not None and "2000 Credits" in said and "Neues Guthaben ab" in said
    now[0] += 3600  # within 6 hours: no new request, the same sentence
    assert health.video_credits(now=lambda: now[0], read=read) == said and len(reads) == 1
    now[0] += health.CREDITS_EVERY_S
    assert health.video_credits(now=lambda: now[0], read=lambda key: (1_000, 100_000, None)) is None  # plenty
    now[0] += health.CREDITS_EVERY_S
    assert health.video_credits(now=lambda: now[0], read=lambda key: None) is None  # unknown: no warning
    now[0] += health.CREDITS_EVERY_S
    odd = health.video_credits(now=lambda: now[0], read=lambda key: (99_999, 100_000, 10**15))  # Codex
    assert odd is not None and "Neues Guthaben" not in odd
    monkeypatch.setattr(video_gen, "eleven_ready", lambda: None)
    now[0] += health.CREDITS_EVERY_S
    assert health.video_credits(now=lambda: now[0], read=read) is None and len(reads) == 1  # no key: no call


def test_groq_failing_or_refused_is_told_ace_only_understands_slower(monkeypatch: pytest.MonkeyPatch) -> None:
    """18.11.: since 6.11. a third of Noah's sentences took ~2.9 s to understand (local fallback), unseen."""
    from collections import deque

    from ace_desktop.voice import stt

    monkeypatch.setattr(stt, "REFUSED", set())
    monkeypatch.setattr(stt, "CLOUD_TRIES", deque(maxlen=10))
    assert health.stt_fallback() is None
    stt.CLOUD_TRIES.extend([True, False, True, False, True])  # too few to judge
    assert health.stt_fallback() is None
    stt.CLOUD_TRIES.append(False)  # 3 of 6 fell back
    assert "3 von 6" in (health.stt_fallback() or "")
    stt.CLOUD_TRIES.extend([True] * 6)  # mostly fine again
    assert health.stt_fallback() is None
    stt.REFUSED.add("groq")
    assert "Schlüssel" in (health.stt_fallback() or "")
    assert "stt" in health.checks(None)


def test_the_claude_brain_failing_again_and_again_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    """19.11.: a rejected or dead Claude-API brain falls back to a weaker one sentence by sentence, unseen."""
    from collections import deque

    from ace_desktop.voice import brain

    monkeypatch.setattr(brain, "CLAUDE_TRIES", deque(maxlen=10))
    assert health.brain_fallback() is None
    brain.CLAUDE_TRIES.extend([True, False, True])  # too few to judge
    assert health.brain_fallback() is None
    brain.CLAUDE_TRIES.append(False)  # 2 of 4 failed
    assert "2 von 4" in (health.brain_fallback() or "")
    brain.CLAUDE_TRIES.extend([True] * 6)
    assert health.brain_fallback() is None
    assert "brain" in health.checks(None)


def test_asking_again_what_noah_answered_is_said(monkeypatch: Any) -> None:
    from collections import deque
    from datetime import datetime, timedelta

    from ace_desktop.voice import thread

    now = datetime(2026, 12, 18, 12, 0)
    monkeypatch.setattr(thread, "REPEATED", deque(maxlen=20))
    assert health.question_loops(now) is None
    thread.REPEATED.extend([now - timedelta(hours=30), now - timedelta(hours=1)])  # one old, one fresh
    assert health.question_loops(now) is None
    thread.REPEATED.append(now)
    assert "2-mal" in (health.question_loops(now) or "")
    assert "loops" in health.checks(None)


def test_a_trading_config_this_code_cannot_read_is_said(tmp_path: Any) -> None:
    """22.11.: a new market in trading.yaml before the restart — the running code refused it every minute."""
    from pathlib import Path

    real = Path(__file__).resolve().parents[2] / "config" / "trading.yaml"
    assert health.trading_config(real) is None
    broken = tmp_path / "trading.yaml"
    broken.write_text(real.read_text("utf-8").replace("LDO/USDT]", "LDO/USDT, PEPE/USDT]"), "utf-8")
    assert "Neustart" in (health.trading_config(broken) or "")
    assert health.trading_config(tmp_path / "missing.yaml") is None  # no trading set up: nothing stands
    assert "trading" in health.checks(None)


def test_noah_25_11_a_missing_brain_rulebook_is_said(tmp_path: Any) -> None:
    """The arena reads Noah's rulebook before every look — without it, that must not stay silent."""
    config = tmp_path / "trading.yaml"
    config.write_text("version: 1\n", encoding="utf-8")
    vault = tmp_path / "vault"
    (vault / "wiki" / "concepts").mkdir(parents=True)
    assert "Regelwerk" in (health.trading_rules(vault, config) or "")
    (vault / "wiki" / "concepts" / "Trading-Regelwerk (Arena).md").write_text(
        "# Regeln\n1. Warten.\n", "utf-8"
    )
    assert health.trading_rules(vault, config) is None
    assert health.trading_rules(tmp_path / "kein-vault", config) is None  # no Brain set up: nothing missing
    assert "trading_rules" in health.checks(None)


def test_a_hung_tailscale_gets_its_app_started_once_a_login_or_open_app_is_told(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """11./12.12.: after the PC was off Tailscale hung („NoState“) until Noah's app was opened."""
    import sys
    from types import SimpleNamespace

    from ace_desktop import health

    (tmp_path / "tailscale.exe").write_text("x")
    (tmp_path / "tailscale-ipn.exe").write_text("x")
    monkeypatch.setattr(health, "_TS_DIR", tmp_path)
    for name in ("_TASKLIST", "_EXPLORER"):
        (tmp_path / f"{name}.exe").write_text("x")
        monkeypatch.setattr(health, name, tmp_path / f"{name}.exe")
    monkeypatch.setattr(health, "_TS_STARTED", {"done": False})
    monkeypatch.setattr(sys, "platform", "win32")
    state, app_open, started = {"v": "NoState"}, {"v": False}, []

    def run(argv: list[str], **_k: Any) -> Any:
        if argv[0].endswith("_TASKLIST.exe"):
            return SimpleNamespace(
                stdout='"tailscale-ipn.exe","1"' if app_open["v"] else "INFO: none", returncode=0
            )
        return SimpleNamespace(stdout=json.dumps({"BackendState": state["v"]}))

    def check() -> str | None:
        return health.tailscale_stuck(run, lambda argv, **_k: started.append(argv))

    explorer = str(tmp_path / "_EXPLORER.exe")
    assert check() is None and started == [[explorer, str(tmp_path / "tailscale-ipn.exe")]]
    assert "neu öffnen" in (check() or "") and len(started) == 1  # once per hang, even if the app died
    state["v"] = "Running"
    assert check() is None  # running again: the next hang may start it once more
    state["v"] = "NoState"
    app_open["v"] = True
    assert "neu öffnen" in (check() or "") and len(started) == 1  # app open: never a second copy
    app_open["v"] = False
    assert check() is None and len(started) == 2
    state["v"] = "NeedsLogin"
    assert "anmelden" in (check() or "")
