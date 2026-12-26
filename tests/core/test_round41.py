"""Codex round 41 — content posting (PLAN §12/§14): each fix pinned by a test (plan-audit-gaps-41.md)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ace_core.social import PostStore, SocialTransient, caption_problem, publish_due
from ace_core.social_platforms import YouTube

from .test_social import SETTINGS, Clock, FakePlatform, _plan
from .test_social_platforms import CHANNEL, KEYS, POST


def test_41_16_every_invisible_format_character_is_refused() -> None:
    for sneaky in (f"k{chr(0x2060)}auf", f"{chr(0xFEFF)}Text", f"a{chr(0xAD)}b", f"x{chr(0x180E)}y"):
        assert "Steuerzeichen" in (caption_problem("youtube", "Titel", sneaky, SETTINGS) or "")
    assert caption_problem("youtube", "Titel", "Zeile 1\nZeile 2 #trading", SETTINGS) is None


def test_41_02_the_pc_without_its_reviewer_holds_the_post(tmp_path: Path) -> None:
    from ace_kernel.db import Database

    clock = Clock()
    store = PostStore(Database(tmp_path / "s.db"), clock=clock)
    post = _plan(store, clock)
    platform = FakePlatform()
    video = tmp_path / "v.mp4"
    video.write_bytes(b"v")
    report = publish_due(
        store, SETTINGS, {"youtube": platform}, lambda art: (video, "sha-1"), allowed=lambda: True,
        reviewer=None, require_review=True,
    )  # fmt: skip
    assert report.held == [post.id] and platform.uploads == 0


class PagedGoogle:
    """60 foreign uploads on top of ours: the marker is on page 2; ``pages`` = how many pages exist."""

    def __init__(self, pages: int) -> None:
        self.pages = pages

    def __call__(self, method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN204
        if url.startswith("https://oauth2.googleapis.com/token"):
            return 200, {}, json.dumps({"access_token": "ya29.x", "expires_in": 3599}).encode()
        if "/channels" in url:
            uploads = {
                "items": [{"id": "UCnoah123456", "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]
            }
            return 200, {}, json.dumps(uploads).encode()
        if "/playlistItems" in url:
            page = int(url.split("pageToken=p")[1].split("&")[0]) if "pageToken=" in url else 0
            items = [{"contentDetails": {"videoId": f"v{page}-{i}"}} for i in range(50)]
            more = {"nextPageToken": f"p{page + 1}"} if page + 1 < self.pages else {}
            return 200, {}, json.dumps({"items": items} | more).encode()
        if "/videos" in url:
            ids = url.split("id=")[1].split("&")[0].split("%2C")
            items = [{"id": v, "snippet": {"tags": ["ace-p1" if v == "v1-7" else "x"]}} for v in ids]
            return 200, {}, json.dumps({"items": items}).encode()
        raise AssertionError(url)


def test_41_13_the_lookup_pages_back_and_never_calls_an_unsearched_list_absent() -> None:
    assert YouTube(KEYS.get, request=PagedGoogle(pages=3)).find(POST, CHANNEL) == "v1-7"
    deep = PagedGoogle(pages=YouTube.FIND_PAGES + 5)
    other = type(POST)(*[*POST.__dict__.values()][:9], "ace-elsewhere", *[*POST.__dict__.values()][10:])
    try:
        YouTube(KEYS.get, request=deep).find(other, CHANNEL)
    except SocialTransient as exc:
        assert "nicht vollständig" in str(exc)
    else:
        raise AssertionError("an unsearched rest must stay unknown")
