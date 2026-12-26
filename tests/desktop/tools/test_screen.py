"""M2b camera (PLAN §10/§12): Ace may look at the screen — but never at Noah's bank window.

Pillow does the drawing here, so the picture handling (scaling, grid, before/after difference,
retention) is tested for real; only the Windows calls are stand-ins.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.tools import screen as screen_mod
from ace_desktop.tools.screen import Camera, Shot, difference, for_vision, prune
from PIL import Image


@dataclass
class FakeRef:
    hwnd: int = 5
    title: str = "Rechner"
    process: str = "calculatorapp.exe"


def picture(width: int = 40, height: int = 30, colour: str = "black") -> Image.Image:
    return Image.new("RGB", (width, height), colour)


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "image": picture(),
        "windows": [],
        "rect": (0, 0, 40, 30),
        "rects": {},
        "titles": {},
    }
    monkeypatch.setattr(screen_mod, "_grab", lambda rect: (state["image"], (rect[0], rect[1])))
    monkeypatch.setattr(screen_mod, "window_rect", lambda hwnd: state["rects"].get(hwnd, state["rect"]))

    class Win32:
        def title(self, hwnd: int) -> str:
            return state["titles"].get(hwnd, "Rechner")

    monkeypatch.setattr(screen_mod._uia, "win32", lambda: Win32())
    monkeypatch.setattr(screen_mod, "_grab_window", lambda _hwnd: state.get("own"))
    monkeypatch.setattr(screen_mod, "virtual_screen", lambda: (0, 0, 40, 30))
    monkeypatch.setattr(screen_mod._uia, "list_windows", lambda: state["windows"])
    return state


def test_a_window_picture_is_saved_and_described(desk: dict[str, Any], tmp_path: Path) -> None:
    shot = Camera(tmp_path).window(FakeRef())
    assert shot.path.exists() and shot.width == 40 and shot.window.title == "Rechner"
    assert shot.path.parent == tmp_path / "screens"


def test_a_sensitive_window_is_never_photographed(desk: dict[str, Any], tmp_path: Path) -> None:
    camera = Camera(tmp_path, ("sparkasse", "anmelden"))
    with pytest.raises(PermissionError, match="sensibel"):
        camera.window(FakeRef(title="Sparkasse — Online-Banking"))
    assert not (tmp_path / "screens").exists()


def test_no_full_screen_picture_while_a_bank_window_is_open(desk: dict[str, Any], tmp_path: Path) -> None:
    desk["windows"] = [FakeRef(title="Sparkasse — Anmelden")]
    camera = Camera(tmp_path, ("sparkasse",))
    with pytest.raises(PermissionError, match="Sparkasse"):
        camera.screen()
    desk["windows"] = [FakeRef(title="Rechner")]
    assert camera.screen().path.exists()  # bank window gone: fine again


def test_old_screenshots_are_deleted(tmp_path: Path) -> None:
    folder = tmp_path / "screens"
    folder.mkdir()
    for i in range(8):
        path = folder / f"{i}.png"
        picture(4, 4).save(path)
        import os

        os.utime(path, (i, i))  # oldest first
    assert prune(folder, keep=3) == 5
    assert sorted(p.name for p in folder.glob("*.png")) == ["5.png", "6.png", "7.png"]


def test_the_picture_for_the_model_is_scaled_down_and_gridded(tmp_path: Path) -> None:
    path = tmp_path / "big.png"
    picture(2000, 1000, "white").save(path)
    data, scale = for_vision(path, max_px=500, grid=True)
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and 0 < scale < 1
    small = Image.open(path.with_name("big.png"))
    assert small.width == 2000  # the original is not touched


def test_before_and_after_tell_whether_anything_happened(tmp_path: Path) -> None:
    before, after, same = tmp_path / "a.png", tmp_path / "b.png", tmp_path / "c.png"
    picture(20, 20, "black").save(before)
    picture(20, 20, "black").save(same)
    changed = picture(20, 20, "black")
    for x in range(20):
        for y in range(10):
            changed.putpixel((x, y), (255, 255, 255))
    changed.save(after)
    assert difference(before, same) == 0.0
    assert difference(before, after) > 0.4


def test_a_shot_knows_where_it_is_on_the_screen() -> None:
    shot = Shot(path=Path("x.png"), width=100, height=50, origin=(300, 200), window=None, taken_at=0.0)
    assert shot.rect == (300, 200, 400, 250)
    assert shot.to_screen(10, 5) == (310, 205)
    assert shot.contains(350, 210) and not shot.contains(10, 10)


def test_a_window_that_turned_into_a_login_page_is_not_photographed(
    desk: dict[str, Any], tmp_path: Path
) -> None:
    desk["titles"][5] = "Anmelden – Sparkasse"  # the title Ace resolved earlier was still harmless
    with pytest.raises(PermissionError, match="sensibel"):
        Camera(tmp_path, ("sparkasse",)).window(FakeRef(title="Rechner"))


def test_a_bank_window_lying_over_the_target_blocks_the_picture(desk: dict[str, Any], tmp_path: Path) -> None:
    bank = FakeRef(hwnd=9, title="Passwort-Manager")
    desk["windows"] = [bank]
    desk["rects"] = {5: (0, 0, 400, 300), 9: (100, 100, 300, 200)}
    with pytest.raises(PermissionError, match="Passwort-Manager"):
        Camera(tmp_path, ("passwort",)).window(FakeRef())
    desk["rects"][9] = (1000, 1000, 1200, 1200)  # far away on the other monitor: fine
    assert Camera(tmp_path, ("passwort",)).window(FakeRef()).path.exists()


def test_a_clipped_picture_knows_its_real_corner(monkeypatch: pytest.MonkeyPatch) -> None:
    """A window hanging off the left edge: the picture starts at the screen edge, not at the window."""

    class Grab:
        @staticmethod
        def grab(all_screens: bool = True) -> Image.Image:
            return picture(100, 100)

    import PIL

    monkeypatch.setattr(PIL, "ImageGrab", Grab, raising=False)
    monkeypatch.setitem(__import__("sys").modules, "PIL.ImageGrab", Grab)
    monkeypatch.setattr(screen_mod, "virtual_screen", lambda: (0, 0, 100, 100))
    image, origin = screen_mod._grab((-20, 10, 50, 60))
    assert origin == (0, 10) and image.width == 50


def test_a_password_manager_popping_up_during_the_grab_throws_the_picture_away(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def grab_while_it_pops_up(rect: Any) -> Any:
        desk["windows"] = [FakeRef(hwnd=9, title="Passwort-Manager")]
        desk["rects"][9] = (0, 0, 400, 300)
        return desk["image"], (rect[0], rect[1])

    monkeypatch.setattr(screen_mod, "_grab", grab_while_it_pops_up)
    with pytest.raises(PermissionError, match="Passwort-Manager"):
        Camera(tmp_path, ("passwort",)).window(FakeRef())
    assert not (tmp_path / "screens").exists() or list((tmp_path / "screens").glob("*.png")) == []


def test_the_windows_own_pixels_are_used_when_windows_can_render_them(
    desk: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PrintWindow captures only this window — a popup over it cannot be in the picture (Codex)."""
    desk["own"] = picture(40, 30, "white")
    monkeypatch.setattr(screen_mod, "_grab", lambda _rect: pytest.fail("no screen crop needed"))
    desk["windows"] = [FakeRef(hwnd=9, title="Passwort-Manager")]  # even over it: not in the picture
    shot = Camera(tmp_path, ("passwort",)).window(FakeRef())
    assert shot.path.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_every_open_window_can_be_photographed_without_a_handle_overflow() -> None:
    """Noah's live test 2026-09-25: "argument 1: OverflowError: int too long to convert" on every pc.do —
    64-bit GDI handles went through ctypes without argtypes."""
    from ace_desktop.tools import windows as win
    from ace_desktop.tools.screen import _grab_window

    for window in win.enum_windows():
        _grab_window(window.hwnd)  # an image or None (app refuses) — never an exception
