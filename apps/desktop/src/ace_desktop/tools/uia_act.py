"""Acting through UI Automation instead of the mouse.

Noah: "Ace soll alles auf meinem PC steuern können — ohne für jede App eigene Links." The generic way is the
accessibility layer every Windows app exposes: a button found by UIA is *invoked*, a checkbox *toggled*, a
tab *selected*, a text field *focused* — no ``SendInput`` involved, so it also works when Windows refuses
Ace's synthetic mouse and keyboard input.

What is deliberately NOT here (Codex design review 2026-09-25):
* No "universal priority list": the pattern must be the equivalent of a click on THAT control type. A
  control without such a pattern goes back to the mouse — never the other way round after a failed pattern.
* No ``PostMessage`` keys: they skip the real keyboard pipeline and are unreliable in Chromium/Electron.
* No appending via ``SetValue``: typing inserts at the caret, ``SetValue`` replaces. Only an EMPTY field is
  filled this way; anything else stays with the keyboard (or is honestly reported as not possible).

The guard rails stay the ones of the mouse path (sensitive windows, window in front, point not covered, kill
switch right before) and add what UIA makes necessary: the element must really belong to the bound window
(UIA can reach hidden and foreign-process elements), and the password status must be KNOWN — UIA reports
``IsPassword = False`` by default for providers that never set it, so it is read with defaults suppressed.
"""

from __future__ import annotations

import re
import sys
from collections import deque
from typing import Any

_CLICK_ACTIONS: dict[str, tuple[str, ...]] = {
    "Button": ("invoke",),
    "Hyperlink": ("invoke",),
    "MenuItem": ("invoke",),
    "CheckBox": ("toggle",),
    "RadioButton": ("select",),
    "TabItem": ("select",),
    "ListItem": ("invoke", "select"),
    "Edit": ("focus",),
    "Document": ("focus",),
    "ComboBox": ("focus",),
}
_IFACE = {"invoke": "iface_invoke", "toggle": "iface_toggle", "select": "iface_selection_item"}
VERBS = {"invoke": "ausgelöst", "toggle": "umgeschaltet", "select": "ausgewählt", "focus": "angewählt"}

_UIA_IS_PASSWORD = 30019
_GA_ROOT = 2
_MAX_PARENTS = 40

_CREDENTIAL = re.compile(
    r"passw|kennwort|\bpin\b|\btan\b|\biban\b|kredit\s*karte|kartennummer|card\s*number|\bcvv\b|\bcvc\b|"
    r"prüfnummer|sicherheitscode|security\s*code|bestätigungscode|verification\s*code|\b2fa\b|\botp\b|"
    r"einmalcode|one[- ]time|secret|api[- ]?key|token|\bcode\b|\w+code\b|authenti|\bauth\b|\bmfa\b|\bsms\b|"
    r"anmeldedaten|zugangsdaten|credential|"
    # the other parts of a card form (Codex 3.23: a number split over four fields, expiry, holder)
    r"ablaufdatum|gültig\s*bis|g(ue|ü)ltigkeit|expir|\bmm\s*/\s*(jj|yy)\b|karteninhaber|card\s*holder|"
    r"cardholder|\bcard\b|\bkarte\b",
    re.I,
)


class UiaError(RuntimeError):
    """The pattern was CALLED and failed — its effect is unknown. Message is German and goes to Noah."""


def _info(element: Any) -> Any:
    return element.element_info


def control_type(element: Any) -> str:
    try:
        return str(_info(element).control_type or "")
    except Exception:  # noqa: BLE001 — element vanished
        return ""


def _supports(element: Any, action: str) -> bool:
    if action == "focus":
        return True
    try:
        return getattr(element, _IFACE[action]) is not None
    except Exception:  # noqa: BLE001 — pywinauto raises NoPatternInterfaceError (and COM errors)
        return False


def click_action(element: Any) -> str | None:
    """The UIA action equivalent to a left click on this element, or ``None`` → use the mouse."""
    if element is None:
        return None
    for action in _CLICK_ACTIONS.get(control_type(element), ()):
        if _supports(element, action):
            return action
    return None


