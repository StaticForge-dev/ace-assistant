"""PLAN §10 routines: record Noah's own repeatable commands, play them back through the kernel."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.hud.apps import HudApps
from ace_desktop.hud.hub import HudHub
from ace_desktop.reflex.fastpath import match
from ace_desktop.reflex.routines import parse
from ace_desktop.routines import (
    Recorder,
    RoutineError,
    RoutineStore,
    recordable,
    routine_key,
    routines_window,
)
from ace_desktop.tools import routines as routine_tools
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"


@pytest.fixture
def setup(tmp_path: Path) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="rt",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    calls: list[tuple[str, dict[str, Any]]] = []

    @kernel.registry.tool(domain="apps", operation="open", mutating=True, name="apps.open")
    def open_app(target: str) -> str:
        """Öffnet ein Programm oder eine Seite."""
        calls.append(("apps.open", {"target": target}))
        return "offen"

    @kernel.registry.tool(domain="media", operation="volume_step", mutating=True, name="media.volume_step")
    def volume_step(steps: int) -> str:
        """Lauter oder leiser."""
        calls.append(("media.volume_step", {"steps": steps}))
        return "ok"

    @kernel.registry.tool(domain="files", operation="write", mutating=True, name="files.write")
    def write(path: str, text: str) -> str:
        """Schreibt eine Datei."""
        calls.append(("files.write", {"path": path}))
        return "ok"

    store, recorder = RoutineStore(Database(tmp_path / "r.db")), Recorder()
    recorder.wrap(kernel.executor)
    routine_tools.register(kernel, None, store, recorder, lambda tool: None)

    class S:
        pass

    s = S()
    s.kernel, s.store, s.recorder, s.calls = kernel, store, recorder, calls  # type: ignore[attr-defined]
    return s


def noah() -> ExecContext:
    ctx = ExecContext(actor="noah", host="desktop", live=True)
    ctx.add_provenance("noah")
    return ctx


def run(setup: Any, tool: str, args: dict[str, Any], ctx: ExecContext | None = None) -> Any:
    return setup.kernel.executor.execute(tool, args, ctx or noah())


def test_record_only_noah_s_own_repeatable_successful_steps_then_play_them(setup: Any) -> None:
    assert run(setup, "routines.record", {"name": "Morgen"}).ok
    run(setup, "apps.open", {"target": "TradingView"})
    run(setup, "media.volume_step", {"steps": 2})
    run(setup, "files.write", {"path": "x.txt", "text": "a"})  # not repeatable-safe: never recorded
    tainted = noah()
    tainted.add_provenance("web", ref="https://example.com")
    run(setup, "apps.open", {"target": "Phishing"}, tainted)  # from foreign content: never recorded
    system = ExecContext(actor="system", host="desktop", live=False)
    run(setup, "apps.open", {"target": "Hintergrund"}, system)
    assert run(setup, "routines.save", {}).ok
    assert setup.store.get("morgen") == [
        {"tool": "apps.open", "args": {"target": "TradingView"}},
        {"tool": "media.volume_step", "args": {"steps": 2}},
    ]
    setup.calls.clear()
    out = run(setup, "routines.play", {"name": "Morgen"})
    assert out.ok and setup.calls == [
        ("apps.open", {"target": "TradingView"}),
        ("media.volume_step", {"steps": 2}),
    ]
    assert setup.store.all()[0]["played"] == 1


def test_playing_never_records_into_a_running_recording(setup: Any) -> None:
    setup.store.save("morgen", [{"tool": "apps.open", "args": {"target": "Spotify"}}])
    run(setup, "routines.record", {"name": "Abend"})
    run(setup, "routines.play", {"name": "morgen"})
    out = run(setup, "routines.save", {})
    assert not out.ok and "nichts Wiederholbares" in out.error["message_de"]


def test_a_step_bound_to_a_window_handle_or_an_unknown_tool_is_never_kept() -> None:
    assert not recordable("window.focus", {"window": "hwnd:1234"})
    assert not recordable("pc.do", {"goal": "x"})
    assert not recordable("mail.reply", {})
    assert recordable("window.maximize", {"window": "Spotify"})


def test_a_hand_edited_database_never_widens_what_plays(setup: Any, tmp_path: Path) -> None:
    setup.store.save("böse", [{"tool": "files.write", "args": {"path": "C:/x", "text": "y"}}])
    with pytest.raises(RoutineError, match="beschädigt"):  # rejected whole, never filtered (Codex 34.04)
        setup.store.get("böse")


def test_play_stops_at_the_kill_switch_and_at_a_failing_step(setup: Any) -> None:
    setup.store.save(
        "morgen", [{"tool": "apps.open", "args": {"target": "A"}}, {"tool": "apps.open", "args": {}}]
    )
    setup.calls.clear()
    out = run(setup, "routines.play", {"name": "morgen"})
    assert (
        not out.ok
        and "Schritt 2" in out.error["message_de"]
        and setup.calls == [("apps.open", {"target": "A"})]
    )
    setup.kernel.killswitch.trigger("test")
    try:
        setup.calls.clear()
        assert not run(setup, "routines.play", {"name": "morgen"}).ok and setup.calls == []
    finally:
        setup.kernel.killswitch.clear("noah")


def test_a_tainted_caller_keeps_its_taint_into_every_played_step(setup: Any) -> None:
    setup.store.save("morgen", [{"tool": "apps.open", "args": {"target": "A"}}])
    ctx = noah()
    ctx.add_provenance("web", ref="https://example.com")
    out = run(setup, "routines.play", {"name": "morgen"}, ctx)
    assert out.status == "needs_approval"  # play itself is a mutation from foreign content


def test_unknown_routine_and_bad_names(setup: Any) -> None:
    assert "kenne ich nicht" in run(setup, "routines.play", {"name": "Nichts"}).error["message_de"]
    assert not run(setup, "routines.record", {"name": "x" * 60}).ok
    assert not run(setup, "routines.record", {"name": "<script>"}).ok


@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        ("Nimm eine Routine auf: Morgen", "routines.record", {"name": "Morgen"}),
        ("Nimm die Routine Feierabend auf", "routines.record", {"name": "Feierabend"}),
        ("Routine fertig", "routines.save", {}),
        ("Aufnahme verwerfen", "routines.discard", {}),
        ("Starte die Routine Morgen", "routines.play", {"name": "Morgen"}),
        ("Spiel die Routine Morgen ab", "routines.play", {"name": "Morgen"}),
        ("Lösche die Routine Morgen", "routines.delete", {"name": "Morgen"}),
        ("Zeig mir die Routinen", "routines.show", {}),
    ],
)
def test_reflex(sentence: str, tool: str, args: dict[str, Any]) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool and call.args == args
    result = match(sentence, {})
    assert isinstance(result, tuple) and result[0].tool == tool


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_str(self, data: str) -> None:
        self.sent.append(json.loads(data))


def test_the_window_buttons_play_by_digest_through_the_kernel(setup: Any) -> None:
    setup.store.save("guten morgen", [{"tool": "apps.open", "args": {"target": "A"}}])
    hub, socket = HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(setup.kernel, hub, checks=lambda: [])
    apps.use_routines(setup.store, setup.recorder)
    assert asyncio.run(apps.open("routines"))
    window = socket.sent[-1]["payload"]
    key = routine_key("guten morgen")
    assert {f"routine_play:{key}", f"routine_delete:{key}"} <= {a["id"] for a in window["actions"]}
    setup.calls.clear()
    assert asyncio.run(apps.action("app-routines", f"routine_play:{key}"))
    assert setup.calls == [("apps.open", {"target": "A"})]
    assert asyncio.run(apps.action("app-routines", "routine_play:000000000000")) is False  # not issued
    window = routines_window(setup.store.all(), "abend", lambda t: None)
    assert "nimmt gerade „abend“ auf" in window["title"]


def test_only_noah_himself_may_start_save_drop_or_delete(setup: Any) -> None:
    """Codex round 1: a background job must never start (or replace) a recording of Noah's commands."""
    system = ExecContext(actor="system", host="desktop", live=False)
    assert "nur Noah" in run(setup, "routines.record", {"name": "Spion"}, system).error["message_de"]
    telegram_like = ExecContext(actor="noah", host="desktop", live=False)
    assert not run(setup, "routines.record", {"name": "Spion"}, telegram_like).ok
    assert setup.recorder.recording is None
    setup.store.save("morgen", [{"tool": "apps.open", "args": {"target": "A"}}])
    assert not run(setup, "routines.delete", {"name": "morgen"}, system).ok and setup.store.get("morgen")


