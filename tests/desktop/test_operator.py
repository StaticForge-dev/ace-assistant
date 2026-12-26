"""M2b operator loop (PLAN §10): plan → step → verification → recovery, with every stop rule.

No desktop and no model: camera, vision, locator and executor are stand-ins, so what is tested is the
loop itself — budgets, the kill switch, approvals, and that only the five known actions ever run.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from ace_desktop import operator as operator_module
from ace_desktop.operator import ACTIONS, OperatorError, Run, ScreenOperator, describe
from ace_kernel.executor import Outcome


@pytest.fixture(autouse=True)
def _no_real_picture(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop turns a screenshot into an image for the model — here it stays a stand-in."""
    monkeypatch.setattr(operator_module, "for_vision", lambda _path, grid=False: (b"bild", None))


class FakeRef:
    hwnd, title, process = 7, "Rechner", "calculatorapp.exe"


class FakeCamera:
    def window(self, _ref: Any) -> Any:
        return type("Shot", (), {"path": "shot.png"})()


class FakeLocator:
    def candidates(self, _ref: Any) -> list[Any]:
        return []


class FakeVision:
    """Answers with the prepared steps, one per call, and records what it was shown."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    def ask(self, _image: Any, prompt: str) -> Any:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError("Das Modell wurde öfter gefragt als erwartet")
        return type("Answer", (), {"data": self.answers.pop(0)})()


class FakeExecutor:
    """Runs nothing: records the calls and returns the prepared outcomes."""

    def __init__(self, *outcomes: Outcome) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.outcomes = list(outcomes)

    def execute(self, tool: str, args: dict[str, Any], _ctx: Any) -> Outcome:
        self.calls.append((tool, args))
        return self.outcomes.pop(0) if self.outcomes else ok("fertig")


def ok(result: str) -> Outcome:
    return Outcome(status="ok", result=result)


def failed(message: str) -> Outcome:
    return Outcome(status="error", error={"message_de": message, "code": "TOOL"})


def needs_approval() -> Outcome:
    return Outcome(
        status="needs_approval",
        approval={"id": "ap-1", "risk_text": "Klick in einem fremden Fenster"},
    )


def operator(vision: FakeVision, executor: FakeExecutor, *, hud: Any = None, clock: Any = None):  # noqa: ANN201
    return ScreenOperator(
        executor=executor,
        camera=FakeCamera(),
        vision=vision,
        locator=FakeLocator(),
        hud=hud,
        clock=clock or (lambda: 0.0),
        resolve=lambda _window: FakeRef(),
    )


# --- the happy path ----------------------------------------------------------------------------------


def test_a_goal_is_worked_through_step_by_step_and_then_reported() -> None:
    vision = FakeVision(
        {"aktion": "klick", "was": "Sieben"},
        {"aktion": "taste", "tasten": "enter"},
        {"aktion": "fertig", "antwort": "Im Rechner steht 84."},
    )
    executor = FakeExecutor(ok("Geklickt: Sieben"), ok("„enter“ gesendet"))
    run = operator(vision, executor).run("rechne 12 mal 7", "hwnd:7")
    assert run.done is True and run.summary() == "Im Rechner steht 84."
    assert [tool for tool, _ in executor.calls] == ["input.click_on", "input.key"]
    assert executor.calls[0][1] == {"window": "hwnd:7", "what": "Sieben"}  # the window it looked at
    assert [s.action for s in run.steps] == ["klick", "taste", "fertig"]


def test_what_happened_so_far_is_shown_to_the_model_including_a_click_that_did_nothing() -> None:
    vision = FakeVision(
        {"aktion": "klick", "was": "Speichern"},
        {"aktion": "fertig", "antwort": "Anders gelöst."},
    )
    executor = FakeExecutor(ok("Klick auf (10, 10). Achtung: auf dem Bildschirm hat sich nichts geändert."))
    operator(vision, executor).run("speichere die Datei")
    assert "nichts geändert" in vision.prompts[1]  # the model sees its failed step, it is not hidden


# --- the stop rules ----------------------------------------------------------------------------------


def test_an_approval_ends_the_run_instead_of_looking_for_a_way_around_it() -> None:
    vision = FakeVision({"aktion": "klick", "was": "Überweisen"}, {"aktion": "fertig", "antwort": "nie"})
    executor = FakeExecutor(needs_approval())
    run = operator(vision, executor).run("klick irgendwo")
    assert run.done is False and "Freigabe" in run.answer
    assert len(executor.calls) == 1 and len(vision.prompts) == 1  # the model is not asked again


def test_a_failed_step_ends_the_run_honestly() -> None:
    vision = FakeVision({"aktion": "klick", "was": "Speichern"})
    run = operator(vision, FakeExecutor(failed("Not-Aus ist aktiv"))).run("speichere")
    assert run.done is False and "Not-Aus ist aktiv" in run.answer


def test_an_unknown_action_is_never_executed() -> None:
    for action in ({"aktion": "kaufen", "was": "alles"}, {"aktion": ""}, {"antwort": "hm"}):
        executor = FakeExecutor()
        run = operator(FakeVision(action), executor).run("tu was")
        assert run.done is False and "Unbekannter Schritt" in run.answer
        assert executor.calls == []


def test_the_model_may_refuse_and_that_is_the_answer() -> None:
    run = operator(FakeVision({"aktion": "unmöglich", "grund": "kein Passwortfeld"}), FakeExecutor()).run("x")
    assert run.done is False and "kein Passwortfeld" in run.answer


def test_the_step_budget_stops_the_loop() -> None:
    vision = FakeVision(*[{"aktion": "klick", "was": "weiter"} for _ in range(3)])
    executor = FakeExecutor(*[ok("Geklickt") for _ in range(3)])
    run = operator(vision, executor).run("klick dich durch", max_steps=3)
    assert run.done is False and "Nach 3 Schritten" in run.answer
    assert len(executor.calls) == 3


def test_the_time_budget_stops_the_loop_before_the_next_step() -> None:
    # start, before step 1, after its answer, before step 2 → out of time
    ticks = iter([0.0, 5.0, 6.0, 500.0, 500.0])
    vision = FakeVision({"aktion": "klick", "was": "weiter"}, {"aktion": "klick", "was": "weiter"})
    executor = FakeExecutor(ok("Geklickt"))
    run = operator(vision, executor, clock=lambda: next(ticks)).run("lange Aufgabe", budget_s=60)
    assert "Zeitbudget" in run.answer and len(executor.calls) == 1


def test_blind_eyes_stop_the_loop_instead_of_clicking_anyway() -> None:
    class BlindVision:
        def ask(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("Claude-Limit erreicht")

    executor = FakeExecutor()
    run = ScreenOperator(
        executor=executor,
        camera=FakeCamera(),
        vision=BlindVision(),
        locator=FakeLocator(),
        resolve=lambda _w: FakeRef(),
    ).run("mach was")
    assert run.done is False and "Ich sehe gerade nichts" in run.answer
    assert executor.calls == []


def test_an_empty_goal_is_refused() -> None:
    with pytest.raises(OperatorError, match="Kein Auftrag"):
        operator(FakeVision(), FakeExecutor()).run("   ")


def test_a_step_without_its_main_argument_is_refused() -> None:
    vision = FakeVision({"aktion": "klick"})  # no "was"
    with pytest.raises(OperatorError, match="ohne was"):
        operator(vision, FakeExecutor()).run("klick was")


def test_scrolling_gets_sane_defaults() -> None:
    executor = FakeExecutor(ok("gescrollt"))
    operator(FakeVision({"aktion": "scrolle"}, {"aktion": "fertig", "antwort": "gut"}), executor).run(
        "scroll"
    )
    assert executor.calls[0] == ("input.scroll", {"window": "hwnd:7", "direction": "runter", "amount": 3})


def test_only_the_five_known_actions_exist() -> None:
    assert set(ACTIONS) == {"klick", "tippe", "taste", "scrolle"}
    assert {tool for tool, _ in ACTIONS.values()} == {
        "input.click_on",
        "input.type",
        "input.key",
        "input.scroll",
    }


def test_the_hud_is_told_what_is_happening_and_a_broken_hud_never_stops_the_run() -> None:
    class Hub:
        connected = True

        def __init__(self) -> None:
            self.messages: list[dict[str, Any]] = []

        def publish(self, message: dict[str, Any]) -> int:
            self.messages.append(message)
            return 1

    hub = Hub()
    vision = FakeVision({"aktion": "klick", "was": "OK"}, {"aktion": "fertig", "antwort": "Fertig."})
    run = operator(vision, FakeExecutor(ok("Geklickt")), hud=hub).run("klick OK")
    texts = [m["payload"]["text"] for m in hub.messages]
    assert texts[0].startswith("Ace übernimmt den Bildschirm")
    assert any("klick" in t for t in texts) and texts[-1] == "Fertig."
    assert run.done is True

    class BrokenHub:
        connected = True

        def publish(self, _message: dict[str, Any]) -> int:
            raise RuntimeError("HUD weg")

    vision = FakeVision({"aktion": "fertig", "antwort": "Trotzdem fertig."})
    assert operator(vision, FakeExecutor(), hud=BrokenHub()).run("x").done is True


def test_the_run_is_written_down_for_the_audit() -> None:
    vision = FakeVision({"aktion": "klick", "was": "OK"}, {"aktion": "fertig", "antwort": "Fertig."})
    run = operator(vision, FakeExecutor(ok("Geklickt"))).run("klick OK")
    data = json.loads(describe(run))
    assert data["goal"] == "klick OK" and data["done"] is True
    assert [s["action"] for s in data["steps"]] == ["klick", "fertig"]
    assert data["steps"][0]["args"] == {"was": "OK"}


def test_an_empty_run_still_summarises_honestly() -> None:
    assert Run(goal="x", window="").summary() == "Abgebrochen."


def test_every_step_is_bound_to_the_window_the_model_looked_at() -> None:
    """Noah switches windows while Ace thinks: the step names the OBSERVED window, the hands then refuse."""
    vision = FakeVision({"aktion": "klick", "was": "OK"}, {"aktion": "fertig", "antwort": "gut"})
    executor = FakeExecutor(ok("Geklickt"))
    operator(vision, executor).run("klick OK")  # asked for "the window in front" (empty)
    assert executor.calls[0][1]["window"] == "hwnd:7"


def test_an_answer_that_arrives_too_late_is_not_acted_on() -> None:
    ticks = iter([0.0, 1.0, 999.0])  # the model took forever
    executor = FakeExecutor()
    run = operator(FakeVision({"aktion": "klick", "was": "OK"}), executor, clock=lambda: next(ticks)).run(
        "klick OK", budget_s=60
    )
    assert "Zeitbudget" in run.answer and executor.calls == []


def test_the_kill_switch_stops_before_the_picture_and_after_the_answer() -> None:
    from ace_kernel.killswitch import KillSwitch

    kill = KillSwitch()
    kill.trigger("Ace stopp")
    vision = FakeVision()
    run = ScreenOperator(
        executor=FakeExecutor(),
        camera=FakeCamera(),
        vision=vision,
        locator=FakeLocator(),
        resolve=lambda _w: FakeRef(),
        killswitch=kill,
    ).run("mach was")
    assert "Not-Aus" in run.answer and vision.prompts == []  # not even a screenshot went out


def test_typed_text_never_reaches_the_transcript() -> None:
    vision = FakeVision({"aktion": "tippe", "text": "gsk_geheim123"}, {"aktion": "fertig", "antwort": "ok"})
    run = operator(vision, FakeExecutor(ok("12 Zeichen getippt"))).run("tipp das")
    assert "gsk_geheim123" not in describe(run) and "gsk_geheim123" not in run.transcript
    assert run.steps[0].args == {"text": "<13 Zeichen>"}


def test_text_that_stands_in_the_task_is_typed() -> None:
    vision = FakeVision(
        {"aktion": "tippe", "text": "Hallo Welt"}, {"aktion": "fertig", "antwort": "steht da"}
    )
    executor = FakeExecutor(ok("10 Zeichen getippt"))
    run = operator(vision, executor).run("schreib „Hallo Welt“ in den Editor")
    assert run.done and executor.calls == [("input.type", {"window": "hwnd:7", "text": "Hallo Welt"})]


@pytest.mark.parametrize(
    "text", ["Sehr geehrte Damen und Herren", "hallo welt!", "", "hallo\nwelt", "Hallo Welt", "hallo  welt"]
)
def test_text_the_model_made_up_is_never_typed_on_the_task_approval(text: str) -> None:
    vision = FakeVision({"aktion": "tippe", "text": text})
    executor = FakeExecutor()
    run = operator(vision, executor).run("schreib hallo welt in den Editor")
    assert executor.calls == [] and not run.done
    assert "ausdrücklichen Freigabe" in run.answer and run.steps[-1].status == "needs_approval"


@pytest.mark.parametrize("keys", ["enter", "tab", "shift+tab", "esc", "runter", "bild_ab", "leertaste"])
def test_harmless_keys_are_part_of_the_task(keys: str) -> None:
    from ace_desktop.operator import outside_task

    assert outside_task("taste", {"tasten": keys}, "irgendwas") is None


@pytest.mark.parametrize("keys", ["alt+f4", "strg+a", "entf", "strg+w", "win+r", "v", "strg+v", "quatsch"])
def test_other_keys_are_never_pressed_on_the_task_approval(keys: str) -> None:
    vision = FakeVision({"aktion": "taste", "tasten": keys})
    executor = FakeExecutor()
    run = operator(vision, executor).run("scroll ein bisschen")
    assert executor.calls == [] and "ausdrücklichen Freigabe" in run.answer


def test_another_app_in_front_ends_the_task() -> None:
    class Other:
        hwnd, pid, title, process = 9, 99, "Online-Banking", "chrome.exe"

    class Mine(FakeRef):
        pid = 1

    refs = iter([Mine(), Mine(), Mine(), Other()])
    vision = FakeVision({"aktion": "klick", "was": "OK"})
    executor = FakeExecutor(ok("Geklickt"))
    run = ScreenOperator(
        executor=executor,
        camera=FakeCamera(),
        vision=vision,
        locator=FakeLocator(),
        clock=lambda: 0.0,
        resolve=lambda _w: next(refs),
    ).run("klick zweimal OK")
    assert len(executor.calls) == 1 and "anderes Programm" in run.answer and len(vision.prompts) == 1


# --- pc.do: the loop as one tool for the voice brain ------------------------------------------------------


def _pc_kernel(tmp_path: Any, done: bool, loop: Any = None):  # noqa: ANN202
    from pathlib import Path

    from ace_desktop import assistant
    from ace_kernel import build_kernel
    from ace_kernel.tools import ToolRegistry

    kernel = build_kernel(
        config_dir=Path(__file__).resolve().parents[2] / "config",
        data_dir=None,
        host="desktop",
        chain="pc-do",
        registry=ToolRegistry(),
        home=tmp_path,
    )
    runs: list[tuple[str, str]] = []

    class Loop:
        def run(self, goal: str, window: str) -> Run:
            runs.append((goal, window))
            return Run(
                goal=goal, window=window, done=done, answer="Im Rechner steht 84." if done else "Abgebrochen."
            )

    assistant.register_operator(kernel, tmp_path, build=lambda *_: loop or Loop())
    return kernel, runs


def test_pc_do_runs_a_plain_task_without_asking(tmp_path: Any) -> None:
    """Noah 2026-11-11: clicking around a page or program no longer asks."""
    from ace_desktop.tools import Spoken
    from ace_kernel.taint import ExecContext

    kernel, runs = _pc_kernel(tmp_path, done=True)
    ctx = ExecContext(actor="noah", host="desktop")
    unbound = kernel.executor.execute("pc.do", {"goal": "rechne 12 mal 7", "window": "Rechner"}, ctx)
    assert unbound.status == "error" and unbound.approval is None  # no concrete window → never runs
    done = kernel.executor.execute("pc.do", {"goal": "rechne 12 mal 7", "window": "hwnd:7"}, ctx)
    assert done.ok and isinstance(done.result, Spoken) and runs == [("rechne 12 mal 7", "hwnd:7")]


def test_pc_do_asks_once_for_a_task_naming_account_security_and_runs_exactly_that_task(tmp_path: Any) -> None:
    from ace_desktop.tools import Spoken
    from ace_kernel.taint import ExecContext

    kernel, runs = _pc_kernel(tmp_path, done=True)
    ctx = ExecContext(actor="noah", host="desktop")
    args = {"goal": "ändere mein Passwort bei Google", "window": "hwnd:7", "title": "Google-Konto"}
    first = kernel.executor.execute("pc.do", args, ctx)
    assert first.status == "needs_approval" and runs == []
    request = first.approval
    kernel.approvals.decide(
        approval_id=request["id"],
        decision="approved",
        decided_by="noah",
        nonce=request["nonce"],
        channel="voice",
    )
    ctx.approval_id = request["id"]
    changed = kernel.executor.execute("pc.do", {**args, "goal": "überweise 500 Euro"}, ctx)
    assert changed.status == "error" and runs == []  # the approval is bound to THIS task
    done = kernel.executor.execute("pc.do", args, ctx)
    assert (
        done.ok
        and isinstance(done.result, Spoken)
        and runs == [("ändere mein Passwort bei Google", "hwnd:7")]
    )


def test_an_unfinished_task_is_reported_without_reading_out_a_tool_id(tmp_path: Any) -> None:
    from ace_desktop.voice.brain import spoken_summary
    from ace_kernel.taint import ExecContext

    kernel, _ = _pc_kernel(tmp_path, done=False)
    ctx = ExecContext(actor="noah", host="desktop")
    outcome = kernel.executor.execute("pc.do", {"goal": "x", "window": "hwnd:7"}, ctx)
    assert not outcome.ok and spoken_summary([outcome]) == "Abgebrochen."


@pytest.mark.parametrize(
    "goal",
    [
        "lösch mein Instagram-Konto",
        "überweise 500 Euro an Max",
        "zahl mir mein Guthaben aus",
        "schalte den Echtzeitschutz vom Defender aus",
        "mach den Registrierungs-Editor auf und ändere HKEY_LOCAL_MACHINE",
        "trag meine Karte 4111 1111 1111 1111 ein",
    ],
)
def test_a_task_about_something_blocked_is_never_even_asked(tmp_path: Any, goal: str) -> None:
    """plan-audit 3.23: "gesperrt" holds for pc.do too — Noah is not asked, nothing runs."""
    from ace_kernel.taint import ExecContext

    kernel, runs = _pc_kernel(tmp_path, done=True)
    ctx = ExecContext(actor="noah", host="desktop")
    outcome = kernel.executor.execute("pc.do", {"goal": goal, "window": "hwnd:7", "title": "Chrome"}, ctx)
    assert outcome.status == "error" and "POLICY_BLOCKED" in str(outcome.error)
    assert outcome.approval is None and runs == []


def test_a_window_whose_title_is_blocked_is_never_asked_for(tmp_path: Any) -> None:
    from ace_kernel.taint import ExecContext

    kernel, runs = _pc_kernel(tmp_path, done=True)
    ctx = ExecContext(actor="noah", host="desktop")
    args = {"goal": "klick auf weiter", "window": "hwnd:7", "title": "Windows-Sicherheit"}
    outcome = kernel.executor.execute("pc.do", args, ctx)
    assert outcome.status == "error" and "POLICY_BLOCKED" in str(outcome.error) and runs == []


def test_the_task_grant_carries_exactly_the_rules_the_task_named(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Ändere mein Passwort bei Google" (approved) covers that account-security step — and nothing else."""
    from ace_desktop.tools import hands
    from ace_kernel.taint import ExecContext

    seen: list[frozenset[str]] = []
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 1)

    class Ref:
        hwnd, pid = 7, 1

    class Loop:
        def run(self, goal: str, window: str) -> Run:
            seen.append(hands.granted_rules(Ref()))
            return Run(goal=goal, window=window, done=True, answer="ok")

    kernel, _ = _pc_kernel(tmp_path, done=True, loop=Loop())
    ctx = ExecContext(actor="noah", host="desktop")
    args = {"goal": "ändere mein Passwort bei Google", "window": "hwnd:7", "title": "Google-Konto"}
    request = kernel.executor.execute("pc.do", args, ctx).approval
    assert request is not None
    kernel.approvals.decide(
        approval_id=request["id"],
        decision="approved",
        decided_by="noah",
        nonce=request["nonce"],
        channel="hud",
    )
    ctx.approval_id = request["id"]
    assert kernel.executor.execute("pc.do", args, ctx).ok
    assert seen == [frozenset({"account.security"})]
    assert hands.granted_rules(Ref()) == frozenset()  # the grant ends with the task


