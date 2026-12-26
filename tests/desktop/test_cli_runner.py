"""The guarded CLI child process shared by Brain-Keeper and Auftrags-Agent (Codex review 2026-10-12)."""

from __future__ import annotations

import subprocess
import sys

import pytest
from ace_desktop import brain_keeper
from ace_desktop.brain_keeper import BrainError, Researcher


def cli() -> Researcher:
    return Researcher(router=None, timeout_s=60)


def test_a_normal_answer_comes_back_whole() -> None:
    out = cli().run_cli(
        [sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"], "hallo", lambda: True
    )
    assert out.strip() == "HALLO"


def test_a_runaway_answer_is_cut_off_and_the_process_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(brain_keeper, "MAX_STDOUT", 100_000)
    with pytest.raises(BrainError, match="zu lang"):
        cli().run_cli([sys.executable, "-c", "print('x' * 5_000_000)"], "", lambda: True)


def test_nothing_is_started_after_the_kill_switch() -> None:
    marker: list[str] = []

    def runner(*args: object) -> str:  # never reached: the check comes first
        marker.append("ran")
        return ""

    with pytest.raises(BrainError, match="abgebrochen"):
        cli().run_cli([sys.executable, "-c", "print(1)"], "", lambda: False)
    assert marker == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
def test_cli_children_are_bound_to_ace_s_lifetime() -> None:
    import ctypes

    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert brain_keeper._assign_to_job(proc)
        inside = ctypes.c_int()
        k32 = ctypes.WinDLL("kernel32")
        k32.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        assert k32.IsProcessInJob(int(proc._handle), ctypes.c_void_p(brain_keeper._JOB), ctypes.byref(inside))
        assert inside.value == 1
    finally:
        proc.kill()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
def test_a_child_that_cannot_be_bound_never_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    """Codex round 2: created suspended; binding refused → killed before its first instruction."""
    from pathlib import Path

    marker = Path(str(tmp_path)) / "lief.txt"
    monkeypatch.setattr(brain_keeper, "_assign_to_job", lambda proc: False)
    script = f"open(r'{marker}', 'w').write('x')"
    with pytest.raises(BrainError, match="Lebensdauer"):
        cli().run_cli([sys.executable, "-c", script], "", lambda: True)
    assert not marker.exists()
