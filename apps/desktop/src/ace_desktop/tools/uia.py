"""UIA tools (M2, PLAN §10): read and operate native Windows apps through UI Automation.

Why AutomationId/ControlType and never visible texts: Noah's Windows is German. The "=" button of
the calculator is called "Gleich" here and "Equals" elsewhere, and Notepad's text area is
"Text-Editor". Names change with language, app version and state ("Die Anzeige lautet 42"); the
AutomationId (``equalButton``, ``15``) does not. So every operating tool takes an ``automation_id``
as its anchor; names only appear in read output.

Why own pywinauto tools instead of Windows-MCP: see ``docs/adr/0004-uia.md`` (coordinate clicks,
a built-in shell tool that bypasses our shell policy, localized addressing).

Guard rails, in code (not in a prompt):
* A window whose title contains a ``desktop.sensitive_titles`` entry (bank, login, passwort …) is
  refused outright — reading included. ``risk_for`` reports it as ``blocked`` so the policy never
  even asks.
* Password fields (UIA ``IsPassword``) are never read (``credentials.*`` is blocked).
* Operating (Invoke/SetValue) goes ONLY through the hands (``input.click_on``/``input.type``, UIA first):
  the direct ``uia.invoke``/``uia.set_text`` tools were removed in Codex round 31 — they skipped the
  hands' 12-digit rule, the empty-field rule, the unread-dialog rule and the foreground/occlusion checks.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import psutil
from ace_kernel import pc_guard
from ace_kernel.tools import ToolRegistry

from ..paths import repo_root
from . import ToolEnv, uia_act, windows

TREE_MAX_NODES = 300
TREE_MAX_CHARS = 15_000
READ_MAX_CHARS = 4_000
TEXT_MAX_CHARS = 20_000
ELEMENT_TIMEOUT_S = 3.0
FOCUS_TIMEOUT_S = 3.0
_FRAME_HOST = "applicationframehost"
_CORE_WINDOW = "Windows.UI.Core.CoreWindow"
_TRADINGVIEW = "tradingview"
_WM_CLOSE = 0x0010
_SW_RESTORE = 9
_DWMWA_CLOAKED = 14
_CREATE_NO_WINDOW = 0x08000000
_PINNED = re.compile(r"hwnd:\d+", re.I)


# --- win32 layer (ctypes, own WinDLL instance so our argtypes never clash with other modules) ---------


class _Win32:
    def __init__(self) -> None:
        import ctypes.wintypes as wt

        self.wt = wt
        self.enumproc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.EnumWindows.argtypes = [self.enumproc, wt.LPARAM]
        u.EnumChildWindows.argtypes = [wt.HWND, self.enumproc, wt.LPARAM]
        u.GetWindowTextLengthW.argtypes = [wt.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u.GetWindowThreadProcessId.restype = wt.DWORD
        for name in ("IsWindowVisible", "IsWindow", "IsIconic", "SetForegroundWindow"):
            getattr(u, name).argtypes = [wt.HWND]
            getattr(u, name).restype = wt.BOOL
        u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        u.GetForegroundWindow.restype = wt.HWND
        self.user32 = u
        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        dwm.DwmGetWindowAttribute.restype = ctypes.c_long
        self.dwm = dwm

    def enum(self, parent: int | None = None) -> list[int]:
        found: list[int] = []

        def collect(hwnd: Any, _lparam: Any) -> bool:
            if hwnd:
                found.append(int(hwnd))
            return True

        callback = self.enumproc(collect)
        if parent is None:
            self.user32.EnumWindows(callback, 0)
        else:
            self.user32.EnumChildWindows(parent, callback, 0)
        return found

    def title(self, hwnd: int) -> str:
        length = self.user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        self.user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value

    def class_name(self, hwnd: int) -> str:
        buffer = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, buffer, 256)
        return buffer.value

    def pid(self, hwnd: int) -> int:
        pid = self.wt.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def visible(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindow(hwnd)) and bool(self.user32.IsWindowVisible(hwnd))

    def cloaked(self, hwnd: int) -> bool:
        """Suspended UWP windows are 'visible' but cloaked (invisible) — they are not real targets."""
        value = ctypes.c_int(0)
        result = self.dwm.DwmGetWindowAttribute(
            hwnd, _DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)
        )
        return result == 0 and value.value != 0

    def area(self, hwnd: int) -> int:
        rect = self.wt.RECT()
        if not self.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return 0
        return max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)


_WIN32: _Win32 | None = None


def win32() -> _Win32:
    global _WIN32
    if sys.platform != "win32":
        raise RuntimeError("UIA-Werkzeuge gibt es nur unter Windows.")
    if _WIN32 is None:
        _WIN32 = _Win32()
    return _WIN32


def _stem(pid: int) -> str:
    try:
        return psutil.Process(pid).name().lower().removesuffix(".exe")
    except psutil.Error:
        return ""


# --- windows ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WindowRef:
    hwnd: int
    pid: int
    title: str
    process: str  # exe stem (lower case) of the app behind the window; UWP: the hosted app
    area: int = 0


def hosted_pid(hwnd: int, pid: int) -> int:
    """UWP: the frame is ApplicationFrameHost.exe, the app itself owns a child CoreWindow. Its pid; 0 when
    this is no frame or more than one process claims it (an embedded third process is never the app)."""
    if _stem(pid) != _FRAME_HOST:
        return 0
    api = win32()
    apps = {api.pid(child) for child in api.enum(hwnd) if api.class_name(child) == _CORE_WINDOW} - {0, pid}
    return apps.pop() if len(apps) == 1 else 0


def _window_ref(hwnd: int) -> WindowRef:
    api = win32()
    pid = api.pid(hwnd)
    process = _stem(hosted_pid(hwnd, pid) or pid) or _stem(pid)
    return WindowRef(hwnd=hwnd, pid=pid, title=api.title(hwnd), process=process, area=api.area(hwnd))


def list_windows() -> list[WindowRef]:
    """Visible, titled, non-cloaked top-level windows. Plain EnumWindows: walking the UIA desktop
    instead took ~9 s on Noah's PC (TradingView/Electron trees), this takes milliseconds.

    Deliberately NOT ``windows.enum_windows``: this list keeps tool windows (the screenshot guard in
    ``screen.py`` must see every titled window that could be sensitive) and names a Store app by the app
    behind ApplicationFrameHost (the UIA allowlist goes by that name). The MATCHING is shared."""
    api = win32()
    refs = []
    for hwnd in api.enum():
        if api.visible(hwnd) and api.title(hwnd) and not api.cloaked(hwnd):
            refs.append(_window_ref(hwnd))
    return refs


def resolve_window(query: str, windows: Iterable[WindowRef] | None = None) -> WindowRef:
    """``hwnd:<n>`` pins one window; otherwise the shared rule ``windows.pick_window``."""
    from .windows import pick_window

    needle = str(query or "").strip()
    if not needle:
        raise LookupError("Kein Zielfenster angegeben.")
    pinned = re.fullmatch(r"hwnd:(\d+)", needle, re.I)
    if pinned:
        hwnd = int(pinned[1])
        if not win32().visible(hwnd):
            raise LookupError(f"Fenster {needle} gibt es nicht (mehr).")
        return _window_ref(hwnd)
    found = pick_window(needle, list_windows() if windows is None else windows)
    if found is None:
        raise LookupError(f"Kein Fenster „{needle}“ gefunden — weder im Titel noch als Programmname.")
    return found


def is_sensitive(title: str, words: Iterable[str]) -> bool:
    low = title.lower()
    return any(word and word in low for word in words)


def is_allowed_process(process: str, allowed: Iterable[str]) -> bool:
    """Exact exe stem or a prefix of it: ``calculator`` covers ``CalculatorApp.exe``, ``notepad``
    covers ``notepad.exe``. Never matched against the title."""
    return bool(process) and any(app and (process == app or process.startswith(app)) for app in allowed)


def close_windows_of(pid: int) -> int:
    """Politely ask every top-level window of ``pid`` to close (WM_CLOSE). Used by focus mode."""
    if sys.platform != "win32":
        return 0
    api = win32()
    count = 0
    for hwnd in api.enum():
        if api.pid(hwnd) == pid and api.visible(hwnd):
            api.user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            count += 1
    return count


def explorer_folder(hwnd: int) -> str | None:
    """The folder an Explorer window shows (its title says only "config"), via the shell's own window list;
    ``None`` when it cannot be read — callers treat that as the worst case."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        import pythoncom  # noqa: PLC0415 — COM, only when an Explorer window is operated
        import win32com.client  # noqa: PLC0415

        pythoncom.CoInitialize()
        for window in win32com.client.Dispatch("Shell.Application").Windows():
            try:
                if int(window.HWND) == int(hwnd):
                    return str(window.Document.Folder.Self.Path)
            except Exception:  # noqa: BLE001 — an Internet Explorer leftover or a closing window
                continue
    except Exception:  # noqa: BLE001 — COM unavailable
        return None
    return None