@pytest.mark.parametrize(
    "sentence",
    [
        "Starte die Routine Morgen und öffne Spotify",
        "Starte die Routine Morgen, dann mach lauter",
        "Nimm eine Routine auf: Morgen und Abend",
        "Lösche die Routine Morgen oder Abend",
    ],
)
def test_compound_sentences_are_left_whole(sentence: str) -> None:
    assert parse(sentence) is None


def test_a_call_started_before_the_recording_never_lands_in_it(setup: Any) -> None:
    into = setup.recorder.target()  # the call starts while nothing records
    setup.recorder.start("morgen")
    setup.recorder.observe(into, "apps.open", {"target": "A"}, noah(), True)
    first = setup.recorder.target()
    setup.recorder.stop()
    setup.recorder.start("abend")  # a new recording replaced the old one mid-call
    setup.recorder.observe(first, "apps.open", {"target": "B"}, noah(), True)
    assert setup.recorder.stop().steps == []


def test_recorded_arguments_are_a_frozen_copy(setup: Any) -> None:
    setup.recorder.start("morgen")
    args: dict[str, Any] = {"target": "A", "extra": {"x": [1]}}
    setup.recorder.observe(setup.recorder.target(), "apps.open", args, noah(), True)
    args["extra"]["x"].append(2)
    args["target"] = "B"
    assert setup.recorder.stop().steps == [
        {"tool": "apps.open", "args": {"target": "A", "extra": {"x": [1]}}}
    ]


