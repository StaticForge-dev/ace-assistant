"""M2b hands (PLAN §10): Ace clicks and types himself — and every guard rail holds.

Nothing here touches a real desktop: ``_send`` is replaced, windows are stand-ins. The live variant
(a real Notepad) stays opt-in behind ACE_LIVE_DESKTOP=1 like the other window tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.tools import hands
from ace_desktop.tools.hands import Guard, Hands, InputError, looks_like_secret, normalize, parse_keys
from ace_desktop.tools.uia_act import looks_like_credentials as REAL_LABEL_CHECK
from ace_kernel import pc_guard
from ace_kernel.killswitch import KillSwitch


@dataclass
class FakeRef:
    hwnd: int = 4242
    title: str = "Rechner"
    process: str = "calculatorapp.exe"
    pid: int = 7


class FakeCamera:
    """Two pictures: the test decides whether they differ."""

    def __init__(self, changed: float = 0.5) -> None:
        self.changed = changed
        self.shots = 0

    def window(self, _ref: Any) -> Any:
        self.shots += 1
        return type("Shot", (), {"path": Path(f"shot-{self.shots}.png")})()


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A desk Ace may work on: one allowlisted window, input captured instead of sent."""
    sent: list[Any] = []
    state = {"front": True, "rect": (0, 0, 800, 600), "password": False, "changed": 0.5, "sent": sent}
    monkeypatch.setattr(hands, "_send", lambda events: sent.append(events))
    monkeypatch.setattr(hands, "ensure_dpi_aware", lambda: None)
    monkeypatch.setattr(hands, "window_rect", lambda _hwnd: state["rect"])
    monkeypatch.setattr(hands, "difference", lambda _a, _b: state["changed"])
    monkeypatch.setattr(hands, "focused_is_password", lambda: state["password"])
    monkeypatch.setattr(hands._uia, "resolve_window", lambda query: FakeRef())
    monkeypatch.setattr(hands._uia, "bring_to_front", lambda _hwnd: state["front"])
    # the last look before SendInput: what is really in front, under the point, in the title bar
    state.update({"foreground": 4242, "under_point": 4242, "title_now": "Rechner", "dpi": True})
    monkeypatch.setattr(hands, "foreground_hwnd", lambda: state["foreground"])
    monkeypatch.setattr(hands, "window_at", lambda _x, _y: state["under_point"])
    monkeypatch.setattr(hands, "current_title", lambda _hwnd: state["title_now"])
    monkeypatch.setattr(hands, "per_monitor_dpi", lambda: state["dpi"])
    state["focus"] = (1, 2, 3)
    monkeypatch.setattr(hands, "focused_control", lambda: state["focus"])
    monkeypatch.setattr(hands.uia_act, "focused", lambda: None)  # no UIA field: the keyboard path
    # what UIA finds at a UIA element's point: the element itself, unless a test lays something over it
    monkeypatch.setattr(hands.uia_act, "hit_is", lambda _el, _x, _y: state.get("hit", True))
    # what UIA says sits under a point / has the focus (plan-audit 3.23) — never the real desktop
    state.update({"under_names": ["Eins"], "focused_names": ["Eingabe"], "context": []})
    monkeypatch.setattr(hands.uia_act, "names_at", lambda _x, _y: state["under_names"])
    monkeypatch.setattr(hands.uia_act, "focused_names", lambda _ref: state["focused_names"])
    monkeypatch.setattr(hands.uia_act, "context_at", lambda _x, _y: state["context"])
    monkeypatch.setattr(hands.uia_act, "context_of", lambda _el: state["context"])
    monkeypatch.setattr(hands.uia_act, "focused_context", lambda _ref: state["context"])
    monkeypatch.setattr(hands._uia, "explorer_folder", lambda _hwnd: state.get("folder"))
    monkeypatch.setattr(hands, "_clipboard_text", lambda: state.get("clipboard", "Hallo"))
    # the focused field's text and caret/selection
    monkeypatch.setattr(hands, "_field_state", lambda _ref: (state.get("value"), state.get("span")))
    own = frozenset({"link.json", "policy.yaml", "apps.yaml", "hands.py"})  # not a walk of the real checkout
    monkeypatch.setattr(hands._uia, "own_names", lambda: own)
    return state


def build(state: dict[str, Any], tmp_path: Path, *, secrets: tuple[str, ...] = ()) -> Hands:
    guard = Guard(sensitive=("sparkasse", "anmelden"), allowed=("calculatorapp.exe",), settle_s=0.0)
    return Hands(guard, FakeCamera(), KillSwitch(tmp_path / "kill.json"), lambda: secrets)


# --- events (pure) ------------------------------------------------------------------------------


def test_coordinates_are_normalized_onto_the_virtual_screen() -> None:
    assert normalize(0, 0, (0, 0, 1920, 1080)) == (0, 0)
    assert normalize(1919, 1079, (0, 0, 1920, 1080)) == (65535, 65535)  # last pixel, Win32 convention
    # a second monitor left of the main one has negative coordinates: they must still map into 0..65535
    x, y = normalize(-1080, 0, (-1080, 0, 3000, 1080))
    assert 0 <= x <= 65535 and 0 <= y <= 65535


def test_key_combos_are_parsed_and_bounded() -> None:
    assert len(parse_keys("strg+s")) == 2
    assert len(parse_keys("strg+shift+esc")) == 3
    with pytest.raises(InputError, match="kenne ich nicht"):
        parse_keys("strg+glibber")
    with pytest.raises(InputError, match="Keine Taste"):
        parse_keys("  ")
    with pytest.raises(InputError, match="vier Tasten"):
        parse_keys("strg+alt+shift+a+b")


def test_text_is_typed_as_unicode_including_emoji() -> None:
    assert len(hands.text_events("ab")) == 4  # two units, down + up each
    assert len(hands.text_events("🙂")) == 4  # surrogate pair: two units


def test_scroll_direction_is_checked() -> None:
    assert hands.scroll_events(10, 10, "runter", 3)
    with pytest.raises(InputError, match="Richtung"):
        hands.scroll_events(10, 10, "schräg", 3)


def test_secrets_are_recognised_in_text() -> None:
    assert looks_like_secret("mein key ist gsk_abcdefgh", ["gsk_abcdefgh"]) is True
    assert looks_like_secret("harmloser Satz", ["gsk_abcdefgh"]) is False
    assert looks_like_secret("abc", ["abc"]) is False  # too short to be a secret


# --- the guard rails ----------------------------------------------------------------------------


def test_a_sensitive_window_is_refused_even_as_the_foreground_window(
    desk: dict[str, Any], tmp_path: Path
) -> None:
    """The window in front is checked at execution time — a bank window is never typed into."""
    guard = Guard(sensitive=("rechner",), allowed=("calculatorapp.exe",), settle_s=0.0)
    hands_ = Hands(guard, FakeCamera(), KillSwitch(tmp_path / "kill.json"), lambda: ())
    with pytest.raises(PermissionError, match="sensibel"):
        hands_.click("", 10, 10)
    with pytest.raises(PermissionError, match="sensibel"):
        hands_.type_text("hwnd:4242", "egal")  # not even a pinned window helps
    assert desk["sent"] == []


def test_a_program_that_is_not_allowlisted_needs_an_hwnd(desk: dict[str, Any], tmp_path: Path) -> None:
    guard = Guard(sensitive=(), allowed=("notepad.exe",), settle_s=0.0)
    hands_ = Hands(guard, FakeCamera(), KillSwitch(tmp_path / "k.json"), lambda: ())
    with pytest.raises(PermissionError, match="Freigabeliste"):
        hands_.click("Rechner", 10, 10)
    assert hands_.click("hwnd:4242", 10, 10).startswith("Klick")  # pinned: approval decided it


def test_the_policy_risk_matches_the_execution_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = Guard(sensitive=("sparkasse",), allowed=("calculatorapp.exe",))
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(title="Sparkasse — Anmelden"))
    assert guard.risk({"window": "Sparkasse"}) == "blocked"
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef())
    assert guard.risk({"window": "Rechner"}) is None  # allowlisted process
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(process="steam.exe"))
    assert guard.risk({"window": "Steam"}) == "blocked"
    assert guard.risk({"window": "hwnd:99"}) == "ask"

    def missing(_q: str) -> FakeRef:
        raise LookupError("weg")

    monkeypatch.setattr(hands._uia, "resolve_window", missing)
    assert guard.risk({"window": "Was auch immer"}) == "ask"
    assert guard.risk({}) is None  # foreground: checked at execution time


