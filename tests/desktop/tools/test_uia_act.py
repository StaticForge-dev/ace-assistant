"""UIA actions: which pattern counts as a click, and which field may be filled."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from ace_desktop.tools import uia, uia_act


class NoPattern(Exception):
    pass


class FakeElement:
    def __init__(self, control: str, patterns: tuple[str, ...] = (), **info: Any) -> None:
        self._patterns = patterns
        raw = SimpleNamespace(
            GetCurrentPropertyValueEx=lambda _id, _ignore: info.get("password"),
            CurrentHelpText=info.get("help", ""),
        )
        self.element_info = SimpleNamespace(
            control_type=control, name=info.get("name", ""), automation_id=info.get("aid", ""), element=raw
        )
        self.value = SimpleNamespace(
            CurrentIsReadOnly=info.get("readonly", False), CurrentValue=info.get("value", "")
        )

    def _iface(self, name: str) -> Any:
        if name not in self._patterns:
            raise NoPattern(name)
        return self.value if name == "value" else object()

    iface_invoke = property(lambda self: self._iface("invoke"))
    iface_toggle = property(lambda self: self._iface("toggle"))
    iface_selection_item = property(lambda self: self._iface("select"))
    iface_value = property(lambda self: self._iface("value"))


@pytest.mark.parametrize(
    ("control", "patterns", "expected"),
    [
        ("Button", ("invoke",), "invoke"),
        ("Button", ("toggle",), None),  # a toggle button is not in the agreed map: mouse (Codex review)
        ("TreeItem", ("invoke", "select"), None),  # Invoke may OPEN a tree item a click only selects
        ("DataItem", ("invoke",), None),
        ("CheckBox", ("toggle",), "toggle"),
        ("TabItem", ("select",), "select"),
        ("ListItem", ("select",), "select"),
        ("ListItem", ("invoke", "select"), "invoke"),
        ("Edit", (), "focus"),
        ("Text", ("invoke",), None),  # a label is no button: the mouse decides
        ("Button", (), None),  # no pattern: mouse
        ("RadioButton", ("invoke",), None),  # Invoke is not what a click on a radio button means
    ],
)
def test_only_the_pattern_equivalent_to_a_click_is_used(
    control: str, patterns: tuple[str, ...], expected: str | None
) -> None:
    assert uia_act.click_action(FakeElement(control, patterns)) == expected


@pytest.mark.parametrize(
    ("owner", "root", "owned"),
    [
        (20, 7, True),  # a Store app's button inside its own frame (Rechner)
        (10, 7, True),  # the frame's own close button
        (30, 7, False),  # a third process embedded in the window
        (20, 8, False),  # the app's button, but in another window
        (0, 7, False),  # no process known
    ],
)
def test_a_store_app_owns_its_buttons_and_nobody_else_gets_in(
    monkeypatch: pytest.MonkeyPatch, owner: int, root: int, owned: bool
) -> None:
    monkeypatch.setattr(uia_act.sys, "platform", "win32")
    monkeypatch.setattr(uia, "hosted_pid", lambda hwnd, pid: 20 if (hwnd, pid) == (7, 10) else 0)
    monkeypatch.setattr(uia_act, "_info", lambda _el: SimpleNamespace(process_id=owner, handle=5))
    monkeypatch.setattr(uia_act, "_root", lambda _handle: root)
    assert uia_act.owned_by(object(), 7, 10) is owned


@pytest.mark.parametrize(
    ("children", "hosted"),
    [
        ({1: (20, uia._CORE_WINDOW)}, 20),
        ({1: (30, "Chrome_WidgetWin_0"), 2: (20, uia._CORE_WINDOW)}, 20),  # listed first, still not the app
        ({1: (20, uia._CORE_WINDOW), 2: (30, uia._CORE_WINDOW)}, 0),  # two claim it: nobody is trusted
        ({1: (10, uia._CORE_WINDOW)}, 0),
        ({}, 0),
    ],
)
def test_only_the_one_core_window_names_the_app_in_a_frame(
    monkeypatch: pytest.MonkeyPatch, children: dict[int, tuple[int, str]], hosted: int
) -> None:
    api = SimpleNamespace(
        enum=lambda _parent: list(children),
        pid=lambda child: children[child][0],
        class_name=lambda child: children[child][1],
    )
    monkeypatch.setattr(uia, "win32", lambda: api)
    monkeypatch.setattr(uia, "_stem", lambda pid: "applicationframehost" if pid == 10 else "x")
    assert uia.hosted_pid(7, 10) == hosted
    assert uia.hosted_pid(7, 11) == 0  # no frame at all


def test_no_element_means_the_mouse() -> None:
    assert uia_act.click_action(None) is None


def test_the_password_status_is_unknown_unless_the_provider_says_so() -> None:
    assert uia_act.password_status(FakeElement("Edit", password=False)) is False
    assert uia_act.password_status(FakeElement("Edit", password=True)) is True
    assert uia_act.password_status(FakeElement("Edit", password=object())) is None  # "not supported"


@pytest.mark.parametrize(
    ("info", "credential"),
    [
        ({"name": "Passwort"}, True),
        ({"name": "PIN eingeben"}, True),
        ({"aid": "cardNumber", "name": "Kartennummer"}, True),
        ({"help": "Bestätigungscode aus der App"}, True),
        ({"name": "IBAN"}, True),
        ({"name": "Authentication code"}, True),
        ({"name": "Authenticator-Code"}, True),
        ({"name": "Code"}, True),
        ({"aid": "smsCode"}, True),
        ({"aid": "code_input"}, True),  # Codex re-review: identifiers without a label
        ({"aid": "codeInput"}, True),
        ({"aid": "otp-field"}, True),
        ({"aid": "passWordInput"}, True),  # camelCase split must not break "passw"
        ({"aid": "searchInput", "name": "Suche"}, False),
        ({"name": "Zugangsdaten"}, True),
        ({"name": "Suchen"}, False),
        ({"name": "Was möchtest du hören?"}, False),
        ({"name": "Spinner"}, False),  # "pin" only as a word
    ],
)
def test_credential_labels_are_recognised(info: dict[str, str], credential: bool) -> None:
    assert uia_act.looks_like_credentials(FakeElement("Edit", **info)) is credential


def test_only_an_empty_writable_field_counts() -> None:
    assert uia_act.empty_writable(FakeElement("Edit", ("value",))) is True
    assert uia_act.empty_writable(FakeElement("Edit", ("value",), value="abc")) is False
    assert uia_act.empty_writable(FakeElement("Edit", ("value",), readonly=True)) is False
    assert uia_act.empty_writable(FakeElement("Edit")) is False  # no ValuePattern


def test_a_pattern_failing_mid_call_is_reported_as_uncertain() -> None:
    def broken() -> None:
        raise OSError("COM")

    element = SimpleNamespace(iface_invoke=SimpleNamespace(Invoke=broken))
    with pytest.raises(uia_act.UiaError, match="unklar"):
        uia_act.perform(element, "invoke")


def test_the_same_element_is_recognised_by_its_runtime_id_only() -> None:
    def el(runtime: Any) -> Any:
        return SimpleNamespace(element_info=SimpleNamespace(runtime_id=runtime))

    assert uia_act.same_element(el((42, 1, 7)), el([42, 1, 7])) is True
    assert uia_act.same_element(el((42, 1, 7)), el((42, 1, 8))) is False
    assert uia_act.same_element(el(()), el(())) is False  # unknown never matches
    assert uia_act.same_element(el((1,)), None) is False


class _Node:
    """A UIA element info stand-in: name, control type, parent, children."""

    def __init__(self, name: str, control_type: str = "Text", kids: list[Any] | None = None) -> None:
        self.name, self.control_type, self.parent = name, control_type, None
        self.kids = kids or []
        for kid in self.kids:
            kid.parent = self

    def children(self) -> list[Any]:
        return self.kids


def test_the_surroundings_reach_the_warning_in_the_containing_dialog() -> None:
    """Codex 3.23 round 2: dialog (Window) "Settings" → warning text + button bar → "Confirm"."""
    confirm = _Node("Confirm", "Button")
    dialog = _Node(
        "Settings",
        "Window",
        [_Node("Your account will be deleted"), _Node("", "Pane", [_Node("Cancel", "Button"), confirm])],
    )
    _Node("Settings app", "Window", [dialog])  # the app window above is not read any more
    names = uia_act._context(confirm)
    assert "Your account will be deleted" in names and "Settings app" not in names


def test_the_surroundings_reach_deeply_nested_warnings() -> None:
    """Codex 3.23 round 8: "Window → Pane → Pane → Text" next to a plain "OK" — read to the end."""
    ok = _Node("OK", "Button")
    deep = _Node("", "Pane", [_Node("", "Pane", [_Node("", "Group", [_Node("Dein Konto wird gelöscht")])])])
    _Node("Hinweis", "Window", [deep, _Node("", "Pane", [ok])])
    names = uia_act._context(ok)
    assert "Dein Konto wird gelöscht" in names and names.complete


def test_a_subtree_without_its_window_is_incomplete() -> None:
    """Codex 3.23 round 18: a detached Pane subtree never reached the dialog that says what "OK" means."""
    ok = _Node("OK", "Button")
    _Node("", "Pane", [_Node("Weiter so"), ok])  # no Window/Document above
    assert not uia_act._context(ok).complete
    window = _Node("Hinweis", "Window", [_Node("Alles gut")])
    assert uia_act._context(window).complete  # the control is the window itself


def test_the_controls_own_subtree_is_read_too() -> None:
    """Codex 3.23 round 11: a warning inside the button itself counts."""
    confirm = _Node("Confirm", "Button", [_Node("", "Pane", [_Node("Your account will be deleted")])])
    _Node("Einstellungen", "Window", [confirm])
    names = uia_act._context(confirm)
    assert "Your account will be deleted" in names and names.complete


def test_more_ancestors_than_read_make_the_surroundings_incomplete() -> None:
    """Codex 3.23 round 9: "OK" under more nested panes than read — the dialog's warning was never reached."""
    ok = _Node("OK", "Button")
    branch: Any = ok
    for _ in range(uia_act._MAX_PARENTS + 2):
        branch = _Node("", "Pane", [branch])
    _Node("Hinweis", "Window", [_Node("Dein Konto wird gelöscht"), branch])
    assert not uia_act._context(ok).complete