def place_texts(ref: Any, title: str) -> tuple[str, ...]:
    """What a window shows of where it is: the title — and for Explorer the folder it really shows (its
    title is only "config"; Ace's own checkout must never be clicked/typed into, Codex 3.23 round 1)."""
    if str(getattr(ref, "process", "") or "").casefold().removesuffix(".exe") != "explorer":
        return (title,)
    folder = explorer_folder(int(getattr(ref, "hwnd", 0) or 0))
    # unknown folder: treated as Ace's own (fail-closed) — Explorer is allowlisted, so this must not be open
    return (title, folder if folder is not None else str(repo_root()))


def place_rules(ref: Any, title: str) -> set[str]:
    """The money/account rules of a window's place — plus ``ace.self`` when it shows Ace's own checkout or a
    file named like one in it ("link.json - Editor": the title has no folder, so the NAME decides, Codex 3.23
    round 2; a same-named file elsewhere is refused too — fail-closed)."""
    texts = place_texts(ref, title)
    return (
        pc_guard.place_rules(*texts)
        | ({"ace.self"} if touches_ace(*texts) else set())
        | ({"shell.via_input"} if command_surface(ref, title) else set())
    )


#: Programs where typed text RUNS as a command (Codex 3.23 round 4: "reg add …" typed into the Run dialog
#: would skip the shell policy). Commands go through ``shell.run`` and its rules only.
_CONSOLES = frozenset(
    {"cmd", "powershell", "powershell_ise", "pwsh", "windowsterminal", "wt", "conhost", "openconsole", "wsl",
     "bash", "mintty", "searchhost", "searchapp", "searchui", "startmenuexperiencehost"}
)  # fmt: skip
_RUN_TITLE = re.compile(r"^\s*(?:ausführen|run)\s*$", re.I)
_ADDRESS_FIELD = re.compile(r"\b(?:adresse|address|adressleiste|öffnen|open)\b", re.I)


