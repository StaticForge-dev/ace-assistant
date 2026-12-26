"""media.*: Core Audio backend (faked) and the virtual-key fallback; a live read-only check."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import media as media_mod
from ace_kernel.executor import Outcome
from ace_kernel.tools import ToolRegistry
from conftest import windows_only


class FakeAudio:
    def __init__(self, percent: int = 40, muted: bool = False) -> None:
        self.percent, self.muted = percent, muted

    def get(self) -> tuple[int, bool]:
        return self.percent, self.muted

    def set_percent(self, percent: int) -> None:
        self.percent = percent
        if percent > 0:
            self.muted = False

    def set_mute(self, muted: bool) -> None:
        self.muted = muted


@pytest.fixture
def presses() -> list[tuple[int, int]]:
    return []


def _setup(
    registry: ToolRegistry, env: ToolEnv, presses: list[tuple[int, int]], audio: FakeAudio | None
) -> None:
    media_mod.register(registry, env, audio=audio, press=lambda vk, n: presses.append((vk, n)))


def test_core_audio_sets_exact_values(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], presses: list[tuple[int, int]]
) -> None:
    audio = FakeAudio(percent=95, muted=True)
    _setup(registry, env, presses, audio)
    assert call("media.volume_set", percent=30).ok and audio.percent == 30 and not audio.muted
    audio.percent = 95
    assert "100 Prozent" in call("media.volume_step", direction="up", step=10).result
    assert call("media.volume_step", direction="down").ok and audio.percent == 90
    assert call("media.mute", muted=True).ok and audio.muted
    assert call("media.mute", muted=False).ok and not audio.muted
    assert presses == []


def test_ranges_are_validated(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], presses: list[tuple[int, int]]
) -> None:
    _setup(registry, env, presses, FakeAudio())
    assert "zwischen 0 und 100" in call("media.volume_set", percent=150).error["message_de"]
    assert call("media.volume_step", direction="up", step=0).status == "error"
    assert call("media.volume_step", direction="sideways").error["code"] == "ARGS_INVALID"


def test_key_fallback_approximates(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], presses: list[tuple[int, int]]
) -> None:
    _setup(registry, env, presses, None)
    assert "etwa 30 Prozent" in call("media.volume_set", percent=30).result
    assert presses == [(media_mod.VK_VOLUME_DOWN, 50), (media_mod.VK_VOLUME_UP, 15)]
    presses.clear()
    assert call("media.volume_step", direction="down", step=10).ok
    assert call("media.mute", muted=True).ok
    assert presses == [(media_mod.VK_VOLUME_DOWN, 5), (media_mod.VK_VOLUME_MUTE, 1)]


@pytest.mark.parametrize(
    ("action", "vk"),
    [
        ("play_pause", media_mod.VK_MEDIA_PLAY_PAUSE),
        ("next", media_mod.VK_MEDIA_NEXT_TRACK),
        ("previous", media_mod.VK_MEDIA_PREV_TRACK),
    ],
)
def test_media_keys(
    registry: ToolRegistry,
    env: ToolEnv,
    call: Callable[..., Outcome],
    presses: list[tuple[int, int]],
    action: str,
    vk: int,
) -> None:
    _setup(registry, env, presses, FakeAudio())
    assert call("media.control", action=action).ok and presses == [(vk, 1)]


@windows_only
def test_core_audio_reads_and_rewrites_the_same_volume() -> None:
    """Live but change-free: read the volume and write back exactly the same value."""
    audio = media_mod.default_audio()
    if audio is None:
        pytest.skip("no Core Audio output device")
    percent, muted = audio.get()
    assert 0 <= percent <= 100
    if not muted:
        audio.set_percent(percent)
        assert audio.get() == (percent, muted)


class FakeSession:
    def __init__(self) -> None:
        self.level, self.muted = 1.0, True

    def SetMasterVolume(self, level: float, _ctx: object) -> None:  # noqa: N802 — COM name
        self.level = level

    def GetMute(self) -> bool:  # noqa: N802
        return self.muted

    def SetMute(self, muted: int, _ctx: object) -> None:  # noqa: N802
        self.muted = bool(muted)


def test_one_app_gets_its_own_volume_and_the_system_volume_stays(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], presses: list[tuple[int, int]]
) -> None:
    """Noah 2026-09-25: "er konnte die Lautstärke nicht von Spotify ändern, nur meine generelle"."""
    from ace_desktop.tools.app_volume import set_app_volume

    spotify, chrome = FakeSession(), FakeSession()
    sessions = lambda: [("spotify.exe", spotify), ("chrome.exe", chrome)]  # noqa: E731
    system = FakeAudio(percent=80)
    media_mod.register(
        registry,
        env,
        audio=system,
        press=lambda vk, n: presses.append((vk, n)),
        app_sessions=lambda app, percent: set_app_volume(app, percent, sessions),
    )
    assert call("media.app_volume", app="Spotify", percent=20).result == "Spotify auf 20 Prozent."
    assert abs(spotify.level - 0.2) < 1e-6 and not spotify.muted
    assert chrome.level == 1.0 and system.percent == 80  # only Spotify changed
    assert "spielt gerade nichts" in call("media.app_volume", app="Discord", percent=50).error["message_de"]


def test_one_app_name_never_turns_down_a_similar_one() -> None:
    """Codex review 2026-09-25: "OBS" must not also turn down Obsidian."""
    from ace_desktop.tools.app_volume import set_app_volume

    obs, obsidian = FakeSession(), FakeSession()
    sessions = lambda: [("obs64.exe", obs), ("Obsidian.exe", obsidian)]  # noqa: E731
    assert set_app_volume("OBS", 30, sessions) == 1  # obs64.exe — the bitness suffix is no other program
    assert abs(obs.level - 0.3) < 1e-6 and obsidian.level == 1.0  # Obsidian untouched
    with pytest.raises(ValueError, match="Ton kommt gerade von: obs, obsidian"):
        set_app_volume("Discord", 30, sessions)
