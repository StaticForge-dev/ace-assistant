"""Window tools (M2, PLAN §10): list, focus, minimize, close — plain ctypes, no pywinauto.

Ported from Ace 1 ``tools/desktop.py`` and ``tools/system.py`` with three lessons kept:

* **Find by title OR process name.** Many programs put the open document in the title instead of
  their own name (TradingView shows "GOLZ2026 4,430.40 / Unnamed"), so a title-only search misses
  windows that are clearly open.
* **Allowlist by process, never by title.** "Sparkasse Online-Banking - Chrome" must not pass just
  because the title contains an allowed word; the process behind the window is the stable fact.
* **Focus means "really in front".** The next click or keystroke otherwise lands in the window that
  was active before — the most common and nastiest UI-automation failure.

pywinauto is deliberately not used here: importing it costs ~3.4 s, and listing/focusing windows
only needs a handful of user32 calls. UIA work lives in workstream C (``tools/uia.py``).
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from collections.abc import Callable, Iterable
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from ace_kernel.tools import ToolRegistry

from . import ToolEnv

_WIN = sys.platform == "win32"

SW_MAXIMIZE = 3
SW_MINIMIZE = 6
SW_RESTORE = 9
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
MIN_ALL = 419  # Shell_TrayWnd command behind "Alle Fenster minimieren" (Shell.MinimizeAll)
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
MOUSEEVENTF_MOVE = 0x0001

FOCUS_TIMEOUT_S = 2.0
CLOSE_WAIT_S = 2.0
TAB_CLOSE_WAIT_S = 1.5  # how long closed tabs may take to leave the strip before „noch offen“
_SHELL_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})

if _WIN:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi")
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.c_void_p]
    _user32.SetWindowPlacement.argtypes = [wintypes.HWND, ctypes.c_void_p]
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )
    _user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        _MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _user32.FindWindowW.restype = wintypes.HWND
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.mouse_event.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_size_t,
    ]
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    _dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]


class WindowError(RuntimeError):
    """A window tool failed; the message is German and goes to Noah as is."""


@dataclass(frozen=True)
class Window:
    hwnd: int
    title: str
    process: str  # executable name, lower case, e.g. "notepad.exe" ("" = unknown)
    pid: int
    minimized: bool
    area: int

    def as_dict(self) -> dict[str, Any]:
        return {"title": self.title, "process": self.process, "pid": self.pid, "minimized": self.minimized}


def _require_windows() -> None:
    if not _WIN:
        raise WindowError("Fenstersteuerung gibt es nur unter Windows.")


def _process_name(pid: int, cache: dict[int, str]) -> str:
    if pid in cache:
        return cache[pid]
    name = ""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if handle:
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                name = os.path.basename(buffer.value).lower()
        finally:
            _kernel32.CloseHandle(handle)
    cache[pid] = name
    return name


def _cloaked(hwnd: int) -> bool:
    """UWP/background windows are "visible" but cloaked by DWM — Noah cannot see them."""
    value = wintypes.DWORD(0)
    result = _dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
    return result == 0 and value.value != 0


def _class_name(hwnd: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


def _describe(hwnd: int, cache: dict[int, str]) -> Window | None:
    if not _user32.IsWindowVisible(hwnd):
        return None
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return None
    if _user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
        return None
    if _class_name(hwnd) in _SHELL_CLASSES or _cloaked(hwnd):
        return None
    buffer = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buffer, length + 1)
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    rect = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return Window(
        hwnd=int(hwnd),
        title=buffer.value,
        process=_process_name(pid.value, cache),
        pid=int(pid.value),
        minimized=bool(_user32.IsIconic(hwnd)),
        area=max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top),
    )


def enum_windows() -> list[Window]:
    """All top-level windows Noah can actually see (visible, titled, not cloaked, no tool windows)."""
    _require_windows()
    handles: list[int] = []

    def collect(hwnd: int, _lparam: int) -> bool:
        handles.append(hwnd)
        return True

    _user32.EnumWindows(_WNDENUMPROC(collect), 0)
    cache: dict[int, str] = {}
    return [w for w in (_describe(h, cache) for h in handles) if w is not None]


def is_sensitive(text: str, sensitive_titles: Iterable[str]) -> bool:
    lowered = text.casefold()
    return any(str(word).casefold() in lowered for word in sensitive_titles if str(word).strip())


PROGRAM_NAMES = {
    "editor": "notepad", "texteditor": "notepad", "text-editor": "notepad",
    "rechner": "calculatorapp", "taschenrechner": "calculatorapp",
    "datei-explorer": "explorer", "dateiexplorer": "explorer", "paint": "mspaint",
    "eingabeaufforderung": "cmd",
}  # fmt: skip


def _process_stem(process: str) -> str:
    return process.removesuffix(".exe")


def pick_window(query: str, pool: Iterable[Any]) -> Any | None:
    """THE matching rule for every window tool — ``window.*`` here and ``uia.*`` (``uia.resolve_window``):
    title substring first (shortest title wins — longer ones are sub-windows/documents; then the larger
    window), else the program name's START („calc“ → calculatorapp; largest window — not a toolbar).
    ``pool`` = anything with ``title``, ``process`` and ``area``; None = no match."""
    needle = str(query or "").casefold().strip()
    candidates = list(pool)
    by_title = [w for w in candidates if needle and needle in w.title.casefold()]
    if by_title:
        return min(by_title, key=lambda w: (len(w.title), -w.area))
    stem = needle.removesuffix(".exe")
    stem = PROGRAM_NAMES.get(stem, stem)
    by_process = [w for w in candidates if stem and _process_stem(w.process.casefold()).startswith(stem)]
    return max(by_process, key=lambda w: w.area) if by_process else None


def find_window(query: str, windows: list[Window] | None = None) -> Window:
    if not str(query or "").strip():
        raise WindowError("Kein Zielfenster angegeben.")
    found = pick_window(query, enum_windows() if windows is None else windows)
    if found is None:
        raise WindowError(f"Kein Fenster gefunden für „{query}“ — weder im Titel noch als Programmname.")
    return found


def wait_for_window(
    predicate: Callable[[Window], bool], timeout_s: float = 10.0, poll_s: float = 0.015
) -> Window | None:
    """Poll EnumWindows until a window matches (used for the window-visible latency measurement)."""
    deadline = time.perf_counter() + timeout_s
    while True:
        for window in enum_windows():
            if predicate(window):
                return window
        if time.perf_counter() >= deadline:
            return None
        time.sleep(poll_s)


@dataclass(frozen=True)
class Screen:
    """One monitor. ``work`` is the usable area (without the taskbar); ``primary`` is Noah's main screen."""

    left: int
    top: int
    right: int
    bottom: int
    work: tuple[int, int, int, int]
    primary: bool

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


