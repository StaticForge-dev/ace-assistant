"""M9d — Ace notices his own errors and offers the fix; nothing runs without Noah."""

from __future__ import annotations

import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ace_desktop import agents
from ace_desktop.action_log import ActionLog
from ace_desktop.agents import AgentBoard
from ace_desktop.reflex.dev import parse
from ace_desktop.self_repair import RepairWatch
from ace_kernel.db import Database
from aiohttp import web


def _log(tmp_path: Path, now: datetime) -> ActionLog:
    return ActionLog(tmp_path / "actions.jsonl", clock=lambda: now)


def test_a_tool_failing_twice_becomes_one_proposal_with_its_reasons(tmp_path: Path) -> None:
    now = datetime(2026, 11, 7, 1, 0)
    log = _log(tmp_path, now)
    log.note("input.click_on", ok=False, text="An Aces eigene Dateien geht Ace nicht ran", kind="call")
    watch = RepairWatch(log, clock=lambda: now)
    assert watch.check() is None  # once is chance
    log.note("input.click_on", ok=False, text="An Aces eigene Dateien geht Ace nicht ran", kind="call")
    said = watch.check()
    assert said is not None and "input.click_on" in said and "Ja, reparier das" in said
    assert watch.check() is None  # never twice for the same tool
    goal = watch.take()
    assert goal is not None and "input.click_on" in goal and "eigene Dateien" in goal and "Sicherheit" in goal
    assert watch.take() is None  # a yes starts it once


def test_expected_failures_and_old_ones_are_no_bug(tmp_path: Path) -> None:
    now = datetime(2026, 11, 7, 1, 0)
    log = _log(tmp_path, now - timedelta(hours=2))
    log.note("mail.send", ok=False, text="x", kind="call")
    log.note("mail.send", ok=False, text="x", kind="call")  # two hours ago
    recent = _log(tmp_path, now)
    recent.note("telegram.send", ok=False, text="Nicht ausgeführt: Freigabe abgelehnt", kind="call")
    recent.note("telegram.send", ok=False, text="Nicht ausgeführt: Freigabe abgelehnt", kind="call")
    recent.note("dev.start", ok=False, text="kaputt", kind="call")
    recent.note("dev.start", ok=False, text="kaputt", kind="call")  # the repairer never repairs itself
    assert RepairWatch(recent, clock=lambda: now).check() is None


def test_repeated_honesty_catches_are_offered_too(tmp_path: Path) -> None:
    now = datetime(2026, 11, 7, 1, 0)
    log = _log(tmp_path, now)
    for _ in range(2):
        log.note("honesty", ok=False, text="Behauptung ohne Beleg ersetzt", kind="gate")
    watch = RepairWatch(log, clock=lambda: now)
    assert "nicht belegen" in (watch.check() or "")
    assert "nie lockern" in (watch.take() or "")


def test_noahs_yes_is_understood() -> None:
    for sentence in ("Ja, reparier das", "Reparier das", "ja reparier dich", "Ace, reparier das bitte"):
        call = parse(sentence)
        assert call is not None and call.tool == "dev.repair", sentence


def test_a_rough_yes_counts_only_while_a_proposal_waits(tmp_path: Path) -> None:
    """Live 11.11.: „Ja, gerne, behebe den Fehler“ missed the exact phrase, the brain planned a web-only
    project and asked Noah to run PowerShell. While a proposal waits, the rough yes is the yes."""
    from ace_desktop import self_repair

    now = datetime(2026, 11, 11, 22, 10)
    log = _log(tmp_path, now)
    rough = (
        "Ja, gerne, behebe den Fehler.",
        "Ok, fix das",
        "Ja klar, korrigier den Fehler",
        "Ja, behebe das bitte",
    )
    clock = {"now": now}
    watch = RepairWatch(log, clock=lambda: clock["now"])
    self_repair.use(watch)
    try:
        assert all(parse(s) is None for s in rough)  # nothing waits: the brain decides what „das“ is
        for _ in range(2):
            log.note("honesty", ok=False, text="Behauptung ohne Beleg ersetzt", kind="gate")
        assert watch.check() is not None and watch.pending()
        watch.heard("Ja …")
        for sentence in rough:
            call = parse(sentence)
            assert call is not None and call.tool == "dev.repair", sentence
        # no yes word, an unrelated object or a bare yes: never the repair (Codex r1)
        for other in ("Ja", "Was ist der Fehler?", "behebe den Fehler in der Mail", "behebe das bitte",
                      "korrigier sie"):  # fmt: skip
            assert parse(other) is None, other
        watch.heard("Ich will die Mail korrigieren")  # the talk moved on (Codex r2): no rough yes any more
        watch.heard("Ja, korrigier das")
        assert not watch.pending() and parse("Ja, gerne, behebe den Fehler.") is None
        clock["now"] = now + timedelta(minutes=6)  # the talk moved on: only the exact phrase still counts
        assert parse("Ja, gerne, behebe den Fehler.") is None
        call = parse("Ja, reparier das")
        assert call is not None and call.tool == "dev.repair"
    finally:
        self_repair.use(None)