def command_surface(ref: Any, title: str) -> bool:
    """A console, the start search, the Run dialog or a browser's DevTools — where typed text is executed."""
    process = str(getattr(ref, "process", "") or "").casefold().removesuffix(".exe")
    low = str(title or "").casefold()
    return (
        process in _CONSOLES
        or bool(_RUN_TITLE.match(str(title or "")))
        or "devtools" in low
        or "entwicklertools" in low
    )


def is_explorer(ref: Any) -> bool:
    return str(getattr(ref, "process", "") or "").casefold().removesuffix(".exe") == "explorer"


_ADDRESS_LIKE = re.compile(r"\b(?:adress\w*|address\w*|url|such\w*leiste|search bar|omnibox)\b", re.I)


def address_like(names: Iterable[str]) -> bool:
    """A browser/Explorer address or search bar — Enter there navigates or runs what it holds."""
    return any(_ADDRESS_LIKE.search(str(name or "")) for name in names)


def command_field(ref: Any, names: Iterable[str]) -> bool:
    """Explorer's address bar runs what is typed into it ("cmd /c …") — never a typing target."""
    process = str(getattr(ref, "process", "") or "").casefold().removesuffix(".exe")
    return process == "explorer" and any(_ADDRESS_FIELD.search(str(name or "")) for name in names)


