"""Mouse and keyboard (M2b, PLAN §10): Ace clicks and types himself when nothing cleaner works.

Noah's rule (2026-09-22): "Ace soll alles machen können, worum ich ihn bitte, auch wenn das heißt,
er darf auf meinem PC herumklicken." The order of preference stays UIA → Browser/API → screen, so
these tools are the last resort, not the first — but they exist, and they run under the same guard
rails as everything else:

* **Sensitive windows are refused** (bank, login, password manager) — ``blocked``, never "ask".
* **Only allowlisted programs run without asking** (``desktop.allowed_apps``, by process, never by
  title). Anything else needs ``window="hwnd:<n>"``, which turns into a bound approval for exactly
  that window (same rule as ``uia.*``, M2 review).
* **Ace never types passwords**: if the focused control is a password field the call is refused, and
  text that contains one of Noah's own secrets (API keys from the credential manager) is refused too.
* **The target window must really be in front** before a key or click is sent — otherwise the input
  lands in whatever was in front (the classic UI-automation accident).
* **A click must land inside the target window.** A coordinate outside it is refused, so a wrong
  vision answer cannot click Noah's other monitor.
* The kill switch is checked directly before every ``SendInput``, and after the action Ace compares a
  before/after picture: "nichts hat sich sichtbar geändert" is reported, not swallowed.
"""

from __future__ import annotations

import ctypes
import itertools
import re
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from ace_kernel import pc_guard
from ace_kernel.tools import ToolRegistry
from loguru import logger

from . import ToolEnv, input_diag, uia_act
from . import uia as _uia
from .locate import Locator
from .screen import Camera, difference, ensure_dpi_aware, per_monitor_dpi, virtual_screen, window_rect
from .uia import WindowRef

MAX_TEXT_CHARS = 2_000
DIGIT_LIMIT = 12
MAX_CLICKS = 3
MAX_SCROLL = 20
#: Below this share of changed pixels a click is reported as "nothing visibly happened".
CHANGE_EPSILON = 0.0005
NOTHING_CHANGED = " Achtung: auf dem Bildschirm hat sich nichts geändert."
#: After Windows refused input for a program, how long Ace does not try that input kind there again.
BLOCKED_TTL_S = 600.0
_PINNED = re.compile(r"hwnd:\d+", re.I)

_granted: ContextVar[tuple[int, int, frozenset[str]] | None] = ContextVar("ace_task_window", default=None)


_task_stop: ContextVar[Callable[[], str | None] | None] = ContextVar("ace_task_stop", default=None)


@contextmanager
def task_stop(reason: Callable[[], str | None]) -> Iterator[None]:
    """While it runs: ``reason()`` names why the task must stop now (``None`` = go on)."""
    token = _task_stop.set(reason)
    try:
        yield
    finally:
        _task_stop.reset(token)


def _pid_of(hwnd: int) -> int:
    return int(_uia.win32().pid(hwnd) or 0)


@contextmanager
def task_grant(window: str, rules: Iterable[str] = ()) -> Iterator[None]:
    """While a pc.do task runs in THIS context: its ONE bound window (``hwnd:<n>``) needs no 2nd approval."""
    hwnd = int(str(window).split(":", 1)[1]) if _PINNED.fullmatch(str(window)) else 0
    pid = _pid_of(hwnd) if hwnd else 0
    if not pid:
        yield  # not bound to one window (or its program is unknown): nothing is granted
        return
    token = _granted.set((hwnd, pid, frozenset(rules)))
    try:
        yield
    finally:
        _granted.reset(token)


def granted(query: str, ref: Any = None) -> bool:
    grant = _granted.get()
    if grant is None or not _PINNED.fullmatch(query) or grant[0] != int(query.split(":", 1)[1]):
        return False
    return ref is not None and int(getattr(ref, "pid", 0) or 0) == grant[1]


def granted_rules(ref: Any) -> frozenset[str]:
    """The money/account rules the running task approved — only for its own window and program."""
    grant = _granted.get()
    if grant is None or ref is None:
        return frozenset()
    same = int(getattr(ref, "hwnd", 0) or 0) == grant[0] and int(getattr(ref, "pid", 0) or 0) == grant[1]
    return grant[2] if same else frozenset()


_INPUT_MOUSE, _INPUT_KEYBOARD = 0, 1
_MOUSEEVENTF = {
    "move": 0x0001,
    "absolute": 0x8000,
    "virtualdesk": 0x4000,
    "wheel": 0x0800,
    "hwheel": 0x01000,
}
_BUTTONS = {
    "links": (0x0002, 0x0004),  # down, up
    "left": (0x0002, 0x0004),
    "rechts": (0x0008, 0x0010),
    "right": (0x0008, 0x0010),
    "mitte": (0x0020, 0x0040),
    "middle": (0x0020, 0x0040),
}
_KEYEVENTF_KEYUP, _KEYEVENTF_UNICODE = 0x0002, 0x0004
#: Keys that activate the focused control like a click: Enter, Space.
_CONFIRM_KEYS = frozenset({0x0D, 0x20})


def _field_state(ref: WindowRef) -> tuple[str | None, tuple[int, int] | None]:
    """The focused field's text and caret/selection — only when it provably belongs to the bound window."""
    field = uia_act.focused()
    if field is None or not uia_act.owned_by(field, ref.hwnd, int(getattr(ref, "pid", 0) or 0)):
        return None, None
    value = uia_act.field_value(field)
    return value, uia_act.selection_span(field, value)


def _clipboard_text() -> str | None:
    """The text Strg+V would insert; ``None`` when there is none or it cannot be read."""
    from .clipboard import read_text  # noqa: PLC0415 — win32 clipboard, only when Ace pastes

    try:
        return read_text()
    except Exception:  # noqa: BLE001 — clipboard busy/unavailable: unknown
        return None


_F_KEYS = frozenset(range(0x70, 0x7C))
#: Modifier keys: Strg, Alt, Umschalt, Win.
_MODS = frozenset({0x11, 0x12, 0x10, 0x5B})
#: Shortcuts whose effect is known and harmless (copy, select, undo, save, find, tabs, zoom, back/forward,
#: switch/close windows). Every other combination with Strg/Alt/Win is refused: an accelerator may press any
#: button of the window, which no check can see beforehand (Codex 3.23 round 5).
_HARMLESS = frozenset(
    frozenset(combo)
    for combo in (
        (0x11, 0x43), (0x11, 0x41), (0x11, 0x5A), (0x11, 0x59), (0x11, 0x53), (0x11, 0x46), (0x11, 0x4C),
        (0x11, 0x54), (0x11, 0x57), (0x11, 0x09), (0x11, 0x10, 0x09), (0x11, 0x24), (0x11, 0x23),
        (0x11, 0x25), (0x11, 0x27), (0x11, 0x26), (0x11, 0x28), (0x11, 0x30),
        (0x12, 0x09), (0x12, 0x73), (0x12, 0x25), (0x12, 0x27),
    )
)  # fmt: skip