def test_what_the_played_steps_read_taints_the_calling_job(setup: Any) -> None:
    @setup.kernel.registry.tool(domain="media", operation="control", mutating=True, name="media.control",
                                taint_source="web")  # fmt: skip
    def control(action: str) -> str:
        """Wiedergabe steuern (liest hier zum Test fremden Inhalt)."""
        setup.calls.append(("media.control", {"action": action}))
        return "ok"

    setup.store.save("musik", [{"tool": "media.control", "args": {"action": "play"}},
                               {"tool": "apps.open", "args": {"target": "A"}}])  # fmt: skip
    outer = noah()
    setup.calls.clear()
    out = run(setup, "routines.play", {"name": "musik"}, outer)
    assert not out.ok and "Freigabe" in out.error["message_de"]  # step 2 is now tainted → asks, playing stops
    assert setup.calls == [("media.control", {"action": "play"})]
    assert any(p["source"] == "web" for p in outer.provenance)  # and the caller knows it read foreign content


# --- a finished screen task (pc.do): kept as goal + program + steps, played as pc.replay -------------------


GOAL = "suche in Spotify nach lofi"
WORKED = [{"aktion": "klick", "was": "Suchen"}, {"aktion": "tippe", "text": "lofi"}]
TASK = {"goal": GOAL, "program": "spotify", "steps": WORKED}