#: Folders of the checkout that hold no file Ace loads (and are huge) — skipped when collecting own names.
_SKIP_DIRS = frozenset(
    {".git", "node_modules", ".venv", "__pycache__", ".ruff_cache", ".pytest_cache", "models", "out", "dist",
     "chrome-profile", "core-backups", "screens", "shots", "logs"}
)  # fmt: skip
_OWN_MAX = 50_000
#: "link.json", "policy.yaml", ".env", ".gitattributes" — a name with a dot, also one that starts with it.
_FILE_TOKEN = re.compile(r"(?<![\w.])[\w-]*(?:\.[\w-]+)+", re.I)
#: Ace 1, read-only reference — its files count as Ace's own too.
_ACE1 = Path("C:/Ace")


@lru_cache(maxsize=1)
def own_names() -> frozenset[str]:
    """Every file name in Ace's checkout (and Ace 1's), lower-case — read once per process."""
    names: set[str] = set()
    for root in (repo_root(), _ACE1):
        if not root.is_dir():
            continue
        for _folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d.casefold() not in _SKIP_DIRS]
            names.update(name.casefold() for name in files if "." in name)  # ".env" too (Codex round 4)
            if len(names) > _OWN_MAX:
                return frozenset(names)
    return frozenset(names)


def touches_ace(*texts: str) -> bool:
    """Does a title/folder show Ace's own checkout (path) or a file named like one of his?"""
    roots = {str(path).casefold().replace("/", "\\").rstrip("\\") for path in (repo_root(), _ACE1)}
    own = own_names()
    for text in texts:
        low = str(text or "").casefold().replace("/", "\\")
        if any(low.rstrip("\\") == root or root + "\\" in low + "\\" for root in roots):
            return True
        if any(token.casefold() in own for token in _FILE_TOKEN.findall(str(text or ""))):
            return True
    return False


def bring_to_front(hwnd: int, timeout_s: float = FOCUS_TIMEOUT_S) -> bool:
    """Restore + foreground, then WAIT until it really is in front (Ace-1 lesson: without the wait
    the next keystroke lands in the window that was active before)."""
    api = win32()
    if api.user32.IsIconic(hwnd):
        api.user32.ShowWindow(hwnd, _SW_RESTORE)
    try:
        _uia_window(hwnd).set_focus()  # handles the foreground lock (AttachThreadInput trick)
    except Exception:  # noqa: BLE001 — fall back to the plain call
        api.user32.SetForegroundWindow(hwnd)
    deadline = time.monotonic() + timeout_s / 2
    while time.monotonic() < deadline:
        if int(api.user32.GetForegroundWindow() or 0) == hwnd:
            return True
        time.sleep(0.05)
    return windows.focus_hwnd(hwnd, timeout_s / 2)


# --- UIA (pywinauto, imported lazily: Windows only, and it prints a SyntaxWarning on import) ----------


def _uia_desktop() -> Any:
    if sys.platform != "win32":
        raise RuntimeError("UIA-Werkzeuge gibt es nur unter Windows.")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", UserWarning)  # "coinit_flags" notices when COM was set up first
        from pywinauto import Desktop
    return Desktop(backend="uia")


def _uia_window(hwnd: int) -> Any:
    return _uia_desktop().window(handle=hwnd).wrapper_object()


def _element(ref: WindowRef, automation_id: str) -> Any:
    spec = _uia_desktop().window(handle=ref.hwnd).child_window(auto_id=automation_id, found_index=0)
    try:
        spec.wait("exists", timeout=ELEMENT_TIMEOUT_S, retry_interval=0.1)
        return spec.wrapper_object()
    except Exception:  # noqa: BLE001 — pywinauto raises several timeout/not-found types
        raise LookupError(f"Kein Element mit AutomationId „{automation_id}“ in diesem Fenster.") from None


def _is_password(element: Any) -> bool:
    try:
        return bool(element.element_info.element.CurrentIsPassword)
    except Exception:  # noqa: BLE001 — unknown = treat as password (fail closed)
        return True


def _value(element: Any) -> str | None:
    try:
        return str(element.iface_value.CurrentValue)
    except Exception:  # noqa: BLE001 — element has no ValuePattern
        return None