def harmless_combo(codes: list[int]) -> bool:
    """Single keys (typing, Enter, Space, arrows … — each checked on its own) and the known shortcuts only."""
    held = set(codes)
    if frozenset(held) in _HARMLESS:
        return True  # Alt+F4 and the other known shortcuts
    if held & _F_KEYS - {0x71, 0x74, 0x7A}:
        return False  # F12 opens the DevTools, F1/F10 menus … — only F2 (rename), F5 (reload), F11 (full)
    if not held & {0x11, 0x12, 0x5B}:
        return True  # no Strg/Alt/Win: a plain key or Umschalt+key
    return frozenset(held) in _HARMLESS


def _pastes(codes: list[int]) -> bool:
    """Strg+V / Umschalt+Einfg put the clipboard into the field — typing in effect."""
    held = set(codes)
    return {0x11, 0x56} <= held or {0x10, 0x2D} <= held


_VK = {
    "strg": 0x11, "ctrl": 0x11, "control": 0x11,
    "alt": 0x12, "shift": 0x10, "umschalt": 0x10,
    "win": 0x5B, "windows": 0x5B,
    "enter": 0x0D, "eingabe": 0x0D, "return": 0x0D,
    "tab": 0x09, "tabulator": 0x09,
    "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "leertaste": 0x20,
    "backspace": 0x08, "rücktaste": 0x08, "entf": 0x2E, "delete": 0x2E,
    "pos1": 0x24, "home": 0x24, "ende": 0x23, "end": 0x23,
    "bild_auf": 0x21, "pageup": 0x21, "bild_ab": 0x22, "pagedown": 0x22,
    "hoch": 0x26, "up": 0x26, "runter": 0x28, "down": 0x28,
    "links_taste": 0x25, "left": 0x25, "rechts_taste": 0x27, "right": 0x27,
    "einfg": 0x2D, "insert": 0x2D,
}  # fmt: skip
_VK.update({f"f{n}": 0x6F + n for n in range(1, 13)})  # F1..F12
_VK.update({chr(code): code for code in range(ord("A"), ord("Z") + 1)})
_VK.update({chr(code).lower(): code for code in range(ord("A"), ord("Z") + 1)})
_VK.update({str(digit): ord(str(digit)) for digit in range(10)})


class InputError(RuntimeError):
    """Message is German and goes to Noah as is."""


class MovedError(InputError):
    """The target moved between finding and acting — raised before anything was triggered."""


MOVED_RETRY_S = 0.5


# --- win32 SendInput -----------------------------------------------------------------------------


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = (
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    )


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = (
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    )


class _INPUTUNION(ctypes.Union):
    _fields_ = (("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT))


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = (("type", wintypes.DWORD), ("u", _INPUTUNION))


class InputRefused(InputError):
    """Windows took fewer events than sent. Carries the counts for the diagnosis (never typed content)."""

    def __init__(self, requested: int, sent: int, kinds: str, error: int) -> None:
        super().__init__(f"Windows hat die Eingabe abgelehnt ({sent}/{requested}, Fehler {error}).")
        self.requested, self.sent, self.kinds, self.error = requested, sent, kinds, error


def _user32() -> Any:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    return user32


def _kinds(events: list[_INPUT]) -> str:
    mouse = sum(1 for e in events if e.type == _INPUT_MOUSE)
    return f"{mouse} Maus, {len(events) - mouse} Tastatur"


def _still_held(events: list[_INPUT]) -> list[_INPUT]:
    """Keys/buttons pressed by the delivered part whose release was NOT delivered — to be let go again, so a
    half-taken sequence never leaves Strg or the left button held down (Codex review 2026-09-25)."""
    keys: dict[tuple[int, int], _INPUT] = {}
    buttons: dict[int, int] = {}
    ups = {down: up for down, up in _BUTTONS.values()}
    for event in events:
        if event.type == _INPUT_KEYBOARD:
            ident = (int(event.ki.wVk), int(event.ki.wScan))
            flags = int(event.ki.dwFlags)
            if flags & _KEYEVENTF_KEYUP:
                keys.pop(ident, None)
            else:
                keys[ident] = _key(
                    vk=ident[0], scan=ident[1], flags=(flags & _KEYEVENTF_UNICODE) | _KEYEVENTF_KEYUP
                )
        else:
            flags = int(event.mi.dwFlags)
            for down, up in ups.items():
                if flags & down:
                    buttons[down] = up
                if flags & up:
                    buttons.pop(down, None)
    return list(keys.values()) + [_mouse(up) for up in buttons.values()]


#: Modifier keys read physically before every SendInput: Umschalt, Strg, Alt, linke + rechte Win-Taste.
_HELD_CHECK = (0x10, 0x11, 0x12, 0x5B, 0x5C)


def _send(events: list[_INPUT]) -> None:
    if sys.platform != "win32":
        raise InputError("Maus und Tastatur steuert Ace nur unter Windows.")
    if not events:
        return
    user32 = _user32()
    if any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in _HELD_CHECK):
        raise InputError("Gerade ist Strg, Alt, Win oder Umschalt gedrückt — lass los, dann nochmal.")
    array = (_INPUT * len(events))(*events)
    ctypes.set_last_error(0)  # SendInput does not always set it: a stale value would mislead the diagnosis
    sent = int(user32.SendInput(len(events), ctypes.byref(array), ctypes.sizeof(_INPUT)))
    error = ctypes.get_last_error()
    if sent == len(events):
        return
    release = _still_held(events[:sent])
    if release:  # never replay the rest — only let go of what is held (best effort, may be refused too)
        rel = (_INPUT * len(release))(*release)
        user32.SendInput(len(release), ctypes.byref(rel), ctypes.sizeof(_INPUT))
    raise InputRefused(len(events), sent, _kinds(events), error)


def normalize(x: int, y: int, screen: tuple[int, int, int, int] | None = None) -> tuple[int, int]:
    """Screen coordinate → the 0…65535 grid SendInput wants (over the whole virtual desktop)."""
    left, top, right, bottom = screen or virtual_screen()
    width, height = max(1, right - left - 1), max(1, bottom - top - 1)
    return (round((x - left) * 65535 / width), round((y - top) * 65535 / height))


def _mouse(flags: int, x: int = 0, y: int = 0, data: int = 0) -> _INPUT:
    event = _INPUT()
    event.type = _INPUT_MOUSE
    event.mi = _MOUSEINPUT(dx=x, dy=y, mouseData=data & 0xFFFFFFFF, dwFlags=flags, time=0, dwExtraInfo=None)
    return event


def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> _INPUT:
    event = _INPUT()
    event.type = _INPUT_KEYBOARD
    event.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=None)
    return event


def move_events(x: int, y: int) -> list[_INPUT]:
    nx, ny = normalize(x, y)
    return [_mouse(_MOUSEEVENTF["move"] | _MOUSEEVENTF["absolute"] | _MOUSEEVENTF["virtualdesk"], nx, ny)]


def click_events(x: int, y: int, button: str, clicks: int) -> list[_INPUT]:
    down, up = _BUTTONS[button]
    events = move_events(x, y)
    for _ in range(clicks):
        events += [_mouse(down), _mouse(up)]
    return events


def _utf16_units(char: str) -> list[int]:
    """UTF-16 code units of one character — an emoji needs two ``KEYEVENTF_UNICODE`` events."""
    data = char.encode("utf-16-le")
    return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]


def text_events(text: str) -> list[_INPUT]:
    """Unicode typing — layout independent, so „ö“ and „@“ arrive on a German keyboard as well."""
    events: list[_INPUT] = []
    for char in text:
        for unit in _utf16_units(char):
            events.append(_key(scan=unit, flags=_KEYEVENTF_UNICODE))
            events.append(_key(scan=unit, flags=_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP))
    return events