class _MONITORINFO(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    )


def screens() -> list[Screen]:
    """All monitors, left to right."""
    _require_windows()
    found: list[Screen] = []

    def callback(handle: Any, _hdc: Any, _rect: Any, _param: Any) -> int:
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if _user32.GetMonitorInfoW(handle, ctypes.byref(info)):
            monitor, work = info.rcMonitor, info.rcWork
            found.append(
                Screen(
                    left=monitor.left,
                    top=monitor.top,
                    right=monitor.right,
                    bottom=monitor.bottom,
                    work=(work.left, work.top, work.right, work.bottom),
                    primary=bool(info.dwFlags & 1),  # MONITORINFOF_PRIMARY
                )
            )
        return True

    _user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(callback), 0)
    return sorted(found, key=lambda s: s.left)


SCREEN_WORDS = {
    "haupt": "primary",
    "main": "primary",
    "hauptbildschirm": "primary",
    "hier": "primary",
    "links": "left",
    "left": "left",
    "rechts": "right",
    "right": "right",
    "neben": "other",
    "nebenschirm": "other",
    "zweiter": "other",
    "anderer": "other",
}


def pick_screen(which: str, monitors: list[Screen] | None = None) -> Screen | None:
    """The screen Noah means, or None when there is nothing to pick (e.g. "links" with a single monitor)."""
    found = monitors if monitors is not None else screens()
    if not found:
        return None
    where = SCREEN_WORDS.get(which.strip().lower(), "primary")
    primary = next((s for s in found if s.primary), found[0])
    if where == "primary" or len(found) == 1:
        return primary if where in ("primary", "left", "right") or len(found) == 1 else None
    if where == "left":
        return found[0]
    if where == "right":
        return found[-1]
    return next((s for s in found if s is not primary), None)  # "other"