def test_the_brain_gets_the_dev_tools_for_a_fix_never_only_a_project() -> None:
    from ace_desktop.voice import brain_tools

    class _Reg:
        def get(self, name: str) -> Any:
            return SimpleNamespace(name=name, taint_source=None)

    names = [s.name for s in brain_tools.select("Ja, gerne, behebe den Fehler", _Reg())]
    assert "dev.repair" in names
    every = [s.name for s in brain_tools.select("x", _Reg(), wide=True)]
    assert "dev.start" not in names and "dev.start" not in every  # a model never writes a dev goal (Codex r1)
    assert "dev.repair" in [s.name for s in brain_tools.select("x", _Reg(), wide=True)]
    assert "nie projects_plan" in brain_tools.TOOLS_NOTE


# --- after the merge: Ace restarts himself (M9d „Ace startet sich selbst neu“) -----------------------------


class _Kill:
    def __init__(self) -> None:
        self.on = False

    def is_set(self) -> bool:
        return self.on


class _Loop:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def call_soon_threadsafe(self, fn: Any) -> None:
        self.calls.append(fn)


def _server(monkeypatch: pytest.MonkeyPatch, *, restartable: bool) -> Any:
    from ace_desktop.voice import server

    monkeypatch.setattr(server, "RESTART_POLL_S", 0.01)
    monkeypatch.setattr(server, "RESTART_SAY_S", 0.0)
    if restartable:
        monkeypatch.setenv("ACE_RESTARTABLE", "1")
    else:
        monkeypatch.delenv("ACE_RESTARTABLE", raising=False)
    said: list[str] = []
    fake = SimpleNamespace(_loop=_Loop(), kernel=SimpleNamespace(killswitch=_Kill()), restart_requested=False,
                           _restart_pending=False, _notify_from_thread=said.append, said=said)  # fmt: skip
    return fake


def _until(check: Any) -> None:
    for _ in range(300):
        if check():
            return
        time.sleep(0.01)


def _end(fake: Any) -> None:
    """Stop the restart thread (it would otherwise wait forever on the fake loop) and join it."""
    fake._restart_pending = False
    fake.kernel.killswitch.on = True
    for call in fake._loop.calls:
        call()  # with Not-Aus: refuses, the thread wakes up and ends
    fake._restart_thread.join(timeout=2)
    assert not fake._restart_thread.is_alive()


def test_restart_waits_for_running_jobs_and_a_stop_then_ends_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop.voice.server import VoiceServer

    board = AgentBoard(Database(tmp_path / "d.db"))
    agents.use_board(board)
    fake = _server(monkeypatch, restartable=True)
    fake.kernel.killswitch.on = True
    try:
        with agents.activity("producer", "Video rendern"):
            assert VoiceServer.restart_soon(fake) is True
            assert VoiceServer.restart_soon(fake) is True  # a second merge: still ONE restart
            time.sleep(0.1)
            assert fake._loop.calls == [] and fake.said == []  # a job runs: no restart, however long
        time.sleep(0.1)
        assert fake._loop.calls == [] and not board.closing  # Not-Aus holds: still none
        fake.kernel.killswitch.on = False
        _until(lambda: fake._loop.calls)
        assert fake.said and "starte mich jetzt kurz neu" in fake.said[0]
        # Codex r1: once Ace has said it, nothing new starts that the restart would cut off
        with pytest.raises(RuntimeError, match="startet gerade neu"), agents.activity("operator", "pc.do"):
            pass
        # Codex r2: a Not-Aus that lands just before the loop runs the last step still wins
        fake.kernel.killswitch.on = True
        fake._loop.calls.pop()()
        assert not fake.restart_requested and not board.closing
        fake.kernel.killswitch.on = False
        _until(lambda: fake._loop.calls)
        with pytest.raises(web.GracefulExit):  # run_app ends like Strg+C, every shutdown hook runs
            fake._loop.calls[-1]()  # stays listed: _end wakes the thread with it (a real Ace ends here)
        assert fake.restart_requested  # → cli_serve returns RESTART_EXIT
    finally:
        agents.use_board(None)
        _end(fake)


def test_a_not_aus_during_the_announcement_wins_and_reopens_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop.voice.server import VoiceServer

    board = AgentBoard(Database(tmp_path / "d.db"))
    agents.use_board(board)
    fake = _server(monkeypatch, restartable=True)
    fake._notify_from_thread = lambda text: (
        fake.said.append(text),
        setattr(fake.kernel.killswitch, "on", True),
    )
    try:
        VoiceServer.restart_soon(fake)
        _until(lambda: fake.said)
        time.sleep(0.1)
        assert fake._loop.calls == [] and not fake.restart_requested
        assert not board.closing  # and work may start again
        with agents.activity("operator", "pc.do"):
            pass
    finally:
        agents.use_board(None)
        _end(fake)