def parse_keys(combo: str) -> list[int]:
    """„strg+s“ → [VK_CONTROL, VK_S]. Unknown names are an error, never silently dropped."""
    parts = [part.strip().lower() for part in str(combo or "").replace(" ", "+").split("+") if part.strip()]
    if not parts:
        raise InputError("Keine Taste angegeben.")
    if len(parts) > 4:
        raise InputError("Höchstens vier Tasten gleichzeitig.")
    codes = []
    for part in parts:
        if part not in _VK:
            raise InputError(f"Taste „{part}“ kenne ich nicht.")
        codes.append(_VK[part])
    # modifiers always go down first: "1+shift" must be sent as the "!" it is checked as (Codex 3.23 round 14)
    return sorted(codes, key=lambda code: code not in (0x10, 0x11, 0x12, 0x5B))


_MODIFIERS = {0x11, 0x12, 0x5B}  # ctrl, alt, win — shift alone still types
_TEXT_FREE = {0x0D, 0x09, 0x1B, 0x08, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x26, 0x28, 0x25, 0x27}


def produces_text(codes: list[int]) -> bool:
    """Would this combo put characters into the focused field? Paste (strg+v, shift+einfg) does, and so do
    printable keys without ctrl/alt/win — "drück v" twelve times types a password as surely as input.type
    does (Codex review 2026-09-24)."""
    held = set(codes)
    if 0x56 in held and 0x11 in held:  # strg+v
        return True
    if 0x2D in held and 0x10 in held:  # shift+einfg
        return True
    printable = any(
        code not in _TEXT_FREE and code not in (0x10, 0x11, 0x12, 0x5B) and not 0x70 <= code <= 0x7B
        for code in held
    )
    if 0x11 in held and 0x12 in held and 0x5B not in held and printable:
        return True
    if held & _MODIFIERS:
        return False
    return any(code not in _TEXT_FREE and code != 0x10 and not 0x70 <= code <= 0x7B for code in held)


_SHIFTED_DIGITS = '=!"§$%&/()'
#: Stands for what an OEM key or AltGr may put in: every character the typed-text rules look at (number
#: separators, the colon of "javascript:", dots and slashes of file names, quotes/parens before a scheme) —
#: and a digit: such a key may type "²", which counts towards the digit limit (Codex 3.23 round 19).
_SOME_SYMBOL = " -:.\"'(/\\1"


def key_texts(codes: list[int]) -> list[str]:
    """What a combo may type into a field, as candidates (Codex 3.23 round 8): the target's keyboard layout
    decides, not Noah's — so a number key is its digit AND its German shifted symbol whether or not Umschalt
    is held (a French layout types "1" with Umschalt, round 20), a letter both cases, an OEM key each of
    ``_SOME_SYMBOL``."""
    altgr = {0x11, 0x12} <= set(codes)
    keys: list[str] = []
    for code in codes:
        if code in _TEXT_FREE or code in (0x10, 0x11, 0x12, 0x5B) or 0x70 <= code <= 0x7B:
            continue
        if altgr:
            keys.append(_SOME_SYMBOL)
        elif 0x30 <= code <= 0x39:
            keys.append(chr(code) + _SHIFTED_DIGITS[code - 0x30])
        elif 0x60 <= code <= 0x69:  # number pad
            keys.append(chr(code - 0x30))
        elif 0x41 <= code <= 0x5A:
            keys.append(chr(code) + chr(code).lower())
        elif code == 0x20:
            keys.append(" ")
        else:
            keys.append(_SOME_SYMBOL)
    return ["".join(chars) for chars in itertools.product(*keys)] if keys else []


def combo_events(codes: list[int]) -> list[_INPUT]:
    return [_key(vk=code) for code in codes] + [
        _key(vk=code, flags=_KEYEVENTF_KEYUP) for code in reversed(codes)
    ]


def scroll_events(x: int, y: int, direction: str, amount: int) -> list[_INPUT]:
    where = str(direction or "").strip().lower()
    steps = {"hoch": 1, "up": 1, "runter": -1, "down": -1, "links": 0, "rechts": 0}
    if where not in steps:
        raise InputError("Richtung: hoch, runter, links oder rechts.")
    horizontal = where in ("links", "rechts")
    delta = 120 * amount * (steps[where] if not horizontal else (-1 if where == "links" else 1))
    flag = _MOUSEEVENTF["hwheel" if horizontal else "wheel"]
    return move_events(x, y) + [_mouse(flag, data=delta & 0xFFFFFFFF)]


# --- password guard ------------------------------------------------------------------------------

_ES_PASSWORD = 0x0020
_GWL_STYLE = -16


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    )


def focused_is_password() -> bool | None:
    """Is the control with the keyboard focus a password field? ``None`` = could not be determined.

    UIA is asked first (works in modern and web-hosted apps), then the classic ``ES_PASSWORD`` style.
    Undetermined does NOT block typing on its own — the allowlist and the sensitive-title rule already
    keep Ace out of login windows — but the caller logs it.
    """
    if sys.platform != "win32":
        return None
    try:
        from pywinauto.uia_defines import IUIA  # noqa: PLC0415 — expensive import, only on demand

        element = IUIA().iuia.GetFocusedElement()
        value = element.GetCurrentPropertyValueEx(30019, True)  # UIA_IsPasswordPropertyId
        if isinstance(value, bool):
            return value
    except Exception:  # noqa: BLE001 — no COM, no focus, pywinauto changed: fall through
        pass
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if not user32.GetGUIThreadInfo(0, ctypes.byref(info)) or not info.hwndFocus:
            return None
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(info.hwndFocus, name, 64)
        if name.value.casefold() != "edit" and not name.value.casefold().startswith("richedit"):
            # a host window (browser, custom control) carries no ES_PASSWORD even around a password field:
            # its missing style proves nothing (Codex 31.03)
            return None
        style = user32.GetWindowLongW(info.hwndFocus, _GWL_STYLE)
        return bool(style & _ES_PASSWORD)
    except OSError:
        return None


def focused_control() -> tuple[int, ...] | None:
    """An identity of the control with the keyboard focus (UIA runtime id, else the focus HWND); ``None`` =
    unknown. Typing only goes out when it is still the control the password check looked at."""
    if sys.platform != "win32":
        return None
    try:
        from pywinauto.uia_defines import IUIA  # noqa: PLC0415 — expensive import, only on demand

        runtime = IUIA().iuia.GetFocusedElement().GetRuntimeId()
        if runtime:
            return tuple(int(part) for part in runtime)
    except Exception:  # noqa: BLE001 — no COM, no focus: fall through to the classic handle
        pass
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if user32.GetGUIThreadInfo(0, ctypes.byref(info)) and info.hwndFocus:
            return (int(info.hwndFocus),)
    except OSError:
        pass
    return None


def looks_like_secret(text: str, secrets: Iterable[str]) -> bool:
    """Does the text contain one of Noah's own keys/tokens? Then it is not typed anywhere."""
    if not text:
        return False
    return any(secret and len(secret) >= 8 and secret in text for secret in secrets)


# --- guarded target ------------------------------------------------------------------------------