class _WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = (
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    )


SW_SHOWNORMAL, SW_SHOWMAXIMIZED = 1, 3


def _place_on(hwnd: int, target: Screen, *, maximized: bool) -> bool:
    """Put the window's NORMAL position onto that screen and show it there (maximized or not) in one step.

    A window maximizes on the screen of its remembered normal position: Spotify, maximized on the right,
    moved left and maximized again, snapped back right. ``SetWindowPlacement``
    moves that remembered position itself. Its coordinates are workspace coordinates — relative to the main
    screen's work area."""
    placement = _WINDOWPLACEMENT()
    placement.length = ctypes.sizeof(_WINDOWPLACEMENT)
    if not _user32.GetWindowPlacement(hwnd, ctypes.byref(placement)):
        return False
    primary = next((s for s in screens() if s.primary), target)
    origin_x, origin_y = primary.work[0], primary.work[1]
    normal = placement.rcNormalPosition  # workspace coordinates → screen: + the main work area's origin
    n_left, n_top = normal.left + origin_x, normal.top + origin_y
    n_width, n_height = normal.right - normal.left, normal.bottom - normal.top
    centre_x, centre_y = n_left + n_width // 2, n_top + n_height // 2
    left, top, right, bottom = target.work
    already_there = left <= centre_x < right and top <= centre_y < bottom
    if not already_there:
        width, height = min(n_width, right - left), min(n_height, bottom - top)
        if width < 200 or height < 150:  # no usable normal size known: 90 % of the target
            width, height = (right - left) * 9 // 10, (bottom - top) * 9 // 10
        x, y = left + (right - left - width) // 2, top + (bottom - top - height) // 2
        placement.rcNormalPosition = wintypes.RECT(
            x - origin_x, y - origin_y, x + width - origin_x, y + height - origin_y
        )
    placement.flags = 0
    placement.showCmd = SW_SHOWMAXIMIZED if maximized else SW_SHOWNORMAL
    return bool(_user32.SetWindowPlacement(hwnd, ctypes.byref(placement)))


def move_to_screen(hwnd: int, target: Screen, maximize: bool = True) -> None:
    """Put a window on that screen (and maximize it there). Checked afterwards: when an app ignores the
    placement, the window is stretched over the target's work area by hand."""
    _require_windows()
    _place_on(hwnd, target, maximized=maximize)
    _settle(hwnd)
    if _screen_of(hwnd, screens()) != target or (maximize and not _user32.IsZoomed(hwnd)):
        if maximize:
            _stretch(hwnd, target)
        else:
            _center_on(hwnd, target)


def _center_on(hwnd: int, target: Screen) -> None:
    left, top, right, bottom = target.work
    width, height = right - left, bottom - top
    _user32.SetWindowPos(
        hwnd, None, left + width // 20, top + height // 20, width * 9 // 10, height * 9 // 10, 0x0004 | 0x0010
    )


def _stretch(hwnd: int, screen: Screen) -> None:
    """Full size by hand, remembering the rectangle before for ``restore_hwnd``."""
    rect = wintypes.RECT()
    if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):  # the size "normal" goes back to (Codex review)
        _stretched.setdefault(hwnd, (rect.left, rect.top, rect.right, rect.bottom))  # keep the FIRST
    left, top, right, bottom = screen.work
    _user32.SetWindowPos(hwnd, None, left, top, right - left, bottom - top, 0x0004 | 0x0010)


