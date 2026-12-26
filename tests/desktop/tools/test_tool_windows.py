"""window.*: lookup by title or process, allowlist by process, sensitive windows, real notepad."""

from __future__ import annotations

import ctypes
import subprocess
from collections.abc import Callable
from ctypes import wintypes
from types import SimpleNamespace
from typing import Any

import pytest
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import windows as win
from ace_desktop.tools.windows import DesktopRules, Window, WindowError, find_window, resolve_target
from ace_kernel import Kernel
from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from conftest import live_desktop, windows_only

NOTEPAD = Window(1, "Einkauf.txt - Editor", "notepad.exe", 10, False, 500_000)
TV = Window(2, "GOLZ2026 4,430.40 / Unnamed", "tradingview.exe", 11, False, 2_000_000)
TV_POPUP = Window(3, "Alarm", "tradingview.exe", 11, False, 20_000)
NEWS = Window(4, "Tagesschau - Google Chrome", "chrome.exe", 12, False, 1_500_000)
BANK = Window(5, "Sparkasse Online-Banking - Google Chrome", "chrome.exe", 13, False, 1_500_000)
CALC = Window(6, "Rechner", "applicationframehost.exe", 14, False, 300_000)
EDGE = Window(10, "Tagesschau - Microsoft Edge", "msedge.exe", 15, False, 1_500_000)  # a browser NOT allowed


@pytest.fixture
def rules(apps_config: dict[str, Any]) -> DesktopRules:
    return DesktopRules.from_config(apps_config)


def test_title_match_prefers_the_shortest_title() -> None:
    long = Window(7, "Editor - Einstellungen - Editor", "notepad.exe", 10, False, 1)
    assert find_window("editor", [long, NOTEPAD]) is NOTEPAD


def test_process_match_finds_windows_whose_title_hides_the_app() -> None:
    assert find_window("TradingView", [NOTEPAD, TV_POPUP, TV]) is TV
    assert find_window("tradingview.exe", [TV_POPUP, TV]) is TV


def test_not_found_is_a_german_error() -> None:
    with pytest.raises(WindowError, match="Kein Fenster gefunden"):
        find_window("photoshop", [NOTEPAD])
    with pytest.raises(WindowError, match="Kein Zielfenster"):
        find_window("  ", [NOTEPAD])


def test_allowlist_is_by_process_not_title(rules: DesktopRules) -> None:
    assert rules.allowed(NOTEPAD) and rules.allowed(TV)
    assert rules.allowed(NEWS) and not rules.allowed(BANK)
    assert not rules.allowed(EDGE)
    assert not rules.allowed(Window(8, "Obsidian Notizen - Microsoft Edge", "msedge.exe", 12, False, 1))
    assert rules.allowed(CALC)  # Store app: title fallback only behind ApplicationFrameHost
    assert not rules.allowed(Window(9, "Passwort ändern - Editor", "notepad.exe", 10, False, 1))


def _registered(registry: ToolRegistry, env: ToolEnv, pool: list[Window]) -> None:
    win.register(registry, env, finder=lambda query: find_window(query, pool))


@pytest.mark.parametrize(
    ("tool", "window", "pool", "expected"),
    [
        ("window.focus", "Editor", [NOTEPAD], "auto"),
        ("window.focus", "chrome", [NEWS], "auto"),  # focus/minimize fine for any non-sensitive window
        ("window.minimize", "chrome", [NEWS], "auto"),
        ("window.focus", "Sparkasse", [BANK], "ask"),  # sensitive title
        ("window.focus", "chrome", [BANK], "ask"),  # generic name, but the window is sensitive
        ("window.minimize", "paypal", [], "ask"),  # the argument itself is sensitive
        ("window.close", "Editor", [NOTEPAD], "auto"),  # allowed program
        ("window.close", "chrome", [NEWS], "auto"),
        ("window.close", "edge", [EDGE], "ask"),  # input-like action outside allowed_apps
        ("window.close", "Rechner", [CALC], "auto"),
        ("window.close", "photoshop", [NOTEPAD], "auto"),  # not found: the tool reports that itself
        ("window.minimize_all", None, [], "auto"),
        ("window.list", None, [], "auto"),
    ],
)
def test_risk_for_asks_only_where_it_should(
    registry: ToolRegistry,
    env: ToolEnv,
    kernel: Kernel,
    ctx: ExecContext,
    tool: str,
    window: str | None,
    pool: list[Window],
    expected: str,
) -> None:
    _registered(registry, env, pool)
    spec = registry.get(tool)
    assert spec is not None
    args = {} if window is None else {"window": window}
    assert kernel.policy.decide(spec, args, ctx).decision == expected