def _closed(rule: str) -> str:
    return "blocked"  # no policy wired in: every money/account rule counts as never


@dataclass(frozen=True)
class Guard:
    """The window rules from ``config/apps.yaml`` (same source as ``uia.*``), plus what ``policy.yaml`` says
    about the money/account rules a step points at (``rule``: rule → auto|ask|blocked)."""

    sensitive: tuple[str, ...]
    allowed: tuple[str, ...]
    settle_s: float = 0.25
    rule: Callable[[str], str] = _closed

    def risk(self, args: dict[str, Any]) -> str | None:
        query = str(args.get("window", "")).strip()
        named = named_rules(args)
        # what the step itself names counts even before the window is known: blocked never runs, and an
        # account-security or purchase step needs an approval that says so (the card shows this rule)
        found = pc_guard.verdict(named, self.rule)
        if found is not None and found[0] == "blocked":
            return f"rule:{found[1]}"
        if not query:
            return f"rule:{found[1]}" if found else None  # foreground window: checked at execution
        try:
            ref = _uia.resolve_window(query)
        except LookupError:
            return "ask"
        if _uia.is_sensitive(ref.title, self.sensitive):
            return "blocked"
        approved = granted_rules(ref) if granted(query, ref) else frozenset()
        found = pc_guard.verdict(named, self.rule, approved=approved)
        place = pc_guard.verdict(_uia.place_rules(ref, ref.title), self.rule, approved=approved | named)
        if place is not None:
            return "blocked" if place[0] == "ask" else f"rule:{place[1]}"
        if found is not None:
            return f"rule:{found[1]}"
        if _uia.is_allowed_process(ref.process, self.allowed) or granted(query, ref):
            return None
        return "ask" if _PINNED.fullmatch(query) else "blocked"

    def check(
        self,
        ref: WindowRef,
        approved: Iterable[str],
        *texts: str,
        title: str | None = None,
        typed: str = "",
        context: Iterable[str] | None = (),
        fields: Iterable[str] = (),
        confirming: bool | None = None,
        activating: bool = False,
    ) -> None:
        """Execution time: the live title (+ Explorer's folder), the control really hit, the dialog around it
        and the text really typed against the money/account rules — blocked never, ask only when the call or
        its task named it."""
        allowed = _uia.is_allowed_process(ref.process, self.allowed)
        if context is None:
            if not allowed:
                raise PermissionError(
                    f"Ich kann nicht lesen, was in „{ref.title}“ um das Element herum steht — dort klicke "
                    "und tippe ich nicht. Mach das bitte selbst."
                )
            context = ()
        if getattr(context, "complete", True) is False and not allowed:
            # more around the control than Ace reads (Codex 3.23 rounds 8+13): what it means — a plain "OK",
            # an "Aktiviert" switch under an MFA heading — may sit in the unread part: unknown = refused
            raise PermissionError(
                f"Um das Element in „{ref.title}“ herum steht mehr, als ich lesen kann — dort klicke und "
                "tippe ich nicht. Mach das bitte selbst."
            )
        context = list(context)
        submitting = confirming is True  # Enter: the whole form is submitted, whatever has the focus
        if confirming is None:  # Enter submits whatever the form is: the caller says so (Codex 3.23 round 3)
            confirming = bool(texts) and pc_guard.is_confirm(*texts)
        if activating_paste(texts):
            # the clipboard would go in without input.type's checks (password field, 12 digits, keys) — Strg+V
            # through input.key reads it and types it checked (Codex 31.08)
            raise PermissionError(
                "„Einfügen“ klicke ich nicht — sag „drück Strg+V“, dann prüfe ich vorher, was eingefügt wird."
            )
        live = (
            _uia.place_rules(ref, ref.title if title is None else title)
            | pc_guard.action_rules(*texts)
            # a plain "Weiter"/"Bestätigen" takes its meaning from the dialog — purchases included
            | pc_guard.context_rules(*context, confirming=confirming)
            # "Account" heading + "Delete" button in two controls (Codex 3.23 round 3)
            | ({"account.delete"} if pc_guard.destructive_in_account(texts, context) else set())
            | pc_guard.typed_rules(typed)
            # Ace's own files: typed ("link.json" in Save-as), named or in the dialog ("… ersetzen?")
            | ({"ace.self"} if _uia.touches_ace(typed, *texts, *context) else set())
            | pc_guard.field_rules(*fields)
            # an amount AND a recipient around it: only leaving the form is allowed (Codex 3.23 round 4)
            | ({"payment.transfer"} if pc_guard.money_form(texts, [*context, *fields]) else set())
            # Explorer's address bar runs what is typed into it
            | ({"shell.via_input"} if _uia.command_field(ref, [*texts, *fields]) else set())
            # starting a program/script ("setup.exe", "Ausführen") — and in Explorer every double-click/Enter
            # on an item, whose hidden extension may be ".cmd" (Codex 3.23 round 5)
            | (
                {"shell.via_input"}
                if pc_guard.launches(*texts) or (activating and _uia.is_explorer(ref))
                else set()
            )
            # "javascript:…" into an address bar runs code; DevTools/consoles are command surfaces (round 6)
            | ({"shell.via_input"} if pc_guard.runs_code(typed) else set())
            | ({"shell.via_input"} if pc_guard.devtools(*texts, *context) else set())  # also docked (round 7)
            # an order ticket's Buy/Sell/Submit — or Enter in any of its fields — is a live order (rounds 6+7)
            | ({"trading.live"} if pc_guard.order_ticket(texts, context, submitting=submitting) else set())
        )
        found = pc_guard.verdict(live, self.rule, approved=set(approved) | granted_rules(ref))
        if found is not None:
            raise PermissionError(pc_guard.refusal(*found))


#: "Einfügen …" as the FIRST word (its variants) or "paste" anywhere; "Bild einfügen" (= insert) is no paste.
_PASTE = re.compile(r"((inhalte|als text|nur text|unformatiert)\s+)?einfügen\b.*|.*\bpaste\b.*", re.I)


def activating_paste(names: Iterable[str]) -> bool:
    """A control named exactly like the paste command ("Einfügen", "Einfügen (Strg+V)", "Paste")."""
    for name in names:
        plain = re.sub(r"\s*\(.*?\)\s*$|\s*(strg|ctrl)\s*\+\s*v\s*$|&", "", str(name), flags=re.I).strip()
        if _PASTE.fullmatch(plain):
            return True
    return False


def named_rules(args: dict[str, Any]) -> frozenset[str]:
    """The money/account rules the call's own arguments name — what Noah reads on an approval card."""
    return frozenset(
        pc_guard.action_rules(str(args.get("what") or ""), str(args.get("window") or ""))
        | pc_guard.typed_rules(str(args.get("text") or ""))
    )


def foreground_hwnd() -> int:
    return int(_uia.win32().user32.GetForegroundWindow() or 0)


def window_at(x: int, y: int) -> int:
    """The top-level window that would receive a click at (x, y) — what is REALLY there."""
    user32 = _uia.win32().user32
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
    user32.GetAncestor.restype = wintypes.HWND
    hit = user32.WindowFromPoint(wintypes.POINT(x, y))
    return int(user32.GetAncestor(hit, 2) or 0) if hit else 0  # GA_ROOT