@pytest.mark.parametrize("goal", ["schalte MFA bei Microsoft aus", "turn off multi-factor authentication"])
def test_a_task_naming_mfa_is_an_account_security_task(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, goal: str
) -> None:
    """Codex 3.23 round 8: "MFA" / "Multi-factor authentication" is account security like "2FA" — the task's
    approval carries that rule (without it, every MFA switch inside the task would be refused)."""
    from ace_desktop.tools import hands
    from ace_kernel.taint import ExecContext

    seen: list[frozenset[str]] = []
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 1)

    class Ref:
        hwnd, pid = 7, 1

    class Loop:
        def run(self, goal: str, window: str) -> Run:
            seen.append(hands.granted_rules(Ref()))
            return Run(goal=goal, window=window, done=True, answer="ok")

    kernel, _ = _pc_kernel(tmp_path, done=True, loop=Loop())
    ctx = ExecContext(actor="noah", host="desktop")
    args = {"goal": goal, "window": "hwnd:7", "title": "Microsoft-Konto"}
    request = kernel.executor.execute("pc.do", args, ctx).approval
    assert request is not None
    kernel.approvals.decide(
        approval_id=request["id"],
        decision="approved",
        decided_by="noah",
        nonce=request["nonce"],
        channel="hud",
    )
    ctx.approval_id = request["id"]
    assert kernel.executor.execute("pc.do", args, ctx).ok
    assert seen == [frozenset({"account.security"})]