def test_a_rich_editor_without_value_pattern_is_read_through_its_text() -> None:
    class RichEditor:
        iface_text = SimpleNamespace(DocumentRange=_Range("Hallo"))

        @property
        def iface_value(self) -> Any:
            raise RuntimeError("no ValuePattern")

    assert uia_act.field_value(RichEditor()) == "Hallo"
    assert uia_act.field_value(SimpleNamespace()) is None


def test_too_many_elements_around_make_the_surroundings_incomplete() -> None:
    ok = _Node("OK", "Button")
    _Node("Seite", "Document", [_Node(f"Absatz {i}") for i in range(uia_act.CONTEXT_MAX + 5)] + [ok])
    names = uia_act._context(ok)
    assert not names.complete and "Absatz 0" in names


class _Range:
    def __init__(self, text: str, start: int = 0, end: int | None = None) -> None:
        self.text, self.start = text, start
        self.end = len(text) if end is None else end

    def GetText(self, _max: int) -> str:  # noqa: N802 — COM name
        return self.text[self.start : self.end]

    def Clone(self) -> _Range:  # noqa: N802
        return _Range(self.text, self.start, self.end)

    def MoveEndpointByRange(self, mine: int, other: _Range, theirs: int) -> None:  # noqa: N802
        target = other.start if theirs == 0 else other.end
        if mine == 1:
            self.end = target
        else:
            self.start = target


