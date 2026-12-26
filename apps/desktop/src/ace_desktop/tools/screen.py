"""Screen capture (M2b, PLAN §10 "Ace klickt notfalls selbst"): the eyes of the operator.

Ace looks at the screen only when there is no clean way (UIA, browser, API) — the picture is the
fallback, never the first choice. Everything here is read-only; clicking and typing lives in
``input.py``.

Decisions:
* **One grab of the whole virtual screen, cropped in Python.** Pillow's ``bbox`` is relative to the
  captured image, and Noah's second monitor starts at x=-1080 — doing the offset ourselves keeps
  every coordinate in real screen coordinates (which is what the mouse needs).
* **DPI awareness is set before the first capture** (``PER_MONITOR_AWARE_V2``). Without it Windows
  hands a scaled picture and scaled cursor coordinates back, and every click lands next to its target.
* **Sensitive windows are never photographed** (``desktop.sensitive_titles``: bank, login, passwor …).
  A full-screen shot is refused while such a window is visible — Ace says which one instead of
  quietly capturing it. Reading an image is not mutating, so this guard is the only thing between a
  screenshot and Noah's online banking.
* Screenshots are ``sensitive`` data: they stay in ``data/screens`` (gitignored), the newest
  ``KEEP_SHOTS`` are kept, everything older is deleted on the next capture.
"""

from __future__ import annotations

import ctypes
import io
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ace_kernel.tools import ToolRegistry

from . import ToolEnv
from . import uia as _uia
from .uia import WindowRef

#: Long edge of the picture that goes to the vision model. Anthropic resizes anything above ~1568 px
#: anyway; 1400 keeps text readable and the call cheap.
VISION_MAX_PX = 1400
KEEP_SHOTS = 40
GRID_STEP_PX = 100

_SM_XVIRTUALSCREEN, _SM_YVIRTUALSCREEN, _SM_CXVIRTUALSCREEN, _SM_CYVIRTUALSCREEN = 76, 77, 78, 79
_DPI_AWARE_PER_MONITOR_V2 = ctypes.c_void_p(-4)
#: DPI_AWARENESS value for "per monitor" (what GetAwarenessFromDpiAwarenessContext reports).
_DPI_AWARENESS_PER_MONITOR = 2
_dpi_done = False


class ScreenError(RuntimeError):
    """Message is German and goes to Noah as is."""


Rect = tuple[int, int, int, int]  # left, top, right, bottom in screen coordinates


@dataclass(frozen=True)
class Shot:
    """One capture. ``origin`` is where the image's top-left sits on Noah's desktop, so a point in the
    image maps back to a screen coordinate: ``screen = origin + point / scale``."""

    path: Path
    width: int
    height: int
    origin: tuple[int, int]
    window: WindowRef | None = None
    taken_at: float = 0.0

    @property
    def rect(self) -> Rect:
        return (self.origin[0], self.origin[1], self.origin[0] + self.width, self.origin[1] + self.height)

    def to_screen(self, x: float, y: float, scale: float = 1.0) -> tuple[int, int]:
        """Point inside the (possibly downscaled) image → absolute screen coordinate."""
        return (round(self.origin[0] + x / scale), round(self.origin[1] + y / scale))

    def contains(self, x: int, y: int) -> bool:
        left, top, right, bottom = self.rect
        return left <= x < right and top <= y < bottom


def ensure_dpi_aware() -> None:
    """Per-monitor DPI awareness — once per process, before the first capture or click."""
    global _dpi_done
    if _dpi_done or sys.platform != "win32":
        _dpi_done = True
        return
    user32 = ctypes.WinDLL("user32")
    try:
        user32.SetProcessDpiAwarenessContext(_DPI_AWARE_PER_MONITOR_V2)
    except (AttributeError, OSError):  # pre-1703 Windows: the older call is good enough
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            pass
    _dpi_done = True