def _screen_of(hwnd: int, monitors: list[Screen]) -> Screen | None:
    """The monitor the window's centre lies on."""
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
    return next((m for m in monitors if m.left <= x < m.right and m.top <= y < m.bottom), None)


def maximize_hwnd(hwnd: int, target: Screen | None = None) -> None:
    """Full size on its screen. Some apps (Spotify, Electron) ignore SW_MAXIMIZE without being active —
    Noah 2026-09-25: "er wollte Vollbild, aber es hat nicht funktioniert" — then the window is stretched over
    the screen's work area by hand."""
    _require_windows()
    screen = target or _screen_of(hwnd, screens())
    if screen is None:
        raise WindowError("Ich finde den Bildschirm des Fensters nicht.")
    _place_on(hwnd, screen, maximized=True)
    _settle(hwnd)
    if not _user32.IsZoomed(hwnd) or _screen_of(hwnd, screens()) != screen:
        _stretch(hwnd, screen)


#: Windows Ace stretched by hand (they ignored SW_MAXIMIZE): hwnd → the rectangle before, for restore_hwnd.
_stretched: dict[int, tuple[int, int, int, int]] = {}


def _settle(hwnd: int, wait_s: float = 0.4) -> None:
    """Windows applies a placement a moment later (a fresh window reported "not maximized" at once and got
    stretched by hand — its old rectangle then pulled "normal" back to the other screen, 2026-09-25). Wait
    briefly; a real maximize makes any hand-stretch note obsolete."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and not _user32.IsZoomed(hwnd):
        time.sleep(0.05)
    if _user32.IsZoomed(hwnd):
        _stretched.pop(hwnd, None)


def restore_hwnd(hwnd: int) -> None:
    """Back to normal size (from maximized, minimized or Ace's hand-made full size)."""
    _require_windows()
    zoomed = bool(_user32.IsZoomed(hwnd))
    _user32.ShowWindow(hwnd, SW_RESTORE)
    before = _stretched.pop(hwnd, None)
    if before is not None and not zoomed:  # only Ace's own stretch is undone by hand; Windows knows the rest
        left, top, right, bottom = before
        _user32.SetWindowPos(hwnd, None, left, top, right - left, bottom - top, 0x0004 | 0x0010)


def window_exists(hwnd: int) -> bool:
    return bool(_WIN and _user32.IsWindow(hwnd))


def _foreground() -> int:
    return int(_user32.GetForegroundWindow() or 0)


def focus_hwnd(hwnd: int, timeout_s: float = FOCUS_TIMEOUT_S) -> bool:
    """Restore if minimized, bring to front, then WAIT until Windows reports it as foreground.

    Windows only lets the foreground process hand over focus. Attaching our input queue to the
    current foreground thread makes the request legitimate; last resort is a zero-distance mouse move
    (our process then owns the last input, which unlocks SetForegroundWindow). Never an Alt tap: that
    key would reach whatever window is in front before the target is confirmed (Codex 6.12.).
    """
    _require_windows()
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)

    def attempt(use_attach: bool) -> None:
        if not use_attach:
            _user32.SetForegroundWindow(hwnd)
            return
        current = _kernel32.GetCurrentThreadId()
        other = _user32.GetWindowThreadProcessId(_user32.GetForegroundWindow(), None)
        attached = bool(other and other != current and _user32.AttachThreadInput(current, other, True))
        try:
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                _user32.AttachThreadInput(current, other, False)

    steps: list[Callable[[], None]] = [
        lambda: attempt(False),
        lambda: attempt(True),
        lambda: (
            _user32.mouse_event(MOUSEEVENTF_MOVE, 0, 0, 0, 0),
            attempt(False),
        ),
    ]
    per_step = timeout_s / len(steps)
    for step in steps:
        step()
        deadline = time.perf_counter() + per_step
        while time.perf_counter() < deadline:
            if _foreground() == hwnd:
                return True
            time.sleep(0.02)
    return _foreground() == hwnd