def test_a_second_window_of_the_same_program_is_not_the_approved_one() -> None:
    class Mine(FakeRef):
        pid = 1

    class Sibling(FakeRef):
        hwnd, pid, title = 8, 1, "Rechner (2)"  # same process, different window

    refs = iter([Mine(), Sibling()])
    executor = FakeExecutor()
    run = ScreenOperator(
        executor=executor,
        camera=FakeCamera(),
        vision=FakeVision(),
        locator=FakeLocator(),
        clock=lambda: 0.0,
        resolve=lambda _w: next(refs),
    ).run("klick OK", "hwnd:7")
    assert executor.calls == [] and "anderes Programm oder Fenster" in run.answer


def test_bind_window_fixes_one_concrete_window_before_the_question() -> None:
    from ace_desktop.operator import bind_window

    assert bind_window("Rechner", resolve=lambda _w: FakeRef()) == ("hwnd:7", "Rechner")

    class Gone:
        hwnd, title = 0, ""

    with pytest.raises(OperatorError):
        bind_window("Rechner", resolve=lambda _w: Gone())


def test_a_window_change_while_the_model_thinks_stops_before_acting() -> None:
    class Other:
        hwnd, pid, title = 9, 1, "Anderes Fenster"

    refs = iter([FakeRef(), FakeRef(), Other()])  # bound, fine before the picture, gone after the answer
    executor = FakeExecutor()
    run = ScreenOperator(
        executor=executor,
        camera=FakeCamera(),
        vision=FakeVision({"aktion": "klick", "was": "OK"}),
        locator=FakeLocator(),
        clock=lambda: 0.0,
        resolve=lambda _w: next(refs),
    ).run("klick OK", "hwnd:7")
    assert executor.calls == [] and "nachgedacht" in run.answer