def per_monitor_dpi() -> bool:
    """Is this thread really per-monitor DPI aware? The SET call above fails silently when the process
    already chose another mode (Codex review 2026-09-24) — then screen pixels and window coordinates
    disagree on Noah's mixed monitors, and a click would land somewhere else. So ask what is in effect."""
    if sys.platform != "win32":
        return False
    ensure_dpi_aware()
    try:
        user32 = ctypes.WinDLL("user32")
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        context = user32.GetThreadDpiAwarenessContext()
        return int(user32.GetAwarenessFromDpiAwarenessContext(context)) == _DPI_AWARENESS_PER_MONITOR
    except (AttributeError, OSError):
        return False


def virtual_screen() -> Rect:
    """The rectangle spanning every monitor, in screen coordinates (Noah's left one starts negative)."""
    if sys.platform != "win32":
        raise ScreenError("Bildschirmaufnahmen gibt es nur unter Windows.")
    ensure_dpi_aware()
    user32 = ctypes.WinDLL("user32")
    x, y = user32.GetSystemMetrics(_SM_XVIRTUALSCREEN), user32.GetSystemMetrics(_SM_YVIRTUALSCREEN)
    width, height = user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN), user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)
    return (x, y, x + width, y + height)


def window_rect(hwnd: int) -> Rect:
    import ctypes.wintypes as wt

    ensure_dpi_aware()
    rect = wt.RECT()
    if not ctypes.WinDLL("user32").GetWindowRect(hwnd, ctypes.byref(rect)):
        raise ScreenError("Das Fenster hat keine Position mehr — vermutlich ist es zu.")
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def _grab(rect: Rect) -> tuple[Any, tuple[int, int]]:
    """Crop ``rect`` (screen coordinates) out of one grab of the whole virtual screen.

    Returns the picture AND where its top-left pixel really is: a window hanging off the left screen edge
    is clipped, and a vision answer measured from the requested corner would be clicked somewhere else
    (Codex review 2026-09-24)."""
    from PIL import ImageGrab

    left, top, right, bottom = rect
    if right - left < 2 or bottom - top < 2:
        raise ScreenError("Der Bildausschnitt ist zu klein.")
    origin_x, origin_y = virtual_screen()[:2]
    image = ImageGrab.grab(all_screens=True)
    box = (left - origin_x, top - origin_y, right - origin_x, bottom - origin_y)
    clipped = (
        max(0, box[0]),
        max(0, box[1]),
        min(image.width, box[2]),
        min(image.height, box[3]),
    )
    if clipped[0] >= clipped[2] or clipped[1] >= clipped[3]:
        raise ScreenError("Dieser Bereich liegt außerhalb der Bildschirme.")
    return image.crop(clipped), (clipped[0] + origin_x, clipped[1] + origin_y)


def _grab_window(hwnd: int) -> Any | None:
    """Only this window's own pixels (``PrintWindow`` with ``PW_RENDERFULLCONTENT``): whatever lies over it —
    a password manager popping up for a split second — cannot end up in the picture, unlike a crop of the
    screen (Codex review 2026-09-24). ``None`` when Windows cannot render it this way (then the caller
    falls back to the screen crop with its before/after checks)."""
    if sys.platform != "win32":
        return None
    import ctypes.wintypes as wt

    from PIL import Image

    left, top, right, bottom = window_rect(hwnd)
    width, height = right - left, bottom - top
    if width < 2 or height < 2:
        return None
    user32, gdi32 = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
    user32.GetWindowDC.argtypes, user32.GetWindowDC.restype = [wt.HWND], wt.HDC
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user32.PrintWindow.argtypes, user32.PrintWindow.restype = [wt.HWND, wt.HDC, wt.UINT], wt.BOOL
    gdi32.CreateCompatibleDC.argtypes, gdi32.CreateCompatibleDC.restype = [wt.HDC], wt.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ
    gdi32.GetDIBits.argtypes = [
        wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT
    ]  # fmt: skip
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wt.HDC]
    window_dc = user32.GetWindowDC(hwnd)
    memory_dc = gdi32.CreateCompatibleDC(window_dc)
    bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height)
    try:
        gdi32.SelectObject(memory_dc, bitmap)
        if not user32.PrintWindow(hwnd, memory_dc, 0x2):  # PW_RENDERFULLCONTENT
            return None

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = (
                ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD),
            )  # fmt: skip

        header = BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        header.biWidth, header.biHeight = width, -height  # top-down rows
        header.biPlanes, header.biBitCount = 1, 32
        buffer = ctypes.create_string_buffer(width * height * 4)
        if not gdi32.GetDIBits(memory_dc, bitmap, 0, height, buffer, ctypes.byref(header), 0):
            return None
        image = Image.frombuffer("RGB", (width, height), buffer, "raw", "BGRX", 0, 1)
        return None if image.getbbox() is None else image  # all black = the app refused to render
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, window_dc)