def current_title(hwnd: int) -> str:
    return _uia.win32().title(hwnd)


def dispatch_check(
    ref: WindowRef,
    sensitive: tuple[str, ...],
    *,
    point: tuple[int, int] | None,
    text: bool,
    rect: tuple[int, int, int, int] | None = None,
    final: Callable[[str], None] | None = None,
    events: list[_INPUT] | None = None,
) -> None:
    """The last look right before ``SendInput`` (Codex review 2026-09-24, critical): a screenshot and a
    model answer take seconds, and Noah may have switched windows in between. Input only goes out when the
    target is STILL in front, STILL harmless, the click point really belongs to it, and — for anything that
    types — the focused field is certainly no password field (unknown counts as "maybe": refused)."""
    keys = any(event.type == _INPUT_KEYBOARD for event in events or ())
    control = focused_control() if text or keys else None
    if text and (control is None or focused_is_password() is not False):
        raise PermissionError(
            "Ich kann nicht sicher sagen, dass das kein Passwortfeld ist — Ace tippt dort nichts."
        )
    title = current_title(ref.hwnd)
    if _uia.is_sensitive(title, sensitive):
        raise PermissionError("Das Fenster zeigt jetzt etwas Sensibles — da tippt und klickt Ace nicht.")
    if final is not None:
        final(title)  # the money/account rules on the title as it is NOW (the page may have changed)
    if point is not None:
        if not per_monitor_dpi():
            raise InputError(
                "Die Bildschirm-Skalierung ist unklar — Ace klickt nicht, um nicht daneben zu liegen."
            )
        if window_at(*point) != ref.hwnd:
            raise InputError(f"Am Punkt {point} liegt gerade ein anderes Fenster — nichts geklickt.")
    # the geometry the click point was measured in, and the control the password check looked at, must
    # still be the same right now — a move or a focus jump inside the SAME window is caught too (Codex)
    if rect is not None and window_rect(ref.hwnd) != rect:
        raise InputError(f"„{ref.title}“ hat sich bewegt — nichts geklickt.")
    if (text or keys) and focused_control() != control:
        raise PermissionError("Der Fokus ist gerade in ein anderes Feld gesprungen — Ace tippt nichts.")
    if foreground_hwnd() != ref.hwnd:
        raise InputError(f"„{ref.title}“ ist nicht mehr vorne — nichts gesendet.")


def _category(events: list[_INPUT]) -> str:
    return "Maus" if any(event.type == _INPUT_MOUSE for event in events) else "Tastatur"


def diagnose(ref: WindowRef, refused: InputRefused) -> str:
    """Measure (read-only) why Windows refused the input, log the evidence, and say it to Noah carefully."""
    try:
        evidence = input_diag.collect(
            target_title=ref.title,
            target_pid=int(getattr(ref, "pid", 0) or 0),
            foreground=foreground_hwnd(),
            requested=refused.requested,
            sent=refused.sent,
            kinds=refused.kinds,
            error=refused.error,
        )
    except Exception as exc:  # noqa: BLE001 — the diagnosis must never hide the refusal itself
        logger.warning(f"Eingabe abgelehnt ({refused}), Diagnose fehlgeschlagen: {exc}")
        return f"{refused} Die Ursache konnte ich nicht messen."
    logger.warning(f"Eingabe abgelehnt — Befund: {evidence}")
    return input_diag.explain(evidence)


def foreground_window() -> WindowRef:
    """The window Noah is working in — used when he says „klick auf Speichern“ without naming one."""
    hwnd = foreground_hwnd()  # one place reads the foreground (the tests' fake desk replaces exactly this)
    if not hwnd:
        raise InputError("Gerade ist kein Fenster im Vordergrund.")
    return _uia.resolve_window(f"hwnd:{hwnd}")