def test_a_task_binds_the_program_it_names_never_ace_or_a_helper_window() -> None:
    from ace_desktop.operator import bind_window

    class W:
        def __init__(self, hwnd: int, title: str, process: str, area: int) -> None:
            self.hwnd, self.title, self.process, self.area = hwnd, title, process, area

    ace, razer = W(1, "Ace-OS", "electron.exe", 900_000), W(2, "RzMonitorForegroundWindow", "razer.exe", 1)
    spotify, desktop = W(3, "Spotify Premium", "spotify.exe", 800_000), W(4, "", "explorer.exe", 2_000_000)
    windows = lambda: [ace, razer, spotify, desktop]  # noqa: E731
    assert bind_window("", goal="Setze Spotify auf Vollbild", windows=windows) == (
        "hwnd:3",
        "Spotify Premium",
    )
    for front in (ace, razer, desktop):  # nothing named: the window in front — but never these
        with pytest.raises(OperatorError, match="welchem Programm"):
            bind_window("", resolve=lambda _w, f=front: f, goal="klick OK", windows=windows)
    with pytest.raises(OperatorError, match="welchem Programm"):  # named outright: still never Ace-OS
        bind_window("Ace-OS", resolve=lambda _w: ace, goal="klick OK", windows=windows)


# --- replay: a finished run again, without a model ---------------------------------------------------------