def test_sensitive_window_needs_approval_through_the_executor(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome]
) -> None:
    _registered(registry, env, [BANK])
    outcome = call("window.close", window="Sparkasse")
    assert outcome.status == "needs_approval"


def test_tool_refuses_a_sensitive_window_the_arguments_did_not_name(rules: DesktopRules) -> None:
    # risk_for saw "chrome" → a news tab; by execution time the tab is online banking.
    with pytest.raises(WindowError, match="sensibel"):
        resolve_target("chrome", rules, lambda q: BANK)
    assert resolve_target("Sparkasse", rules, lambda q: BANK) is BANK


# --- real desktop -------------------------------------------------------------------------------


@windows_only
def test_enum_windows_lists_real_windows(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome]
) -> None:
    win.register(registry, env)
    listed = call("window.list")
    assert listed.ok and isinstance(listed.result, list)
    assert all(item["title"] and isinstance(item["pid"], int) for item in listed.result)


@live_desktop
def test_focus_minimize_close_on_our_own_notepad(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], spawned: list[Any]
) -> None:
    proc = subprocess.Popen(["notepad.exe"])
    spawned.append(proc)
    ours = win.wait_for_window(lambda w: w.pid == proc.pid, 10)
    assert ours is not None, "notepad window did not appear"
    win.register(
        registry, env, finder=lambda q: find_window(q, [w for w in win.enum_windows() if w.pid == proc.pid])
    )

    assert call("window.minimize", window="Editor").ok
    assert next(w for w in win.enum_windows() if w.hwnd == ours.hwnd).minimized
    focused = call("window.focus", window="Editor")
    assert focused.ok, focused.error
    state = next(w for w in win.enum_windows() if w.hwnd == ours.hwnd)
    assert not state.minimized and win._foreground() == ours.hwnd
    closed = call("window.close", window="Editor")
    assert closed.ok and "geschlossen" in closed.result
    assert proc.wait(timeout=5) == 0


# --- screens ---------------------------------------------------------------------------------------


def _screen(left: int, primary: bool = False) -> win.Screen:
    return win.Screen(
        left=left, top=0, right=left + 1920, bottom=1080, work=(left, 0, left + 1920, 1040), primary=primary
    )


def test_pick_screen_resolves_by_geometry_not_by_monitor_number() -> None:
    portrait_left, main_right = _screen(-1080), _screen(0, primary=True)
    both = [portrait_left, main_right]
    assert win.pick_screen("links", both) is portrait_left
    assert win.pick_screen("rechts", both) is main_right
    assert win.pick_screen("haupt", both) is main_right
    assert win.pick_screen("neben", both) is portrait_left  # the one that is not the main screen
    assert win.pick_screen("", both) is main_right


def test_with_one_screen_everything_stays_on_it() -> None:
    only = [_screen(0, primary=True)]
    assert win.pick_screen("links", only) is only[0]
    assert win.pick_screen("neben", only) is only[0]
    assert win.pick_screen("haupt", []) is None


@live_desktop
def test_a_window_really_lands_on_the_second_screen(spawned: list[Any]) -> None:
    """Noah's desk has two monitors; with one, there is nothing to move and the tool says so."""
    monitors = win.screens()
    proc = subprocess.Popen(["notepad.exe"])
    spawned.append(proc)
    ours = win.wait_for_window(lambda w: w.pid == proc.pid, 10)
    assert ours is not None
    target = win.pick_screen("neben", monitors)
    if len(monitors) < 2 or target is None:
        pytest.skip("only one monitor on this machine")
    win.move_to_screen(ours.hwnd, target)
    rect = wintypes.RECT()
    win._user32.GetWindowRect(ours.hwnd, ctypes.byref(rect))
    center = ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    assert target.left <= center[0] < target.right
    assert target.top <= center[1] < target.bottom


