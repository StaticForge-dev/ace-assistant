"""Live M2 test 5.12.: a window that just opened still animates — click_on looks again once, never more."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_desktop.tools import hands
from ace_desktop.tools.hands import Guard, Hands, InputError, MovedError
from ace_kernel.killswitch import KillSwitch


def _hands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results: list[object]) -> tuple[Hands, list[int]]:
    built = Hands(Guard(sensitive=(), allowed=(), settle_s=0.0), None, KillSwitch(tmp_path / "k.json"), tuple)  # type: ignore[arg-type]
    calls: list[int] = []

    def once(locator: object, window: str, what: str) -> str:
        calls.append(1)
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return str(result)

    monkeypatch.setattr(built, "_click_on_once", once)
    monkeypatch.setattr(hands, "MOVED_RETRY_S", 0.0)
    return built, calls


def test_moved_target_is_found_again_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built, calls = _hands(tmp_path, monkeypatch, [MovedError("verschoben"), "Geklickt"])
    assert built.click_on(None, "hwnd:1", "clearButton") == "Geklickt"  # type: ignore[arg-type]
    assert len(calls) == 2


def test_still_moving_gives_up_after_one_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built, calls = _hands(tmp_path, monkeypatch, [MovedError("a"), MovedError("b"), "nie"])
    with pytest.raises(MovedError):
        built.click_on(None, "hwnd:1", "x")  # type: ignore[arg-type]
    assert len(calls) == 2


def test_other_errors_are_never_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built, calls = _hands(tmp_path, monkeypatch, [InputError("verdeckt"), "nie"])
    with pytest.raises(InputError):
        built.click_on(None, "hwnd:1", "x")  # type: ignore[arg-type]
    assert len(calls) == 1
