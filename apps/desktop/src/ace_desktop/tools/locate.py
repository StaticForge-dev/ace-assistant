"""Where is „Speichern"? (M2b, PLAN §10) — finding a control on the screen, cheapest way first.

Three steps, in this order, because each one is more expensive and less exact than the one before:

1. **UIA with an exact/prefix name match.** Deterministic, milliseconds, pixel-exact rectangle. Most
   targets Noah names ("Speichern", "Suchen", "Neuer Tab") are right here.
2. **UIA + vision.** The model does not guess coordinates, it only picks one of the numbered elements
   we found — a text decision, not a pixel decision, so a wrong pick is still a real control.
3. **Pure vision on a raster image.** Only for surfaces without UIA (Electron canvas, games, remote
   desktops). The model answers in image coordinates on a 100-px grid; the point is checked against
   the window rectangle before anything is clicked.

The result is a point in screen coordinates plus where it came from — the operator logs that, so
"Ace hat danebengeklickt" can always be traced back to UIA or to the picture.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from .screen import Camera, Rect, Shot, for_vision
from .uia import WindowRef

MAX_CANDIDATES = 60
MAX_SCAN = 400
MAX_DEPTH = 24
MAX_NODES = 2_000
COLLECT_BUDGET_S = 3.0
#: Chromium builds its accessibility tree only when a client asks — an empty first read gets one more look.
RETRY_S = 0.8
MIN_SIZE_PX = 4
#: Control types worth clicking. ``Text`` is in because many apps label their buttons with a Text node.
INTERACTIVE = frozenset(
    {
        "Button",
        "CheckBox",
        "ComboBox",
        "Edit",
        "Hyperlink",
        "ListItem",
        "MenuItem",
        "RadioButton",
        "SplitButton",
        "TabItem",
        "Text",
        "TreeItem",
        "Custom",
    }
)


_NO_MODEL: ContextVar[bool] = ContextVar("locate_no_model", default=False)


@contextmanager
def no_model() -> Iterator[None]:
    """A replay plays what worked, nobody is looking: only controls found by name (PLAN §10)."""
    token = _NO_MODEL.set(True)
    try:
        yield
    finally:
        _NO_MODEL.reset(token)


class LocateError(RuntimeError):
    """Message is German and goes to Noah as is."""


@dataclass(frozen=True)
class Candidate:
    index: int
    control: str
    name: str
    automation_id: str
    rect: Rect
    enabled: bool
    element: Any = field(default=None, compare=False, repr=False)

    @property
    def center(self) -> tuple[int, int]:
        left, top, right, bottom = self.rect
        return ((left + right) // 2, (top + bottom) // 2)

    @property
    def label(self) -> str:
        name = " ".join(self.name.split())[:60]
        shown = f"„{name}“" if name else "(ohne Namen)"
        extra = f" #{self.automation_id}" if self.automation_id else ""
        return f"{self.control} {shown}{extra}"

    def as_line(self) -> str:
        x, y = self.center
        state = "" if self.enabled else " [deaktiviert]"
        return f"{self.index}: {self.label} bei ({x},{y}){state}"


@dataclass(frozen=True)
class Target:
    point: tuple[int, int]
    label: str
    source: str  # "uia" | "uia+bild" | "bild"
    candidate: Candidate | None = None

    def describe(self) -> str:
        return f"{self.label} bei {self.point} (Quelle: {self.source})"


def _info(element: Any) -> tuple[str, str, str]:
    info = element.element_info
    return (
        str(info.control_type or "?"),
        " ".join(str(info.name or "").split()),
        str(info.automation_id or ""),
    )


def collect(
    root: Any,
    max_items: int = MAX_CANDIDATES,
    *,
    budget_s: float = COLLECT_BUDGET_S,
    clock: Callable[[], float] = time.monotonic,
) -> list[Candidate]:
    """Interactive, visible, sized UIA elements of one window — breadth first, so the outer controls
    (toolbar, menu, buttons) come before deeply nested list rows. Bounded by count, depth AND time — the
    time budget is SOFT and per read: it is checked between nodes, so a blocking UIA call can overrun it
    without a fixed upper bound, and the empty-read retry gets its own budget (Codex re-review 2026-09-25)."""
    found: list[Candidate] = []
    queue: list[tuple[Any, int]] = [(root, 0)]
    seen = 0
    deadline = clock() + budget_s
    while queue and len(found) < max_items and seen < MAX_NODES and clock() < deadline:
        element, depth = queue.pop(0)
        seen += 1
        try:
            control, name, automation_id = _info(element)
            rect = element.rectangle()
            box = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:  # noqa: BLE001 — element vanished between walk and read
            continue
        wide, high = box[2] - box[0], box[3] - box[1]
        if control in INTERACTIVE and wide >= MIN_SIZE_PX and high >= MIN_SIZE_PX and (name or automation_id):
            try:
                enabled = bool(element.is_enabled())
            except Exception:  # noqa: BLE001
                enabled = True
            found.append(Candidate(len(found), control, name, automation_id, box, enabled, element))
        if depth < MAX_DEPTH:
            try:
                queue.extend((child, depth + 1) for child in element.children())
            except Exception:  # noqa: BLE001 — a subtree we cannot read is skipped, not fatal
                pass
    return found


_STOPWORDS = frozenset(
    "der die das den dem des ein eine einen einem einer von vom zum zur mit und oder im in am an auf "
    "für bei the and for with from erste erstes ersten ergebnis element liste knopf button feld".split()
)


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[\wäöüß]{3,}", str(text or "").casefold())
    return {word for word in words if word not in _STOPWORDS}


def shortlist(candidates: list[Candidate], what: str = "", limit: int = MAX_CANDIDATES) -> list[Candidate]:
    """The controls the model gets to choose from: first those whose name shares words with what Noah is
    looking for (most shared words first), then the rest in window order — renumbered 0..n."""
    wanted = _tokens(what)

    def score(candidate: Candidate) -> int:
        name = candidate.name.casefold()
        return sum(1 for word in wanted if word in name)

    ranked = sorted(candidates, key=lambda c: -score(c)) if wanted else list(candidates)
    return [replace(c, index=i) for i, c in enumerate(ranked[:limit])]


def match_by_name(what: str, candidates: list[Candidate], *, exact: bool = False) -> Candidate | None:
    """Exact name, then unique prefix, then unique substring — each only if it is unambiguous.

    Deactivated controls never win: clicking them would do nothing and hide the real target.
    ``exact``: a replay's „Speichern“ never becomes „Speichern unter“.
    """
    needle = " ".join(str(what or "").split()).casefold()
    if not needle:
        return None
    pool = [c for c in candidates if c.enabled]
    if exact:
        hits = [c for c in pool if c.name.casefold() == needle]
        return hits[0] if len(hits) == 1 else None
    for test in (
        lambda c: c.name.casefold() == needle or c.automation_id.casefold() == needle,
        lambda c: c.name.casefold().startswith(needle),
        lambda c: needle in c.name.casefold(),
    ):
        hits = [c for c in pool if test(c)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return None  # ambiguous: ask the model instead of picking the first one
    return None


PROMPT_PICK = """Du siehst ein Fenster („{title}“) von Noahs Windows-PC.
Gesucht: {what}