def _text_field(value: str, start: int, end: int) -> Any:
    selection = SimpleNamespace(Length=1, GetElement=lambda _i: _Range(value, start, end))
    return SimpleNamespace(
        iface_text=SimpleNamespace(GetSelection=lambda: selection, DocumentRange=_Range(value))
    )


def test_the_selection_is_read_as_offsets_into_the_value() -> None:
    assert uia_act.selection_span(_text_field("4111 XXXX", 5, 9), "4111 XXXX") == (5, 9)
    assert uia_act.selection_span(_text_field("abc", 3, 3), "abc") == (3, 3)
    assert uia_act.selection_span(_text_field("abc", 1, 1), "abcd") is None  # pattern text is not the value
    assert uia_act.selection_span(SimpleNamespace(), "abc") is None  # no TextPattern


def test_unreadable_surroundings_are_unknown_not_empty() -> None:
    class Broken:
        @property
        def parent(self) -> Any:
            raise RuntimeError("COM gone")

    assert uia_act.context_of(SimpleNamespace(element_info=Broken())) is None


def test_the_state_check_reports_a_toggle_that_did_not_switch() -> None:
    assert uia_act.reached("toggle", 0, 0) is False
    assert uia_act.reached("toggle", 0, 1) is True
    assert uia_act.reached("select", None, False) is False
    assert uia_act.reached("invoke", None, None) is None


@pytest.mark.parametrize("ladder", [True, False])
def test_a_refused_foreground_falls_back_to_the_focus_ladder(
    monkeypatch: pytest.MonkeyPatch, ladder: bool
) -> None:
    """Live M2 6.12.: Windows' foreground lock refused set_focus once — the windows.py ladder retries."""
    user32 = SimpleNamespace(
        IsIconic=lambda _h: False, GetForegroundWindow=lambda: 1, SetForegroundWindow=lambda _h: 0
    )
    monkeypatch.setattr(uia, "win32", lambda: SimpleNamespace(user32=user32))
    monkeypatch.setattr(uia, "_uia_window", lambda _h: SimpleNamespace(set_focus=lambda: None))
    calls: list[tuple[int, float]] = []
    monkeypatch.setattr(uia.windows, "focus_hwnd", lambda h, t: calls.append((h, t)) or ladder)
    assert uia.bring_to_front(42, timeout_s=0.1) is ladder
    assert calls == [(42, 0.05)]