def overlaps(a: Rect, b: Rect) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def prune(directory: Path, keep: int = KEEP_SHOTS) -> int:
    """Delete all but the newest ``keep`` screenshots. Returns how many were removed."""
    shots = sorted(directory.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for old in shots[keep:]:
        try:
            old.unlink()
            removed += 1
        except OSError:  # locked by a viewer: try again next time
            pass
    return removed


def visible_sensitive(sensitive: Iterable[str]) -> list[WindowRef]:
    """Visible windows whose title looks sensitive (bank, login, password manager …)."""
    words = tuple(sensitive)
    return [w for w in _uia.list_windows() if _uia.is_sensitive(w.title, words)]


class Camera:
    """Captures and stores screenshots. Injectable so tests never need a real desktop."""

    def __init__(self, data_dir: Path, sensitive: Iterable[str] = ()) -> None:
        self._dir = Path(data_dir) / "screens"
        self._sensitive = tuple(str(word).lower() for word in sensitive if str(word).strip())

    @property
    def directory(self) -> Path:
        return self._dir

    def _save(self, image: Any, origin: tuple[int, int], window: WindowRef | None) -> Shot:
        self._dir.mkdir(parents=True, exist_ok=True)
        prune(self._dir)
        path = self._dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.png"
        image.save(path, "PNG")
        return Shot(
            path=path,
            width=image.width,
            height=image.height,
            origin=origin,
            window=window,
            taken_at=time.time(),
        )

    def window(self, ref: WindowRef) -> Shot:
        """A picture of one window. The pixels are screen pixels, so everything lying over the window is in
        the picture too — a password manager over an allowed window must never reach a model, and a window
        that just turned into a login page must not pass on its old title (Codex review 2026-09-24)."""
        current = _uia.win32().title(ref.hwnd) if sys.platform == "win32" else ref.title
        if _uia.is_sensitive(ref.title, self._sensitive) or _uia.is_sensitive(current, self._sensitive):
            raise PermissionError(
                "Dieses Fenster sieht sensibel aus (Bank/Login/Passwort) — davon macht Ace kein Bild."
            )
        rect = window_rect(ref.hwnd)
        own = _grab_window(ref.hwnd)
        if own is not None:
            # the window's own pixels: nothing lying over it can be in the picture
            if _uia.is_sensitive(_uia.win32().title(ref.hwnd), self._sensitive):
                raise PermissionError("Das Fenster zeigt jetzt etwas Sensibles — Bild verworfen.")
            return self._save(own, (rect[0], rect[1]), ref)
        self._refuse_overlap(ref, rect)  # fallback: a crop of the screen, checked before and after
        image, origin = _grab(rect)
        # a password manager may pop up DURING the grab: look again and throw the picture away if anything
        # changed — it is only saved (and only ever reaches a model) when both looks agree (Codex re-review)
        current = _uia.win32().title(ref.hwnd) if sys.platform == "win32" else ref.title
        if _uia.is_sensitive(current, self._sensitive) or window_rect(ref.hwnd) != rect:
            raise PermissionError("Das Fenster hat sich beim Fotografieren verändert — Bild verworfen.")
        self._refuse_overlap(ref, rect)
        return self._save(image, origin, ref)

    def _refuse_overlap(self, ref: WindowRef, rect: Rect) -> None:
        for hot in visible_sensitive(self._sensitive):
            if hot.hwnd != ref.hwnd and overlaps(rect, window_rect(hot.hwnd)):
                raise PermissionError(
                    f"„{hot.title}“ liegt über oder neben diesem Fenster — solange mache ich kein Bild."
                )

    def screen(self, rect: Rect | None = None) -> Shot:
        """A whole monitor (or ``rect``). Refused while a sensitive window is visible: a full-screen
        picture would contain it, and Ace must not carry Noah's banking window into a model prompt."""
        hot = visible_sensitive(self._sensitive)
        if hot:
            raise PermissionError(
                f"„{hot[0].title}“ ist offen — solange mache ich kein Bild vom ganzen Bildschirm. "
                "Fenster minimieren, oder ich fotografiere gezielt ein anderes Fenster."
            )
        area = rect or virtual_screen()
        image, origin = _grab(area)
        if visible_sensitive(
            self._sensitive
        ):  # popped up DURING the grab: the picture is thrown away (31.63)
            raise PermissionError("Beim Fotografieren ging ein sensibles Fenster auf — Bild verworfen.")
        return self._save(image, origin, None)


def for_vision(path: Path, max_px: int = VISION_MAX_PX, grid: bool = False) -> tuple[bytes, float]:
    """PNG bytes for the vision model plus the scale that was applied (1.0 = untouched).

    ``grid`` draws a labelled 100-px raster on the copy. Vision models place points noticeably better
    with visible reference lines — it is only used when no UIA element could be matched.
    """
    from PIL import Image, ImageDraw

    image = Image.open(path).convert("RGB")
    scale = min(1.0, max_px / max(image.width, image.height))
    if scale < 1.0:
        image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))))
    if grid:
        draw = ImageDraw.Draw(image)
        for x in range(GRID_STEP_PX, image.width, GRID_STEP_PX):
            draw.line([(x, 0), (x, image.height)], fill=(255, 0, 128), width=1)
            draw.text((x + 2, 2), str(x), fill=(255, 0, 128))
        for y in range(GRID_STEP_PX, image.height, GRID_STEP_PX):
            draw.line([(0, y), (image.width, y)], fill=(255, 0, 128), width=1)
            draw.text((2, y + 2), str(y), fill=(255, 0, 128))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue(), scale