@pytest.fixture
def screen(tmp_path: Path) -> Any:
    from ace_desktop import assistant
    from ace_desktop.operator import Run

    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="rt-pc",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    # the approval binding itself is tested here: it still guards tasks naming money/account rules
    kernel.policy.config.rules.update({"pc.do": "ask", "pc.replay": "ask"})

    class S:
        pass

    s: Any = S()
    s.kernel, s.played, s.windows, s.finished = kernel, [], {"spotify": ("hwnd:7", "Spotify")}, True

    class Loop:
        def run(self, goal: str, window: str) -> Run:
            return Run(goal=goal, window=window, done=s.finished, answer="Fertig.", program="spotify",
                       worked=list(WORKED))  # fmt: skip

        def replay(self, goal: str, window: str, steps: list[dict[str, Any]], program: str, ctx: Any) -> Run:
            from ace_desktop.tools import locate

            s.played.append((goal, window, steps))
            s.ctx, s.exact_only = ctx, locate._NO_MODEL.get()  # noqa: SLF001 — what the hands see right now
            return Run(goal=goal, window=window, done=True, answer="Abgespielt.")

    def bind(program: str) -> tuple[str, str]:
        if program not in s.windows:
            raise RuntimeError(f"Das Fenster von „{program}“ ist nicht offen")
        return s.windows[program]

    @kernel.registry.tool(domain="apps", operation="open", mutating=True, name="apps.open")
    def open_app(target: str) -> str:
        """Öffnet ein Programm oder eine Seite."""
        s.played.append(("apps.open", target))
        return "offen"

    assistant.register_operator(kernel, tmp_path, build=lambda *_: Loop())
    s.store, s.recorder = RoutineStore(Database(tmp_path / "r.db")), Recorder()
    s.recorder.wrap(kernel.executor)
    routine_tools.register(kernel, None, s.store, s.recorder, lambda tool: None, bind=bind)
    return s


def yes(kernel: Any, request: dict[str, Any], ctx: ExecContext) -> ExecContext:
    """Noah's yes: the same bound, single-use path the card takes."""
    kernel.approvals.decide(approval_id=request["id"], decision="approved", decided_by="noah",
                            nonce=request["nonce"], channel="hud")  # fmt: skip
    return replace(ctx, approval_id=request["id"])


def approve(kernel: Any, tool: str, args: dict[str, Any], ctx: ExecContext) -> Any:
    first = kernel.executor.execute(tool, args, ctx)
    assert first.status == "needs_approval"
    return kernel.executor.execute(tool, first.approval_args, yes(kernel, first.approval, ctx))


def test_a_finished_screen_task_is_kept_without_its_window(screen: Any) -> None:
    run(screen, "routines.record", {"name": "Musik"})
    done = approve(screen.kernel, "pc.do", {"goal": GOAL, "window": "hwnd:9", "title": "Spotify"}, noah())
    assert done.ok
    assert run(screen, "routines.save", {}).ok
    assert screen.store.get("musik") == [{"tool": "pc.do", "args": TASK}]


def test_playing_runs_the_plain_steps_then_asks_for_exactly_the_stored_task(screen: Any) -> None:
    screen.store.save("musik", [{"tool": "apps.open", "args": {"target": "Spotify"}},
                                {"tool": "pc.do", "args": TASK}])  # fmt: skip
    ctx = noah()
    first = run(screen, "routines.play", {"name": "Musik"}, ctx)
    assert first.status == "needs_approval" and screen.played == [("apps.open", "Spotify")]
    assert first.approval["tool"] == "pc.replay"
    assert first.approval_args == {**TASK, "window": "hwnd:7", "title": "Spotify"}
    assert "hwnd:7" in first.approval["args_preview"] and "lofi" in first.approval["args_preview"]

    screen.played.clear()
    approved = yes(screen.kernel, first.approval, ctx)
    changed = {**first.approval_args, "steps": [{"aktion": "klick", "was": "Bezahlen"}]}
    assert not screen.kernel.executor.execute("pc.replay", changed, approved).ok  # bound to THESE steps
    assert screen.played == []
    assert screen.kernel.executor.execute("pc.replay", first.approval_args, approved).ok
    assert screen.played == [(GOAL, "hwnd:7", WORKED)]


def test_a_played_screen_task_finds_buttons_by_exact_name_only(screen: Any) -> None:
    """6.21 (PLAN §10, 2.11.): the replay runs with the model switched off — „Speich“ is never „Speichern“
    (the locator side: ``tools/test_locate.py::test_a_replay_never_asks_the_model``)."""
    args = {**TASK, "window": "hwnd:7", "title": "Spotify"}
    assert approve(screen.kernel, "pc.replay", args, noah()).ok
    assert screen.exact_only is True