STORED = [{"aktion": "klick", "was": "Suchen"}, {"aktion": "tippe", "text": "lofi"}]
APP = FakeRef.process


def test_a_run_keeps_every_step_that_worked_and_marks_the_quiet_ones() -> None:
    from ace_desktop.tools.hands import NOTHING_CHANGED

    vision = FakeVision(
        {"aktion": "klick", "was": "Falsch"},
        {"aktion": "klick", "was": "Suchen"},
        {"aktion": "tippe", "text": "lofi"},
        {"aktion": "fertig", "antwort": "ok"},
    )
    executor = FakeExecutor(ok(f"Klick.{NOTHING_CHANGED}"), ok("Klick."), ok("Getippt."))
    run = operator(vision, executor).run("suche lofi", "hwnd:7")
    assert run.done and run.worked == [{"aktion": "klick", "was": "Falsch", "ruhig": True}, *STORED]
    assert run.program == APP


def test_a_replay_needs_no_model_and_uses_the_same_hands() -> None:
    executor = FakeExecutor(ok("Klick."), ok("Getippt."))
    run = operator(FakeVision(), executor).replay("suche lofi", "hwnd:7", STORED, APP)
    assert run.done
    assert executor.calls == [
        ("input.click_on", {"window": "hwnd:7", "what": "Suchen"}),
        ("input.type", {"window": "hwnd:7", "text": "lofi"}),
    ]


