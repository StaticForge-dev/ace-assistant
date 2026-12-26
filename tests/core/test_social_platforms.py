"""M6d platform adapters against fakes (no keys yet): YouTube private upload + marker lookup, TikTok draft."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_core.social import Channel, Post, SocialNotStarted, SocialRejected, SocialTransient
from ace_core.social_platforms import InstagramReels, TikTokDraft, YouTube

KEYS = {"YOUTUBE_CLIENT_ID": "cid", "YOUTUBE_CLIENT_SECRET": "sec", "YOUTUBE_REFRESH_TOKEN": "rt",
        "TIKTOK_ACCESS_TOKEN": "tt-token"}  # fmt: skip
CHANNEL = Channel("yt-main", "youtube", "Noah", "private", "UCnoah123456")
POST = Post(
    "p1", "yt-main", "youtube", "art", "sha", "Titel", "Text #trading", "noah:1", "bind", "ace-p1",
    "2026-10-04T12:00:00.000Z", "uploading", None, "lease", None, None,
)  # fmt: skip


class FakeGoogle:
    def __init__(self) -> None:
        self.videos: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.token_status = 200
        self.lose_put_answer = False
        self.channel_id = "UCnoah123456"

    def __call__(self, method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN204
        self.calls.append((method, url.split("?")[0]))
        if url.startswith("https://oauth2.googleapis.com/token"):
            if self.token_status != 200:
                return self.token_status, {}, b"{}"
            return 200, {}, json.dumps({"access_token": "ya29.x", "expires_in": 3599}).encode()
        assert headers.get("Authorization") == "Bearer ya29.x"
        if method == "POST" and "/upload/youtube/v3/videos" in url:
            self.meta = json.loads(body)
            return 200, {"location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=abc"}, b""
        if method == "PUT":
            assert isinstance(body, Path)
            vid = f"v{len(self.videos) + 1}"
            self.videos[vid] = self.meta
            if self.lose_put_answer:
                raise TimeoutError("answer lost")
            return 200, {}, json.dumps({"id": vid}).encode()
        if "/channels" in url and "part=id" in url:
            return 200, {}, json.dumps({"items": [{"id": self.channel_id}]}).encode()
        if "/channels" in url:
            return (
                200,
                {},
                json.dumps(
                    {
                        "items": [
                            {
                                "id": self.channel_id,
                                "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}},
                            }
                        ]
                    }
                ).encode(),
            )
        if "/playlistItems" in url:
            items = [{"contentDetails": {"videoId": v}} for v in self.videos]
            return 200, {}, json.dumps({"items": items}).encode()
        if "/videos" in url:
            items = [{"id": v, "snippet": m["snippet"]} for v, m in self.videos.items()]
            return 200, {}, json.dumps({"items": items}).encode()
        raise AssertionError(url)


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x" * 1000)
    return path


def test_youtube_uploads_private_with_marker_and_finds_it_again(video: Path) -> None:
    google = FakeGoogle()
    yt = YouTube(KEYS.get, request=google, clock=lambda: datetime(2026, 10, 4, tzinfo=UTC))
    assert yt.connected()
    assert yt.upload(POST, video, CHANNEL, lambda: True) == "v1"
    assert google.meta["status"]["privacyStatus"] == "private" and google.meta["snippet"]["tags"] == [
        "ace-p1"
    ]
    assert yt.find(POST, CHANNEL) == "v1"
    other = Post(*[*POST.__dict__.values()][:9], "ace-other", *[*POST.__dict__.values()][10:])
    assert yt.find(other, CHANNEL) is None


def test_youtube_lost_answer_is_found_not_reuploaded(video: Path) -> None:
    google = FakeGoogle()
    google.lose_put_answer = True
    yt = YouTube(KEYS.get, request=google, clock=lambda: datetime(2026, 10, 4, tzinfo=UTC))
    with pytest.raises(TimeoutError):
        yt.upload(POST, video, CHANNEL, lambda: True)
    assert yt.find(POST, CHANNEL) == "v1"


def test_youtube_login_failure_means_nothing_started(video: Path) -> None:
    google = FakeGoogle()
    google.token_status = 401
    yt = YouTube(KEYS.get, request=google, clock=lambda: datetime(2026, 10, 4, tzinfo=UTC))
    with pytest.raises(SocialNotStarted):
        yt.upload(POST, video, CHANNEL, lambda: True)
    assert all("upload" not in url for _m, url in google.calls)
    assert not YouTube({}.get, request=google).connected()


def test_tiktok_is_only_a_draft(video: Path) -> None:
    seen: list[tuple[str, str]] = []

    def tiktok(method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN202
        seen.append((method, url))
        if method == "GET":
            return 200, {}, json.dumps({"data": {"user": {"open_id": "open-noah-1"}}}).encode()
        if method == "POST":
            assert "/inbox/" in url  # the draft endpoint — never direct posting
            return (
                200,
                {},
                json.dumps(
                    {"data": {"upload_url": "https://upload.tiktok.test/x", "publish_id": "pub1"}}
                ).encode(),
            )
        return 201, {}, b""

    tt = TikTokDraft(KEYS.get, request=tiktok)
    assert (
        tt.upload(POST, video, Channel("tt", "tiktok", "TikTok", "private", "open-noah-1"), lambda: True)
        == "pub1"
    )
    with pytest.raises(SocialTransient):
        tt.find(POST, Channel("tt", "tiktok", "TikTok"))


def test_instagram_waits_for_the_vps(video: Path) -> None:
    ig = InstagramReels(KEYS.get)
    assert not ig.connected()
    with pytest.raises(SocialRejected, match="VPS"):
        ig.upload(POST, video, Channel("ig", "instagram", "IG"), lambda: True)


def test_youtube_refuses_a_login_of_another_channel(video: Path) -> None:
    google = FakeGoogle()
    google.channel_id = "UCsomeoneelse"
    yt = YouTube(KEYS.get, request=google, clock=lambda: datetime(2026, 10, 4, tzinfo=UTC))
    with pytest.raises(SocialRejected, match="nicht zum erlaubten Kanal"):
        yt.upload(POST, video, CHANNEL, lambda: True)
    assert not google.videos


def test_stop_during_the_upload_steps_sends_nothing_more(video: Path) -> None:
    google = FakeGoogle()
    answers = iter([True, False])  # allowed at the start, stopped before the bytes go out
    yt = YouTube(KEYS.get, request=google, clock=lambda: datetime(2026, 10, 4, tzinfo=UTC))
    with pytest.raises(SocialNotStarted):
        yt.upload(POST, video, CHANNEL, lambda: next(answers))
    assert not google.videos and not any(m == "PUT" for m, _u in google.calls)


def test_tiktok_chunks_above_64_mb() -> None:
    from ace_core.social_platforms import MB, chunk_layout

    assert chunk_layout(50 * MB) == (50 * MB, 1)
    chunk, count = chunk_layout(100 * MB + 123)
    assert chunk == 10 * MB and count == 10  # the last chunk takes the rest (<= 20 MB)


def test_a_failed_account_check_means_not_started(video: Path) -> None:
    def broken(method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN202
        raise TimeoutError("account check timed out")

    with pytest.raises(SocialNotStarted):
        TikTokDraft(KEYS.get, request=broken).upload(
            POST, video, Channel("tt", "tiktok", "TikTok", "private", "open-noah-1"), lambda: True
        )


def test_tiktok_stop_between_chunks_is_unclear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ace_core.social_platforms as module

    monkeypatch.setattr(module, "chunk_layout", lambda size: (4, 3))
    big = tmp_path / "big.mp4"
    big.write_bytes(b"x" * 13)
    puts: list[str] = []

    def tiktok(method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN202
        if method == "GET":
            return 200, {}, json.dumps({"data": {"user": {"open_id": "open-noah-1"}}}).encode()
        if method == "POST":
            return (
                200,
                {},
                json.dumps(
                    {"data": {"upload_url": "https://upload.tiktok.test/x", "publish_id": "pub1"}}
                ).encode(),
            )
        puts.append(headers["Content-Range"])
        return 206, {}, b""

    answers = iter([True, True, True, False])  # init ok, chunk 1 ok, chunk 2 ok … stop before chunk 3
    with pytest.raises(SocialTransient):
        TikTokDraft(KEYS.get, request=tiktok).upload(
            POST, big, Channel("tt", "tiktok", "TikTok", "private", "open-noah-1"), lambda: next(answers)
        )
    assert puts == ["bytes 0-3/13", "bytes 4-7/13"]


def _quota(tmp_path: Path, when: datetime) -> Any:
    from ace_core.social_platforms import YouTubeQuota
    from ace_kernel.db import Database

    now = [when]
    return YouTubeQuota(Database(tmp_path / "q.db"), clock=lambda: now[0]), now


def test_every_data_api_call_is_counted_by_google_s_prices(tmp_path: Path, video: Path) -> None:
    quota, _ = _quota(tmp_path, datetime(2026, 10, 27, 12, tzinfo=UTC))
    google = FakeGoogle()
    yt = YouTube(KEYS.get, request=google, quota=quota)
    yt.upload(POST, video, CHANNEL, lambda: True)  # channels.list 1 + insert (own bucket) + bytes free
    assert quota.used_today() == {"units": 1, "insert": 1, "search": 0}
    yt.find(POST, CHANNEL)  # channels + playlistItems + videos list
    assert quota.used_today()["units"] == 4


def test_ace_s_share_used_up_sends_nothing(tmp_path: Path, video: Path) -> None:
    from ace_core.social_platforms import YouTubeQuota

    quota, now = _quota(tmp_path, datetime(2026, 10, 27, 12, tzinfo=UTC))
    for _ in range(YouTubeQuota.limit("insert")):
        quota.charge("POST", "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable")
    google = FakeGoogle()
    yt = YouTube(KEYS.get, request=google, quota=quota)
    with pytest.raises(SocialNotStarted, match="kontingent"):
        yt.upload(POST, video, CHANNEL, lambda: True)
    assert (
        not google.videos
        and ("POST", "https://www.googleapis.com/upload/youtube/v3/videos") not in google.calls
    )
    now[0] = datetime(2026, 10, 28, 7, 1, tzinfo=UTC)  # 00:01 in California: a new day
    yt.upload(POST, video, CHANNEL, lambda: True)
    assert google.videos


def test_what_is_not_the_data_api_costs_nothing() -> None:
    from ace_core.social_platforms import youtube_cost

    assert youtube_cost("POST", "https://oauth2.googleapis.com/token") is None
    assert youtube_cost("GET", "https://youtubeanalytics.googleapis.com/v2/reports?x=1") is None
    assert youtube_cost("PUT", "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=a") is None
    assert youtube_cost("GET", "https://www.googleapis.com/youtube/v3/search?q=x") == ("search", 1)
    assert youtube_cost("PUT", "https://www.googleapis.com/youtube/v3/videos") == ("units", 50)


def test_a_further_account_uses_its_own_token_and_never_another_accounts_uploads(video: Path) -> None:
    """Noah 2026-12-09: several accounts per platform — each channel's own refresh token
    (``channel_key``), the plain one for the first account; ``find`` never reads another account's
    uploads as „not there“ (that would count a lost upload as failed)."""
    from ace_core.social_platforms import channel_key

    assert channel_key("YOUTUBE_REFRESH_TOKEN", "yt-clips") == "YOUTUBE_REFRESH_TOKEN__YT_CLIPS"
    assert channel_key("YOUTUBE_REFRESH_TOKEN", "") == "YOUTUBE_REFRESH_TOKEN"
    sent: list[str] = []
    google = FakeGoogle()

    def request(method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN202
        if url.startswith("https://oauth2.googleapis.com/token"):
            sent.append(dict(__import__("urllib.parse").parse.parse_qsl(body.decode()))["refresh_token"])
        return google(method, url, body, headers, timeout)

    keys = {**KEYS, "YOUTUBE_REFRESH_TOKEN__YT_CLIPS": "rt-clips"}
    clips = Channel("yt-clips", "youtube", "Clips", "private", "UCnoah123456")
    yt = YouTube(keys.get, request=request, clock=lambda: datetime(2026, 10, 4, tzinfo=UTC))
    assert yt.connected("yt-clips") and yt.connected("yt-main")
    yt.upload(POST, video, clips, lambda: True)
    yt.upload(POST, video, CHANNEL, lambda: True)
    assert sent == ["rt-clips", "rt"]  # one renewal each, cached per token
    google.channel_id = "UCsomeoneelse"  # the login belongs to another channel
    with pytest.raises(SocialTransient):
        yt.find(POST, clips)
    assert not YouTube({k: v for k, v in keys.items() if "REFRESH" not in k}.get).connected("yt-clips")


def test_a_further_tiktok_account_renews_and_stores_only_its_own_token(video: Path) -> None:
    from ace_core.social_platforms import TikTokTokens

    stored: dict[str, str] = {}
    sent: list[str] = []

    def renew(method: str, url: str, body: Any, headers: dict[str, str], timeout: float):  # noqa: ANN202
        old = dict(__import__("urllib.parse").parse.parse_qsl(body.decode()))["refresh_token"]
        sent.append(old)
        return (
            200,
            {},
            json.dumps(
                {"access_token": f"a-{old}", "expires_in": 86400, "refresh_token": f"{old}+"}
            ).encode(),
        )

    keys = {"TIKTOK_CLIENT_KEY": "ck", "TIKTOK_CLIENT_SECRET": "cs", "TIKTOK_REFRESH_TOKEN": "r1",
            "TIKTOK_REFRESH_TOKEN__TT_CLIPS": "c1"}  # fmt: skip
    tokens = TikTokTokens(lambda n: stored.get(n) or keys.get(n), stored.__setitem__, request=renew)
    draft = TikTokDraft(tokens.get)
    assert draft._token("tt-clips") == "a-c1" and draft._token("tt-main") == "a-r1"  # noqa: SLF001
    assert stored == {"TIKTOK_REFRESH_TOKEN__TT_CLIPS": "c1+", "TIKTOK_REFRESH_TOKEN": "r1+"}
    assert draft._token("tt-clips") == "a-c1" and sent == ["c1", "r1"]  # noqa: SLF001 — cached per account
    assert draft._token("tt-other") == "a-r1"  # no own login: the plain one (the open_id check guards it)