def difference(before: Path, after: Path) -> float:
    """How much of the picture changed (0.0 = identical, 1.0 = everything). The cheap verification
    after a click: no change at all means the click did nothing."""
    from PIL import Image, ImageChops

    first = Image.open(before).convert("L")
    second = Image.open(after).convert("L")
    if first.size != second.size:
        return 1.0
    diff = ImageChops.difference(first, second)
    changed = sum(count for value, count in enumerate(diff.histogram()) if value > 12)
    return changed / float(first.width * first.height)


def register(registry: ToolRegistry, env: ToolEnv, *, camera: Camera | None = None) -> None:
    desktop_cfg = env.apps_config.get("desktop") or {}
    sensitive = tuple(str(word).lower() for word in desktop_cfg.get("sensitive_titles") or ())
    eye = camera or Camera(env.data_dir, sensitive)

    def risk_shot(args: dict[str, Any]) -> str | None:
        query = str(args.get("window", "")).strip()
        if not query:
            return None  # full screen: the camera itself refuses while a sensitive window is visible
        if _uia.is_sensitive(query, sensitive):
            return "blocked"
        try:
            ref = _uia.resolve_window(query)
        except LookupError:
            return None  # nothing to photograph; the tool says so
        return "blocked" if _uia.is_sensitive(ref.title, sensitive) else None

    @registry.tool(
        domain="desktop",
        operation="screenshot",
        mutating=False,
        name="screen.shot",
        data_class_out="sensitive",
        risk_for=risk_shot,
    )
    def shot(window: str = "") -> str:
        """Macht ein Bild vom Bildschirm oder von einem Fenster (Titel, Programm oder ``hwnd:<n>``).

        Ohne ``window`` wird der ganze Bildschirm aufgenommen — das lehnt Ace ab, solange ein sensibles
        Fenster (Bank, Login, Passwort-Manager) offen ist. Das Bild bleibt auf dem PC.
        """
        taken = eye.window(_uia.resolve_window(window)) if window.strip() else eye.screen()
        where = f"„{taken.window.title}“" if taken.window else "dem ganzen Bildschirm"
        return f"Bild von {where}: {taken.width}×{taken.height} Pixel ({taken.path.name})."