def owned_by(element: Any, hwnd: int, pid: int) -> bool:
    """Does the element really live in the bound window? Same process (for a Store app: the app inside the
    frame, Rechner 2026-11-02) AND its nearest native window has the bound window as root. Anything unclear is
    ``False`` (fail closed)."""
    if sys.platform != "win32":
        return False
    from .uia import hosted_pid  # noqa: PLC0415 — uia imports this module

    try:
        info = _info(element)
        owner = int(info.process_id or 0)
        if owner == 0 or owner not in (int(pid), hosted_pid(int(hwnd), int(pid))):
            return False
        for _ in range(_MAX_PARENTS):
            handle = int(info.handle or 0)
            if handle:
                return _root(handle) == int(hwnd)
            info = info.parent
            if info is None:
                return False
    except Exception:  # noqa: BLE001 — element vanished or COM refused: not provably ours
        return False
    return False


def _root(handle: int) -> int:
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
    user32.GetAncestor.restype = wintypes.HWND
    return int(user32.GetAncestor(handle, _GA_ROOT) or 0)


def reachable(element: Any) -> tuple[int, int] | None:
    """Enabled, on screen, with a size → its centre (screen pixels); otherwise ``None``."""
    try:
        if not element.is_enabled() or bool(_info(element).element.CurrentIsOffscreen):
            return None
        rect = element.rectangle()
    except Exception:  # noqa: BLE001
        return None
    if rect.right - rect.left < 2 or rect.bottom - rect.top < 2:
        return None
    return ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)


def hit_is(element: Any, x: int, y: int) -> bool:
    """Is THIS element what UIA finds at (x, y) — itself or one of its own children (a button's caption)?
    A dialog inside the same page lies over it otherwise (Codex 31.06). Unclear = ``False``."""
    if sys.platform != "win32":
        return False
    try:
        from pywinauto.uia_element_info import UIAElementInfo  # noqa: PLC0415 — costly import

        info, target = UIAElementInfo.from_point(int(x), int(y)), _info(element)
        for _ in range(_MAX_PARENTS):
            if info is None:
                return False
            if _same(info, target):
                return True
            info = info.parent
    except Exception:  # noqa: BLE001 — nothing readable under the point
        return False
    return False


def state(element: Any, action: str) -> Any:
    """What the action should change, read before and after (``None`` = not readable → picture only)."""
    try:
        if action == "toggle":
            return int(element.iface_toggle.CurrentToggleState)
        if action == "select":
            return bool(element.iface_selection_item.CurrentIsSelected)
        if action == "focus":
            return bool(_info(element).element.CurrentHasKeyboardFocus)
    except Exception:  # noqa: BLE001
        return None
    return None


def reached(action: str, before: Any, after: Any) -> bool | None:
    """Did the state change the way a click would change it? ``None`` = cannot tell."""
    if after is None:
        return None
    if action == "toggle":
        return None if before is None else after != before
    if action in ("select", "focus"):
        return bool(after)
    return None


def perform(element: Any, action: str) -> None:
    try:
        if action == "invoke":
            element.iface_invoke.Invoke()
        elif action == "toggle":
            element.iface_toggle.Toggle()
        elif action == "select":
            element.iface_selection_item.Select()
        elif action == "focus":
            _info(element).element.SetFocus()
        else:
            raise UiaError(f"Unbekannte Bedienhilfe-Aktion „{action}“.")
    except UiaError:
        raise
    except Exception as exc:  # noqa: BLE001 — COM error mid-call: the effect is unknown
        raise UiaError(
            f"Die Bedienhilfe meldete einen Fehler ({type(exc).__name__}) — unklar, ob es gewirkt hat. "
            "Ich klicke nicht blind hinterher."
        ) from None


# --- typing ------------------------------------------------------------------------------------------


def focused() -> Any | None:
    """The element with the keyboard focus as a pywinauto wrapper, or ``None``."""
    if sys.platform != "win32":
        return None
    try:
        from pywinauto.controls.uiawrapper import UIAWrapper  # noqa: PLC0415 — costly import
        from pywinauto.uia_defines import IUIA  # noqa: PLC0415
        from pywinauto.uia_element_info import UIAElementInfo  # noqa: PLC0415

        return UIAWrapper(UIAElementInfo(IUIA().iuia.GetFocusedElement()))
    except Exception:  # noqa: BLE001 — no focus / COM down
        return None


def _names(info: Any, levels: int) -> list[str]:
    """Name + AutomationId of the element and its nearest parents — a button's caption often sits on a text
    child, the clickable parent carries another (plan-audit 3.23: what a click really hits)."""
    names: list[str] = []
    for _ in range(levels):
        if info is None or str(info.control_type or "") in _CONTAINERS:
            break  # a page/window name is its title — the title has its own (stricter-for-places) check
        names += [str(info.name or ""), str(info.automation_id or "")]
        info = info.parent
    return [name for name in names if name.strip()]