def test_window_and_uia_tools_pick_the_same_window() -> None:
    from ace_desktop.tools.uia import WindowRef, resolve_window

    pool = [
        Window(hwnd=1, title="Rechner", process="calculatorapp.exe", pid=1, minimized=False, area=100),
        Window(hwnd=2, title="Notizen – Editor", process="notepad.exe", pid=2, minimized=False, area=500),
        Window(hwnd=3, title="Editor", process="notepad.exe", pid=2, minimized=False, area=50),
        Window(hwnd=4, title="Editor", process="notepad.exe", pid=2, minimized=False, area=900),
    ]
    refs = [WindowRef(hwnd=w.hwnd, pid=w.pid, title=w.title, process=w.process.removesuffix(".exe"),
                      area=w.area) for w in pool]  # fmt: skip
    for query, hwnd in (("editor", 4), ("calc", 1), ("CALCULATORAPP.EXE", 1)):
        assert find_window(query, pool).hwnd == hwnd == resolve_window(query, refs).hwnd
    # the program name counts from its START only — „app“ is no part-word match for calculatorapp
    with pytest.raises(WindowError):
        find_window("app", pool)
    with pytest.raises(LookupError):
        resolve_window("app", refs)


def _tabs(*titles: str) -> tuple[list[Any], list[str]]:
    from ace_desktop.tools.tabs import Tab

    closed: list[str] = []
    tabs: list[Any] = []

    def close(title: str) -> None:
        closed.append(title)
        if "fragt" not in title:  # a page with „Seite verlassen?“ stays in the strip
            tabs[:] = [t for t in tabs if t.title != title]

    tabs.extend(Tab(t, lambda t=t: close(t)) for t in titles)
    return tabs, closed