def test_a_screen_task_ends_the_routine_even_in_a_hand_edited_database(screen: Any) -> None:
    """6.21 (PLAN §10, 31.10.): no step after ``pc.do`` ever plays — not even one written into the DB."""
    screen.store.save(
        "musik", [{"tool": "pc.do", "args": TASK}, {"tool": "apps.open", "args": {"target": "X"}}]
    )
    first = run(screen, "routines.play", {"name": "musik"})
    assert (
        first.status == "error" and "beschädigt" in first.error["message_de"]
    )  # whole routine refused (34.04)
    assert screen.played == []  # apps.open never ran, before or instead of the question


def test_a_screen_task_is_only_ever_approved_where_noah_can_see_it(screen: Any) -> None:
    from ace_desktop.hud.approvals import REMOTE_BLOCKED_DOMAINS

    assert screen.kernel.registry.get("pc.replay").domain in REMOTE_BLOCKED_DOMAINS


def test_a_task_about_something_blocked_is_not_asked_for_again(screen: Any) -> None:
    stored = {
        "goal": "überweise 500 Euro",
        "program": "spotify",
        "steps": [{"aktion": "klick", "was": "Senden"}],
    }
    screen.store.save("geld", [{"tool": "pc.do", "args": stored}])
    out = run(screen, "routines.play", {"name": "geld"})
    assert out.status == "error" and out.approval is None and screen.played == []


def test_a_program_that_is_not_open_ends_the_play_without_a_question(screen: Any) -> None:
    screen.windows.clear()
    screen.store.save("musik", [{"tool": "pc.do", "args": TASK}])
    out = run(screen, "routines.play", {"name": "musik"})
    assert out.status == "error" and "nicht offen" in out.error["message_de"] and screen.played == []


@pytest.mark.parametrize(
    "steps",
    [
        [{"aktion": "klick", "was": "x"}, {"aktion": "tippe", "text": "rm -rf"}],
        [{"aktion": "klick", "was": "x"}, {"aktion": "taste", "tasten": "alt+f4"}],
        [{"aktion": "tippe", "text": "lofi"}],  # first a click: never into whatever has the focus
    ],
)
def test_steps_outside_the_task_never_play_even_with_an_approval(screen: Any, steps: list[Any]) -> None:
    args = {**TASK, "steps": steps, "window": "hwnd:7", "title": "Spotify"}
    assert not approve(screen.kernel, "pc.replay", args, noah()).ok
    assert screen.played == []
    screen.store.save("böse", [{"tool": "pc.do", "args": {**TASK, "steps": steps}}])
    with pytest.raises(RoutineError):  # a hand-edited database does not even get that far
        screen.store.get("böse")


def test_an_unfinished_task_is_not_kept(screen: Any) -> None:
    screen.finished = False
    run(screen, "routines.record", {"name": "Musik"})
    run(screen, "apps.open", {"target": "Spotify"})
    assert not approve(screen.kernel, "pc.do", {"goal": GOAL, "window": "hwnd:9"}, noah()).ok
    out = run(screen, "routines.save", {})
    assert out.ok and screen.store.get("musik") == [{"tool": "apps.open", "args": {"target": "Spotify"}}]


def test_nothing_is_kept_behind_a_screen_task_and_noah_hears_it(screen: Any) -> None:
    run(screen, "routines.record", {"name": "Musik"})
    approve(screen.kernel, "pc.do", {"goal": GOAL, "window": "hwnd:9"}, noah())
    run(screen, "apps.open", {"target": "Später"})
    out = run(screen, "routines.save", {})
    assert out.ok and "1 davon" in out.result and len(screen.store.get("musik")) == 1


def test_the_routine_button_shows_the_card_of_a_screen_task(screen: Any) -> None:
    screen.store.save("musik", [{"tool": "pc.do", "args": TASK}])
    offered: list[Any] = []

    async def offer(outcome: Any, _ctx: Any) -> None:
        offered.append(outcome)

    apps = HudApps(screen.kernel, HudHub())
    apps.use_routines(screen.store, screen.recorder, offer)
    asyncio.run(apps._arg_actions[("routines", "routine_play")](routine_key("musik")))
    assert [o.approval["tool"] for o in offered] == ["pc.replay"]