Erkannte Bedienelemente (Nummer: Typ „Name“ bei Bildschirmkoordinaten):
{candidates}

Antworte NUR mit JSON, ohne Text davor oder danach:
{{"index": <Nummer des passenden Elements>}}
oder wenn keines passt:
{{"found": false, "reason": "<kurz, deutsch>"}}"""

PROMPT_POINT = """Du siehst ein Fenster („{title}“) von Noahs Windows-PC. Das Bild hat ein rosa Raster
alle 100 Pixel mit Beschriftung.
Gesucht: {what}

Antworte NUR mit JSON, ohne Text davor oder danach:
{{"x": <Pixel von links im Bild>, "y": <Pixel von oben im Bild>, "was": "<was dort zu sehen ist>"}}
oder wenn es nicht im Bild ist:
{{"found": false, "reason": "<kurz, deutsch>"}}"""


class Locator:
    """UIA + vision. ``tree`` is injectable (tests hand in candidates instead of a real window)."""

    def __init__(
        self, camera: Camera, vision: Any, *, tree: Any = None, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self._camera = camera
        self._vision = vision
        self._tree = tree  # (WindowRef) -> list[Candidate]
        self._sleep = sleep

    def _read(self, ref: WindowRef) -> list[Candidate]:
        if self._tree is not None:
            return list(self._tree(ref))
        from .uia import _uia_window  # noqa: PLC0415 — pywinauto import costs ~3 s, keep it lazy

        return collect(_uia_window(ref.hwnd), MAX_SCAN)

    def _all(self, ref: WindowRef) -> list[Candidate]:
        found = self._read(ref)
        if not found:
            self._sleep(RETRY_S)  # Chromium turns its tree on at the first request — look once more
            found = self._read(ref)
        return found

    def candidates(self, ref: WindowRef, what: str = "") -> list[Candidate]:
        """At most 60 controls for the model — the ones matching ``what`` first."""
        return shortlist(self._all(ref), what)

    def _pick_with_vision(self, ref: WindowRef, what: str, found: list[Candidate], shot: Shot) -> Target:
        listing = "\n".join(c.as_line() for c in found)
        image, _ = for_vision(shot.path)
        answer = self._vision.ask(image, PROMPT_PICK.format(title=ref.title, what=what, candidates=listing))
        data = answer.data
        if data.get("found") is False:
            # the list is only part of the window: what the model SEES may still be there — point at it
            return self._point_with_vision(ref, what, shot)
        index = data.get("index")
        if not isinstance(index, int) or not 0 <= index < len(found):
            raise LocateError(f"Das Modell nannte keine gültige Elementnummer ({json.dumps(data)[:120]}).")
        chosen = found[index]
        if not chosen.enabled:
            raise LocateError(f"{chosen.label} ist gerade deaktiviert.")
        return Target(chosen.center, chosen.label, "uia+bild", chosen)

    def _point_with_vision(self, ref: WindowRef, what: str, shot: Shot) -> Target:
        image, scale = for_vision(shot.path, grid=True)
        answer = self._vision.ask(image, PROMPT_POINT.format(title=ref.title, what=what))
        data = answer.data
        if data.get("found") is False:
            raise LocateError(f"Nicht gefunden: {str(data.get('reason') or 'nicht im Bild')[:160]}")
        x, y = data.get("x"), data.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            raise LocateError(f"Das Modell nannte keinen Punkt ({json.dumps(data)[:120]}).")
        point = shot.to_screen(float(x), float(y), scale)
        if not shot.contains(*point):
            raise LocateError("Der genannte Punkt liegt außerhalb des Fensters — Ace klickt da nicht.")
        label = " ".join(str(data.get("was") or what).split())[:60]
        return Target(point, f"„{label}“", "bild")

    def find(self, ref: WindowRef, what: str) -> Target:
        """The point Noah means. Raises ``LocateError`` with a German reason when it is not findable."""
        if not str(what or "").strip():
            raise LocateError("Kein Ziel genannt — worauf soll ich klicken?")
        everything = self._all(ref)
        # over ALL read controls: ambiguity is judged on the whole
        direct = match_by_name(what, everything, exact=_NO_MODEL.get())
        if direct is not None:
            return Target(direct.center, direct.label, "uia", direct)
        if _NO_MODEL.get():
            raise LocateError(f"„{what}“ ist nicht mehr da, wo es war — ohne Modell rate ich nicht.")
        shot = self._camera.window(ref)
        found = shortlist(everything, what)
        if found:
            return self._pick_with_vision(ref, what, found, shot)
        return self._point_with_vision(ref, what, shot)