@pytest.mark.parametrize(
    ("outcome", "word"),
    [
        (failed("Nicht gefunden"), "ging nicht"),
        (needs_approval(), "ging nicht"),
        (ok("Klick. Achtung: auf dem Bildschirm hat sich nichts geändert."), "nichts bewirkt"),
    ],
)
def test_any_deviation_ends_a_replay_at_that_step(outcome: Outcome, word: str) -> None:
    executor = FakeExecutor(outcome, ok("Getippt."))
    run = operator(FakeVision(), executor).replay("suche lofi", "hwnd:7", STORED, APP)
    assert not run.done and word in run.answer and len(executor.calls) == 1


def test_a_replay_stops_when_the_window_is_another_one_and_at_the_kill_switch() -> None:
    other = iter([FakeRef(), type("R", (), {"hwnd": 8, "title": "Bank"})()])
    executor = FakeExecutor()
    moved = operator(FakeVision(), executor)
    moved._resolve = lambda _window: next(other)
    assert "anderes Fenster" in moved.replay("x", "hwnd:7", STORED, APP).answer and executor.calls == []

    stopped = operator(FakeVision(), executor)
    stopped._kill = type("K", (), {"is_set": lambda self: True})()
    assert "Not-Aus" in stopped.replay("x", "hwnd:7", STORED, APP).answer and executor.calls == []


