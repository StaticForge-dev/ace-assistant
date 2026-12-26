"""PLAN §17: a post the PC checked goes out at its time with the PC off — only that one, and only once."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.duties import valid
from ace_core.server_posts import CANCEL, MIRROR, ServerPosts
from ace_core.social import Channel, PostStore, SocialSettings, binding_of
from ace_kernel.db import Database

YT = Channel("yt-main", "youtube", "Noah Trading", "private", "UCnoah123456")
SETTINGS = SocialSettings(enabled=True, channels={"yt-main": YT}, hashtags=("trading",))
CLIP = b"das fertige video"
SHA = hashlib.sha256(CLIP).hexdigest()
TITLE, CAPTION, TRIGGER = "Mein Clip", "Mein Clip #trading", "noah:plan"
NOW = datetime(2026, 11, 1, 18, 0, tzinfo=UTC)


class Clock:
    now = NOW

    def __call__(self) -> datetime:
        return self.now


class Kill:
    on = False

    def is_set(self) -> bool:
        return self.on


class Platform:
    def __init__(self, online: bool = True) -> None:
        self.online = online
        self.uploads: list[tuple[str, bytes]] = []

    def connected(self, channel_id: str = "") -> bool:
        return self.online

    def upload(self, post: Any, video: Path, channel: Any, allowed: Any) -> str:
        self.uploads.append((post.marker, video.read_bytes()))
        return "yt-1"

    def find(self, post: Any, channel: Any) -> str | None:
        return None


class Duties:
    def __init__(self) -> None:
        self.owner: str | None = None
        self.pc_there = False
        self.finished: list[tuple[str, str]] = []

    def devices(self) -> list[str]:
        return ["pc"]

    def state(self, kind: str, key: str) -> str | None:
        return self.owner

    def take(self, kind: str, key: str, due: datetime) -> bool:
        if self.owner is not None or self.pc_there:
            return False
        self.owner = "taken"
        return True

    def finish(self, kind: str, key: str, state: str) -> None:
        self.finished.append((key, state))


class Artifacts:
    def __init__(self, data: bytes = CLIP) -> None:
        self.data = data
        self.posted: list[str] = []

    def chunks(self, artifact: str) -> Any:
        yield self.data

    def mark_posted(self, artifact: str) -> None:
        self.posted.append(artifact)


class World:
    def __init__(self, tmp: Path, *, platform: Platform | None = None, data: bytes = CLIP) -> None:
        self.db = Database(tmp / "core.db")
        self.db.script(
            "CREATE TABLE core_inbox (device TEXT, envelope_id TEXT, kind TEXT, payload TEXT,"
            " handled_at TEXT)"
        )
        self.clock, self.kill, self.duties = Clock(), Kill(), Duties()
        self.platform, self.artifacts = platform or Platform(), Artifacts(data)
        self.store = PostStore(self.db, clock=self.clock)
        self.sent: list[str] = []
        self.workdir = tmp / "post-tmp"

        async def send(text: str) -> bool:
            self.sent.append(text)
            return True

        self.posts = ServerPosts(
            self.db, self.store, SETTINGS, {"youtube": self.platform}, self.artifacts, self.duties, send,
            killswitch=self.kill, clock=self.clock, workdir=self.workdir,
        )  # fmt: skip

    def message(self, tool: str, args: dict[str, Any], device: str = "pc") -> None:
        number = len(self.db.query("SELECT 1 FROM core_inbox"))
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO core_inbox VALUES (?, ?, 'command', ?, NULL)",
                (device, f"e{number}", json.dumps({"tool": tool, "args": args})),
            )
        self.posts.handle()

    def tick(self, later: timedelta = timedelta(minutes=3)) -> None:
        self.clock.now = NOW + later
        asyncio.run(self.posts.tick())

    def state(self) -> str | None:
        post = self.store.get(POST_ID)
        return post.state if post else None


POST_ID = "a" * 20


def mirrored(**change: Any) -> dict[str, Any]:
    args = {
        "id": POST_ID, "channel": "yt-main", "artifact": f"post-{SHA[:24]}", "artifact_sha": SHA,
        "title": TITLE, "caption": CAPTION, "trigger": TRIGGER, "due_at": "2026-11-01T18:00:00.000Z",
        "binding": binding_of(SHA, YT.key, TITLE, CAPTION, TRIGGER), "approved": False,
    }  # fmt: skip
    return {**args, **change}


def test_post_is_a_job_the_core_can_hold() -> None:
    assert valid("post", POST_ID)


def test_a_checked_post_goes_out_once_with_the_pc_off(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.message(MIRROR, mirrored())
    w.tick()
    w.tick()
    assert w.platform.uploads == [(f"ace-{POST_ID}", CLIP)]
    assert w.state() == "published" and w.duties.finished == [(POST_ID, "sent")]
    assert w.artifacts.posted == [f"post-{SHA[:24]}"] and len(w.sent) == 1 and "Server" in w.sent[0]
    assert not w.workdir.exists()  # the clear clip does not outlive the round


def test_nothing_goes_out_before_the_grace_time(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.message(MIRROR, mirrored())
    w.tick(timedelta(seconds=30))
    assert w.platform.uploads == [] and w.state() == "planned"


def test_a_pc_that_was_there_keeps_the_post(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.duties.pc_there = True
    w.message(MIRROR, mirrored())
    w.tick()
    assert w.platform.uploads == [] and w.state() == "planned"


def test_a_post_the_pc_published_is_dropped_here(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.duties.owner = "pc_done"
    w.message(MIRROR, mirrored())
    w.tick()
    assert w.platform.uploads == [] and w.state() == "cancelled"


def test_without_a_token_the_core_never_takes_it_so_the_pc_can(tmp_path: Path) -> None:
    w = World(tmp_path, platform=Platform(online=False))
    w.message(MIRROR, mirrored())
    w.tick()
    assert w.duties.owner is None and w.state() == "planned"


def test_a_changed_video_never_goes_out(tmp_path: Path) -> None:
    w = World(tmp_path, data=b"ein anderes video")
    w.message(MIRROR, mirrored())
    w.tick()
    assert w.platform.uploads == [] and w.state() == "failed"
    assert w.duties.finished == [(POST_ID, "missed")] and "Blick" in w.sent[0]


@pytest.mark.parametrize(
    "change",
    [
        {"caption": "Anderer Text #trading"},
        {"channel": "fremd"},
        {"artifact_sha": "b" * 64},
        {"id": "../../boese"},
        {"due_at": "bald"},
        {"trigger": "web:fremd", "binding": binding_of(SHA, YT.key, TITLE, CAPTION, "web:fremd")},
    ],
)
def test_a_broken_or_changed_hand_over_is_dropped(tmp_path: Path, change: dict[str, Any]) -> None:
    w = World(tmp_path)
    w.message(MIRROR, mirrored(**change))
    assert w.store.recent() == []
    assert w.db.query("SELECT handled_at FROM core_inbox")[0]["handled_at"]  # used up, never retried


def test_only_an_enrolled_device_hands_over(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.message(MIRROR, mirrored(), device="fremd")
    assert w.store.recent() == []


def test_a_cancel_from_the_pc_stops_it(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.message(MIRROR, mirrored())
    w.message(CANCEL, {"id": POST_ID})
    w.tick()
    assert w.platform.uploads == [] and w.state() == "cancelled"


def test_the_not_aus_holds_everything(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.message(MIRROR, mirrored())
    w.kill.on = True
    w.tick()
    assert w.platform.uploads == [] and w.state() == "planned" and w.sent == []


def test_a_campaign_post_is_checked_again_on_the_server(tmp_path: Path) -> None:
    """Codex 16.05/16.06: the server posts with the PC off — it checks the creator list and the campaign's
    last day itself (its own social.yaml), even for a post Noah approved."""
    from dataclasses import replace
    from datetime import date

    from ace_core.social import ClipCreator, origin_of

    caption = "#ad Big jump Clip: Casey #casey"
    origin = origin_of("https://www.twitch.tv/videos/1", "casey")
    casey = ClipCreator(
        "Casey", hashtag="casey", ad="#ad", until=date(2026, 11, 1), platforms=("youtube",), twitch="casey"
    )
    clip_yt = {"yt-main": replace(YT, foreign_clips=True)}
    listed = replace(
        SETTINGS, channels=clip_yt, hashtags=("trading", "casey", "ad"), clip_creators={"casey": casey}
    )
    moved = replace(listed, clip_creators={"casey": replace(casey, twitch="casey_new")})
    for settings, later, out in (
        (listed, timedelta(minutes=3), True),
        (listed, timedelta(hours=6), False),
        (replace(listed, clip_creators={}), timedelta(minutes=3), False),
        (moved, timedelta(minutes=3), False),  # Codex r3: still listed, but now another channel — no cancel
        (replace(listed, channels=SETTINGS.channels), timedelta(minutes=3), False),  # no clip channel now
    ):
        w = World(tmp_path / str(len(list(tmp_path.iterdir()))))
        w.posts._settings = settings  # noqa: SLF001 — the server's own social.yaml
        bound = binding_of(SHA, YT.key, TITLE, caption, TRIGGER, origin)
        w.message(MIRROR, mirrored(caption=caption, approved=True, origin=origin, binding=bound))
        w.tick(later)
        w.tick(later)
        assert (w.state() == "published") is out and bool(w.platform.uploads) is out


def test_the_origin_is_bound_a_changed_one_is_dropped(tmp_path: Path) -> None:
    """Codex 16.03 r3: a foreign clip's origin is part of the binding — swapped on the way, never adopted."""
    from ace_core.social import origin_of

    caption = "#ad Big jump Clip: Casey #casey"
    real = origin_of("https://www.twitch.tv/videos/1", "casey")
    w = World(tmp_path)
    w.message(MIRROR, mirrored(caption=caption, origin=origin_of("https://www.twitch.tv/videos/1", "other"),
                               binding=binding_of(SHA, YT.key, TITLE, caption, TRIGGER, real)))  # fmt: skip
    assert w.state() is None
    assert binding_of(SHA, YT.key, TITLE, CAPTION, TRIGGER) == binding_of(
        SHA, YT.key, TITLE, CAPTION, TRIGGER, ""
    )
