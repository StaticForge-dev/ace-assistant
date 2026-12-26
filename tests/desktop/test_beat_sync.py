"""M6d rest: Noah's Beat-Sync editor as a content tool — the edit becomes a fingerprinted clip."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from ace_desktop.content_desk import BeatSync, ContentDesk, ContentError
from ace_desktop.reflex.content import parse
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"


@pytest.fixture
def setup(tmp_path: Path) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="beat",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    editor = tmp_path / "editor"
    (editor / "out").mkdir(parents=True)
    calls: list[list[str]] = []
    result = {"path": editor / "out" / "clip_hard_1.mp4"}

    def runner(argv: list[str], cwd: Path, timeout: float) -> str:
        calls.append(argv)
        result["path"].write_bytes(b"video")
        return f"Ingest: x\nSchnitt: ...\nFertig: {result['path']}\n"

    desk = ContentDesk(kernel=kernel, db=Database(tmp_path / "c.db"), settings=None, platforms={},
                       probe=lambda p: 14.0, beat_sync=BeatSync(editor, runner=runner))  # fmt: skip

    class S:
        pass

    s = S()
    s.desk, s.calls, s.result, s.editor, s.kernel = desk, calls, result, editor, kernel  # type: ignore[attr-defined]
    return s


def test_a_beat_edit_becomes_a_registered_clip(setup: Any) -> None:
    clip = setup.desk.beat_cut("https://www.youtube.com/watch?v=abc", 128, 8, "hard")
    assert clip.job == "beat-sync-hard" and len(clip.sha256) == 64
    argv = setup.calls[0]
    assert argv[1:] == ["-m", "src.cli", "cut", "--bpm", "128", "--bars", "8", "--preset", "hard", "--",
                        "https://www.youtube.com/watch?v=abc"]  # fmt: skip
    assert setup.desk.clip(clip.id) is not None


@pytest.mark.parametrize(
    ("video", "bpm", "bars", "preset"),
    [("http://evil.example/x", 128, 8, "hard"), ("https://x.example/v", 300, 8, "hard"),
     ("https://x.example/v", 128, 0, "hard"), ("https://x.example/v", 128, 8, "rm -rf")],
)  # fmt: skip
def test_bad_inputs_never_start_the_editor(
    setup: Any, video: str, bpm: float, bars: int, preset: str
) -> None:
    with pytest.raises(ContentError):
        setup.desk.beat_cut(video, bpm, bars, preset)
    assert setup.calls == []


def test_a_result_outside_the_out_folder_is_refused(setup: Any, tmp_path: Path) -> None:
    setup.result["path"] = tmp_path / "elsewhere.mp4"
    with pytest.raises(ContentError, match="out-Ordner"):
        setup.desk.beat_cut("https://x.example/v", 128, 8, "hard")


def test_kill_switch_stops_before_the_editor(setup: Any) -> None:
    setup.kernel.killswitch.trigger("test")
    try:
        with pytest.raises(Exception):  # noqa: B017 — whatever the kill switch raises
            setup.desk.beat_cut("https://x.example/v", 128, 8, "hard")
        assert setup.calls == []
    finally:
        setup.kernel.killswitch.clear("noah")


@pytest.mark.parametrize(
    ("sentence", "args"),
    [
        ("Schneid https://www.youtube.com/watch?v=abc auf 128 BPM, 8 Takte",
         {"video": "https://www.youtube.com/watch?v=abc", "bpm": 128, "bars": 8}),
        ("Mach aus https://x.example/v einen Edit mit 140 bpm und 16 Takten, chaos",
         {"video": "https://x.example/v", "bpm": 140, "bars": 16, "preset": "chaos"}),
    ],
)  # fmt: skip
def test_reflex(sentence: str, args: dict[str, Any]) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "content.beat_cut" and call.args == args


def test_clips_sentence_still_goes_to_clipcutter() -> None:
    call = parse("Mach aus https://x.example/v 3 Clips")
    assert call is not None and call.tool == "content.make_clips"


def test_the_tool_refuses_a_bad_request_before_starting(setup: Any) -> None:
    with pytest.raises(ContentError):
        setup.desk.check_beat("https://x.example/v", 128, 8, "rm -rf")
    assert setup.desk.check_beat(" https://x.example/v ", 128, 8, "hard") == "https://x.example/v"


def test_kill_switch_after_the_edit_registers_nothing(setup: Any) -> None:
    def runner(argv: list[str], cwd: Path, timeout: float) -> str:
        setup.result["path"].write_bytes(b"video")
        setup.kernel.killswitch.trigger("test")  # „Ace stopp“ while the editor runs
        return f"Fertig: {setup.result['path']}\n"

    setup.desk.beat_sync = BeatSync(setup.editor, runner=runner)
    try:
        with pytest.raises(Exception):  # noqa: B017
            setup.desk.beat_cut("https://x.example/v", 128, 8, "hard")
        assert setup.desk._db.query("SELECT COUNT(*) FROM content_clips")[0][0] == 0
    finally:
        setup.kernel.killswitch.clear("noah")


def test_the_editor_never_starts_when_stopped(tmp_path: Path) -> None:
    beat = BeatSync(tmp_path)
    with pytest.raises(ContentError, match="abgebrochen"):
        beat._run(["definitely-not-run"], lambda: False)


def test_relative_paths_are_anchored(setup: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "local.mp4").write_bytes(b"v")
    assert setup.desk.check_beat("local.mp4", 128, 8, "hard") == str((tmp_path / "local.mp4").resolve())

    def runner(argv: list[str], cwd: Path, timeout: float) -> str:
        (cwd / "out" / "rel.mp4").write_bytes(b"video")
        return "Fertig: out/rel.mp4"

    monkeypatch.chdir(tmp_path.parent)  # Ace's own folder differs from the editor's
    path = BeatSync(setup.editor, runner=runner).cut("https://x.example/v", 128, 8, "hard", lambda: True)
    assert path == (setup.editor / "out" / "rel.mp4").resolve()


def test_network_paths_are_refused_without_touching_the_drive(setup: Any) -> None:
    with pytest.raises(ContentError, match="Netzwerkpfad"):
        setup.desk.check_beat(r"\\server\share\v.mp4", 128, 8, "hard", touch_fs=False)
    assert setup.desk.check_beat(r"Z:\missing.mp4", 128, 8, "hard", touch_fs=False) == r"Z:\missing.mp4"


def test_aborting_the_producer_stops_the_render(setup: Any, tmp_path: Path) -> None:
    """Codex (Agenten round 3): „Brich den Producer ab“ must end Beat-Sync like the kill switch does."""
    from ace_desktop import agents as agents_mod
    from ace_desktop.agents import AgentBoard

    board = AgentBoard(Database(tmp_path / "board.db"))
    seen: list[bool] = []

    def cut(video: str, bpm: float, bars: int, preset: str, allowed: Any) -> Path:
        seen.append(allowed())
        board.cancel("producer")
        seen.append(allowed())
        raise ContentError("Beat-Sync abgebrochen.")

    setup.desk.beat_sync.cut = cut
    with board.activity("producer", "Beat-Sync"), pytest.raises(ContentError):
        setup.desk.beat_cut("https://www.youtube.com/watch?v=abc", 128, 8, "hard")
    assert seen == [True, False]
    assert agents_mod.should_stop() is False


def test_add_clip_registers_a_short_video_and_respects_a_stop(setup: Any, tmp_path: Path) -> None:
    video = tmp_path / "clip_01_Katzen.mp4"
    video.write_bytes(b"video")
    with pytest.raises(ContentError, match="Abgebrochen"):
        setup.desk.add_clip(video, "short-video", lambda: False)
    assert setup.desk.clips() == []
    clip = setup.desk.add_clip(video, "short-video")
    assert clip.job == "short-video" and setup.desk.clips()[0].id == clip.id


def test_a_missing_editor_is_told_before_anything_starts(tmp_path: Path) -> None:
    """Codex audit 9.09: no editor venv → an honest „nicht gefunden“, nothing launched."""
    beat = BeatSync(tmp_path)
    assert "nicht gefunden" in (beat.missing() or "")
    with pytest.raises(ContentError, match="nicht gefunden"):
        beat.cut("https://x.example/v", 128, 8, "hard", lambda: True)


def test_a_crashing_editor_is_an_honest_error_and_the_next_cut_works(tmp_path: Path) -> None:
    """Codex audit 9.09 (Disconnect/Retry), end to end through ``cut()``: a stand-in editor in a real venv
    (``python -m src.cli cut …`` in its own folder) crashes once, then delivers — the first cut ends with a
    clear error and no result, the second returns the real file inside ``out``."""
    import subprocess
    import sys

    editor = tmp_path / "editor"
    (editor / "src").mkdir(parents=True)
    (editor / "out").mkdir()
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(editor / ".venv")], check=True)  # noqa: S603
    (editor / "src" / "cli.py").write_text(
        "import pathlib, sys\n"
        "flag = pathlib.Path('crashed')\n"
        "if not flag.exists():\n"
        "    flag.write_text('1')\n"
        "    sys.exit(3)\n"
        "assert sys.argv[1:4] == ['cut', '--bpm', '128'] and sys.argv[-2] == '--'\n"
        "pathlib.Path('out/clip_hard_1.mp4').write_bytes(b'video')\n"
        "print('Fertig: out/clip_hard_1.mp4')\n",
        "utf-8",
    )
    beat = BeatSync(editor)
    assert beat.missing() is None
    with pytest.raises(ContentError, match="meldet einen Fehler"):
        beat.cut("https://x.example/v", 128, 8, "hard", lambda: True)
    assert not (editor / "out" / "clip_hard_1.mp4").exists()
    path = beat.cut("https://x.example/v", 128, 8, "hard", lambda: True)
    assert path == (editor / "out" / "clip_hard_1.mp4").resolve() and path.read_bytes() == b"video"