def minimize_hwnd(hwnd: int) -> None:
    _require_windows()
    _user32.ShowWindow(hwnd, SW_MINIMIZE)


def close_hwnd(hwnd: int, wait_s: float = CLOSE_WAIT_S) -> bool:
    """Graceful WM_CLOSE only — the program may still ask to save. True = window is gone."""
    _require_windows()
    _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    deadline = time.perf_counter() + wait_s
    while time.perf_counter() < deadline:
        if not _user32.IsWindow(hwnd):
            return True
        time.sleep(0.05)
    return not _user32.IsWindow(hwnd)


def minimize_all_windows() -> None:
    _require_windows()
    tray = _user32.FindWindowW("Shell_TrayWnd", None)
    if tray:
        _user32.PostMessageW(tray, WM_COMMAND, MIN_ALL, 0)
        return
    for window in enum_windows():  # no taskbar (e.g. Explorer restarting): minimize one by one
        _user32.ShowWindow(window.hwnd, SW_MINIMIZE)


# --- policy helpers -----------------------------------------------------------------------------


@dataclass(frozen=True)
class DesktopRules:
    """``config/apps.yaml`` → ``desktop``: which programs Ace may operate freely, which titles are hot."""

    allowed_apps: tuple[str, ...]
    sensitive_titles: tuple[str, ...]

    @classmethod
    def from_config(cls, apps_config: dict[str, Any]) -> DesktopRules:
        desktop = apps_config.get("desktop") or {}
        return cls(
            allowed_apps=tuple(str(a).casefold() for a in desktop.get("allowed_apps") or ()),
            sensitive_titles=tuple(str(t).casefold() for t in desktop.get("sensitive_titles") or ()),
        )

    def sensitive(self, text: str) -> bool:
        return is_sensitive(text, self.sensitive_titles)

    def allowed_program(self, window: Window) -> bool:
        """The program alone on the allowlist, whatever its active tab shows (for ``window.close_tabs``)."""
        stem = _process_stem(window.process)
        return bool(stem) and stem != "applicationframehost" and any(app in stem for app in self.allowed_apps)

    def allowed(self, window: Window) -> bool:
        """Process on the allowlist. Title fallback only for Store apps hosted by ApplicationFrameHost,
        whose own process name says nothing — and only after the sensitive check passed."""
        if self.sensitive(window.title):
            return False
        stem = _process_stem(window.process)
        if stem and stem != "applicationframehost":
            return any(app in stem for app in self.allowed_apps)
        title = window.title.casefold()
        return any(app in title for app in self.allowed_apps)


def _risk(rules: DesktopRules, *, input_like: bool, finder: Callable[[str], Window]) -> Callable[..., Any]:
    """``risk_for`` for window tools. The policy kernel calls it before execution; "ask" makes it an
    approval. It can only tighten the verdict (policy.decide takes the stricter one)."""

    def risk_for(args: dict[str, Any]) -> str | None:
        query = str(args.get("window", ""))
        if rules.sensitive(query):
            return "ask"
        try:
            window = finder(query)
        except WindowError:
            return None  # nothing to act on — the tool itself reports "not found"
        if rules.sensitive(window.title):
            return "ask"
        if input_like and not rules.allowed(window):
            return "ask"
        return None

    return risk_for


def resolve_target(query: str, rules: DesktopRules, finder: Callable[[str], Window]) -> Window:
    """Find the window for execution and refuse a sensitive one the approval did not name.

    ``risk_for`` ran on the *arguments*. If they did not name a sensitive window (e.g. "chrome") but
    the tab switched to online banking in the meantime, there is no approval covering that window, so
    we refuse. If the arguments DO contain a sensitive word, ``risk_for`` returned "ask" and Noah
    approved exactly these arguments — then acting on that window is what he confirmed.
    """
    window = finder(query)
    if rules.sensitive(window.title) and not rules.sensitive(query):
        raise WindowError(
            f"„{window.title}“ sieht sensibel aus (Bank, Login, Passwort …). "
            "Nenne das Fenster ausdrücklich, dann frage ich vorher nach."
        )
    return window