class Hands:
    """Executes single input steps against one window, with every guard rail in one place."""

    def __init__(self, guard: Guard, camera: Camera, killswitch: Any, secrets: Callable[[], Any]) -> None:
        self._guard = guard
        self._camera = camera
        self._kill = killswitch
        self._secrets = secrets
        #: (program, "Maus"|"Tastatur") → until when Windows is known to refuse that input — the program, not
        #: its process id: a restarted program is refused the same way (Codex 31.19)
        self._blocked: dict[tuple[str, str], float] = {}

    # -- target -------------------------------------------------------------------------------

    def _go(self) -> None:
        """Not-Aus, and the running task's own stop/budget (Codex 31.17/31.18)."""
        self._kill.ensure_allowed()
        check = _task_stop.get()
        reason = check() if check is not None else None
        if reason:
            raise InputError(f"{reason} — nichts mehr gesendet.")

    def target(self, window: str) -> WindowRef:
        """Resolve + re-check at execution time (the window may have changed since the policy decided)."""
        query = str(window or "").strip()
        ref = foreground_window() if not query else _uia.resolve_window(query)
        grant = _granted.get()
        if grant is not None and int(getattr(ref, "hwnd", 0) or 0) == grant[0] and ref.pid != grant[1]:
            raise InputError("Hinter dem Fenster steckt jetzt ein anderes Programm — ich höre auf.")  # R1.05
        if _uia.is_sensitive(ref.title, self._guard.sensitive):
            raise PermissionError(
                "Dieses Fenster sieht sensibel aus (Bank/Login/Passwort) — da tippt und klickt Ace nicht."
            )
        pinned = bool(query and _PINNED.fullmatch(query))
        if not pinned and not _uia.is_allowed_process(ref.process, self._guard.allowed):
            raise PermissionError(
                f"„{ref.process or ref.title}“ steht nicht auf der Freigabeliste — Fenster als "
                f"hwnd:{ref.hwnd} angeben, dann frage ich vorher nach."
            )
        return ref

    def front(self, ref: WindowRef) -> WindowRef:
        """In front and confirmed — otherwise the next click lands in another program."""
        self._go()  # a stopped/expired task changes nothing on the screen any more (Codex r1 R1.08)
        if not _uia.bring_to_front(ref.hwnd):
            raise InputError(f"„{ref.title}“ ließ sich nicht in den Vordergrund holen — nichts gesendet.")
        return ref

    def _readable(self, ref: WindowRef, names: Iterable[str]) -> None:
        """Fail-closed (Codex 3.23 round 1): outside Noah's allowlisted programs Ace only clicks what Windows
        can name — an unnamed spot could be the "Bestätigen" of anything."""
        if any(str(name).strip() for name in names):
            return
        if _uia.is_allowed_process(ref.process, self._guard.allowed):
            return
        raise PermissionError(
            f"Ich kann nicht erkennen, worauf ich in „{ref.title}“ klicken würde — dort klicke ich nur auf "
            "Bedienelemente, die Windows benennt. Mach das bitte selbst."
        )

    def _after_edit(
        self,
        ref: WindowRef,
        state: tuple[str | None, tuple[int, int] | None],
        inserts: Iterable[str],
        delete: str = "",
    ) -> str:
        """What the field holds now and every text it can hold after the edit, one per line — for the typed
        text rules (Codex 3.23 round 8: caret, selection and Rücktaste/Entf count, not only appending)."""
        value, span = state
        inserts = list(inserts)
        allowed = _uia.is_allowed_process(ref.process, self._guard.allowed)
        digits = sum(ch.isdigit() for ch in value or "") + max(
            (sum(ch.isdigit() for ch in t) for t in inserts), default=0
        )
        if not allowed and digits >= DIGIT_LIMIT:
            raise PermissionError(
                f"In dem Feld in „{ref.title}“ stünden {DIGIT_LIMIT} oder mehr Ziffern — dort tippe ich "
                "außerhalb deiner freigegebenen Programme nicht. Gib das bitte selbst ein."
            )
        # a field that drops what it does not accept ("x" in a number field) types only the digits — or the
        # letters and digits — and its caret moves only for those (Codex 3.23 rounds 15+16)
        kept = {form for text in inserts for form in (re.sub(r"\D", "", text), re.sub(r"[\W_]", "", text))}
        inserts += sorted(form for form in kept if form and form not in inserts)
        results = pc_guard.edit_results(value, inserts, span, delete)
        if results is None and value is None and allowed:
            results = inserts or [""]
        if results is None:
            raise PermissionError(
                f"Ich kann nicht sicher sehen, was danach in dem Feld in „{ref.title}“ steht (Inhalt oder "
                "Cursor nicht lesbar) — so tippe ich dort nichts. Mach das bitte selbst."
            )
        # ... and what was already in the field is filtered the same way (round 15)
        filtered = [
            form for text in results for form in (re.sub(r"\D", "", text), re.sub(r"[\W_]", "", text))
        ]
        return "\n".join([value or "", *results, *filtered])

    def _inside(self, ref: WindowRef, x: int, y: int) -> None:
        left, top, right, bottom = window_rect(ref.hwnd)
        if not (left <= x < right and top <= y < bottom):
            raise InputError(
                f"Der Punkt ({x}, {y}) liegt außerhalb von „{ref.title}“ — dort klickt Ace nicht."
            )

    # -- actions ------------------------------------------------------------------------------

    def _perform(
        self,
        ref: WindowRef,
        events: list[_INPUT],
        verify: bool,
        *,
        point: tuple[int, int] | None = None,
        text: bool = False,
        rect: tuple[int, int, int, int] | None = None,
        final: Callable[[str], None] | None = None,
    ) -> str:
        """Kill switch → picture before → kill switch + last look → send → settle → picture after."""
        key = (str(getattr(ref, "process", "") or "").casefold(), _category(events))
        if self._blocked.get(key, 0.0) > time.monotonic():
            raise InputError(
                f"Windows nimmt für „{ref.title}“ gerade keine {key[1]}-Eingaben von Ace an "
                "(eben gemessen) — ich versuche es nicht blind nochmal."
            )
        ensure_dpi_aware()
        self._go()
        before = self._camera.window(ref) if verify else None
        self._go()  # the capture takes ~100 ms; check again right before SendInput
        dispatch_check(
            ref, self._guard.sensitive, point=point, text=text, rect=rect, final=final, events=events
        )
        self._go()  # the last look can take a moment too — a stop in it still wins
        try:
            _send(events)
        except InputRefused as refused:
            # remembered per program + input kind for a while, never globally (Codex): the next steps of the
            # task go through UIA instead of failing the same way again
            self._blocked[key] = time.monotonic() + BLOCKED_TTL_S
            raise InputError(diagnose(ref, refused)) from None
        time.sleep(self._guard.settle_s)
        if before is None:
            return ""
        try:
            after = self._camera.window(ref)
            changed = difference(before.path, after.path)
        except Exception as exc:  # noqa: BLE001 — window closed by the action: that IS a change
            logger.debug(f"Verifikation ohne Bild: {exc}")
            return ""
        return "" if changed > CHANGE_EPSILON else NOTHING_CHANGED

    def click(self, window: str, x: int, y: int, button: str = "links", clicks: int = 1) -> str:
        if button.lower() not in _BUTTONS:
            raise InputError("Taste: links, rechts oder mitte.")
        if not 1 <= clicks <= MAX_CLICKS:
            raise InputError(f"Zwischen 1 und {MAX_CLICKS} Klicks.")
        ref = self.front(self.target(window))
        where = window_rect(ref.hwnd)
        self._inside(ref, x, y)
        approved = named_rules({"window": window})

        def final(title: str) -> None:
            # what really sits under the point and the dialog around it (a coordinate names nothing itself)
            hit = uia_act.names_at(x, y)
            self._readable(ref, hit)
            self._guard.check(
                ref, approved, *hit, title=title, context=uia_act.context_at(x, y), activating=clicks > 1
            )

        final(ref.title)
        note = self._perform(
            ref,
            click_events(x, y, button.lower(), clicks),
            verify=True,
            point=(x, y),
            rect=where,
            final=final,
        )
        what = "Doppelklick" if clicks == 2 else "Klick"
        return f"{what} auf ({x}, {y}) in „{ref.title}“.{note}"

    def click_on(self, locator: Locator, window: str, what: str) -> str:
        try:
            return self._click_on_once(locator, window, what)
        except MovedError:
            # nothing was triggered yet: wait for the window to settle, then find and check everything anew
            time.sleep(MOVED_RETRY_S)
            return self._click_on_once(locator, window, what)

    def _click_on_once(self, locator: Locator, window: str, what: str) -> str:
        ref = self.front(self.target(window))
        where = window_rect(ref.hwnd)
        found = locator.find(ref, what)
        self._inside(ref, *found.point)
        self.front(ref)  # the locator may have taken seconds (vision) — bring it back before the last look
        if window_rect(ref.hwnd) != where:
            raise MovedError(f"„{ref.title}“ hat sich bewegt, während ich gesucht habe — bitte nochmal.")
        candidate = getattr(found, "candidate", None)
        approved = named_rules({"window": window, "what": what})
        names = (
            str(getattr(found, "label", "") or ""),
            str(getattr(candidate, "name", "") or ""),
            str(getattr(candidate, "automation_id", "") or ""),
        )

        element = getattr(candidate, "element", None)
        action = uia_act.click_action(element)

        def final(title: str) -> None:
            hit = [*names[1:], *uia_act.names_at(*found.point)]  # the vision label is only the model's words
            self._readable(ref, hit)
            context = uia_act.context_of(element) if element is not None else uia_act.context_at(*found.point)
            self._guard.check(
                ref, approved, *names, *hit, title=title, context=context, activating=action == "invoke"
            )

        final(current_title(ref.hwnd))
        if action is not None:
            note = self._perform_uia(ref, element, action, point=found.point, rect=where, final=final)
            return (
                f"Geklickt: {found.describe()} in „{ref.title}“ (Bedienhilfe: {uia_act.VERBS[action]}).{note}"
            )
        note = self._perform(
            ref,
            click_events(*found.point, "links", 1),
            verify=True,
            point=found.point,
            rect=where,
            final=final,
        )
        return f"Geklickt: {found.describe()} in „{ref.title}“.{note}"

    def _perform_uia(
        self,
        ref: WindowRef,
        element: Any,
        action: str,
        *,
        point: tuple[int, int],
        rect: tuple[int, int, int, int],
        final: Callable[[str], None] | None = None,
    ) -> str:
        """The mouse path's guard rails, for a UIA pattern: UIA can reach hidden, covered and foreign
        elements, so the element must provably belong to the bound window, be visible at the very point the
        mouse would have clicked, and that point must not be covered — plus kill switch and foreground right
        before."""
        ensure_dpi_aware()
        self._go()
        before = self._camera.window(ref)
        self._go()
        state_before = uia_act.state(element, action)  # first: no slow read after the checks (R1.04, R2.02)
        if not uia_act.owned_by(element, ref.hwnd, int(getattr(ref, "pid", 0) or 0)):
            raise PermissionError(f"Das Element gehört nicht sicher zu „{ref.title}“ — Ace bedient es nicht.")
        centre = uia_act.reachable(element)
        if centre is None:
            raise InputError("Das Element ist gerade nicht sichtbar oder deaktiviert — nichts ausgelöst.")
        if centre != point:
            raise MovedError("Das Element hat sich verschoben, während ich gesucht habe — bitte nochmal.")
        if not uia_act.hit_is(element, *point):
            # same window, but a dialog inside the page lies over the button (Codex 31.06)
            raise InputError("Über dem Element liegt gerade etwas anderes — nichts ausgelöst.")
        dispatch_check(ref, self._guard.sensitive, point=point, text=False, rect=rect, final=final)
        self._go()
        try:
            uia_act.perform(element, action)
        except uia_act.UiaError as exc:
            raise InputError(str(exc)) from None
        time.sleep(self._guard.settle_s)
        if uia_act.reached(action, state_before, uia_act.state(element, action)) is False:
            return " Achtung: das Element hat nicht reagiert."
        try:
            changed = difference(before.path, self._camera.window(ref).path)
        except Exception as exc:  # noqa: BLE001 — window closed/turned sensitive by the action
            logger.debug(f"Verifikation ohne Bild: {exc}")
            return ""
        return "" if changed > CHANGE_EPSILON else NOTHING_CHANGED

    def type_text(self, window: str, text: str) -> str:
        if not text:
            raise InputError("Kein Text angegeben.")
        if len(text) > MAX_TEXT_CHARS:
            raise InputError(f"Text zu lang (max. {MAX_TEXT_CHARS} Zeichen).")
        if looks_like_secret(text, self._secrets()):
            raise PermissionError("In diesem Text steht ein Schlüssel von dir — den tippt Ace nirgends.")
        ref = self.front(self.target(window))
        approved = named_rules({"window": window})

        def final(title: str) -> None:
            # a card number or IBAN is never typed, whatever was approved; nor anything into a field (or a
            # form) that asks for a code, a card part or a password — and outside the allowlisted programs
            # only into a field Windows can name (Codex 3.23 round 1)
            names = uia_act.focused_names(ref)
            self._readable(ref, names)
            context = uia_act.focused_context(ref)
            # the field's RESULTING value counts: "java" + "script:…" typed in two calls (Codex round 7), at
            # the caret or over the selection (round 8)
            typed = self._after_edit(ref, _field_state(ref), [text])
            if looks_like_secret(typed, self._secrets()):  # half a key now, half before (Codex 31.04)
                raise PermissionError(
                    "In dem Feld stünde dann ein Schlüssel von dir — den tippt Ace nirgends."
                )
            self._guard.check(
                ref,
                approved,
                title=title,
                typed=typed,
                context=context,
                fields=[*names, *(context or [])],
            )

        final(ref.title)
        if focused_is_password():
            raise PermissionError("Das aktive Feld ist ein Passwortfeld — Ace tippt nie Passwörter.")
        field = uia_act.focused()
        if field is not None and uia_act.owned_by(field, ref.hwnd, int(getattr(ref, "pid", 0) or 0)):
            if uia_act.looks_like_credentials(field):
                raise PermissionError(
                    "Das Feld sieht nach Zugangsdaten aus (Passwort/PIN/Code) — Ace tippt dort nichts."
                )
            if uia_act.password_status(field) is False and uia_act.empty_writable(field):
                return self._fill_uia(ref, field, text, final=final)
        self._perform(ref, text_events(text), verify=False, text=True, final=final)
        return f"{len(text)} Zeichen in „{ref.title}“ getippt."

    def _fill_uia(
        self, ref: WindowRef, field: Any, text: str, final: Callable[[str], None] | None = None
    ) -> str:
        """An EMPTY, writable, explicitly-not-password field gets the text via ValuePattern — the one case
        where replacing equals typing (Codex 2026-09-25); the content is never logged."""
        self._go()
        if not uia_act.same_element(field, uia_act.focused()):
            raise InputError("Der Fokus ist gerade in ein anderes Feld gesprungen — Ace schreibt nichts.")
        if not uia_act.owned_by(field, ref.hwnd, int(getattr(ref, "pid", 0) or 0)):
            raise PermissionError(
                f"Das Feld gehört nicht mehr sicher zu „{ref.title}“ — Ace schreibt nichts."
            )
        if uia_act.password_status(field) is not False or uia_act.looks_like_credentials(field):
            raise PermissionError(
                "Ich kann nicht sicher sagen, dass das kein Passwortfeld ist — Ace tippt dort nichts."
            )
        if not uia_act.empty_writable(field):
            raise InputError("Das Feld hat sich gerade gefüllt — ich schreibe nichts darüber.")
        centre = uia_act.reachable(field)
        if centre is None or not uia_act.hit_is(field, *centre):
            # focus alone proves nothing: an overlay may cover the field (Codex r1 R1.02)
            raise InputError("Das Feld ist gerade verdeckt oder nicht sichtbar — Ace schreibt nichts.")
        # … and only then the window checks (foreground LAST) and the kill switch, right before the write
        dispatch_check(ref, self._guard.sensitive, point=None, text=True, final=final)
        self._go()
        try:
            exact = uia_act.set_value(field, text)
        except uia_act.UiaError as exc:
            raise InputError(str(exc)) from None
        time.sleep(self._guard.settle_s)
        note = "" if exact else " Achtung: der zurückgelesene Text weicht ab."
        return f"{len(text)} Zeichen in „{ref.title}“ eingetragen (Bedienhilfe).{note}"

    def press(self, window: str, keys: str) -> str:
        codes = parse_keys(keys)
        if sum(code not in (0x10, 0x11, 0x12, 0x5B) for code in codes) > 1:
            # "rücktaste+rücktaste" deletes twice — each key is checked on its own (Codex 3.23 round 18)
            raise InputError("Bitte eine Taste nach der anderen (Strg/Alt/Umschalt/Win dürfen dazu).")
        if _pastes(codes):
            # Strg+V would insert whatever is in the clipboard THEN (another program may change it): Ace
            # reads it once and TYPES exactly that text through input.type's guards (Codex 3.23 round 4)
            text = _clipboard_text()
            if not text:
                raise PermissionError(
                    "Ich kann nicht lesen, was in der Zwischenablage ist — einfügen mache ich so nicht."
                )
            return self.type_text(window, text)
        if not harmless_combo(codes):
            # Alt+P may press "Pay" anywhere in the window — what a shortcut triggers is not visible first
            raise PermissionError(
                f"„{keys}“ löst eine Aktion aus, die ich vorher nicht sehen kann — sag mir lieber, welchen "
                "Knopf ich drücken soll, oder drück sie selbst."
            )
        ref = self.front(self.target(window))
        approved = named_rules({"window": window})
        if set(codes) in ({0x11, 0x5A}, {0x11, 0x59}) and not _uia.is_allowed_process(
            ref.process, self._guard.allowed
        ):
            # Strg+Z/Strg+Y bring back text Ace never saw — a card number in the redo history (Codex 31.09)
            raise PermissionError(
                f"Rückgängig/Wiederholen in „{ref.title}“ bringt Text zurück, den ich nicht prüfen kann — "
                "das mache ich nur in deinen freigegebenen Programmen."
            )

        def final(title: str) -> None:
            # Enter/Space on a focused "Konto löschen" button is a click on it: the focused control and the
            # dialog around it count, and outside the allowlist an unnamed focus is not confirmed blindly
            names = uia_act.focused_names(ref)
            context = uia_act.focused_context(ref)
            # keys that type are typing: the same field rules as input.type (Codex 3.23 round 2)
            types = produces_text(codes)
            if set(codes) & _CONFIRM_KEYS or types:
                self._readable(ref, names)
            if types:  # a bare "Code" field: the same label check as input.type (Codex 3.23 round 5)
                field = uia_act.focused()
                if field is not None and uia_act.looks_like_credentials(field):
                    raise PermissionError(
                        "Das Feld sieht nach Zugangsdaten aus (Passwort/PIN/Code) — Ace tippt dort nichts."
                    )
            fields = [*names, *(context or [])] if types else []
            state = _field_state(ref)
            value = state[0]
            if 0x0D in codes and value is None and _uia.address_like(names):
                raise PermissionError(
                    "Ich kann nicht lesen, was in der Adresszeile steht — Enter drücke ich dort nicht."
                )
            # Enter sends the whole field: "javascript:…" assembled earlier (round 7); a typing key or
            # Rücktaste/Entf changes it first — "1" completes "411111111111111" to a card number (round 8)
            delete = "back" if 0x08 in codes else "forward" if 0x2E in codes else ""
            inserts = key_texts(codes) if types and not _pastes(codes) else []
            edits = inserts or delete
            typed = self._after_edit(ref, state, inserts, delete) if edits else value or ""
            if edits and looks_like_secret(typed, self._secrets()):  # the last letter of a key (Codex 31.04)
                raise PermissionError(
                    "In dem Feld stünde dann ein Schlüssel von dir — den tippt Ace nirgends."
                )
            self._guard.check(
                ref,
                approved,
                *names,
                title=title,
                typed=typed,
                context=context,
                fields=fields,
                # Enter submits the form whatever field has the focus — the purchase around it counts
                confirming=True if 0x0D in codes else None,
                activating=0x0D in codes,  # Enter on an Explorer item opens/runs it
            )

        final(ref.title)
        note = self._perform(ref, combo_events(codes), verify=True, text=produces_text(codes), final=final)
        return f"„{keys}“ an „{ref.title}“ gesendet.{note}"

    def scroll(self, window: str, direction: str, amount: int = 3) -> str:
        if not 1 <= amount <= MAX_SCROLL:
            raise InputError(f"Zwischen 1 und {MAX_SCROLL} Schritten.")
        ref = self.front(self.target(window))
        approved = named_rules({"window": window})

        def final(title: str) -> None:
            self._guard.check(ref, approved, title=title)

        final(ref.title)
        where = window_rect(ref.hwnd)
        left, top, right, bottom = where
        centre = ((left + right) // 2, (top + bottom) // 2)
        # Windows scrolls the window UNDER the pointer: it must be this one, unmoved (Codex 31.13)
        self._perform(
            ref,
            scroll_events(*centre, direction, amount),
            verify=False,
            point=centre,
            rect=where,
            final=final,
        )
        return f"In „{ref.title}“ {amount} Schritte nach {direction} gescrollt."


def build_hands(env: ToolEnv, secrets: Callable[[], Any] | None = None) -> tuple[Hands, Guard]:
    desktop_cfg = env.apps_config.get("desktop") or {}
    guard = Guard(
        sensitive=tuple(str(w).lower() for w in desktop_cfg.get("sensitive_titles") or ()),
        allowed=tuple(str(a).lower() for a in desktop_cfg.get("allowed_apps") or ()),
        settle_s=max(0.0, float(desktop_cfg.get("settle_ms", 250)) / 1000),
        rule=pc_guard.decider(env.policy),
    )
    camera = Camera(env.data_dir, guard.sensitive)
    return Hands(guard, camera, env.killswitch, secrets or (lambda: ())), guard


def register(
    registry: ToolRegistry,
    env: ToolEnv,
    *,
    hands: Hands | None = None,
    locator: Locator | None = None,
    secrets: Callable[[], Any] | None = None,
) -> None:
    built, guard = build_hands(env, secrets or _default_secrets)
    hands = hands or built
    eyes = locator or Locator(Camera(env.data_dir, guard.sensitive), _default_vision(env.router))

    @registry.tool(domain="input", operation="click", mutating=True, name="input.click", risk_for=guard.risk)
    def click(window: str, x: int, y: int, button: str = "links", clicks: int = 1) -> str:
        """Klickt auf einen Bildschirmpunkt in einem Fenster (Koordinaten aus screen.find/uia.tree).

        ``window``: Titel, Programmname oder ``hwnd:<n>``; leer = das Fenster im Vordergrund.
        Der Punkt muss in diesem Fenster liegen, sonst lehnt Ace ab.
        """
        return hands.click(window, x, y, button, clicks)

    @registry.tool(
        domain="input", operation="click", mutating=True, name="input.click_on", risk_for=guard.risk
    )
    def click_on(what: str, window: str = "") -> str:
        """Klickt auf das beschriebene Bedienelement („Speichern“, „das Suchfeld oben“).

        Sucht es zuerst über UIA (exakt), sonst über ein Bild des Fensters. Danach prüft Ace, ob sich
        auf dem Bildschirm etwas geändert hat, und sagt es, wenn nicht.
        """
        return hands.click_on(eyes, window, what)

    @registry.tool(domain="input", operation="type", mutating=True, name="input.type", risk_for=guard.risk)
    def type_text(text: str, window: str = "") -> str:
        """Tippt Text in das gerade aktive Feld des Fensters (Unicode, unabhängig vom Tastaturlayout).

        Passwortfelder werden hart abgelehnt, ebenso Text, der einen Schlüssel von Noah enthält.
        """
        return hands.type_text(window, text)

    @registry.tool(domain="input", operation="key", mutating=True, name="input.key", risk_for=guard.risk)
    def key(keys: str, window: str = "") -> str:
        """Drückt eine Tastenkombination, z. B. „strg+s“, „alt+tab“, „enter“, „f5“."""
        return hands.press(window, keys)

    @registry.tool(
        domain="input", operation="scroll", mutating=True, name="input.scroll", risk_for=guard.risk
    )
    def scroll(direction: str, amount: int = 3, window: str = "") -> str:
        """Scrollt im Fenster: Richtung „hoch“, „runter“, „links“ oder „rechts“."""
        return hands.scroll(window, direction, amount)


def _default_vision(router: Any) -> Any:
    from ..vision import Vision  # noqa: PLC0415 — avoids importing the CLI worker in every test

    return Vision(router=router)  # a screenshot is sensitive: the router decides who may see it


def _default_secrets() -> list[str]:
    """Noah's own keys/tokens — never typed anywhere (the same list the audit uses for redaction)."""
    from ..keys import secret_values  # noqa: PLC0415 — keyring access, only when a tool really types

    return secret_values()