def test_a_click_outside_the_window_is_refused(desk: dict[str, Any], tmp_path: Path) -> None:
    hands_ = build(desk, tmp_path)
    with pytest.raises(InputError, match="außerhalb"):
        hands_.click("", 900, 10)
    assert desk["sent"] == []


def test_nothing_is_sent_when_the_window_cannot_be_brought_to_the_front(
    desk: dict[str, Any], tmp_path: Path
) -> None:
    desk["front"] = False
    with pytest.raises(InputError, match="Vordergrund"):
        build(desk, tmp_path).click("", 10, 10)
    assert desk["sent"] == []


def test_passwords_are_never_typed(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["password"] = True
    with pytest.raises(PermissionError, match="Passwortfeld"):
        build(desk, tmp_path).type_text("", "geheim123")
    assert desk["sent"] == []


def test_a_text_with_one_of_noahs_keys_is_refused(desk: dict[str, Any], tmp_path: Path) -> None:
    hands_ = build(desk, tmp_path, secrets=("gsk_verygoodsecret",))
    with pytest.raises(PermissionError, match="Schlüssel"):
        hands_.type_text("", "Der Key ist gsk_verygoodsecret, bitte eintragen")
    assert desk["sent"] == []


def test_the_kill_switch_stops_input_before_it_is_sent(desk: dict[str, Any], tmp_path: Path) -> None:
    kill = KillSwitch(tmp_path / "kill.json")
    guard = Guard(sensitive=(), allowed=("calculatorapp.exe",), settle_s=0.0)
    hands_ = Hands(guard, FakeCamera(), kill, lambda: ())
    kill.trigger("Ace stopp")
    with pytest.raises(Exception, match="(?i)stopp|not-aus|gesperrt"):
        hands_.click("", 10, 10)
    assert desk["sent"] == []


def test_too_many_clicks_or_a_wrong_button_are_refused(desk: dict[str, Any], tmp_path: Path) -> None:
    hands_ = build(desk, tmp_path)
    with pytest.raises(InputError, match="Taste"):
        hands_.click("", 10, 10, button="fuß")
    with pytest.raises(InputError, match="Klicks"):
        hands_.click("", 10, 10, clicks=7)
    with pytest.raises(InputError, match="Schritten"):
        hands_.scroll("", "runter", amount=99)
    with pytest.raises(InputError, match="zu lang"):
        hands_.type_text("", "x" * 3000)


# --- honest verification -------------------------------------------------------------------------


def test_a_click_that_changed_nothing_is_reported(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["changed"] = 0.0
    answer = build(desk, tmp_path).click("", 10, 10)
    assert "nichts geändert" in answer
    desk["changed"] = 0.5
    assert "nichts geändert" not in build(desk, tmp_path).click("", 10, 10)


def test_a_real_click_is_sent_once_with_the_right_number_of_events(
    desk: dict[str, Any], tmp_path: Path
) -> None:
    build(desk, tmp_path).click("", 10, 10, clicks=2)
    (events,) = desk["sent"]
    assert len(events) == 5  # move + 2× (down, up)


def test_nothing_is_sent_when_noah_switched_windows_meanwhile(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["foreground"] = 777
    with pytest.raises(InputError, match="nicht mehr vorne"):
        build(desk, tmp_path).click("", 10, 10)
    with pytest.raises(InputError, match="nicht mehr vorne"):
        build(desk, tmp_path).type_text("", "hallo")
    assert desk["sent"] == []


def test_a_click_point_covered_by_another_window_is_refused(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["under_point"] = 555  # a popup lies over the spot
    with pytest.raises(InputError, match="anderes Fenster"):
        build(desk, tmp_path).click("", 10, 10)
    assert desk["sent"] == []


def test_a_window_that_turned_sensitive_gets_no_input(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["title_now"] = "Sparkasse — Anmelden"
    with pytest.raises(PermissionError, match="Sensibles"):
        build(desk, tmp_path).press("", "enter")
    assert desk["sent"] == []


def test_no_clicks_while_the_screen_scaling_is_unclear(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["dpi"] = False
    with pytest.raises(InputError, match="Skalierung"):
        build(desk, tmp_path).click("", 10, 10)
    assert desk["sent"] == []


def test_typing_is_refused_when_the_field_cannot_be_checked(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["password"] = None  # UIA and the classic check both failed
    with pytest.raises(PermissionError, match="Passwortfeld"):
        build(desk, tmp_path).type_text("", "hallo")
    assert desk["sent"] == []


def test_paste_and_printable_keys_count_as_typing(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["password"] = True
    for combo in ("strg+v", "shift+einfg", "a", "7", "leertaste"):
        with pytest.raises(PermissionError, match="Passwortfeld"):
            build(desk, tmp_path).press("", combo)
    assert desk["sent"] == []
    for combo in ("enter", "strg+s", "alt+tab", "f5", "tab"):  # these put no characters into a field
        assert build(desk, tmp_path).press("", combo).startswith("„")
    assert hands.produces_text(hands.parse_keys("strg+v")) is True
    assert hands.produces_text(hands.parse_keys("strg+c")) is False


def test_strg_alt_counts_as_typing_because_it_is_altgr_on_a_german_keyboard() -> None:
    assert hands.produces_text(hands.parse_keys("strg+alt+q")) is True  # "@"
    assert hands.produces_text(hands.parse_keys("strg+alt+e")) is True  # "€"
    assert hands.produces_text(hands.parse_keys("strg+alt+entf")) is False  # no character
    assert hands.produces_text(hands.parse_keys("strg+s")) is False


def test_a_stop_during_the_last_look_still_wins(desk: dict[str, Any], tmp_path: Path) -> None:
    kill = KillSwitch(tmp_path / "kill.json")
    guard = Guard(sensitive=(), allowed=("calculatorapp.exe",), settle_s=0.0)
    hands_ = Hands(guard, FakeCamera(), kill, lambda: ())
    real = hands.dispatch_check

    def slow_look(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        kill.trigger("Ace stopp")

    hands.dispatch_check = slow_look
    try:
        with pytest.raises(Exception, match="(?i)not-aus"):
            hands_.click("", 10, 10)
    finally:
        hands.dispatch_check = real
    assert desk["sent"] == []


def test_the_foreground_is_checked_after_the_slow_password_look(desk: dict[str, Any], tmp_path: Path) -> None:
    def password_look_while_noah_switches() -> bool:
        desk["foreground"] = 777  # he clicked somewhere else during the UIA query
        return False

    hands.focused_is_password = password_look_while_noah_switches  # type: ignore[assignment]
    with pytest.raises(InputError, match="nicht mehr vorne"):
        build(desk, tmp_path).type_text("", "hallo")
    assert desk["sent"] == []


def test_a_window_that_moved_while_the_model_looked_gets_no_click(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hands, "MOVED_RETRY_S", 0.0)

    class MovingLocator:
        def find(self, _ref: Any, _what: str) -> Any:
            left = desk["rect"][0] + 50
            desk["rect"] = (left, 50, left + 800, 650)
            return type("Found", (), {"point": (100, 100), "describe": lambda self: "OK"})()

    with pytest.raises(InputError, match="bewegt"):
        build(desk, tmp_path).click_on(MovingLocator(), "", "OK")
    assert desk["sent"] == []


def test_a_focus_jump_inside_the_same_window_stops_typing(desk: dict[str, Any], tmp_path: Path) -> None:
    real = hands.focused_control
    looks = iter([(1, 2, 3), (9, 9, 9)])  # checked field, then the password field it jumped to
    hands.focused_control = lambda: next(looks)  # type: ignore[assignment]
    try:
        with pytest.raises(PermissionError, match="Fokus"):
            build(desk, tmp_path).type_text("", "hallo")
    finally:
        hands.focused_control = real  # type: ignore[assignment]
    assert desk["sent"] == []


def test_typing_is_refused_when_the_focused_control_is_unknown(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["focus"] = None
    with pytest.raises(PermissionError, match="Passwortfeld"):
        build(desk, tmp_path).type_text("", "hallo")
    assert desk["sent"] == []


def test_a_window_moving_during_the_check_picture_gets_no_click(desk: dict[str, Any], tmp_path: Path) -> None:
    class MovingCamera(FakeCamera):
        def window(self, ref: Any) -> Any:
            desk["rect"] = (40, 40, 840, 640)  # moved while Ace took the "before" picture
            return super().window(ref)

    guard = Guard(sensitive=(), allowed=("calculatorapp.exe",), settle_s=0.0)
    hands_ = Hands(guard, MovingCamera(), KillSwitch(tmp_path / "k.json"), lambda: ())
    with pytest.raises(InputError, match="bewegt"):
        hands_.click("", 100, 100)
    assert desk["sent"] == []


def test_an_approved_task_covers_its_own_window_only_while_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Noah's live test 2026-09-25: after "ja" to "such in Spotify nach …" the first click asked AGAIN —
    Spotify is no pre-allowed program. The task approval now covers its one window, for its duration."""
    guard = Guard(sensitive=("sparkasse",), allowed=("calculatorapp.exe",))
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(process="spotify.exe"))
    assert guard.risk({"window": "hwnd:99"}) == "ask"
    with hands.task_grant("hwnd:99"):
        assert guard.risk({"window": "hwnd:99"}) is None  # the approved task's window
        assert guard.risk({"window": "hwnd:100"}) == "ask"  # any other window still asks
        monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(title="Sparkasse — Anmelden"))
        assert guard.risk({"window": "hwnd:99"}) == "blocked"  # sensitive stays blocked, grant or not
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(process="spotify.exe"))
    assert guard.risk({"window": "hwnd:99"}) == "ask"  # task over: grant gone
    with hands.task_grant("Spotify"):  # not bound to one window: grants nothing
        assert guard.risk({"window": "hwnd:99"}) == "ask"


def test_the_task_grant_is_invisible_to_calls_outside_the_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex review 2026-09-25: another tool call to the same window, made at the same time from elsewhere
    (another thread), must not ride on the task's approval."""
    import threading

    guard = Guard(sensitive=(), allowed=())
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(process="spotify.exe"))
    outside: list[str | None] = []
    with hands.task_grant("hwnd:99"):
        assert guard.risk({"window": "hwnd:99"}) is None  # the task itself
        thread = threading.Thread(target=lambda: outside.append(guard.risk({"window": "hwnd:99"})))
        thread.start()
        thread.join()
    assert outside == ["ask"]


def test_the_task_grant_dies_with_its_program(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex design review 2026-09-25: the grant is bound to hwnd AND process — a handle Windows hands to
    another program after Spotify closed does not inherit Noah's "ja"."""
    guard = Guard(sensitive=(), allowed=())
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(process="other.exe", pid=8))
    with hands.task_grant("hwnd:99"):
        assert guard.risk({"window": "hwnd:99"}) == "ask"
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 0)  # program unknown: nothing is granted
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(process="spotify.exe"))
    with hands.task_grant("hwnd:99"):
        assert guard.risk({"window": "hwnd:99"}) == "ask"


class FoundOnce:
    """A locator that found one UIA element at (100, 100)."""

    def __init__(self, element: Any = "element") -> None:
        from ace_desktop.tools.locate import Candidate, Target

        candidate = Candidate(0, "Button", "Suchen", "", (90, 90, 111, 111), True, element)
        self.target = Target((100, 100), candidate.label, "uia", candidate)

    def find(self, _ref: Any, _what: str) -> Any:
        return self.target


@pytest.fixture
def uia(monkeypatch: pytest.MonkeyPatch, desk: dict[str, Any]) -> dict[str, Any]:
    state: dict[str, Any] = {
        "action": "invoke",
        "owned": True,
        "centre": (100, 100),
        "done": [],
        "fails": False,
    }

    def perform(_element: Any, action: str) -> None:
        if state["fails"]:
            raise hands.uia_act.UiaError("Die Bedienhilfe meldete einen Fehler — unklar, ob es gewirkt hat.")
        state["done"].append(action)

    monkeypatch.setattr(hands.uia_act, "click_action", lambda el: state["action"] if el else None)
    monkeypatch.setattr(hands.uia_act, "owned_by", lambda _el, _hwnd, _pid: state["owned"])
    monkeypatch.setattr(hands.uia_act, "reachable", lambda _el: state["centre"])
    monkeypatch.setattr(hands.uia_act, "state", lambda _el, _action: None)
    monkeypatch.setattr(hands.uia_act, "perform", perform)
    return state


def test_a_found_button_is_invoked_through_uia_not_clicked(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    """Noah's PC refuses SendInput — a button UIA knows is pressed through the accessibility layer."""
    result = build(desk, tmp_path).click_on(FoundOnce(), "", "Suchen")
    assert uia["done"] == ["invoke"]
    assert desk["sent"] == []
    assert "Bedienhilfe" in result


def test_without_a_click_pattern_the_mouse_is_used(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    uia["action"] = None
    build(desk, tmp_path).click_on(FoundOnce(), "", "Suchen")
    assert uia["done"] == []
    assert len(desk["sent"]) == 1


def test_a_uia_element_that_is_not_provably_in_the_window_is_not_touched(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    uia["owned"] = False
    with pytest.raises(PermissionError, match="gehört nicht sicher"):
        build(desk, tmp_path).click_on(FoundOnce(), "", "Suchen")
    assert uia["done"] == [] and desk["sent"] == []


def test_a_covered_or_hidden_uia_element_is_not_touched(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    """UIA could press a button behind another window — the point must be visibly the bound window's."""
    desk["under_point"] = 9999
    with pytest.raises(InputError, match="anderes Fenster"):
        build(desk, tmp_path).click_on(FoundOnce(), "", "Suchen")
    desk["under_point"] = 4242
    uia["centre"] = None  # offscreen or disabled
    with pytest.raises(InputError, match="nicht sichtbar"):
        build(desk, tmp_path).click_on(FoundOnce(), "", "Suchen")
    uia["centre"] = (300, 300)  # moved since it was found
    with pytest.raises(InputError, match="verschoben"):
        build(desk, tmp_path).click_on(FoundOnce(), "", "Suchen")
    assert uia["done"] == [] and desk["sent"] == []


def test_uia_needs_the_window_in_front_and_honours_the_kill_switch(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    desk["foreground"] = 1
    with pytest.raises(InputError, match="nicht mehr vorne"):
        build(desk, tmp_path).click_on(FoundOnce(), "", "Suchen")
    desk["foreground"] = 4242
    built = build(desk, tmp_path)
    built._kill.trigger("Ace stopp")
    with pytest.raises(Exception, match="(?i)stopp|not-aus|gesperrt"):
        built.click_on(FoundOnce(), "", "Suchen")
    assert uia["done"] == []


def test_a_failed_uia_pattern_is_never_followed_by_a_blind_click(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    uia["fails"] = True
    with pytest.raises(InputError, match="unklar"):
        build(desk, tmp_path).click_on(FoundOnce(), "", "Suchen")
    assert desk["sent"] == []


# --- typing through UIA: only into an empty, explicitly-not-password field -------------------------------


@pytest.fixture
def field(monkeypatch: pytest.MonkeyPatch, desk: dict[str, Any]) -> dict[str, Any]:
    state: dict[str, Any] = {"password": False, "empty": True, "label": False, "written": [], "exact": True}
    monkeypatch.setattr(hands.uia_act, "focused", lambda: "field")
    monkeypatch.setattr(hands.uia_act, "owned_by", lambda _el, _hwnd, _pid: True)
    monkeypatch.setattr(hands.uia_act, "password_status", lambda _el: state["password"])
    monkeypatch.setattr(hands.uia_act, "empty_writable", lambda _el: state["empty"])
    monkeypatch.setattr(hands.uia_act, "looks_like_credentials", lambda _el: state["label"])
    state["same"] = True
    monkeypatch.setattr(hands.uia_act, "same_element", lambda _a, _b: state["same"])
    monkeypatch.setattr(hands.uia_act, "reachable", lambda _el: (10, 10))  # visible, uncovered (R1.02)

    def set_value(_el: Any, text: str) -> bool:
        state["written"].append(text)
        return state["exact"]

    monkeypatch.setattr(hands.uia_act, "set_value", set_value)
    return state


def test_an_empty_field_is_filled_through_uia(
    desk: dict[str, Any], field: dict[str, Any], tmp_path: Path
) -> None:
    result = build(desk, tmp_path).type_text("", "Vibing")
    assert field["written"] == ["Vibing"] and desk["sent"] == []
    assert "Bedienhilfe" in result and "Vibing" not in result  # the content is never echoed


def test_a_field_with_content_is_typed_on_the_keyboard(
    desk: dict[str, Any], field: dict[str, Any], tmp_path: Path
) -> None:
    """SetValue would REPLACE what is there; typing inserts — so only the keyboard may do it."""
    field["empty"] = False
    build(desk, tmp_path).type_text("", "Vibing")
    assert field["written"] == [] and len(desk["sent"]) == 1


def test_a_field_with_unknown_password_status_is_not_filled(
    desk: dict[str, Any], field: dict[str, Any], tmp_path: Path
) -> None:
    field["password"] = None  # the provider does not say — UIA's default "False" is NOT trusted
    build(desk, tmp_path).type_text("", "Vibing")
    assert field["written"] == []


def test_a_field_labelled_like_credentials_gets_nothing(
    desk: dict[str, Any], field: dict[str, Any], tmp_path: Path
) -> None:
    field["label"] = True
    with pytest.raises(PermissionError, match="Zugangsdaten"):
        build(desk, tmp_path).type_text("", "1234")
    assert field["written"] == [] and desk["sent"] == []


@pytest.mark.parametrize(
    "identifier", ["code_input", "codeInput", "otp-field", "authCode", "passWordInput", "PasswordBox"]
)
def test_a_2fa_field_known_only_by_its_identifier_gets_nothing(
    desk: dict[str, Any],
    field: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    identifier: str,
) -> None:
    """Codex re-review 2026-09-25, end to end with the REAL label check: no SetValue, no keyboard."""
    from types import SimpleNamespace

    element = SimpleNamespace(
        element_info=SimpleNamespace(
            name="", automation_id=identifier, element=SimpleNamespace(CurrentHelpText="")
        )
    )
    monkeypatch.setattr(hands.uia_act, "focused", lambda: element)
    monkeypatch.setattr(hands.uia_act, "looks_like_credentials", REAL_LABEL_CHECK)
    with pytest.raises(PermissionError, match="Zugangsdaten"):
        build(desk, tmp_path).type_text("", "123456")
    assert field["written"] == [] and desk["sent"] == []


def test_nothing_is_written_when_the_focus_left_the_checked_field(
    desk: dict[str, Any], field: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Codex review 2026-09-25: right before SetValue the field must still be THE focused element and still
    belong to the bound window — a stale element is never written to."""
    field["same"] = False
    with pytest.raises(InputError, match="anderes Feld"):
        build(desk, tmp_path).type_text("", "Vibing")
    field["same"] = True
    owned = iter([True, False])  # owned at the first look, gone at the last
    monkeypatch.setattr(hands.uia_act, "owned_by", lambda _el, _hwnd, _pid: next(owned))
    with pytest.raises(PermissionError, match="nicht mehr sicher"):
        build(desk, tmp_path).type_text("", "Vibing")
    assert field["written"] == [] and desk["sent"] == []


# --- refused input: diagnosed, remembered, released -------------------------------------------------------


def test_refused_input_is_diagnosed_and_not_retried_blindly(
    desk: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    attempts: list[int] = []

    def refuse(events: list[Any]) -> None:
        attempts.append(len(events))
        raise hands.InputRefused(len(events), 0, "3 Maus, 0 Tastatur", 0)

    monkeypatch.setattr(hands, "_send", refuse)
    monkeypatch.setattr(hands, "diagnose", lambda ref, refused: "Gemessen: Riot Vanguard ist aktiv.")
    built = build(desk, tmp_path)
    with pytest.raises(InputError, match="Vanguard ist aktiv"):
        built.click("", 100, 100)
    with pytest.raises(InputError, match="eben gemessen"):
        built.click("", 100, 100)
    assert attempts == [3]  # the second click never reached SendInput
    with pytest.raises(InputError):
        built.press("", "enter")  # the keyboard is another input kind: it may still be tried once
    assert attempts == [3, 2]


def test_the_refusal_block_lasts_ten_minutes_then_the_input_kind_is_tried_again(
    desk: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PLAN §10 (Codex audit 10.05): the same input kind is not retried for 10 min — and only that long."""
    assert hands.BLOCKED_TTL_S == 600.0
    attempts: list[int] = []

    def refuse(events: list[Any]) -> None:
        attempts.append(len(events))
        raise hands.InputRefused(len(events), 0, "3 Maus, 0 Tastatur", 0)

    monkeypatch.setattr(hands, "_send", refuse)
    monkeypatch.setattr(hands, "diagnose", lambda ref, refused: "Gemessen: nichts Auffälliges.")
    monkeypatch.setattr(hands, "BLOCKED_TTL_S", -1.0)  # the 10 minutes are over at once
    built = build(desk, tmp_path)
    for _ in range(2):
        with pytest.raises(InputError, match="Gemessen"):
            built.click("", 100, 100)
    assert attempts == [3, 3]  # after the block ran out, the mouse is tried again (and measured again)


def test_a_half_taken_sequence_lets_go_of_held_keys() -> None:
    held = hands._still_held(hands.combo_events(parse_keys("strg+v"))[:2])  # both downs, no ups
    assert [(e.ki.wVk, bool(e.ki.dwFlags & 0x0002)) for e in held] == [(0x11, True), (0x56, True)]
    assert hands._still_held(hands.combo_events(parse_keys("enter"))) == []
    clicked = hands._still_held(hands.click_events(10, 10, "links", 1)[:2])  # move + button down
    assert [e.mi.dwFlags for e in clicked] == [0x0004]  # left button up


def test_the_diagnosis_reports_measurements_not_guesses() -> None:
    from ace_desktop.tools import input_diag

    base = {
        "requested": 3,
        "sent": 0,
        "target": "Spotify",
        "target_pid": 7,
        "ace_integrity": "mittel",
        "target_integrity": "mittel",
        "job_ui_limits": 0,
        "input_desktop": True,
        "anti_cheat": [],
    }
    assert "Bedienhilfe" in input_diag.explain(base)
    higher = input_diag.explain({**base, "target_integrity": "hoch"})
    assert "mehr Rechten (hoch) als Ace (mittel)" in higher and "noch nicht bestätigt" in higher
    vanguard = input_diag.explain({**base, "anti_cheat": ["Riot Vanguard"]})
    assert "Riot Vanguard ist aktiv" in vanguard and "noch nicht bestätigt" in vanguard
    assert "anderer Bildschirm" in input_diag.explain({**base, "input_desktop": False})
    assert "1 von 3" in input_diag.explain({**base, "sent": 1})


# --- money and accounts behind generic clicks (plan-audit 3.23 / 3.11) --------------------------------------


REPO = Path(__file__).resolve().parents[3]


def policy_guard(**kwargs: Any) -> Guard:
    """The real ``policy.yaml`` decides the money/account rules — not a stand-in."""
    from ace_kernel.config import load_policy
    from ace_kernel.policy import Policy

    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    defaults: dict[str, Any] = {
        "sensitive": ("sparkasse",),
        "allowed": ("calculatorapp.exe",),
        "settle_s": 0.0,
    }
    return Guard(**{**defaults, **kwargs}, rule=pc_guard.decider(policy))


def policy_hands(tmp_path: Path, **kwargs: Any) -> Hands:
    return Hands(policy_guard(**kwargs), FakeCamera(), KillSwitch(tmp_path / "kill.json"), lambda: ())


class FoundNamed(FoundOnce):
    def __init__(self, name: str, label: str | None = None) -> None:
        from ace_desktop.tools.locate import Candidate, Target

        candidate = Candidate(0, "Button", name, "", (90, 90, 111, 111), True, "element")
        self.target = Target((100, 100), label or candidate.label, "uia", candidate)


@pytest.mark.parametrize(
    "what", ["Konto löschen", "Auszahlung beantragen", "Jetzt überweisen", "Echtzeitschutz", "Bitwarden"]
)
def test_a_blocked_action_is_refused_by_the_policy_before_the_call(what: str) -> None:
    """The step names it itself: the policy blocks it before anything runs (``rule:`` → blocked)."""
    from ace_kernel.config import load_policy
    from ace_kernel.policy import Policy

    rule = policy_guard().risk({"what": what, "window": ""})
    assert rule is not None and rule.startswith("rule:")
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy._dynamic(rule).decision == "blocked"


@pytest.mark.parametrize(
    "name", ["Konto löschen", "Delete account", "Withdraw", "Auszahlen", "Überweisung senden"]
)
def test_a_blocked_control_is_never_clicked_even_when_noah_named_it(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, name: str
) -> None:
    """Even a call that names it (an approval would cover it) does not run: blocked is blocked."""
    with pytest.raises(PermissionError, match="nie|nicht"):
        policy_hands(tmp_path).click_on(FoundNamed(name), "", name)
    assert uia["done"] == [] and desk["sent"] == []


def test_a_harmless_description_does_not_hide_what_is_really_hit(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    """The model says "den roten Knopf" — UIA says the control is "Konto endgültig löschen"."""
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).click_on(
            FoundNamed("Konto endgültig löschen", "„den roten Knopf“"), "", "den roten Knopf"
        )
    uia["action"] = None  # the mouse way: same refusal, from what sits under the point
    desk["under_names"] = ["Konto endgültig löschen"]
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).click_on(FoundNamed("", "„den roten Knopf“"), "", "den roten Knopf")
    assert uia["done"] == [] and desk["sent"] == []


def test_a_coordinate_click_is_checked_against_what_sits_under_it(
    desk: dict[str, Any], tmp_path: Path
) -> None:
    desk["under_names"] = ["Text", "Withdraw funds"]
    with pytest.raises(PermissionError, match="Auszahlen"):
        policy_hands(tmp_path).click("", 100, 100)
    desk["under_names"] = ["Speichern"]
    policy_hands(tmp_path).click("", 100, 100)
    assert len(desk["sent"]) == 1


def test_a_page_turning_into_a_blocked_one_is_caught_at_the_last_look(
    desk: dict[str, Any], tmp_path: Path
) -> None:
    """Allowed when Ace looked; the title says "Konto löschen" by the time the input would go out."""
    desk["title_now"] = "Konto löschen – Google-Konto"
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).click("", 100, 100)
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).scroll("", "runter")
    assert desk["sent"] == []


@pytest.mark.parametrize("text", ["4111 1111 1111 1111", "DE89 3704 0044 0532 0130 00"])
def test_card_numbers_and_ibans_are_never_typed(desk: dict[str, Any], tmp_path: Path, text: str) -> None:
    with pytest.raises(PermissionError, match="Kartendaten|Überweisen"):
        policy_hands(tmp_path).type_text("", text)
    assert desk["sent"] == []
    assert str(policy_guard().risk({"text": text, "window": ""})).startswith("rule:")


def test_enter_on_a_focused_blocked_button_is_a_click_on_it(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["focused_names"] = ["Konto deaktivieren"]
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).press("", "enter")
    assert desk["sent"] == []


def test_windows_security_tools_are_never_operated(desk: dict[str, Any], tmp_path: Path) -> None:
    for title in ("Windows-Sicherheit", "Registrierungs-Editor", "Bitwarden"):
        desk["title_now"] = title
        with pytest.raises(PermissionError, match="nie|nicht"):
            policy_hands(tmp_path).click("", 100, 100)
    assert desk["sent"] == []


def test_account_security_needs_an_approval_that_names_it(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLAN §12: account security = fragen. A step that names it asks; a harmless-sounding step that turns
    out to hit it is refused (no approval would have known); the step Noah approved by name runs."""
    guard = policy_guard()
    assert guard.risk({"what": "Zwei-Faktor deaktivieren", "window": ""}) == "rule:account.security"
    assert guard.risk({"what": "MFA ausschalten", "window": ""}) == "rule:account.security"  # Codex R8.4
    with pytest.raises(PermissionError, match="Sicherheitseinstellung"):
        policy_hands(tmp_path).click_on(FoundNamed("Zwei-Faktor deaktivieren"), "", "den Schalter")
    with pytest.raises(PermissionError, match="Sicherheitseinstellung"):
        policy_hands(tmp_path).click_on(FoundNamed("Multi-factor authentication"), "", "den Schalter")
    policy_hands(tmp_path).click_on(FoundNamed("Zwei-Faktor deaktivieren"), "", "Zwei-Faktor deaktivieren")
    assert uia["done"] == ["invoke"]
    # the window alone says it (a 2FA page), the step does not: refused — an approval would cover nothing
    monkeypatch.setattr(
        hands._uia, "resolve_window", lambda q: FakeRef(title="Bestätigung in zwei Schritten")
    )
    assert guard.risk({"what": "Weiter", "window": "hwnd:4242"}) == "blocked"


def test_a_purchase_inside_a_task_needs_the_task_to_be_about_it(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Such mir Kopfhörer bei Amazon" never clicks "Jetzt kaufen"; "kauf mir …" (approved as a task) may."""
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    guard = policy_guard()
    with hands.task_grant("hwnd:4242", rules=()):
        assert guard.risk({"what": "Jetzt kaufen", "window": "hwnd:4242"}) == "rule:payment.purchase"
        with pytest.raises(PermissionError, match="kostet Geld"):
            policy_hands(tmp_path).click_on(FoundNamed("Jetzt kaufen"), "hwnd:4242", "den gelben Knopf")
    with hands.task_grant("hwnd:4242", rules={"payment.purchase"}):
        assert guard.risk({"what": "Jetzt kaufen", "window": "hwnd:4242"}) is None
        policy_hands(tmp_path).click_on(FoundNamed("Jetzt kaufen"), "hwnd:4242", "den gelben Knopf")
    assert uia["done"] == ["invoke"]


def test_a_task_can_never_grant_a_blocked_rule(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    with hands.task_grant("hwnd:4242", rules={"account.delete", "payment.payout"}):
        assert policy_guard().risk({"what": "Konto löschen", "window": "hwnd:4242"}) == "rule:account.delete"
        with pytest.raises(PermissionError, match="Konten löschen"):
            policy_hands(tmp_path).click_on(FoundNamed("Konto löschen"), "hwnd:4242", "Konto löschen")
    assert uia["done"] == []


def test_without_a_policy_every_money_rule_counts_as_never(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    guard = Guard(sensitive=(), allowed=("calculatorapp.exe",), settle_s=0.0)  # no rule wired in
    built = Hands(guard, FakeCamera(), KillSwitch(tmp_path / "k.json"), lambda: ())
    with pytest.raises(PermissionError, match="gesperrt|nie"):
        built.click_on(FoundNamed("Jetzt kaufen"), "", "Jetzt kaufen")
    built.click_on(FoundNamed("Speichern"), "", "Speichern")  # everyday controls are untouched
    assert uia["done"] == ["invoke"]


# --- Codex 3.23 round 1 -----------------------------------------------------------------------------------


def test_a_plain_confirm_in_a_deletion_dialog_is_refused(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    """Title "Einstellungen", button "Bestätigen" — the dialog around it says what it does."""
    desk["context"] = ["Konto löschen?", "Dein Konto wird endgültig gelöscht.", "Abbrechen", "Bestätigen"]
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).click_on(FoundNamed("Bestätigen"), "", "Bestätigen")
    uia["action"] = None
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).click("", 100, 100)
    desk["focused_names"] = ["Bestätigen"]
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).press("", "enter")
    assert uia["done"] == [] and desk["sent"] == []


def test_a_shop_page_around_a_button_does_not_count_as_a_purchase(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    desk["context"] = ["Jetzt kaufen", "In den Warenkorb", "Suche"]
    policy_hands(tmp_path).click_on(FoundNamed("Suche"), "", "Suche")
    assert uia["done"] == ["invoke"]


# --- Codex 3.23 round 2 -----------------------------------------------------------------------------------


def test_a_plain_confirm_on_a_purchase_dialog_needs_a_purchase_approval(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Weiter" under "Zahlungspflichtig bestellen?" buys — only a task about buying covers it."""
    desk["context"] = ["Bestellung prüfen", "Zahlungspflichtig bestellen", "Weiter"]
    with pytest.raises(PermissionError, match="kostet Geld"):
        policy_hands(tmp_path).click_on(FoundNamed("Weiter"), "", "Weiter")
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    with hands.task_grant("hwnd:4242", rules={"payment.purchase"}):
        policy_hands(tmp_path).click_on(FoundNamed("Weiter"), "hwnd:4242", "Weiter")
    assert uia["done"] == ["invoke"]


@pytest.mark.parametrize(
    ("field", "keys"), [(["CVC"], "1"), (["Bestätigungscode"], "strg+v"), (["IBAN"], "D")]
)
def test_keys_that_type_or_paste_follow_the_typing_rules(
    desk: dict[str, Any], tmp_path: Path, field: list[str], keys: str
) -> None:
    desk["focused_names"] = field
    with pytest.raises(PermissionError, match="nie"):
        policy_hands(tmp_path).press("", keys)
    assert desk["sent"] == []


def test_unreadable_surroundings_are_refused_outside_the_allowlist(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk["context"] = None  # UIA could not walk the tree
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(process="spotify.exe"))
    with pytest.raises(PermissionError, match="nicht lesen"):
        policy_hands(tmp_path).click_on(FoundNamed("Abspielen"), "hwnd:4242", "Abspielen")
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef())  # allowlisted Rechner
    policy_hands(tmp_path).click_on(FoundNamed("Gleich"), "", "Gleich")
    assert uia["done"] == ["invoke"]


@pytest.mark.parametrize("title", ["link.json - Editor", "*policy.yaml - Editor", "hands.py - Notepad++"])
def test_a_file_named_like_one_of_aces_is_never_edited(
    desk: dict[str, Any], tmp_path: Path, title: str
) -> None:
    """The title has no folder ("link.json - Editor"): the NAME decides — a same-named copy is refused too."""
    desk["title_now"] = title
    with pytest.raises(PermissionError, match="Aces eigene"):
        policy_hands(tmp_path).type_text("", "x")
    assert desk["sent"] == []


def test_paste_is_checked_like_typing(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.23 round 3: Strg+V puts the clipboard in — a card number there is never pasted, an unreadable
    clipboard is not pasted blindly, and the password-field look applies."""
    monkeypatch.setattr(hands, "_clipboard_text", lambda: "4111 1111 1111 1111")
    with pytest.raises(PermissionError, match="Kartendaten"):
        policy_hands(tmp_path).press("", "strg+v")
    monkeypatch.setattr(hands, "_clipboard_text", lambda: None)
    with pytest.raises(PermissionError, match="Zwischenablage"):
        policy_hands(tmp_path).press("", "strg+v")
    monkeypatch.setattr(hands, "_clipboard_text", lambda: "Einkaufsliste")
    desk["password"] = None  # unknown password status: refused like typing
    with pytest.raises(PermissionError, match="Passwortfeld"):
        policy_hands(tmp_path).press("", "strg+v")
    desk["password"] = False
    policy_hands(tmp_path).press("", "strg+v")
    assert len(desk["sent"]) == 1


def test_enter_in_any_field_submits_the_purchase_around_it(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["focused_names"] = ["Menge"]
    desk["context"] = ["Bestellübersicht", "Zahlungspflichtig bestellen"]
    with pytest.raises(PermissionError, match="kostet Geld"):
        policy_hands(tmp_path).press("", "enter")
    policy_hands(tmp_path).press("", "tab")  # moving on submits nothing
    assert len(desk["sent"]) == 1


def test_a_replace_dialog_naming_aces_file_is_refused(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    desk["context"] = ["link.json ist bereits vorhanden. Möchten Sie sie ersetzen?", "Ja", "Nein"]
    with pytest.raises(PermissionError, match="Aces eigene"):
        policy_hands(tmp_path).click_on(FoundNamed("Ja"), "", "Ja")
    assert uia["done"] == []


def test_account_heading_and_delete_button_in_separate_controls(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    desk["context"] = ["Account", "This action is permanent"]
    with pytest.raises(PermissionError, match="Konten löschen"):
        policy_hands(tmp_path).click_on(FoundNamed("Delete"), "", "Delete")
    assert uia["done"] == []


def test_consoles_the_run_dialog_and_explorers_address_bar_take_no_typed_commands(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.23 round 4: "reg add …" typed into Ausführen/Konsole would skip the shell policy."""
    command = r"reg add HKCU\Software\X /f"
    desk["folder"] = r"C:\Users\noah\Documents"
    surfaces = (
        FakeRef(title="Ausführen", process="explorer.exe"),
        FakeRef(title="Windows PowerShell", process="powershell.exe"),
        FakeRef(title="Eingabeaufforderung", process="cmd.exe"),
    )
    for ref in surfaces:
        monkeypatch.setattr(hands._uia, "resolve_window", lambda q, ref=ref: ref)
        desk["title_now"] = ref.title
        built = policy_hands(tmp_path, allowed=("explorer", "powershell", "cmd"))
        with pytest.raises(PermissionError, match="Shell"):
            built.type_text("x", command)
    desk["title_now"] = "Dokumente"
    desk["folder"] = "C:\\Users\\noah\\Documents"
    desk["focused_names"] = ["Adresse"]
    monkeypatch.setattr(
        hands._uia, "resolve_window", lambda q: FakeRef(title="Dokumente", process="explorer.exe")
    )
    with pytest.raises(PermissionError, match="Shell"):
        policy_hands(tmp_path, allowed=("explorer",)).type_text("explorer", "cmd /c " + command)
    assert desk["sent"] == []


def test_a_money_form_only_lets_ace_leave_it(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    """Amount + recipient around the control: "Transfer funds", "Weiter", typing refused; "Abbrechen" ok."""
    desk["context"] = ["Recipient", "Amount", "Network fee"]
    for name in ("Transfer funds", "Weiter", "Review"):
        with pytest.raises(PermissionError, match="Überweisen"):
            policy_hands(tmp_path).click_on(FoundNamed(name), "", name)
    desk["focused_names"] = ["Betrag"]
    with pytest.raises(PermissionError, match="Überweisen"):
        policy_hands(tmp_path).type_text("", "50")
    desk["under_names"] = ["Abbrechen"]  # what UIA reports under the point
    policy_hands(tmp_path).click_on(FoundNamed("Abbrechen"), "", "Abbrechen")
    assert uia["done"] == ["invoke"]


def test_paste_types_exactly_the_text_that_was_checked(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.23 round 4: no Strg+V against a clipboard that may have changed — the read text is typed."""
    monkeypatch.setattr(hands, "_clipboard_text", lambda: "hallo")
    policy_hands(tmp_path).press("", "strg+v")
    assert desk["sent"] == [hands.text_events("hallo")] or len(desk["sent"]) == 1
    sent = desk["sent"][0]
    assert all(event.type == 1 for event in sent)  # keyboard unicode events, no Strg+V combo


@pytest.mark.parametrize("title", [".env - Editor", "*.gitattributes - Editor"])
def test_dotfiles_of_ace_count_as_his_own(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    monkeypatch.setattr(hands._uia, "own_names", lambda: frozenset({".env", ".gitattributes"}))
    desk["title_now"] = title
    with pytest.raises(PermissionError, match="Aces eigene"):
        policy_hands(tmp_path).type_text("", "X=1")


def test_programs_and_scripts_are_never_started_by_clicks(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.23 round 5: a double-click on "aufräumen.cmd" in Explorer runs it — outside shell.run."""
    monkeypatch.setattr(
        hands._uia, "resolve_window", lambda q: FakeRef(title="Downloads", process="explorer.exe")
    )
    desk.update(
        {"title_now": "Downloads", "folder": r"C:\Users\noah\Downloads", "under_names": ["aufräumen"]}
    )
    built = policy_hands(tmp_path, allowed=("explorer",))
    with pytest.raises(PermissionError, match="Shell"):
        built.click("explorer", 100, 100, clicks=2)  # hidden extension: every double-click on an item counts
    desk["focused_names"] = ["aufräumen"]
    with pytest.raises(PermissionError, match="Shell"):
        built.press("explorer", "enter")
    built.click("explorer", 100, 100)  # a single click only selects
    assert len(desk["sent"]) == 1
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef())
    desk["title_now"] = "Rechner"
    with pytest.raises(PermissionError, match="Shell"):
        policy_hands(tmp_path).click_on(FoundNamed("setup.exe"), "", "setup.exe")


@pytest.mark.parametrize("keys", ["alt+p", "strg+enter", "strg+shift+entf", "win+r", "strg+p"])
def test_shortcuts_that_may_press_any_button_are_refused(
    desk: dict[str, Any], tmp_path: Path, keys: str
) -> None:
    with pytest.raises(PermissionError, match="nicht sehen"):
        policy_hands(tmp_path).press("", keys)
    assert desk["sent"] == []


@pytest.mark.parametrize(
    "keys", ["strg+c", "strg+s", "strg+a", "alt+tab", "alt+f4", "tab", "esc", "shift+tab"]
)
def test_known_harmless_shortcuts_still_work(desk: dict[str, Any], tmp_path: Path, keys: str) -> None:
    policy_hands(tmp_path).press("", keys)
    assert len(desk["sent"]) == 1


def test_a_digit_key_into_a_bare_code_field_is_refused(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.23 round 5: "Code" alone — the label check of input.type applies to typing keys too."""
    monkeypatch.setattr(hands.uia_act, "focused", lambda: "field")
    monkeypatch.setattr(hands.uia_act, "looks_like_credentials", lambda field: True)
    with pytest.raises(PermissionError, match="Zugangsdaten"):
        policy_hands(tmp_path).press("", "1")
    assert desk["sent"] == []


@pytest.mark.parametrize(
    "text", ["javascript:fetch('/api/account',{method:'DELETE'})", "vbscript:x", "file:///C:/x.hta"]
)
def test_code_running_urls_are_never_typed(desk: dict[str, Any], tmp_path: Path, text: str) -> None:
    desk["focused_names"] = ["Adress- und Suchleiste"]
    with pytest.raises(PermissionError, match="Shell"):
        policy_hands(tmp_path).type_text("", text)
    assert desk["sent"] == []


def test_devtools_are_a_console(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["title_now"] = "DevTools - www.example.com/"
    with pytest.raises(PermissionError, match="Shell"):
        policy_hands(tmp_path).type_text("", "fetch('/x')")


def test_click_on_an_explorer_item_through_uia_invoke_counts_as_opening(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.23 round 6: input.click_on → UIA Invoke on "aufräumen" (hidden .cmd) runs it."""
    monkeypatch.setattr(
        hands._uia, "resolve_window", lambda q: FakeRef(title="Downloads", process="explorer.exe")
    )
    desk.update(
        {"title_now": "Downloads", "folder": r"C:\Users\noah\Downloads", "under_names": ["aufräumen"]}
    )
    with pytest.raises(PermissionError, match="Shell"):
        policy_hands(tmp_path, allowed=("explorer",)).click_on(
            FoundNamed("aufräumen"), "explorer", "aufräumen"
        )
    assert uia["done"] == []


@pytest.mark.parametrize("button", ["Buy", "Place order", "Kaufen", "Bestätigen"])
def test_an_order_ticket_never_takes_a_click_even_with_a_purchase_approval(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, button: str
) -> None:
    """Codex 3.23 round 6: "Buy" in a ticket with Limit + Quantity is a live order, not a shop purchase."""
    desk["context"] = ["Order type", "Limit", "Quantity", "Price"]
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    with hands.task_grant("hwnd:4242", rules={"payment.purchase"}):
        with pytest.raises(PermissionError, match="Echte Orders"):
            policy_hands(tmp_path).click_on(FoundNamed(button), "hwnd:4242", button)
    assert uia["done"] == []


def test_a_code_url_typed_in_parts_is_caught_by_the_field_value(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.23 round 7: "java" + "script:fetch(…)" in two calls, then Enter."""
    desk["focused_names"] = ["Adress- und Suchleiste"]
    desk["value"] = "java"
    with pytest.raises(PermissionError, match="Shell"):
        policy_hands(tmp_path).type_text("", "script:fetch('/api/me',{method:'DELETE'})")
    desk["value"] = "javascript:fetch('/api/me')"
    with pytest.raises(PermissionError, match="Shell"):
        policy_hands(tmp_path).press("", "enter")
    desk["value"] = None  # unreadable address bar: no Enter
    with pytest.raises(PermissionError, match="Adresszeile"):
        policy_hands(tmp_path).press("", "enter")
    desk["value"] = "https://tagesschau.de"
    policy_hands(tmp_path).press("", "enter")
    assert len(desk["sent"]) == 1


def test_docked_devtools_are_a_console_too(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["context"] = ["DevTools", "Console", "Elements"]  # the page title stays the shop's
    with pytest.raises(PermissionError, match="Shell"):
        policy_hands(tmp_path).type_text("", "fetch('/api/me',{method:'DELETE'})")


@pytest.mark.parametrize("keys", ["f12", "f1", "f10"])
def test_function_keys_that_open_tools_or_menus_are_refused(
    desk: dict[str, Any], tmp_path: Path, keys: str
) -> None:
    with pytest.raises(PermissionError, match="nicht sehen"):
        policy_hands(tmp_path).press("", keys)


def test_enter_in_any_field_of_an_order_ticket_is_a_live_order(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 3.23 round 7: focus on "Quantity", Enter submits the ticket — a purchase grant is not enough."""
    desk["focused_names"] = ["Quantity"]
    desk["context"] = ["Order type", "Limit", "Price", "Buy"]
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    with hands.task_grant("hwnd:4242", rules={"payment.purchase"}):
        with pytest.raises(PermissionError, match="Echte Orders"):
            policy_hands(tmp_path).press("hwnd:4242", "enter")
    assert desk["sent"] == []


def test_aces_file_names_are_never_typed_into_a_save_dialog(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["title_now"] = "Speichern unter"
    desk["focused_names"] = ["Dateiname:"]
    with pytest.raises(PermissionError, match="Aces eigene"):
        policy_hands(tmp_path).type_text("", "C:\\Users\\noah\\link.json")
    policy_hands(tmp_path).type_text("", "einkaufsliste.txt")
    assert len(desk["sent"]) == 1


def test_outside_the_allowlist_an_unnamed_target_is_never_clicked(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-closed: an unnamed spot could be the "Bestätigen" of anything (allowlisted programs excepted)."""
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(process="spotify.exe"))
    desk["under_names"] = []
    uia["action"] = None
    with pytest.raises(PermissionError, match="nicht erkennen"):
        policy_hands(tmp_path).click("hwnd:4242", 100, 100)
    with pytest.raises(PermissionError, match="nicht erkennen"):
        policy_hands(tmp_path).click_on(FoundNamed("", "„der Knopf“"), "hwnd:4242", "der Knopf")
    desk["focused_names"] = []
    with pytest.raises(PermissionError, match="nicht erkennen"):
        policy_hands(tmp_path).type_text("hwnd:4242", "hallo")
    with pytest.raises(PermissionError, match="nicht erkennen"):
        policy_hands(tmp_path).press("hwnd:4242", "enter")
    policy_hands(tmp_path).press("hwnd:4242", "tab")  # moving the focus confirms nothing
    assert len(desk["sent"]) == 1
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef())  # allowlisted Rechner: as before
    policy_hands(tmp_path).click("", 100, 100)
    assert len(desk["sent"]) == 2


@pytest.mark.parametrize(
    ("field", "text"),
    [
        (["Bestätigungscode"], "123456"),
        (["Verification code"], "123456"),
        (["Kartennummer (Block 2)"], "1111"),
        (["CVC"], "123"),
        (["Ablaufdatum MM/JJ"], "12/29"),
        (["IBAN"], "DE89"),
    ],
)
def test_codes_and_card_parts_are_never_typed(
    desk: dict[str, Any], tmp_path: Path, field: list[str], text: str
) -> None:
    desk["focused_names"] = field
    with pytest.raises(PermissionError, match="nie"):
        policy_hands(tmp_path).type_text("", text)
    desk["focused_names"] = ["Feld 2"]
    desk["context"] = ["Zahlung", *field, "Feld 2"]  # the form around an unnamed part counts too
    with pytest.raises(PermissionError, match="nie"):
        policy_hands(tmp_path).type_text("", text)
    assert desk["sent"] == []


def test_aces_own_files_are_never_edited_through_an_editor_or_explorer(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for title in ("policy.yaml - Editor", "apps.yaml - C:\\Ace2.0-public - Visual Studio Code"):
        desk["title_now"] = title
        with pytest.raises(PermissionError, match="Aces eigene"):
            policy_hands(tmp_path).type_text("", "x")
    desk["title_now"] = "config"
    explorer = FakeRef(title="config", process="explorer.exe")
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: explorer)
    built = policy_hands(tmp_path, allowed=("explorer",))
    for folder in ("C:\\Ace2.0-public\\config", None):  # unknown folder counts as the worst case
        desk["folder"] = folder
        with pytest.raises(PermissionError, match="Aces eigene"):
            built.press("explorer", "entf")
    desk["folder"] = "C:\\Users\\noah\\Documents"
    built.press("explorer", "entf")
    assert len(desk["sent"]) == 1


def test_live_orders_are_never_placed_by_clicks_even_when_named(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hands, "_pid_of", lambda hwnd: 7)
    with hands.task_grant("hwnd:4242", rules={"trading.live"}):
        for name in ("Sell", "Market Order", "Long eröffnen"):
            with pytest.raises(PermissionError, match="Echte Orders"):
                policy_hands(tmp_path).click_on(FoundNamed(name), "hwnd:4242", name)
    assert uia["done"] == []


# --- Codex 3.23 round 8 -----------------------------------------------------------------------------------


def test_a_key_that_completes_a_card_number_is_refused(desk: dict[str, Any], tmp_path: Path) -> None:
    """R8.2: "1" pressed at the end of "4111 1111 1111 111" types the last digit of a card number."""
    desk["value"], desk["span"] = "4111 1111 1111 111", (18, 18)
    with pytest.raises(PermissionError, match="Kartendaten"):
        policy_hands(tmp_path).press("", "1")
    desk["value"], desk["span"] = "412 8888 8888 1881", (1, 1)  # the caret after the 4, typed by input.type
    with pytest.raises(PermissionError, match="Kartendaten"):
        policy_hands(tmp_path).type_text("", "0")
    desk["span"] = (len(desk["value"]), len(desk["value"]))  # at the end: no card number
    policy_hands(tmp_path).type_text("", "0")
    assert len(desk["sent"]) == 1


def test_no_field_outside_the_allowlist_ends_up_with_twelve_digits(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noah 2026-10-22 (Codex 3.23 round 17): field + text with 12+ digits → nothing is typed outside the
    allowlist — whatever the field filters ("DE8x9370400440532013000" in an upper-case-only field)."""
    _not_allowlisted(monkeypatch, desk)
    key = next(name for name in ("rücktaste", "backspace") if name in hands._VK)
    with hands.task_grant("hwnd:4242"):
        desk["value"], desk["span"] = "", (0, 0)
        for text in ("DE8x9370400440532013000", "0151 2345 6789"):  # an IBAN, a long phone number
            with pytest.raises(PermissionError, match="12 oder mehr Ziffern"):
                policy_hands(tmp_path).type_text("hwnd:4242", text)
        desk["value"], desk["span"] = "12345678901", (11, 11)  # 11 digits in the field
        for keys in ("1", "shift+1"):  # shift+1 types "1" on a French layout (round 20)
            with pytest.raises(PermissionError, match="12 oder mehr Ziffern"):
                policy_hands(tmp_path).press("hwnd:4242", keys)
        for keys in ("strg+alt+2", "strg+alt+3"):  # AltGr ("²"/"³", round 19): never pressed at all
            with pytest.raises(PermissionError, match="nicht sehen kann"):
                policy_hands(tmp_path).press("hwnd:4242", keys)
        desk["value"], desk["span"] = "123456789012", (12, 12)  # already 12: also letters and Rücktaste
        for keys in ("a", key):
            with pytest.raises(PermissionError, match="12 oder mehr Ziffern"):
                policy_hands(tmp_path).press("hwnd:4242", keys)
        desk["value"], desk["span"] = "", (0, 0)
        policy_hands(tmp_path).type_text("hwnd:4242", "PLZ 10115")  # short numbers stay possible
    assert len(desk["sent"]) == 1


def test_the_allowlist_keeps_long_numbers(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["value"], desk["span"] = "", (0, 0)  # the calculator is allowlisted: the card/IBAN check still runs
    policy_hands(tmp_path).type_text("", "123456789012345")
    assert len(desk["sent"]) == 1


def test_a_field_that_drops_letters_is_checked_as_it_would_end_up(
    desk: dict[str, Any], tmp_path: Path
) -> None:
    """Codex 3.23 round 15: a number field ignores the "x" — what is left is a card number."""
    desk["value"], desk["span"] = "", (0, 0)
    with pytest.raises(PermissionError, match="Kartendaten"):
        policy_hands(tmp_path).type_text("", "411111111111111x1")
    # round 16: the dropped "x" does not move the caret — "1" then overwrites the "2"
    desk["value"], desk["span"] = "4111111111111211", (13, 13)
    with pytest.raises(PermissionError, match="Kartendaten"):
        policy_hands(tmp_path).type_text("", "x1")
    assert desk["sent"] == []


def test_backspace_that_leaves_a_card_number_is_refused(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["value"], desk["span"] = "41111111111111112", (17, 17)
    key = next(name for name in ("rücktaste", "backspace") if name in hands._VK)
    with pytest.raises(PermissionError, match="Kartendaten"):
        policy_hands(tmp_path).press("", key)
    assert desk["sent"] == []


def test_one_ordinary_key_per_press(desk: dict[str, Any], tmp_path: Path) -> None:
    """Codex 3.23 round 18: two Rücktasten in one press were checked as one."""
    key = next(name for name in ("rücktaste", "backspace") if name in hands._VK)
    for keys in (f"{key}+{key}", "a+b", "1+enter"):
        with pytest.raises(InputError, match="eine Taste nach der anderen"):
            build(desk, tmp_path).press("", keys)
    build(desk, tmp_path).press("", "strg+shift+tab")  # modifiers + one key stay possible
    assert len(desk["sent"]) == 1


def test_the_key_texts_cover_digits_letters_and_symbols() -> None:
    # round 20: the target's layout decides — a number key is digit and symbol, with or without Umschalt
    assert set(hands.key_texts(parse_keys("1"))) == {"1", "!"}
    assert set(hands.key_texts(parse_keys("shift+1"))) == {"1", "!"}
    assert set(hands.key_texts(parse_keys("a"))) == {"a", "A"}
    assert ":" in hands.key_texts(parse_keys("strg+alt+q"))  # AltGr: every symbol the rules look at
    assert "1" in hands.key_texts(parse_keys("strg+alt+2"))  # ... and a possible digit ("²", round 19)
    assert hands.key_texts(parse_keys("enter")) == []
    # round 14: what is sent is what is checked — modifiers go down first, whatever the order written
    assert parse_keys("1+shift") == parse_keys("shift+1") == [0x10, 0x31]
    assert hands.key_texts(parse_keys("1+shift")) == hands.key_texts(parse_keys("shift+1"))


def _not_allowlisted(monkeypatch: pytest.MonkeyPatch, desk: dict[str, Any]) -> None:
    """A window that is NOT on Noah's allowlist (unknown surroundings count there)."""
    monkeypatch.setattr(hands._uia, "resolve_window", lambda q: FakeRef(title="Shop", process="chrome.exe"))
    desk["title_now"] = "Shop"


def test_a_digit_into_an_unreadable_field_is_refused_outside_the_allowlist(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _not_allowlisted(monkeypatch, desk)
    desk["value"] = None
    with hands.task_grant("hwnd:4242"):
        with pytest.raises(PermissionError, match="nicht sicher sehen"):
            policy_hands(tmp_path).type_text("hwnd:4242", "1234")
        with pytest.raises(PermissionError, match="nicht sicher sehen"):  # round 9: "DE" + digits = IBAN
            policy_hands(tmp_path).type_text("hwnd:4242", "DE")
        key = next(name for name in ("rücktaste", "backspace") if name in hands._VK)
        with pytest.raises(PermissionError, match="nicht sicher sehen"):
            policy_hands(tmp_path).press("hwnd:4242", key)
    assert desk["sent"] == []


def test_the_allowlist_still_types_digits_into_an_unreadable_field(
    desk: dict[str, Any], tmp_path: Path
) -> None:
    desk["value"] = None
    policy_hands(tmp_path).press("", "7")
    assert len(desk["sent"]) == 1


def test_incomplete_surroundings_refuse_a_plain_confirm(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8.1: more around "OK" than Ace reads — the warning may sit in the unread part."""
    from ace_desktop.tools.uia_act import Surroundings

    _not_allowlisted(monkeypatch, desk)
    partial = Surroundings(["Einstellungen"])
    partial.complete = False
    desk["context"] = partial
    with hands.task_grant("hwnd:4242"):
        # round 13: also a neutral switch ("Aktiviert" under an unread MFA heading) — unknown = refused
        for name in ("OK", "Löschen", "Aktiviert", "Suche"):
            with pytest.raises(PermissionError, match="mehr, als ich lesen kann"):
                policy_hands(tmp_path).click_on(FoundNamed(name), "hwnd:4242", name)
        desk["value"], desk["span"] = "", (0, 0)  # a readable, empty field: the surroundings decide
        with pytest.raises(PermissionError, match="mehr, als ich lesen kann"):
            policy_hands(tmp_path).type_text("hwnd:4242", "Vibing")
    assert uia["done"] == [] and desk["sent"] == []


def test_incomplete_surroundings_in_an_allowlisted_program_go_on(
    desk: dict[str, Any], uia: dict[str, Any], tmp_path: Path
) -> None:
    from ace_desktop.tools.uia_act import Surroundings

    partial = Surroundings(["Rechner"])
    partial.complete = False
    desk["context"] = partial
    policy_hands(tmp_path).click_on(FoundNamed("Eins"), "", "Eins")
    assert uia["done"] == ["invoke"]