def test_without_start_ace_s_loop_there_is_no_restart_and_the_old_sentence_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop import self_repair
    from ace_desktop.tools.dev import restart_after_merge
    from ace_desktop.voice.server import VoiceServer

    fake = _server(monkeypatch, restartable=False)
    assert VoiceServer.restart_soon(fake) is False  # nobody would start Ace again — never exit
    self_repair.use_restart(None)
    assert self_repair.restart_soon() is False
    assert restart_after_merge(tmp_path, {"base": "x", "commit_sha": "y"}) is None


def test_the_restart_sentence_names_what_it_does_not_cover(tmp_path: Path) -> None:
    from ace_desktop import self_repair
    from ace_desktop.tools.dev import restart_after_merge

    def git(*args: str) -> str:
        cmd = ["git", "-c", "user.name=T", "-c", "user.email=t@x", *args]
        return subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=True).stdout.strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("x = 1\n", "utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "a.py").write_text("x = 2\n", "utf-8")
    git("commit", "-qam", "py")
    python_only = git("rev-parse", "HEAD")
    (tmp_path / "apps/hud/src/renderer").mkdir(parents=True)
    (tmp_path / "apps/hud/src/renderer/x.ts").write_text("1\n", "utf-8")
    git("add", "-A")
    git("commit", "-qm", "hud")
    hud = git("rev-parse", "HEAD")
    asked: list[int] = []
    self_repair.use_restart(lambda: asked.append(1) or True)
    try:
        said = restart_after_merge(tmp_path, {"base": base, "commit_sha": python_only})
        assert said is not None and "starte mich gleich selbst neu" in said and "Ace-OS" not in said
        said = restart_after_merge(tmp_path, {"base": python_only, "commit_sha": hud})
        assert said is not None and "Ace-OS wirkt erst" in said  # never claims the HUD is live
        said = restart_after_merge(tmp_path, {"base": "kaputt", "commit_sha": hud})
        assert said is not None and "Ace-OS wirkt erst" in said  # files unknown: the careful sentence
    finally:
        self_repair.use_restart(None)
    assert len(asked) == 3


def test_cli_serve_ends_with_the_restart_code_only_when_asked() -> None:
    import inspect

    from ace_desktop.voice import server

    assert server.RESTART_EXIT == 75  # start-ace.cmd checks exactly this code
    assert "RESTART_EXIT if server.restart_requested else 0" in inspect.getsource(server.cli_serve)
    script = (Path(__file__).resolve().parents[2] / "start-ace.cmd").read_text("utf-8")
    assert 'if "%errorlevel%"=="75"' in script and 'set "ACE_RESTARTABLE=1"' in script


def test_a_logged_out_claude_is_no_bug_to_repair(tmp_path: Path) -> None:
    """20.11.: after a crash the CLI was logged out — pc.do failed twice and Ace offered a code fix; the
    health check already tells Noah to log in."""
    now = datetime(2026, 11, 20, 20, 36)
    log = _log(tmp_path, now)
    for _ in range(2):
        text = "Ich sehe gerade nichts: Claude meldet einen Fehler: Not logged in · Please run /login"
        log.note("pc.do", ok=False, text=text, kind="call")
    assert RepairWatch(log, clock=lambda: now).check() is None


def test_approval_cards_a_usage_limit_and_a_busy_search_are_no_bug(tmp_path: Path) -> None:
    """Live 23.11.: two approval cards (``needs_approval``) and Claude's „5-hour limit“ made Ace offer to
    „repair“ pc.do and apps.open — none of them is a code bug."""
    now = datetime(2026, 11, 23, 17, 50)
    log = _log(tmp_path, now)
    log.note("apps.open", ok=False, text="needs_approval", kind="call")
    log.note("apps.open", ok=False, text="needs_approval", kind="call")
    log.note("pc.do", ok=False, text="needs_approval", kind="call")
    log.note("pc.do", ok=False, text="pc.do ist fehlgeschlagen: You've hit your 5-hour limit", kind="call")
    log.note("screen.look", ok=False, text="You've hit your 5-hour limit · resets 8:10pm", kind="call")
    log.note("screen.look", ok=False, text="You've hit your 5-hour limit · resets 8:10pm", kind="call")
    log.note("web.search", ok=False, text="Ich suche gerade schon im Web — einen Moment.", kind="call")
    log.note("web.search", ok=False, text="Ich suche gerade schon im Web — einen Moment.", kind="call")
    assert RepairWatch(log, clock=lambda: now).check() is None


def test_posting_tools_are_never_offered_for_self_repair(tmp_path) -> None:  # noqa: ANN001
    """Live 18.12.: Noah said „ja, repariere das“ for social.plan_clip — posting code is protected, the run
    ended „nicht übernehmbar“. Asking him for a fix that cannot land is worse than saying nothing."""
    import json
    from datetime import datetime

    from ace_desktop.self_repair import RepairWatch

    now = datetime(2026, 12, 18, 21, 0)

    class Log:
        KEEP = 50

        def recent(self, n: int) -> list[dict]:
            return [
                {"ts": now.isoformat(), "tool": "social.plan_clip", "ok": False, "text": json.dumps("kaputt")}
            ] * 3

    assert RepairWatch(Log(), clock=lambda: now).check() is None