_CONTAINERS = frozenset({"Document", "Window", "Pane"})


def names_at(x: int, y: int, levels: int = 3) -> list[str]:
    """What sits under a screen point, by name. Best effort: ``[]`` when UIA cannot say (no COM, off Windows)
    — the window title is still checked; a coordinate click never names anything by itself."""
    if sys.platform != "win32":
        return []
    try:
        from pywinauto.uia_element_info import UIAElementInfo  # noqa: PLC0415 — costly import

        return _names(UIAElementInfo.from_point(int(x), int(y)), levels)
    except Exception:  # noqa: BLE001 — nothing readable under the point
        return []


#: How many elements around a control are read at most (nearest first) — a page or window with more is read
#: only that far, and its surroundings count as incomplete.
CONTEXT_MAX = 300


class Surroundings(list[str]):
    """Names around a control, nearest first; ``complete`` is ``False`` when the read budget ran out before
    the containing dialog/window/page was read to its last element."""

    complete: bool = True


def _same(a: Any, b: Any) -> bool:
    if a is b:
        return True
    try:
        rid = tuple(a.runtime_id or ())
        return bool(rid) and rid == tuple(b.runtime_id or ())
    except Exception:  # noqa: BLE001 — no runtime id: not provably the same
        return False


def _context(info: Any, limit: int = CONTEXT_MAX) -> Surroundings:
    """Names around a control, nearest first: at every level up to and INCLUDING the dialog/window or page
    that contains it, that ancestor's name and its WHOLE subtree, breadth-first (the branch already read is
    skipped) — the warning next to a plain "Bestätigen" may sit deep in a sibling pane (Codex 3.23 rounds 1, 2
    and 8: "Window → Pane → Pane → Text"). At most ``limit`` elements; more → ``complete`` is False. Raises
    when UIA cannot walk the tree."""
    names = Surroundings()
    read = 0
    node = info
    # the control's own subtree first: "Confirm" may carry its warning inside (Codex 3.23 round 11)
    queue: deque[Any] = deque(info.children())
    while queue:
        if read >= limit:
            names.complete = False
            return _named(names)
        current = queue.popleft()
        read += 1
        names.append(str(current.name or ""))
        queue.extend(current.children())
    # complete only once the containing Window/Document is read to its end — the control itself may be it;
    # a subtree that ends at a Pane without one (detached, truncated) is unknown (Codex 3.23 rounds 9+18)
    reached = str(info.control_type or "") in _BOUNDARIES
    for _ in range(_MAX_PARENTS):
        if reached:
            break
        parent = node.parent
        if parent is None:
            break
        names.append(str(parent.name or ""))
        queue = deque(child for child in parent.children() if not _same(child, node))
        while queue:
            if read >= limit:
                names.complete = False
                return _named(names)
            current = queue.popleft()
            read += 1
            names.append(str(current.name or ""))
            queue.extend(current.children())
        reached = str(parent.control_type or "") in _BOUNDARIES
        node = parent
    names.complete = reached
    return _named(names)


_BOUNDARIES = ("Window", "Document")


def _named(names: Surroundings) -> Surroundings:
    kept = Surroundings(name for name in names if name.strip())
    kept.complete = names.complete
    return kept


def context_of(element: Any) -> Surroundings | None:
    """The surroundings of a found control; ``None`` when UIA cannot say (callers treat it as unknown)."""
    try:
        return _context(_info(element))
    except Exception:  # noqa: BLE001
        return None


def context_at(x: int, y: int) -> Surroundings | None:
    """The surroundings of whatever sits under a screen point; ``None`` when UIA cannot say."""
    if sys.platform != "win32":
        return None
    try:
        from pywinauto.uia_element_info import UIAElementInfo  # noqa: PLC0415 — costly import

        return _context(UIAElementInfo.from_point(int(x), int(y)))
    except Exception:  # noqa: BLE001
        return None


def focused_context(ref: Any) -> list[str] | None:
    """The surroundings of the focused control — only when it provably belongs to the bound window (no such
    control: ``[]``, the caller's name check decides; unreadable surroundings: ``None``)."""
    element = focused()
    if element is None or not owned_by(
        element, int(getattr(ref, "hwnd", 0) or 0), int(getattr(ref, "pid", 0) or 0)
    ):
        return []
    return context_of(element)


def focused_names(ref: Any, levels: int = 3) -> list[str]:
    """Names of the focused control — only when it provably belongs to the bound window."""
    element = focused()
    if element is None or not owned_by(
        element, int(getattr(ref, "hwnd", 0) or 0), int(getattr(ref, "pid", 0) or 0)
    ):
        return []
    try:
        return _names(_info(element), levels)
    except Exception:  # noqa: BLE001
        return []


