"""PLAN §12.3: „Dateityp/Dauer/Auflösung passen zur Plattform“ — deterministic, before a post is planned."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from ace_core.social import VideoInfo, hard_problem, video_problem
from ace_desktop.content_desk import probe_video

SHORT = VideoInfo("mov", "h264", 45.0, 1080, 1920, 30.0, "yuv420p", "aac", 48_000, 2, 50 * 2**20)


def with_(**changes: object) -> VideoInfo:
    return VideoInfo(**{**SHORT.__dict__, **changes})


def test_a_normal_vertical_clip_fits_everywhere() -> None:
    for platform in ("youtube", "instagram", "tiktok"):
        assert video_problem(platform, SHORT) is None


@pytest.mark.parametrize(
    ("platform", "video", "what"),
    [
        ("instagram", with_(family="webm", codec="vp9"), "Dateiformat"),
        ("instagram", with_(family="matroska"), "Dateiformat"),  # an MKV renamed to .mp4
        ("instagram", with_(width=2160, height=3840), "Breite"),  # wider than 1920 px
        ("instagram", with_(seconds=2.0), "Dauer"),
        ("instagram", with_(audio="pcm_s16le"), "Ton"),
        ("instagram", with_(pix_fmt="yuv422p"), "Farbformat"),
        ("instagram", with_(audio_hz=96_000), "Hz"),  # Codex round 2
        ("instagram", with_(audio_channels=6), "Kanäle"),
        ("instagram", with_(size=2 * 2**30), "Dateigröße"),
        ("tiktok", with_(size=5 * 2**30), "Dateigröße"),
        ("tiktok", with_(width=320, height=568), "Auflösung"),  # under 360 px
        ("tiktok", with_(fps=15.0), "Bildrate"),
        ("tiktok", with_(seconds=601.0), "Dauer"),
        ("youtube", with_(width=160, height=120), "Auflösung"),  # under Ace's 240-px floor
        ("youtube", with_(seconds=0.5), "Dauer"),
    ],
)
def test_what_a_platform_would_refuse_is_named_and_hard(platform: str, video: VideoInfo, what: str) -> None:
    problem = video_problem(platform, video)
    assert problem is not None and what in problem and hard_problem(problem)


@pytest.mark.parametrize(
    ("platform", "video"),
    [
        ("youtube", with_(family="mov", codec="prores", pix_fmt="yuv422p10le", audio="pcm_s16le")),
        ("youtube", with_(family="avi", codec="mpeg4", width=1920, height=1080)),
        ("instagram", with_(width=1080, height=4320, audio="")),  # tall, silent: documented limits only
        ("tiktok", with_(width=360, height=4096)),
        ("tiktok", with_(width=4096, height=360, audio="mp3")),
    ],
)
def test_documented_limits_only_no_invented_ones(platform: str, video: VideoInfo) -> None:
    """Codex round 1: YouTube takes ProRes/AVI; no long-side/aspect limits where none are documented."""
    assert video_problem(platform, video) is None


def test_unreadable_or_unknown_is_refused() -> None:
    assert video_problem("youtube", None) and video_problem("myspace", SHORT)
    assert video_problem("youtube", with_(width=0))


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg fehlt")


def _make(path: Path, *extra: str) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=360x640:rate=30:duration=4",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", *extra, str(path)],
        check=True, timeout=60,
    )  # fmt: skip
    return path


@needs_ffmpeg
def test_probe_reads_a_real_video(tmp_path: Path) -> None:
    info = probe_video(_make(tmp_path / "clip.mp4"))
    assert info is not None
    assert (info.family, info.codec, info.width, info.height, info.pix_fmt, info.audio) == (
        "mov", "h264", 360, 640, "yuv420p", "aac",
    )  # fmt: skip
    assert 3.5 <= info.seconds <= 4.5 and info.fps == pytest.approx(30.0)
    assert video_problem("tiktok", info) is None and video_problem("instagram", info) is None
    broken = tmp_path / "kaputt.mp4"
    broken.write_bytes(b"kein video")
    assert probe_video(broken) is None


@needs_ffmpeg
def test_the_bytes_decide_not_the_file_name(tmp_path: Path) -> None:
    """Codex round 1: a Matroska file named .mp4 is still Matroska — Instagram refuses it."""
    mkv = _make(tmp_path / "echt.mkv")
    renamed = mkv.rename(tmp_path / "verkleidet.mp4")
    info = probe_video(renamed)
    assert info is not None and info.family == "matroska"
    assert "Dateiformat" in (video_problem("instagram", info) or "")


@needs_ffmpeg
def test_real_webm_is_webm(tmp_path: Path) -> None:
    clip = tmp_path / "clip.webm"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=360x640:rate=30:duration=4",
         "-c:v", "libvpx-vp9", "-b:v", "200k", "-an", str(clip)],
        check=True, timeout=120,
    )  # fmt: skip
    info = probe_video(clip)
    assert info is not None and (info.family, info.codec) == ("webm", "vp9")
    assert video_problem("tiktok", info) is None


@needs_ffmpeg
def test_the_average_frame_rate_counts(tmp_path: Path) -> None:
    """Codex round 2: the average rate, not ffprobe's timestamp base."""
    info = probe_video(_make(tmp_path / "clip.mp4"))
    assert info is not None and info.fps == pytest.approx(30.0) and info.size > 0
    assert (info.audio_hz, info.audio_channels) == (44_100, 1)


def test_instagram_bitrate_is_capped() -> None:
    """Codex round 3: ≤ 25 Mbit/s — 10 s at 40 Mbit/s is refused even though the file is small."""
    fast = with_(seconds=10.0, size=50_000_000)  # 40 Mbit/s
    assert "Bitrate" in (video_problem("instagram", fast) or "")
    assert video_problem("tiktok", fast) is None


@needs_ffmpeg
def test_matroska_with_webm_codecs_is_still_matroska(tmp_path: Path) -> None:
    """Codex round 3: VP9 in an .mkv is not WebM — the DocType in the file decides."""
    mkv = tmp_path / "clip.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=360x640:rate=30:duration=4",
         "-c:v", "libvpx-vp9", "-b:v", "200k", "-an", "-f", "matroska", str(mkv)],
        check=True, timeout=120,
    )  # fmt: skip
    info = probe_video(mkv.rename(tmp_path / "verkleidet.webm"))
    assert info is not None and info.family == "matroska"
    assert "Dateiformat" in (video_problem("tiktok", info) or "")
