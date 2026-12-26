"""Codex round 31 (PC control, PLAN §10, M2): the fixes in one place (``docs/plan-audit-gaps-31.md``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from ace_desktop import operator as operator_module
from ace_desktop.operator import ScreenOperator
from ace_desktop.reflex.fastpath import match
from ace_desktop.reflex.targets import Targets
from ace_desktop.tools import browser, hands, windows
from ace_desktop.tools.apps import raw_url_risk
from ace_desktop.tools.hands import Guard, Hands, InputError, activating_paste, task_stop
from ace_desktop.tools.windows import DesktopRules, Window, WindowError
from ace_kernel.executor import Outcome
from ace_kernel.killswitch import KillSwitch

# --- part A: hands + operator ------------------------------------------------------------------------


def test_31_17_the_task_stop_reaches_the_hands_right_before_input(tmp_path: Path) -> None:
    built = Hands(Guard(sensitive=(), allowed=(), settle_s=0.0), None, KillSwitch(tmp_path / "k.json"), tuple)  # type: ignore[arg-type]
    built._go()  # no task: only the kill switch
    with task_stop(lambda: "Abgebrochen"), pytest.raises(InputError, match="Abgebrochen"):
        built._go()
    with task_stop(lambda: None):
        built._go()


def test_31_11_a_held_modifier_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[int] = []

    class User32:
        def GetAsyncKeyState(self, vk: int) -> int:  # noqa: N802 — Win32 name
            return 0x8000 if vk == 0x11 else 0

        def SendInput(self, *args: Any) -> int:  # noqa: N802
            sent.append(1)
            return 0

    monkeypatch.setattr(hands.sys, "platform", "win32")
    monkeypatch.setattr(hands, "_user32", User32)
    with pytest.raises(InputError, match="Strg"):
        hands._send(hands.text_events("w"))
    assert sent == []


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["Einfügen"], True),
        (["&Einfügen\tStrg+V"], True),  # menu text with its accelerator
        (["Einfügen (Strg+V)"], True),
        (["Paste"], True),
        (["Inhalte einfügen"], True),
        (["Bild einfügen"], False),
        (["Speichern"], False),
    ],
)
def test_31_08_a_paste_menu_item_is_recognised(names: list[str], expected: bool) -> None:
    assert activating_paste(names) is expected


class _Ref:
    def __init__(self, pid: int) -> None:
        self.hwnd, self.title, self.process, self.pid = 7, "Rechner", "calculatorapp.exe", pid


class _Exec:
    def __init__(self, *results: str) -> None:
        self.results = list(results)
        self.stops: list[Any] = []

    def execute(self, tool: str, args: dict[str, Any], _ctx: Any) -> Outcome:
        self.stops.append(hands._task_stop.get())  # the hands would see the task's stop here
        return Outcome(status="ok", result=self.results.pop(0) if self.results else "ok")


def _operator(executor: _Exec, pids: list[int]) -> ScreenOperator:
    seen = iter(pids)
    return ScreenOperator(
        executor=executor,
        camera=type("C", (), {"window": lambda _s, _r: type("S", (), {"path": "x.png"})()})(),
        vision=type("V", (), {"ask": lambda _s, _i, _p: type("A", (), {"data": {"aktion": "fertig"}})()})(),
        locator=type("L", (), {"candidates": lambda _s, _r: []})(),
        clock=lambda: 0.0,
        resolve=lambda _w: _Ref(next(seen)),
    )


def test_31_15_a_replay_stops_on_any_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Exec("Geklickt. Achtung: das Element hat nicht reagiert.", "getippt")
    steps = [{"aktion": "klick", "was": "Suche"}, {"aktion": "tippe", "text": "x"}]
    run = _operator(executor, [5, 5, 5, 5]).replay("such x", "hwnd:7", steps, "calculatorapp.exe")
    assert not run.done and "nicht sauber" in run.answer and len(executor.stops) == 1
    assert executor.stops[0] is not None  # 31.17: the hands saw the task's stop/budget check


def test_31_12_a_reused_handle_of_another_process_ends_the_replay() -> None:
    executor = _Exec()
    run = _operator(executor, [5, 9]).replay(
        "x", "hwnd:7", [{"aktion": "klick", "was": "A"}], "calculatorapp.exe"
    )
    assert not run.done and executor.stops == []


def test_31_12_the_run_stops_when_the_process_behind_the_handle_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(operator_module, "for_vision", lambda _p, grid=False: (b"", None))
    run = _operator(_Exec(), [5, 9]).run("rechne", "hwnd:7")
    assert not run.done and "anderes Programm" in run.answer


# --- part B: reflexes, URLs, windows, browser ---------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["Beende den Fokus nicht", "Was bedeutet Fokus 30 Minuten?", "Mein Akku ist bei 20 Prozent"]
)
def test_31_64_negations_questions_and_stray_percent_go_to_the_brain(text: str) -> None:
    assert match(text, Targets.from_config({}, [])) is None


@pytest.mark.parametrize(
    ("text", "tool"),
    [("Fokus 30 Minuten", "focus.start"), ("20 Prozent", "media.volume_set"),
     ("Ton nicht mehr stumm", "media.mute"), ("wie spät ist es", "time.now")],
)  # fmt: skip
def test_31_64_real_commands_still_work(text: str, tool: str) -> None:
    result = match(text, Targets.from_config({}, []))
    assert isinstance(result, tuple) and result[0].tool == tool


def test_31_56_login_data_in_the_query_asks() -> None:
    assert raw_url_risk({"target": "https://example.com/login?username=noah&pass=geheim"}) == "ask"
    assert raw_url_risk({"target": "https://example.com/watch?v=abc"}) is None


def test_31_57_a_signed_action_link_asks_in_aces_browser_too() -> None:
    assert browser.acting_link({"url": "https://shop.example/unsubscribe?token=abc"}) == "ask"
    assert browser.acting_link({"url": "https://blog.example/best-pizza-in-berlin"}) is None


def test_31_67_a_trailing_dot_host_is_blocked_by_the_route_too() -> None:
    assert browser._site_pattern("youtube.com").match("https://youtube.com./watch")


BANK = Window(5, "Sparkasse Online-Banking - Google Chrome", "chrome.exe", 13, False, 1_500_000)


def test_31_60_a_sensitive_window_is_never_closed_whole(registry: Any, env: Any) -> None:
    windows.register(registry, env, finder=lambda _q: BANK)
    spec = registry.get("window.close")
    with pytest.raises(WindowError, match="welchen Tab"):
        spec.fn(window="Sparkasse")


def test_31_62_a_window_whose_active_tab_is_the_named_one_counts_by_its_program() -> None:
    rules = DesktopRules.from_config(
        {"desktop": {"sensitive_titles": ["sparkasse"], "allowed_apps": ["chrome"]}}
    )
    assert not rules.allowed(BANK) and rules.allowed_program(BANK)


# --- Codex r1 on the fixes ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["Paste and Match Style"], True),
        (["Einfügen und Formatierung anpassen"], True),
        (["Bild einfügen"], False),
    ],
)
def test_r1_03_paste_variants_are_recognised(names: list[str], expected: bool) -> None:
    assert activating_paste(names) is expected


def test_r1_13_an_opaque_token_in_the_path_asks_too() -> None:
    assert browser.acting_link({"url": "https://svc.example/unsubscribe/abcDEF0123456789abcdef0123"}) == "ask"


def test_r1_16_a_statement_about_the_volume_changes_nothing() -> None:
    assert match("Die Lautstärke liegt bei 20 Prozent", Targets.from_config({}, [])) is None


@pytest.mark.parametrize(
    "text", ["Die Lautstärke beträgt 20 Prozent", "Der Ton ist bei 30", "Lautstärke liegt bei 50"]
)
def test_r2_05_volume_only_as_a_whole_command(text: str) -> None:
    assert match(text, Targets.from_config({}, [])) is None


@pytest.mark.parametrize(
    "text", ["Lautstärke 30", "stell den Ton auf 70 Prozent", "mach die Lautstärke auf 50"]
)
def test_r2_05_volume_commands_still_work(text: str) -> None:
    result = match(text, Targets.from_config({}, []))
    assert isinstance(result, tuple) and result[0].tool == "media.volume_set"


def test_r3_02_an_action_link_asks_whatever_its_token_looks_like() -> None:
    assert browser.acting_link({"url": "https://svc.example/unsubscribe/AbCdEfGhIjKlMnOpQrStUw"}) == "ask"
    # r3: no guessing at token shapes
    assert browser.acting_link({"url": "https://svc.example/unsubscribe/7f3a9c2d"}) == "ask"


def test_r3_01_a_value_is_never_read_before_the_password_check(
    registry: Any, env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop.tools import uia

    class Value:
        @property
        def CurrentValue(self) -> str:  # noqa: N802 — UIA name
            raise AssertionError("the value was read before the password check")

    class Element:
        iface_value = Value()
        element_info = type("I", (), {"name": "Kennwort"})()  # IsPassword not readable → unknown

    ref = uia.WindowRef(9, 99, "Werkzeug", "custom.exe", 1)
    monkeypatch.setattr(uia, "resolve_window", lambda _q, windows=None: ref)
    monkeypatch.setattr(uia, "_element", lambda _r, _a: Element())
    monkeypatch.setattr(uia, "_is_password", lambda _e: False)  # the defaulted property says "no"
    uia.register(registry, env)
    with pytest.raises(PermissionError, match="Passwortfeld"):
        registry.get("uia.read").fn(window="hwnd:9", automation_id="pw")