# --- Codex round 34 (routines, ``docs/plan-audit-gaps-34.md``) ------------------------------------------


def test_34_01_a_screen_task_that_stopped_half_way_is_not_kept_and_ends_the_recording(setup: Any) -> None:
    from types import SimpleNamespace

    setup.recorder.start("musik")
    half = SimpleNamespace(run=SimpleNamespace(done=False, goal=GOAL, program="spotify", worked=list(WORKED)))
    setup.recorder.observe(setup.recorder.target(), "pc.do", {"goal": GOAL}, noah(), True, half)
    setup.recorder.observe(setup.recorder.target(), "apps.open", {"target": "A"}, noah(), True)
    done = setup.recorder.stop()
    assert done.steps == [] and done.missed == 2


def test_34_02_steps_keep_the_order_they_were_started_in(setup: Any) -> None:
    setup.recorder.start("morgen")
    opening, focusing = setup.recorder.target(), setup.recorder.target()
    setup.recorder.observe(focusing, "window.focus", {"title": "Spotify"}, noah(), True)  # finished first
    setup.recorder.observe(opening, "apps.open", {"target": "Spotify"}, noah(), True)
    assert [s["tool"] for s in setup.recorder.stop().steps] == ["apps.open", "window.focus"]


def test_34_02_a_step_begun_after_a_screen_task_is_dropped_even_if_it_finished_first(setup: Any) -> None:
    from types import SimpleNamespace

    setup.recorder.start("musik")
    task, later = setup.recorder.target(), setup.recorder.target()
    setup.recorder.observe(later, "apps.open", {"target": "A"}, noah(), True)
    whole = SimpleNamespace(run=SimpleNamespace(done=True, goal=GOAL, program="spotify", worked=list(WORKED)))
    setup.recorder.observe(task, "pc.do", {"goal": GOAL}, noah(), True, whole)
    done = setup.recorder.stop()
    assert [s["tool"] for s in done.steps] == ["pc.do"] and done.missed == 1


def test_34_03_an_unkeepable_screen_task_still_ends_the_recording(setup: Any) -> None:
    setup.recorder.start("musik")
    setup.recorder.observe(setup.recorder.target(), "pc.do", {"goal": GOAL}, noah(), True, None)
    setup.recorder.observe(setup.recorder.target(), "apps.open", {"target": "A"}, noah(), True)
    done = setup.recorder.stop()
    assert done.steps == [] and done.missed == 2


def test_34_04_a_routine_with_too_many_steps_plays_nothing(setup: Any) -> None:
    setup.store.save("lang", [{"tool": "apps.open", "args": {"target": "A"}}] * 21)
    setup.calls.clear()
    out = run(setup, "routines.play", {"name": "lang"})
    assert out.status == "error" and "beschädigt" in out.error["message_de"] and setup.calls == []


def test_34_05_a_second_recording_never_throws_the_first_away(setup: Any) -> None:
    assert run(setup, "routines.record", {"name": "Morgen"}).ok
    run(setup, "apps.open", {"target": "A"})
    out = run(setup, "routines.record", {"name": "Abend"})
    assert out.status == "error" and "morgen" in out.error["message_de"]
    assert setup.recorder.recording == "morgen"


def test_34_06_an_existing_routine_is_never_overwritten_by_a_new_recording(setup: Any) -> None:
    setup.store.save("morgen", [{"tool": "apps.open", "args": {"target": "A"}}])
    out = run(setup, "routines.record", {"name": "MORGEN"})
    assert out.status == "error" and "gibt es schon" in out.error["message_de"]
    assert setup.recorder.recording is None
    assert setup.store.get("morgen") == [{"tool": "apps.open", "args": {"target": "A"}}]