def test_a_routine_finds_its_program_again_even_if_it_is_still_opening() -> None:
    from ace_desktop.operator import OperatorError, bind_program

    def ref(hwnd: int, title: str, process: str, area: int) -> Any:
        return type("W", (), {"hwnd": hwnd, "title": title, "process": process, "area": area})()

    ace = ref(1, "Ace-OS", "spotify", 10**6)
    tiny, big = ref(2, "Hilfe", "Spotify", 10), ref(3, "Spotify Free", "spotify", 10**6)
    answers = iter([[ace], [ace, tiny, big]])
    assert bind_program("spotify", lambda: next(answers), sleep=lambda _s: None) == ("hwnd:3", "Spotify Free")
    with pytest.raises(OperatorError, match="nicht offen"):
        bind_program("spotify", lambda: [ace, tiny], wait_s=0)


def test_a_reused_window_handle_stops_a_replay_before_the_first_step() -> None:
    executor = FakeExecutor()
    run = operator(FakeVision(), executor).replay("x", "hwnd:7", STORED, "spotify")
    assert not run.done and "anderes Fenster" in run.answer and executor.calls == []


def test_a_replay_keeps_the_callers_taint_but_not_its_approval() -> None:
    from ace_kernel.taint import ExecContext

    seen: list[Any] = []

    class Seeing(FakeExecutor):
        def execute(self, tool: str, args: dict[str, Any], ctx: Any) -> Outcome:
            seen.append(ctx)
            return super().execute(tool, args, ctx)

    caller = ExecContext(actor="noah", host="desktop", approval_id="apr-1")
    caller.add_provenance("web", ref="https://example.com")
    operator(FakeVision(), Seeing(ok("Klick."), ok("Getippt."))).replay(
        "suche lofi", "hwnd:7", STORED, APP, ctx=caller
    )
    assert seen[0].approval_id is None and seen[0].provenance == caller.provenance


