"""Codex round 42 — video generation (plan-audit-gaps-42.md): the fixes, each pinned by a test."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ace_desktop.brain_keeper import Vault
from ace_desktop.studio_media import FetchError
from ace_desktop.video_gen import _remote_in
from test_studio_desk import Runner, make_video, studio, vault  # noqa: F401 — ``vault`` is the fixture


def test_42_03_only_namespace_names_are_exempt_and_hidden_addresses_count() -> None:
    assert not _remote_in('<svg xmlns="http://www.w3.org/2000/svg">')
    assert _remote_in('<video src="https://www.w3.org/x.mp4">')
    assert _remote_in('<video src="http://www.w3.org/2000/svg">')  # r1: a namespace name only as xmlns
    assert not _remote_in('document.createElementNS("http://www.w3.org/2000/svg", "circle")')
    assert _remote_in('src="https&#58;//evil.example/a"')
    assert _remote_in('fetch("https:\\/\\/evil.example")')


def test_42_05_a_link_without_a_checked_video_is_never_fertig(vault: Vault, tmp_path: Path) -> None:  # noqa: F811
    def no_fetch(url: str, folder: Path, name: str, **kw: Any) -> Path:
        raise FetchError("kein Video unter dem Link")

    desk, _led = studio(vault, tmp_path, Runner(), core=True, fetch=no_fetch)
    window, spoken = make_video(desk)
    assert "fertig" not in window["data"]["text"] and "nicht bestätigt" in spoken


def test_42_07_without_the_claude_cli_nothing_is_reserved(vault: Vault, tmp_path: Path) -> None:  # noqa: F811
    from ace_desktop.studio_desk import StudioError

    desk, led = studio(vault, tmp_path, Runner(), core=True)

    def missing() -> str:
        raise StudioError("Claude-CLI fehlt")

    idea, cost, _why = desk.quote()  # the idea run still had its CLI; it is gone before the paid part
    desk._exe = missing
    window = desk.render(idea, cost if cost is not None else 30)[0][0]
    assert "Claude-CLI fehlt" in window["data"]["text"] and led.used_today("Higgsfield") == 0