def test_34_07_a_failed_save_keeps_the_recording(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    run(setup, "routines.record", {"name": "Morgen"})
    run(setup, "apps.open", {"target": "A"})
    real = setup.store.save

    def full_disk(name: str, steps: list[dict[str, Any]]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(setup.store, "save", full_disk)
    assert not run(setup, "routines.save", {}).ok
    assert setup.recorder.recording == "morgen"
    monkeypatch.setattr(setup.store, "save", real)
    assert run(setup, "routines.save", {}).ok
    assert setup.store.get("morgen") == [{"tool": "apps.open", "args": {"target": "A"}}]


@pytest.mark.parametrize(
    ("sentence", "name"),
    [
        ("Starte die Routine Licht aus", "Licht aus"),
        ("Spiel die Routine Morgen ab", "Morgen"),
        ("Führ die Routine Morgen aus", "Morgen"),
        ("Starte die Routine Morgen", "Morgen"),
    ],
)
def test_34_08_a_particle_belongs_only_to_its_own_verb(sentence: str, name: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "routines.play" and call.args == {"name": name}


def test_34_09_a_screen_routine_waiting_for_noah_is_not_counted_as_played(screen: Any) -> None:
    screen.store.save("musik", [{"tool": "pc.do", "args": TASK}])
    assert run(screen, "routines.play", {"name": "musik"}).status == "needs_approval"
    assert screen.store.all()[0]["played"] == 0


def test_34_r1_01_saving_waits_for_a_command_still_running(setup: Any) -> None:
    run(setup, "routines.record", {"name": "Morgen"})
    opening = setup.recorder.target("apps.open")  # still running
    out = run(setup, "routines.save", {})
    assert out.status == "error" and "läuft noch" in out.error["message_de"]
    setup.recorder.observe(opening, "apps.open", {"target": "A"}, noah(), True)
    assert run(setup, "routines.save", {}).ok
    assert setup.store.get("morgen") == [{"tool": "apps.open", "args": {"target": "A"}}]


def test_34_r1_01_nothing_lands_after_routine_fertig(setup: Any) -> None:
    setup.recorder.start("morgen")
    setup.recorder.observe(setup.recorder.target(), "apps.open", {"target": "A"}, noah(), True)
    frozen = setup.recorder.freeze()
    assert setup.recorder.target("apps.open") is None
    setup.recorder.thaw(frozen)
    assert setup.recorder.target("apps.open") is not None


def test_34_r1_02_the_earliest_started_steps_keep_their_place(setup: Any) -> None:
    setup.recorder.start("morgen")
    first = setup.recorder.target()
    for i in range(20):
        setup.recorder.observe(setup.recorder.target(), "apps.open", {"target": f"B{i}"}, noah(), True)
    setup.recorder.observe(first, "apps.open", {"target": "A"}, noah(), True)  # finishes last
    done = setup.recorder.stop()
    assert len(done.steps) == 20 and done.steps[0]["args"] == {"target": "A"} and done.missed == 1


def test_34_r1_03_a_failed_screen_task_is_still_the_border(setup: Any) -> None:
    setup.recorder.start("musik")
    setup.recorder.observe(setup.recorder.target(), "pc.do", {"goal": GOAL}, noah(), False)
    setup.recorder.observe(setup.recorder.target(), "apps.open", {"target": "A"}, noah(), True)
    done = setup.recorder.stop()
    assert done.steps == [] and done.missed == 2


def test_34_r2_01_a_call_counts_as_running_until_its_step_is_written(setup: Any) -> None:
    setup.recorder.start("morgen")
    into = setup.recorder.target("apps.open")
    real = setup.recorder._commit  # noqa: SLF001
    seen: list[str] = []

    def commit(*a: Any) -> None:
        with pytest.raises(RoutineError, match="läuft noch"):  # „Routine fertig“ in the middle of it
            setup.recorder.freeze()
        seen.append("tried")
        real(*a)

    setup.recorder._commit = commit  # noqa: SLF001
    setup.recorder.observe(into, "apps.open", {"target": "A"}, noah(), True)
    assert seen == ["tried"] and setup.recorder.freeze().steps == [
        {"tool": "apps.open", "args": {"target": "A"}}
    ]


def test_34_r2_02_only_one_save_owns_a_recording(setup: Any) -> None:
    setup.recorder.start("morgen")
    setup.recorder.freeze()
    with pytest.raises(RoutineError, match="gerade schon"):
        setup.recorder.freeze()
