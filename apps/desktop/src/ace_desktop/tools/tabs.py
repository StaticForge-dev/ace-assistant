"""Browser tabs in Noah's Chrome, read and closed over UI Automation — no screenshot, no model, no mouse.

Noah 23.11.: „die anderen drei Twitch-Fenster schließen“ ran as a screen task — ~15 s per tab (a screenshot
and a model decision per click). Chrome's own tab strip is UIA: a ``Tab`` control of class
``TabContainerImpl`` holding one ``TabItem`` per tab, each with its own close button (measured 23.11.: found
in 0.08 s). Only that native strip counts — never a tab widget inside a web page (a page could copy the class
names, so a strip under a ``Document`` is skipped), never Ace-OS (Electron shares Chrome's window class, so
only real browser processes count).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

BROWSERS = ("chrome.exe",)
STRIP_CLASS = "TabContainerImpl"
CLOSE_NAMES = tuple(n.casefold() for n in ("Schließen", "Close"))  # casefold: „ß“ → „ss“
WINDOW_CLASS = "Chrome_WidgetWin_1"
STRIP_DEPTH = 10


class TabError(RuntimeError):
    """German, spoken to Noah as is."""


@dataclass(frozen=True)
class Tab:
    title: str
    close: Callable[[], None]
    #: the tab itself across re-reads (UIA RuntimeId) — a title can change while the tab stays (Codex r2)
    key: Any = None

    @property
    def ident(self) -> Any:
        return self.key if self.key is not None else self.title


def pick(tabs: Iterable[Tab], match: str, keep: str = "") -> list[Tab]:
    """The tabs whose title contains ``match`` and not ``keep`` (both case-insensitive)."""
    want, spare = match.casefold().strip(), keep.casefold().strip()
    if len(want) < 2:
        raise TabError("Sag mir, welche Tabs — zum Beispiel „Twitch“.")
    return [t for t in tabs if want in t.title.casefold() and not (spare and spare in t.title.casefold())]


def _in_page(element: Any) -> bool:
    """True when the element sits inside web content (a ``Document`` above it)."""
    parent = element.parent()
    while parent is not None:
        if parent.element_info.control_type == "Document":
            return True
        parent = parent.parent()
    return False


def _close_button(tab: Any) -> Any | None:
    for button in tab.children(control_type="Button"):
        if button.element_info.name.casefold() in CLOSE_NAMES:
            return button
    return None


def browser_windows(allowed: Callable[[Any], bool] = lambda window: True) -> list[int]:
    """Handles of the visible top-level windows of Noah's browser that ``allowed`` (``allowed_apps``, Codex
    r1) lets Ace act in — over Win32 (measured 23.11.: asking UIA for every window took 2.25 s)."""
    from . import windows

    return [w.hwnd for w in windows.enum_windows() if w.process.lower() in BROWSERS and allowed(w)]


def uia_window(hwnd: int) -> Any:
    from .uia import _uia_window

    return _uia_window(hwnd)


def browser_tabs(
    windows: Callable[[], list[int]] = browser_windows,
    element: Callable[[int], Any] = uia_window,
    *,
    need_strip: bool = False,
) -> list[Tab]:
    """Every tab of every browser window, from the browsers' own tab strips. ``need_strip``: a browser
    window but no tab strip anywhere (full screen) is said, not taken for „no such tab“."""
    tabs: list[Tab] = []
    browsers = strips = 0
    for hwnd, items in _strips(windows, element):
        browsers += 1
        strips += items is not None
        for item in items or []:
            button, key = _close_button(item), _key(hwnd, item)
            # Codex r4: a tab without a stable identity could never be verified closed — it is left alone
            if button is not None and key is not None:
                tabs.append(Tab(item.element_info.name, button.invoke, key))
    if need_strip and browsers and not strips:
        raise TabError(
            "Chromes Tab-Leiste ist gerade versteckt, vermutlich Vollbild. Drück Esc, dann geht's."
        )
    return tabs


@dataclass(frozen=True)
class Snapshot:
    """What is there after closing: every tab's identity (with or without a close button) and the
    windows whose strip could not be seen (full screen) — their tabs are unknown, never „closed“."""

    present: frozenset[Any]
    blind: frozenset[int]

    def gone(self, tab: Tab) -> bool:
        hwnd = tab.key[0] if isinstance(tab.key, tuple) and tab.key else None
        return tab.ident not in self.present and hwnd not in self.blind


def snapshot(
    windows: Callable[[], list[int]] = browser_windows, element: Callable[[int], Any] = uia_window
) -> Snapshot:
    present: set[Any] = set()
    blind: set[int] = set()
    for hwnd, items in _strips(windows, element):
        if items is None:
            blind.add(hwnd)
        for item in items or []:
            key = _key(hwnd, item)
            if key is None:  # Codex r5: a tab without identity makes its window unverifiable, never „closed“
                blind.add(hwnd)
            else:
                present.add(key)
    return Snapshot(frozenset(present), frozenset(blind))


def _key(hwnd: int, item: Any) -> Any:
    runtime = getattr(item.element_info, "runtime_id", None)
    return (hwnd, tuple(runtime)) if runtime else None


def _strips(
    windows: Callable[[], list[int]], element: Callable[[int], Any]
) -> Iterable[tuple[int, list[Any] | None]]:
    """Per browser window: the TabItems of its own tab strip(s), or None when no strip is visible."""
    for hwnd in windows():
        window = element(hwnd)
        if window.element_info.class_name != WINDOW_CLASS:
            continue
        items: list[Any] | None = None
        for strip in window.descendants(control_type="Tab", depth=STRIP_DEPTH):
            if strip.element_info.class_name != STRIP_CLASS or _in_page(strip):
                continue
            items = (items or []) + list(strip.children(control_type="TabItem"))
        yield hwnd, items