def register(
    registry: ToolRegistry,
    env: ToolEnv,
    *,
    finder: Callable[[str], Window] | None = None,
    tab_source: Callable[[], list[Any]] | None = None,
    tab_check: Callable[[], Any] | None = None,
) -> None:
    """``finder`` / ``tab_source`` / ``tab_check`` are injectable so tests run without a real desktop."""
    rules = DesktopRules.from_config(env.apps_config)
    find = finder or find_window

    @registry.tool(
        domain="window",
        operation="close",
        mutating=True,
        name="window.close_tabs",
        risk_for=lambda args: "ask" if rules.sensitive(str(args.get("enthaelt", ""))) else None,
    )
    def close_tabs(enthaelt: str, ausser: str = "") -> str:
        """Schließt sofort Browser-Tabs in Chrome, deren Titel ``enthaelt`` enthält (z. B. „Twitch“), außer
        denen mit ``ausser`` im Titel (z. B. „zarbex“). Für Tabs/Browser-„Fenster“ immer das hier statt
        einer Bildschirm-Aufgabe — dauert unter einer Sekunde."""

        from . import tabs as tab_tools

        def source() -> list[Any]:
            if tab_source is not None:
                return tab_source()
            eligible = rules.allowed_program if rules.sensitive(enthaelt) else rules.allowed
            return tab_tools.browser_tabs(lambda: tab_tools.browser_windows(eligible), need_strip=True)

        def still_there() -> Any:
            """Every tab of every browser window, unfiltered (a window that left allowed_apps must not
            make its tabs look closed, Codex r2), and the windows whose strip is hidden (full screen):
            their tabs are unknown, never closed (Codex r3)."""
            if tab_check is not None:
                return tab_check()
            if tab_source is not None:
                return tab_tools.Snapshot(frozenset(t.ident for t in tab_source()), frozenset())
            return tab_tools.snapshot()

        def matching() -> list[Any]:
            found = tab_tools.pick(source(), enthaelt, ausser)
            # like resolve_target: a sensitive tab the words did not name stays open
            return [t for t in found if not rules.sensitive(t.title) or rules.sensitive(enthaelt)]

        env.killswitch.ensure_allowed()
        found = matching()
        hot = [t for t in found if rules.sensitive(t.title)]
        if len(hot) > 1:
            return (
                f"Mehrere sensible Tabs passen zu „{enthaelt}“ — sag mir genauer, welchen ich schließen soll."
            )
        if not found:
            return f"Ich finde keinen offenen Tab mit „{enthaelt}“" + (
                f" außer „{ausser}“." if ausser else "."
            )
        for tab in found:
            env.killswitch.ensure_allowed()
            tab.close()
        # Codex r1/r2: a page may still ask („Seite verlassen?“) — only a tab that really left the strip
        # counts as closed, recognised by itself (its UIA id), not by a title that may have changed
        deadline = time.monotonic() + TAB_CLOSE_WAIT_S
        while True:
            seen = still_there()
            left = [t for t in found if not seen.gone(t)]
            if not left or time.monotonic() >= deadline:
                break
            time.sleep(0.15)
        gone = [t for t in found if t.ident not in {x.ident for x in left}]
        said = []
        if gone:
            names = ", ".join(f"„{t.title[:40]}“" for t in gone)
            said.append(f"{len(gone)} Tab{'s' if len(gone) != 1 else ''} geschlossen: {names}.")
        if left:
            names = ", ".join(f"„{t.title[:40]}“" for t in left)
            said.append(f"Noch offen (die Seite fragt vermutlich nach): {names}.")
        return " ".join(said)

    @registry.tool(
        domain="window",
        operation="place",
        mutating=True,
        name="window.place",
        risk_for=_risk(rules, input_like=False, finder=find),
    )
    def place(window: str, screen: str) -> str:
        """Schiebt ein Fenster auf einen Bildschirm: „links“, „rechts“, „haupt“ oder „neben“."""
        target = resolve_target(window, rules, find)
        monitors = screens()
        chosen = pick_screen(screen, monitors)
        if chosen is None or len(monitors) < 2:
            raise WindowError("Es gibt nur einen Bildschirm — da ist nichts zu verschieben.")
        env.killswitch.ensure_allowed()
        move_to_screen(target.hwnd, chosen)
        wo = "Hauptbildschirm" if chosen.primary else "zweiten Bildschirm"
        return f"„{target.title}“ liegt jetzt auf dem {wo}."

    @registry.tool(domain="window", operation="list", mutating=False, name="window.list")
    def list_windows() -> list[dict[str, Any]]:
        """Listet alle sichtbaren Fenster mit Titel, Programm und Prozess-ID."""
        return [w.as_dict() for w in enum_windows()]

    @registry.tool(
        domain="window",
        operation="focus",
        mutating=True,
        name="window.focus",
        risk_for=_risk(rules, input_like=False, finder=find),
    )
    def focus(window: str) -> str:
        """Holt ein Fenster (Titel oder Programmname) in den Vordergrund und wartet, bis es vorn ist."""
        target = resolve_target(window, rules, find)
        if not focus_hwnd(target.hwnd):
            raise WindowError(f"„{target.title}“ ließ sich nicht in den Vordergrund holen.")
        return f"„{target.title}“ ist im Vordergrund."

    @registry.tool(
        domain="window",
        operation="minimize",
        mutating=True,
        name="window.minimize",
        risk_for=_risk(rules, input_like=False, finder=find),
    )
    def minimize(window: str) -> str:
        """Minimiert ein Fenster (Titel oder Programmname)."""
        target = resolve_target(window, rules, find)
        minimize_hwnd(target.hwnd)
        return f"„{target.title}“ minimiert."

    @registry.tool(
        domain="window",
        operation="maximize",
        mutating=True,
        name="window.maximize",
        risk_for=_risk(rules, input_like=False, finder=find),
    )
    def maximize(window: str) -> str:
        """Macht ein Fenster groß (Vollbild auf seinem Bildschirm) — Titel oder Programmname."""
        target = resolve_target(window, rules, find)
        env.killswitch.ensure_allowed()
        maximize_hwnd(target.hwnd)
        return f"„{target.title}“ ist jetzt groß."

    @registry.tool(
        domain="window",
        operation="restore",
        mutating=True,
        name="window.restore",
        risk_for=_risk(rules, input_like=False, finder=find),
    )
    def restore(window: str) -> str:
        """Holt ein Fenster auf normale Größe zurück (aus Vollbild oder minimiert)."""
        target = resolve_target(window, rules, find)
        env.killswitch.ensure_allowed()
        restore_hwnd(target.hwnd)
        return f"„{target.title}“ hat wieder normale Größe."

    @registry.tool(domain="window", operation="minimize_all", mutating=True, name="window.minimize_all")
    def minimize_all() -> str:
        """Minimiert alle Fenster und zeigt den Desktop."""
        minimize_all_windows()
        return "Alle Fenster minimiert."

    @registry.tool(
        domain="window",
        operation="close",
        mutating=True,
        name="window.close",
        risk_for=_risk(rules, input_like=True, finder=find),
    )
    def close(window: str) -> str:
        """Schließt ein Fenster sanft (wie das X) — das Programm darf noch nach dem Speichern fragen."""
        target = resolve_target(window, rules, find)
        if rules.sensitive(target.title):
            raise WindowError(
                f"„{target.title}“ ist sensibel — das ganze Fenster schließe ich nicht. Sag mir, welchen Tab."
            )
        if close_hwnd(target.hwnd):
            return f"„{target.title}“ geschlossen."
        return f"„{target.title}“ soll schließen — das Programm fragt vermutlich noch nach (z. B. Speichern)."