def _has_value(element: Any) -> bool:
    """Does the element offer a ValuePattern? Asks for the pattern, never reads the value itself."""
    try:
        return element.iface_value is not None
    except Exception:  # noqa: BLE001 — no ValuePattern
        return False


def _describe(info: Any, depth: int) -> str:
    parts = ["  " * depth + str(info.control_type or "?")]
    if info.automation_id:
        parts.append(f"#{info.automation_id}")
    name = " ".join(str(info.name or "").split())
    if name:
        parts.append(f"„{name[:40]}{'…' if len(name) > 40 else ''}“")
    return " ".join(parts)


def control_tree(root: Any, max_depth: int, max_nodes: int = TREE_MAX_NODES) -> list[str]:
    lines: list[str] = []
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack and len(lines) < max_nodes:
        element, depth = stack.pop()
        lines.append(_describe(element.element_info, depth))
        if depth < max_depth:
            try:
                children = element.children()
            except Exception:  # noqa: BLE001 — a vanished subtree is skipped, not fatal
                children = []
            stack.extend((child, depth + 1) for child in reversed(children))
    if stack:
        lines.append(f"… (gekürzt nach {max_nodes} Elementen)")
    return lines


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


# --- TradingView ------------------------------------------------------------------------------------

# TradingView desktop titles its window with the chart, not its own name:
# "GOLZ2026 ▼ 4,337.40 −0.06% / Unnamed" (symbol, arrow, price, change, layout).
_TV_TITLE = re.compile(
    r"^\s*(?P<symbol>[A-Za-z0-9!:._\-]+)\s+(?:[▲▼]\s*)?(?P<price>\d[\d., ]*)"
    r"\s*(?P<change>[+\-−]?\d[\d.,]*\s?%)?\s*(?:/\s*(?P<layout>.*\S))?\s*$"
)


def parse_tradingview_title(title: str) -> dict[str, str] | None:
    match = _TV_TITLE.match(title or "")
    if not match:
        return None
    return {key: value for key, value in match.groupdict().items() if value}


def query_tradingview_start_apps() -> list[str]:
    """AppsFolder IDs of TradingView from ``Get-StartApps`` (Store app: there is no exe path)."""
    if sys.platform != "win32":
        return []
    command = (
        "Get-StartApps | Where-Object { $_.Name -like '*TradingView*' -or $_.AppID -like '*TradingView*' }"
        " | ForEach-Object { $_.AppID }"
    )
    try:
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line.strip() for line in done.stdout.splitlines() if line.strip()]


def tradingview_windows() -> list[WindowRef]:
    return sorted(
        (w for w in list_windows() if w.process == _TRADINGVIEW), key=lambda w: w.area, reverse=True
    )