def test_a_step_that_was_quiet_when_recorded_may_stay_quiet() -> None:
    from ace_desktop.tools.hands import NOTHING_CHANGED

    executor = FakeExecutor(ok(f"Klick.{NOTHING_CHANGED}"), ok("Getippt."))
    quiet = [{**STORED[0], "ruhig": True}, STORED[1]]
    assert operator(FakeVision(), executor).replay("suche lofi", "hwnd:7", quiet, APP).done
    assert len(executor.calls) == 2


@pytest.mark.parametrize("goal", ["kauf das Ticket für 30 Euro", "ändere mein Passwort bei Google"])
def test_pc_do_on_auto_still_asks_for_money_and_account_tasks(tmp_path: Any, goal: str) -> None:
    """Noah 2026-11-11 + Codex: pc.do is auto, but a task naming money or account security asks first."""
    from ace_kernel.taint import ExecContext

    kernel, runs = _pc_kernel(tmp_path, done=True)
    ctx = ExecContext(actor="noah", host="desktop")
    outcome = kernel.executor.execute("pc.do", {"goal": goal, "window": "hwnd:7", "title": "Chrome"}, ctx)
    assert outcome.status == "needs_approval" and runs == []


def test_pc_do_from_foreign_content_still_asks(tmp_path: Any) -> None:
    """The taint rule is unchanged: a task built from a web page or mail asks."""
    from ace_kernel.taint import ExecContext

    kernel, runs = _pc_kernel(tmp_path, done=True)
    ctx = ExecContext(actor="noah", host="desktop")
    ctx.add_provenance("web", "https://example.com")
    outcome = kernel.executor.execute("pc.do", {"goal": "klick auf weiter", "window": "hwnd:7"}, ctx)
    assert outcome.status == "needs_approval" and runs == []


@pytest.mark.parametrize(
    ("keys", "goal"),
    [("strg+n", "Öffne einen neuen Tab im Notepad."), ("strg+n", "Öffne einen frischen Tab. In Notepad."),
     ("strg+n", "mach mir bitte ein neues Fenster auf"), ("ctrl+n", "Erstelle ein neues Dokument in Word")],
)  # fmt: skip
def test_noah_25_11_a_new_tab_shortcut_is_part_of_a_new_tab_task(keys: str, goal: str) -> None:
    from ace_desktop.operator import outside_task

    assert outside_task("taste", {"tasten": keys}, goal) is None


@pytest.mark.parametrize(
    ("keys", "goal"),
    [("strg+w", "öffne einen neuen Tab"), ("strg+n", "scroll ein bisschen"), ("strg+s", "neue Datei"),
     ("alt+f4", "öffne ein neues Fenster"),
     ("strg+n", "Scrolle, öffne keinen neuen Tab"), ("strg+n", "Tippe „öffne einen neuen Tab“ in das Feld"),
     ("strg+n", "neue Datei"), ("strg+t", "öffne einen neuen Tab"),
     ("strg+n", "Ich erstelle ein neues Dokument; du sollst nur scrollen."),
     ("strg+n", "Bitte erstelle ein neues Dokument auf keinen Fall."),
     ("strg+n", "Öffne einen neuen Tab nicht, scroll nur"),
     ("strg+n", "Ich speichere die Notizen und erstelle eine neue Datei."),
     ("strg+n", "Tippe den Text »Status: öffne einen neuen Tab«."),
     ("strg+n", "Öffne einen neuen Tab im Notepad und lösche alles"),
     ("strg+n", "Öffne einen neuen Tab im Notepad nicht."),
     ("strg+n", "Öffne einen neuen Tab in keinem Fall!"),
     ("strg+n", "Öffne einen neuen Tab in zwei Stunden."),
     ("strg+shift+n", "Öffne ein neues Dokument in Word")],
)  # fmt: skip
def test_only_creating_shortcuts_and_only_when_asked(keys: str, goal: str) -> None:
    from ace_desktop.operator import outside_task

    assert outside_task("taste", {"tasten": keys}, goal) is not None


def test_a_refused_shortcut_says_how_noah_gives_it() -> None:
    vision = FakeVision({"aktion": "taste", "tasten": "strg+w"})
    run = operator(vision, FakeExecutor()).run("scroll ein bisschen")
    assert "ausdrücklichen Freigabe" in run.answer and "Sag „drück strg+w“" in run.answer