def field_value(element: Any) -> str | None:
    """The current text of a field (UIA ValuePattern, else the TextPattern's whole text — rich editors offer
    only that); ``None`` when it cannot be read."""
    if element is None:
        return None
    try:
        return str(element.iface_value.CurrentValue or "")
    except Exception:  # noqa: BLE001 — no ValuePattern / COM refused
        pass
    try:
        return str(element.iface_text.DocumentRange.GetText(-1) or "")
    except Exception:  # noqa: BLE001 — no TextPattern either
        return None


_START, _END = 0, 1  # TextPatternRangeEndpoint


def selection_span(element: Any, value: str | None) -> tuple[int, int] | None:
    """Caret/selection of a field as (start, end) offsets into ``value`` (UIA TextPattern); ``None`` when it
    cannot be read exactly — no TextPattern, several selections, or the pattern's text is not the value
    (offsets would point elsewhere). Codex 3.23 round 8: typed text lands there, not only at the end."""
    if element is None or value is None:
        return None
    try:
        pattern = element.iface_text
        selections = pattern.GetSelection()
        if int(selections.Length) != 1:
            return None
        selected = selections.GetElement(0)
        document = pattern.DocumentRange
        if str(document.GetText(-1) or "") != value:
            return None
        offsets = []
        for endpoint in (_START, _END):
            head = document.Clone()  # from the field's start up to the selection's endpoint
            head.MoveEndpointByRange(_END, selected, endpoint)
            offsets.append(len(str(head.GetText(-1) or "")))
    except Exception:  # noqa: BLE001 — no TextPattern / COM refused
        return None
    start, end = offsets
    return (start, end) if 0 <= start <= end <= len(value) else None


def password_status(element: Any) -> bool | None:
    """``IsPassword`` read WITHOUT the default: ``None`` when the provider does not say (Codex: the default
    ``False`` would make an unknown field look safe)."""
    try:
        value = _info(element).element.GetCurrentPropertyValueEx(_UIA_IS_PASSWORD, True)
    except Exception:  # noqa: BLE001
        return None
    return value if isinstance(value, bool) else None


def looks_like_credentials(element: Any) -> bool:
    """Name, AutomationId or help text say "Passwort", "PIN", "IBAN", "Code" … → never filled."""
    try:
        info = _info(element)
        parts = [str(info.name or ""), str(info.automation_id or "")]
        try:
            parts.append(str(info.element.CurrentHelpText or ""))
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001 — cannot read the label: treat as unknown → caller refuses
        return True
    raw = " ".join(parts)
    # both spellings: split identifiers catch "codeInput", the raw text keeps "passWordInput" whole (Codex)
    return bool(_CREDENTIAL.search(raw) or _CREDENTIAL.search(_words(raw)))


def _words(text: str) -> str:
    """``code_input`` / ``codeInput`` / ``sms-code`` → separate words, so word-bound patterns see them
    (Codex re-review 2026-09-25: identifiers slipped past ``\\bcode\\b``)."""
    split = re.sub(r"(?<=[a-zäöü])(?=[A-ZÄÖÜ])", " ", text)
    return re.sub(r"[_\-.:/]+", " ", split)


def empty_writable(element: Any) -> bool:
    """A writable text field with nothing in it — the only case where ``SetValue`` equals typing."""
    try:
        value = element.iface_value
        return not bool(value.CurrentIsReadOnly) and str(value.CurrentValue or "") == ""
    except Exception:  # noqa: BLE001 — no ValuePattern
        return False


def same_element(a: Any, b: Any) -> bool:
    """Is ``b`` the very element ``a`` (UIA runtime id)? Unknown ids never match (fail closed)."""
    try:
        first, second = _info(a).runtime_id, _info(b).runtime_id
    except Exception:  # noqa: BLE001
        return False
    return bool(first) and tuple(first) == tuple(second or ())


def set_value(element: Any, text: str) -> bool:
    """Fill the field; ``True`` when reading it back gives exactly the text (content is never logged)."""
    try:
        element.iface_value.SetValue(text)
    except Exception as exc:  # noqa: BLE001
        raise UiaError(
            f"Das Feld nahm den Text nicht an ({type(exc).__name__}) — unklar, ob etwas drinsteht."
        ) from None
    try:
        return str(element.iface_value.CurrentValue or "") == text
    except Exception:  # noqa: BLE001
        return False