def test_a_tab_that_stays_open_is_never_reported_closed(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex r1: a page may ask „Seite verlassen?“ — only what really left the strip counts as closed."""
    monkeypatch.setattr(win, "TAB_CLOSE_WAIT_S", 0.2)
    tabs, closed = _tabs("Twitch Chat", "Twitch Formular fragt")
    win.register(registry, env, finder=lambda q: find_window(q, []), tab_source=lambda: list(tabs))
    said = str(call("window.close_tabs", enthaelt="twitch").result)
    assert closed == ["Twitch Chat", "Twitch Formular fragt"]
    assert "1 Tab geschlossen: „Twitch Chat“" in said
    assert "Noch offen" in said and "Formular fragt" in said


def test_close_tabs_closes_the_matching_tabs_and_keeps_the_stream(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome]
) -> None:
    tabs, closed = _tabs(
        "iCloud Notizen", "(1) Saabex - Twitch", "zabax - Twitch", "Starbucks - Twitch", "(1) zarbex - Twitch"
    )
    win.register(registry, env, finder=lambda q: find_window(q, []), tab_source=lambda: tabs)
    outcome = call("window.close_tabs", enthaelt="twitch", ausser="Zarbex")
    assert outcome.ok, outcome
    assert closed == ["(1) Saabex - Twitch", "zabax - Twitch", "Starbucks - Twitch"]
    assert "3 Tabs geschlossen" in str(outcome.result)


def test_close_tabs_never_guesses_and_leaves_sensitive_tabs_it_was_not_told(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], kernel: Kernel, ctx: ExecContext
) -> None:
    tabs, closed = _tabs("Sparkasse Online-Banking - Google Chrome", "Tagesschau - Google Chrome")
    win.register(registry, env, finder=lambda q: find_window(q, []), tab_source=lambda: tabs)
    assert "keinen offenen Tab" in str(call("window.close_tabs", enthaelt="youtube").result)
    assert not call("window.close_tabs", enthaelt="e").ok  # one letter would close nearly everything
    call("window.close_tabs", enthaelt="google chrome")
    assert closed == ["Tagesschau - Google Chrome"]  # the bank tab was not named: it stays
    spec = registry.get("window.close_tabs")
    assert kernel.policy.decide(spec, {"enthaelt": "Sparkasse"}, ctx).decision == "ask"
    assert kernel.policy.decide(spec, {"enthaelt": "twitch"}, ctx).decision == "auto"


def test_only_the_browsers_own_tab_strip_counts() -> None:
    """A web page could copy Chrome's class names: a strip inside a Document is never used; Ace-OS
    (Electron, same window class) and other programs are skipped by process."""
    from ace_desktop.tools import tabs as tab_tools

    class Info:
        def __init__(
            self, control_type: str = "", class_name: str = "", name: str = "", runtime_id: Any = (4, 2)
        ) -> None:
            self.control_type, self.class_name, self.name = control_type, class_name, name
            self.runtime_id = runtime_id

    class El:
        def __init__(self, info: Info, parent: El | None = None, kids: list[El] | None = None) -> None:
            self.element_info, self._parent, self._kids = info, parent, kids or []

        def parent(self) -> El | None:
            return self._parent

        def children(self, control_type: str = "") -> list[El]:
            return [k for k in self._kids if k.element_info.control_type == control_type]

        def invoke(self) -> None: ...

    def strip(parent: El, title: str) -> El:
        s = El(Info("Tab", tab_tools.STRIP_CLASS), parent)
        item = El(Info("TabItem", "Tab", title), s)
        item._kids = [El(Info("Button", name="Schließen"), item)]
        nameless = El(Info("TabItem", "Tab", "ohne ID", runtime_id=None), s)  # Codex r4: never touched
        nameless._kids = [El(Info("Button", name="Schließen"), nameless)]
        s._kids = [item, nameless]
        return s

    window = El(Info("Window"))
    page = El(Info("Document"), window)
    native, fake = strip(window, "echter Tab"), strip(page, "falscher Tab")

    class Win:
        def __init__(self, class_name: str) -> None:
            self.element_info = Info("Window", class_name)

        def descendants(self, control_type: str = "", depth: int = 0) -> list[El]:
            assert depth == tab_tools.STRIP_DEPTH  # never the whole page (2.4 s live)
            return [native, fake]

    chrome, other = Win(tab_tools.WINDOW_CLASS), Win("SomethingElse")
    found = tab_tools.browser_tabs(lambda: [1, 2], {1: chrome, 2: other}.__getitem__)
    assert [t.title for t in found] == ["echter Tab"]

    class FullScreen(Win):
        def descendants(self, control_type: str = "", depth: int = 0) -> list[El]:
            return []

    # Codex r5: on the re-read a tab without identity makes its window unverifiable — never „closed“
    after = tab_tools.snapshot(lambda: [1], lambda h: chrome)
    assert after.blind == frozenset({1})
    assert not after.gone(tab_tools.Tab("echter Tab", lambda: None, key=(1, (9, 9))))

    hidden = FullScreen(tab_tools.WINDOW_CLASS)
    assert tab_tools.browser_tabs(lambda: [1], lambda h: hidden) == []
    with pytest.raises(tab_tools.TabError, match="Vollbild"):
        tab_tools.browser_tabs(lambda: [1], lambda h: hidden, need_strip=True)


def test_only_chrome_windows_are_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ace-OS and Discord are Electron (Chrome's window class) — the process decides, not the class."""
    from ace_desktop.tools import tabs as tab_tools

    pool = [
        Window(1, "Ace-OS", "electron.exe", 1, False, 1),
        Window(2, "zarbex - Twitch - Google Chrome", "chrome.exe", 2, False, 1),
        Window(3, "32 - Discord", "discord.exe", 3, False, 1),
        EDGE,
    ]
    monkeypatch.setattr(win, "enum_windows", lambda: pool)
    assert tab_tools.browser_windows() == [2]
    assert tab_tools.browser_windows(lambda w: False) == []  # allowed_apps says no (Codex r1): nothing


def test_a_tab_that_stays_but_changes_its_title_is_still_open(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex r2: identity, not title — „Twitch Entwurf“ refuses to close and becomes „Ungespeichert“."""
    from ace_desktop.tools.tabs import Tab

    monkeypatch.setattr(win, "TAB_CLOSE_WAIT_S", 0.2)
    tabs: list[Any] = []

    def refuse() -> None:
        tabs[:] = [Tab("Ungespeicherte Änderungen", refuse, key=7)]

    tabs.append(Tab("Twitch Entwurf", refuse, key=7))
    win.register(registry, env, finder=lambda q: find_window(q, []), tab_source=lambda: list(tabs))
    said = str(call("window.close_tabs", enthaelt="twitch").result)
    assert "geschlossen" not in said and "Noch offen" in said


def test_a_tab_whose_strip_vanishes_is_never_reported_closed(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex r3: the window went full screen right after the click — its tabs are unknown, not closed."""
    from ace_desktop.tools.tabs import Snapshot, Tab

    monkeypatch.setattr(win, "TAB_CLOSE_WAIT_S", 0.2)
    tab = Tab("Twitch Chat", lambda: None, key=(42, (1, 2)))
    win.register(
        registry,
        env,
        finder=lambda q: find_window(q, []),
        tab_source=lambda: [tab],
        tab_check=lambda: Snapshot(frozenset(), frozenset({42})),  # window 42: strip hidden
    )
    said = str(call("window.close_tabs", enthaelt="twitch").result)
    assert "geschlossen" not in said and "Noch offen" in said
    assert not Snapshot(frozenset(), frozenset({42})).gone(tab)
    assert Snapshot(frozenset(), frozenset()).gone(tab)  # strip visible, tab not there: really closed


def test_close_tabs_asks_allowed_apps(rules: DesktopRules, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex r1: the real tab source only reads browser windows Ace may act in (``allowed_apps``)."""
    from ace_desktop.tools import tabs as tab_tools

    monkeypatch.setattr(win, "enum_windows", lambda: [NEWS, BANK])
    assert tab_tools.browser_windows(rules.allowed) == [NEWS.hwnd]  # a bank window is never touched


def test_noah_25_11_the_german_program_name_finds_its_window() -> None:
    """Live 25.11.: „schließ den Editor“ → „Kein Fenster gefunden für ‚editor‘“ while Notepad was open (its
    title carried only the document name)."""
    notepad = Window(hwnd=7, title="Unbenannt", process="Notepad.exe", pid=3, minimized=False, area=500_000)
    calc = Window(hwnd=8, title="Rechner", process="CalculatorApp.exe", pid=4, minimized=False, area=90_000)
    assert find_window("Editor", [calc, notepad]) is notepad
    assert find_window("Taschenrechner", [calc, notepad]) is calc
    with pytest.raises(WindowError):
        find_window("Paint", [calc, notepad])


def test_the_focus_ladder_never_types_into_the_window_in_front(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex 6.12.: an Alt tap would reach the foreground window before the target is confirmed."""
    sent: list[str] = []
    user32 = SimpleNamespace(
        IsIconic=lambda _h: False,
        GetForegroundWindow=lambda: 1,
        GetWindowThreadProcessId=lambda _h, _p: 0,
        BringWindowToTop=lambda _h: sent.append("top"),
        SetForegroundWindow=lambda _h: sent.append("front"),
        mouse_event=lambda *a: sent.append(f"mouse{a}"),
    )  # no keybd_event: any key press would raise AttributeError
    monkeypatch.setattr(win, "_WIN", True)
    monkeypatch.setattr(win, "_user32", user32, raising=False)
    monkeypatch.setattr(win, "_kernel32", SimpleNamespace(GetCurrentThreadId=lambda: 5), raising=False)
    assert win.focus_hwnd(42, timeout_s=0.03) is False
    assert "mouse(1, 0, 0, 0, 0)" in sent