# --- registration -------------------------------------------------------------------------------------


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    desktop_cfg = env.apps_config.get("desktop") or {}
    sensitive = tuple(str(w).lower() for w in desktop_cfg.get("sensitive_titles") or ())
    start_apps_cache: dict[str, tuple[float, list[str]]] = {}

    def target(window: str) -> WindowRef:
        ref = resolve_window(window)
        if is_sensitive(ref.title, sensitive):
            raise PermissionError(
                "Dieses Fenster sieht sensibel aus (Bank/Login/Passwort) — da bleibt Ace raus."
            )
        return ref

    def _unchanged(ref: WindowRef) -> None:
        if is_sensitive(win32().title(ref.hwnd), sensitive) or win32().pid(ref.hwnd) != ref.pid:
            raise PermissionError("Das Fenster zeigt jetzt etwas anderes — Ace liest dort nichts.")

    def risk_read(args: dict[str, Any]) -> str | None:
        try:
            ref = resolve_window(str(args.get("window", "")))
        except LookupError:
            return None  # nothing to read; the tool reports it
        return "blocked" if is_sensitive(ref.title, sensitive) else None

    @registry.tool(
        domain="desktop", operation="uia_tree", mutating=False, name="uia.tree", risk_for=risk_read
    )
    def tree(window: str, max_depth: int = 8) -> str:
        """Zeigt den Bedienelement-Baum eines Fensters (ControlType, #AutomationId, Name).

        ``window`` = Teil des Titels, Programmname oder ``hwnd:<n>``.
        """
        if not 1 <= max_depth <= 20:
            raise ValueError("max_depth geht von 1 bis 20.")
        ref = target(window)
        lines = control_tree(_uia_window(ref.hwnd), max_depth)
        # collecting the tree takes time: a page that turned sensitive is not returned (R1.06)
        _unchanged(ref)
        text = f"Fenster „{ref.title}“ ({ref.process}, hwnd:{ref.hwnd})\n" + "\n".join(lines)
        return text if len(text) <= TREE_MAX_CHARS else text[:TREE_MAX_CHARS] + "\n… (gekürzt)"

    @registry.tool(
        domain="desktop", operation="uia_read", mutating=False, name="uia.read", risk_for=risk_read
    )
    def read(window: str, automation_id: str) -> str:
        """Liest Wert oder Text eines Elements (per AutomationId) — z. B. das Rechner-Ergebnis."""
        ref = target(window)
        element = _element(ref, automation_id)
        has_value = _has_value(element)  # the pattern only — its value is read AFTER the check (R3.01)
        if _is_password(element) or (has_value and uia_act.password_status(element) is not False):
            # a value whose provider never says "no password" may be one (R1.01, R2.01); a plain text
            # element (the Rechner result) has no value, only its name
            raise PermissionError("Das ist (vielleicht) ein Passwortfeld — das liest Ace nicht.")
        value = _value(element) if has_value else None
        text = value if value else str(element.element_info.name or "")
        # the lookup can take seconds: a page that turned into a bank/login is not read (31.14)
        _unchanged(ref)
        return _normalize_newlines(text)[:READ_MAX_CHARS]

    @registry.tool(
        domain="desktop", operation="tradingview_status", mutating=False, name="uia.tradingview_status"
    )
    def tradingview_status() -> str:
        """Ist TradingView Desktop installiert, läuft es, was zeigt das Chartfenster (Symbol, Kurs)?"""
        cached = start_apps_cache.get("ids")
        if cached is None or time.monotonic() - cached[0] > 600:
            cached = (time.monotonic(), query_tradingview_start_apps())
            start_apps_cache["ids"] = cached
        installed = bool(cached[1])
        windows = tradingview_windows()
        running = bool(windows) or any(_stem(p.pid) == _TRADINGVIEW for p in psutil.process_iter())
        if not installed and not running:
            return (
                "TradingView Desktop ist auf diesem PC nicht installiert. Ace installiert nichts — "
                "bei Bedarf selbst aus dem Microsoft Store holen (oder tradingview-web im Browser)."
            )
        if not running:
            return "TradingView ist installiert, läuft aber gerade nicht."
        if not windows:
            return "TradingView läuft, hat aber gerade kein sichtbares Fenster."
        main = windows[0]
        if is_sensitive(main.title, sensitive):
            return "TradingView läuft (Fenstertitel sieht sensibel aus, wird nicht vorgelesen)."
        parsed = parse_tradingview_title(main.title)
        if not parsed:
            return f"TradingView läuft. Hauptfenster: „{main.title}“ (hwnd:{main.hwnd})."
        detail = f"Symbol {parsed['symbol']}, Kurs {parsed['price']}"
        if parsed.get("change"):
            detail += f" ({parsed['change']})"
        if parsed.get("layout"):
            detail += f", Layout {parsed['layout']}"
        return f"TradingView läuft. {detail} (hwnd:{main.hwnd})."

    @registry.tool(
        domain="window", operation="focus", mutating=True, name="uia.tradingview_focus", idempotent=True
    )
    def tradingview_focus() -> str:
        """Holt das TradingView-Chartfenster nach vorn und wartet, bis es wirklich vorn ist."""
        env.killswitch.ensure_allowed()
        windows = tradingview_windows()
        if not windows:
            raise LookupError("TradingView läuft nicht — erst öffnen (apps.open tradingview).")
        main = windows[0]
        if not bring_to_front(main.hwnd):
            return "TradingView-Fenster angestoßen, Windows hat es aber nicht nach vorn gelassen."
        return "TradingView ist vorn."
