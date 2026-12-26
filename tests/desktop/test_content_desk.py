"""M6d content desk: ClipCutter over HTTP (local only), clips with fingerprints, planning posts through the
kernel, the post clock — against fakes (no accounts yet)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.server_posts import MIRROR, ServerPosts
from ace_core.social import Channel, ClipCreator, Post, PostStore, SocialSettings, SocialTransient, VideoInfo
from ace_desktop.content_desk import ClipCutter, ContentDesk, ContentError
from ace_desktop.reflex.content import parse as parse_content
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import content as content_tools
from ace_kernel import build_kernel
from ace_kernel.clock import from_wire, to_wire
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"
SETTINGS = SocialSettings(
    enabled=True,
    channels={"yt-main": Channel("yt-main", "youtube", "Noah Trading", "private", "UCnoah123456")},
    hashtags=("trading",),
)
CLIP_CHANNELS = {"yt-main": dataclasses.replace(SETTINGS.channels["yt-main"], foreign_clips=True)}


def _social_base() -> str:
    """The real social.yaml with its creator list emptied — the tests add their own creators."""
    import re

    text = (CONFIG / "social.yaml").read_text("utf-8")
    return re.sub(r"(?ms)^clip_creators:\n.*?(?=^#  - name)", "clip_creators: []\n", text, count=1)


VIDEO_OK = VideoInfo(
    "mov", "h264", 45.0, 1080, 1920, 30.0, "yuv420p", "aac", 48_000, 2, 10 * 2**20
)  # a 9:16 Short


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Answer:
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        self._body, self.status = json.dumps(body).encode(), status

    def read(self, n: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> Answer:
        return self

    def __exit__(self, *a: Any) -> None:
        pass


class FakeClipCutter:
    def __init__(self) -> None:
        self.running = False
        self.requests: list[tuple[str, bytes | None]] = []
        self.states: list[dict[str, Any]] = []  # answers of /api/status before the final one
        self.clips: list[dict[str, Any]] = []

    def __call__(self, request: Any, timeout: float = 0) -> Answer:
        assert request.full_url.startswith("http://127.0.0.1:8000")  # never another host
        if not self.running:
            raise OSError("connection refused")
        self.requests.append((request.full_url, request.data))
        if request.full_url.endswith(("/api/process", "/api/moments")):
            return Answer({"job_id": "job123"})
        if request.full_url.endswith("/api/watch"):  # ClipCutter answers with the channels it now watches
            return Answer(
                {"channels": [x.split("=")[1] for x in (request.data or b"").decode().split("&") if x]}
            )
        return Answer(self.states.pop(0) if self.states else {"status": "done", "clips": self.clips})


class FakeYouTube:
    def __init__(self) -> None:
        self.uploads: list[Path] = []
        self.found: str | None = None
        self.finds = 0

    def connected(self, channel_id: str = "") -> bool:
        return True

    def upload(self, post: Post, video: Path, channel: Channel, allowed: Any = None) -> str:
        self.uploads.append(video)
        return "vid1"

    def find(self, post: Post, channel: Channel) -> str | None:
        self.finds += 1
        return self.found


@pytest.fixture
def setup(tmp_path: Path) -> Any:
    kernel = build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="content-test",
        registry=ToolRegistry(),
        home=tmp_path,
    )
    kernel.policy.config.rules.update({"social.public_post": "ask", "social.caption_unusual": "ask"})
    root = tmp_path / "clipping"
    (root / "backend").mkdir(parents=True)
    (root / "backend" / "main.py").write_text("# fake", "utf-8")
    (root / "run.bat").write_text("rem fake", "utf-8")
    fake = FakeClipCutter()
    launched: list[Path] = []

    def launch(path: Path) -> None:
        launched.append(path)
        fake.running = True

    clock = Clock()
    youtube = FakeYouTube()
    desk = ContentDesk(
        kernel=kernel,
        db=Database(tmp_path / "content.db"),
        settings=SETTINGS,
        platforms={"youtube": youtube},
        clipcutter=ClipCutter(root, opener=fake, launch=launch, sleep=lambda s: None),
        clock=clock,
        probe=lambda path: 0.0 if path.name.startswith("long") else 45.0,
        probe_video_fn=lambda path: VIDEO_OK,  # the clips here are stand-in files, not real videos
        staging=tmp_path / "staging",
        reviewer=lambda post: "ok",  # as in the app (assistant.py); without one the PC holds posts (41.02)
    )
    content_tools.register(
        kernel.registry,
        ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, content=desk),
    )

    class S:
        pass

    s = S()
    s.kernel, s.desk, s.fake, s.launched, s.root, s.clock, s.youtube = (  # type: ignore[attr-defined]
        kernel,
        desk,
        fake,
        launched,
        root,
        clock,
        youtube,
    )
    return s


def _noah() -> ExecContext:
    return ExecContext(actor="noah", live=True, correlation_id=uuid.uuid4().hex)


def _clip(s: Any) -> str:
    folder = s.root / "outputs" / "job123"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "clip_01.mp4").write_bytes(b"video-bytes")
    (clip,) = s.desk.register_clips()
    return clip.id


def test_clipcutter_is_started_and_driven_over_local_http(setup: Any) -> None:
    s = setup
    out = s.kernel.executor.execute(
        "content.make_clips", {"url": "https://youtu.be/abc", "count": 3}, _noah()
    )
    assert out.ok and "job123" in str(out.result) and s.launched == [s.root]
    url, data = next(r for r in s.fake.requests if r[0].endswith("/api/process"))
    assert url.endswith("/api/process") and b"max_len=120" in data and b"num_clips=3" in data
    with pytest.raises(ContentError):
        s.desk.clipcutter.start("kein link", 3, 60, 120)


def test_several_links_in_one_sentence_go_to_one_clipcutter_job(setup: Any) -> None:
    """Noah 16.11.: „Mach aus <Link> und <Link> je 3 Clips“ → one job, every video gets the clip count."""
    s = setup
    call = parse_content("Mach aus https://youtu.be/a und https://youtu.be/b, 3 Clips")
    assert (
        call is not None
        and call.tool == "content.make_clips"
        and call.args["url"] == ("https://youtu.be/a https://youtu.be/b")
    )
    gta = parse_content("Mach GTA-Clips aus https://twitch.tv/videos/1 https://twitch.tv/videos/2 für TikTok")
    assert gta is not None and gta.args["url"].count("https://") == 2 and gta.args["platform"] == "tiktok"
    out = s.kernel.executor.execute("content.make_clips", {**call.args, "count": 3}, _noah())
    assert out.ok
    _, data = next(r for r in s.fake.requests if r[0].endswith("/api/process"))
    assert data.count(b"urls=") == 2 and b"num_clips=3" in data
    with pytest.raises(ContentError, match="1 bis 10"):
        s.desk.clipcutter.start(" ".join(f"https://youtu.be/{n}" for n in range(11)), 3, 60, 120)
    with pytest.raises(ContentError, match="kein Video-Link"):  # every link is checked, not only the first
        s.desk.clipcutter.start("https://youtu.be/a javascript:alert(1)", 3, 60, 120)


def test_no_claude_hooks_while_the_weekly_brake_is_on(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from ace_desktop.limits import WATCH

    monkeypatch.setattr(WATCH, "braked", lambda provider: (0.9, datetime(2099, 1, 1)))
    out = setup.kernel.executor.execute(
        "content.make_clips", {"url": "https://youtu.be/x", "count": 3, "moments": True}, _noah()
    )
    assert out.ok
    _url, data = next(r for r in setup.fake.requests if r[0].endswith("/api/moments"))
    assert b"ai_titles=false" in data


def test_gta_moments_go_to_the_moments_pipeline_and_every_post_credits_the_creator(setup: Any) -> None:
    """Noah 15.11. (GTA 6): „Mach GTA-Clips aus <Link>“ → ClipCutter's /api/moments (up to 30 clips); a clip's
    sidecar names its creator, and the planned post says „Clip: <creator>“ (only creators who allow clips)."""
    from ace_desktop.content_desk import clip_credit
    from ace_desktop.reflex import content as reflex_content

    s = setup
    call = reflex_content.parse("Mach GTA-Clips aus https://www.twitch.tv/videos/123")
    assert call is not None and call.tool == "social.moments_auto" and call.args["count"] == 10
    assert (
        reflex_content.parse("Mach 50 Clips mit GTA-Highlights aus https://youtu.be/x").args["count"] == 30
    )  # cap
    assert (
        reflex_content.parse("Mach GTA-Clips aus https://youtu.be/x für TikTok").args["platform"] == "tiktok"
    )
    assert reflex_content.parse("Mach 3 Clips aus https://youtu.be/x").tool == "content.make_clips"  # old way
    out = s.kernel.executor.execute("content.make_clips", {**call.args, "moments": True}, _noah())
    assert out.ok and "besten Momente" in str(out.result)
    url, data = next(r for r in s.fake.requests if r[0].endswith("/api/moments"))
    assert b"num_clips=10" in data and b"twitch.tv" in data
    assert b"ai_titles=true" in data
    clip = s.root / "outputs" / "job9" / "v1_clip_01_he_jumped.mp4"
    clip.parent.mkdir(parents=True)
    clip.with_suffix(".json").write_text('{"title": "He jumped the bridge", "creator": "@xQc"}', "utf-8")
    assert clip_credit(clip, "He jumped") == ("He jumped the bridge", "Clip: xQc")
    assert clip_credit(clip.with_name("none.mp4"), "T") == ("T", "")  # no sidecar: the old title, no credit
    clip.with_suffix(".json").write_text("[1]", "utf-8")
    with pytest.raises(ContentError, match="ohne Creator"):  # Codex r2: a foreign clip never posts uncredited
        clip_credit(clip, "T")
    clip.with_suffix(".json").unlink()
    with pytest.raises(ContentError, match="ohne Creator"):
        clip_credit(clip, "T")
    title, caption = s.desk._auto_text("He jumped the bridge", "youtube", "Clip: xQc")
    assert title == "He jumped the bridge" and "Clip: xQc" in caption


def test_a_campaign_clip_gets_hook_credit_and_tags_as_post_text_on_every_platform(setup: Any) -> None:
    """Noah 12.12.: the text under the post — the hook, the credit, the campaign tag + general clip tags."""
    s = setup
    casey = ClipCreator("Casey", "casey", "#ad", None, ("youtube", "tiktok"), "casey", "caseyhimself")
    tags = (*s.desk.settings.hashtags, "ad", "casey", "streamer", "livestream", "clips", "shorts")
    s.desk.settings = dataclasses.replace(s.desk.settings, clip_creators={"casey": casey}, hashtags=tags)
    title, caption = s.desk._auto_text("How many 8 year olds can I take on", "tiktok", "Clip: Casey")
    assert title == ""  # TikTok has no title: the hook goes into the text
    assert (
        caption == "#ad How many 8 year olds can I take on\nClip: Casey\n#casey #streamer #livestream #clips"
    )
    title, caption = s.desk._auto_text("How many 8 year olds can I take on", "youtube", "Clip: Casey")
    assert title == "How many 8 year olds can I take on" and caption.endswith("#clips #shorts")
    assert casey.problem("tiktok", caption, None) is None  # the campaign's own rules still pass
    with pytest.raises(ContentError, match="Creator-Nennung"):  # Codex: never posted without the credit
        s.desk._auto_text("x", "youtube", "Clip: " + "https://evil.example/" * 3)


def test_gta_moments_are_planned_only_for_listed_creators_spread_over_the_days(setup: Any) -> None:
    """Noah 15.11.: „Mach GTA-Clips aus <Link>“ → every clip of a creator on the list (social.yaml) goes on
    each own channel, ``clips_per_day`` a day (start slowly), each post says „Clip: <creator>“; a creator
    not on the list is never planned — also not through ``social.plan`` with a hand-made text."""
    s = setup
    own = Channel("yt-own", "youtube", "Noah Trading", "private", "UCown1234567")  # no foreign_clips
    s.desk.settings = dataclasses.replace(
        SETTINGS,
        channels={**CLIP_CHANNELS, "yt-own": own},
        hashtags=("trading", "gta6"),
        clip_creators={"xqc": ClipCreator("xQc", twitch="xqc")},
        watch_channels=("xqc",),
        clips_per_day=2,
    )
    folder = s.root / "outputs" / "job123"
    folder.mkdir(parents=True)
    s.fake.clips = []
    for n, creator in ((1, "xQc"), (2, "xQc"), (3, "xQc"), (4, "Stranger")):
        name = f"v1_clip_{n:02d}_moment.mp4"
        (folder / name).write_bytes(f"video-{n}".encode())
        (folder / name).with_suffix(".json").write_text(
            json.dumps(
                {
                    "title": f"Moment {n}",
                    "creator": creator,
                    "channel": creator.lower(),
                    "source": "https://www.twitch.tv/videos/1",
                }
            )
        )
        s.fake.clips.append({"index": n, "filename": name, "title": f"Moment {n}"})
    s.fake.running = True
    trigger = "noah:abc"
    s.clock.now = datetime(2026, 10, 4, 0, 0, tzinfo=UTC)  # before the first slot of the (local) day
    said = s.desk.plan_moments("job123", trigger, lambda: True)
    posts = sorted(s.desk.posts.recent(50), key=lambda p: p.due_at)
    assert len(posts) == 3 and said.startswith("3 GTA-Posts geplant") and "Stranger" in said
    assert {p.channel for p in posts} == {"yt-main"}
    assert all(
        "Clip: xQc" in p.caption and "#gta6" in p.caption and "#trading" not in p.caption for p in posts
    )
    days = [from_wire(p.due_at).astimezone().date() for p in posts]
    assert days[0] == days[1] != days[2]  # 2 a day, the third on the next day
    assert all(from_wire(p.due_at) > s.clock.now for p in posts)
    # again: nothing twice
    assert s.desk.plan_moments("job123", trigger, lambda: True).startswith("0 GTA-Posts")
    # Codex r3: a second channel added later (or one that failed) gets exactly the missing posts
    tiktok = Channel("tt-main", "tiktok", "TikTok", "private", "ttluke123456", foreign_clips=True)
    s.desk.settings = dataclasses.replace(s.desk.settings, channels={**SETTINGS.channels, "tt-main": tiktok})
    assert s.desk.plan_moments("job123", trigger, lambda: True).startswith("3 GTA-Posts")
    assert sorted(p.channel for p in s.desk.posts.recent(50)) == ["tt-main"] * 3 + ["yt-main"] * 3
    s.desk.settings = dataclasses.replace(s.desk.settings, channels=CLIP_CHANNELS)
    # the stranger's clip through the plain planning tool, with the credit written by hand → still refused
    stranger = next(c for c in s.desk.clips(50) if "clip_04" in c.path)
    with pytest.raises(ContentError, match="Creator-Liste"):
        s.desk._plan(stranger, CLIP_CHANNELS["yt-main"], "T", "Clip: Stranger", s.clock.now, trigger,
                     approved=False)  # fmt: skip
    listed = next(c for c in s.desk.clips(50) if "clip_01" in c.path)
    with pytest.raises(ContentError, match="kein Clip-Kanal"):
        s.desk._plan(listed, own, "T", "Clip: xQc #gta6", s.clock.now, trigger, approved=False)
    with pytest.raises(ContentError, match="ohne „Clip: xQc“"):  # a listed creator still needs the credit
        s.desk._plan(listed, CLIP_CHANNELS["yt-main"], "T", "Toller Clip", s.clock.now, trigger,
                     approved=False)  # fmt: skip
    # Codex r1: a renamed foreign clip (sidecar with a creator) is still foreign
    renamed = folder / "my_clip.mp4"
    renamed.write_bytes(b"renamed")
    renamed.with_suffix(".json").write_text('{"creator": "Stranger"}', "utf-8")
    s.desk.register_clips()
    clip = next(c for c in s.desk.clips(50) if c.path.endswith("my_clip.mp4"))
    with pytest.raises(ContentError, match="Creator-Liste"):
        s.desk._plan(clip, CLIP_CHANNELS["yt-main"], "T", "x", s.clock.now, trigger, approved=False)
    renamed.with_suffix(".json").write_text("kaputt", "utf-8")  # Codex r2: unreadable never means „own“
    with pytest.raises(ContentError, match="Creator-Liste"):
        s.desk._plan(clip, CLIP_CHANNELS["yt-main"], "T", "x", s.clock.now, trigger, approved=False)
    # Codex r1: slots by time — a post at a slot's time takes that slot, the next free one is used
    s.desk.settings = dataclasses.replace(s.desk.settings, clips_per_day=5)
    s.clock.now = datetime(2026, 10, 10, 0, 0, tzinfo=UTC)
    first = s.desk.next_slot("youtube")
    s.desk.posts.plan(
        channel=CLIP_CHANNELS["yt-main"], artifact=listed.id, artifact_sha=listed.sha256, title="T",
        caption="Clip: xQc", trigger=trigger, due_at=first, approved=False,
    )  # fmt: skip
    second = s.desk.next_slot("youtube")
    assert second > first and second.date() == first.date()
    # the chat watcher follows the list (start of Ace); an empty list clears ClipCutter's saved one
    assert "xqc" in s.desk.sync_watch()
    url, data = s.fake.requests[-1]
    assert url.endswith("/api/watch") and data == b"channels=xqc"
    s.fake.running = False
    (s.root / "watch.json").write_text('["xqc"]', "utf-8")
    s.desk.settings = dataclasses.replace(s.desk.settings, watch_channels=())
    s.desk.sync_watch()
    assert (s.root / "watch.json").read_text("utf-8") == "[]"


def test_a_clipping_campaigns_rules_hold_for_every_post(setup: Any) -> None:
    """Noah 16.11. („Kampagnen beitreten“): a creator's clips go out only inside the campaign Noah joined —
    disclosure at the start, the campaign's own tag, only its apps, nothing due after its last day."""
    from datetime import date

    s = setup
    tiktok = Channel("tt-main", "tiktok", "TikTok", "private", "ttluke123456", foreign_clips=True)
    casey = ClipCreator(
        "Casey", hashtag="casey", ad="#ad", until=date(2026, 10, 5), platforms=("tiktok",), youtube="casey"
    )
    s.desk.settings = dataclasses.replace(
        SETTINGS, channels={**CLIP_CHANNELS, "tt-main": tiktok}, hashtags=("gta6", "casey", "ad"),
        clip_creators={"casey": casey}, clips_per_day=1,
    )  # fmt: skip
    folder = s.root / "outputs" / "job123"
    folder.mkdir(parents=True)
    s.fake.clips = []
    for n in (1, 2, 3):
        name = f"v1_clip_{n:02d}_moment.mp4"
        (folder / name).write_bytes(f"video-{n}".encode())
        (folder / name).with_suffix(".json").write_text(
            json.dumps(
                {
                    "title": f"Moment {n}",
                    "creator": "Casey",
                    "channel": "@Casey",
                    "source": "https://www.youtube.com/watch?v=x",
                }
            )
        )
        s.fake.clips.append({"index": n, "filename": name, "title": f"Moment {n}"})
    s.fake.running = True
    s.clock.now = datetime(2026, 10, 4, 0, 0, tzinfo=UTC)
    said = s.desk.plan_moments("job123", "noah:abc", lambda: True)
    posts = s.desk.posts.recent(50)
    assert [p.channel for p in posts] == ["tt-main", "tt-main"] and said.startswith("2 GTA-Posts")
    assert "endet am 05.10." in said or "gilt nicht für youtube" in said
    assert all(p.caption.startswith("#ad ") and "#casey" in p.caption.split() and "Clip: Casey" in p.caption
               for p in posts)  # fmt: skip
    clip = next(c for c in s.desk.clips(50) if "clip_03" in c.path)
    for caption, why in (
        ("Clip: Casey #casey", "Werbe-Kennzeichnung"),
        ("#adventure Clip: Casey #casey", "Werbe-Kennzeichnung"),  # Codex: „#ad“ is a whole word
        ("#ad Clip: Casey", "Pflicht-Hashtag"),
    ):
        with pytest.raises(ContentError, match=why):  # a hand-made text through social.plan keeps them too
            s.desk._plan(clip, tiktok, "", caption, s.clock.now, "noah:abc", approved=False)
    # Codex 16.07: the credit is the WHOLE name — „Clip: Caseyfan“ never counts as „Clip: Casey“
    with pytest.raises(ContentError, match="ohne „Clip: Casey“"):
        s.desk._plan(clip, tiktok, "", "#ad Clip: Caseyfan #casey", s.clock.now, "noah:abc", approved=False)
    # Codex 16.03: the display name proves nothing — only the creator's own channel id counts
    sidecar = Path(clip.path).with_suffix(".json")
    for meta in (
        {"creator": "Casey", "channel": "@casey_reuploads", "source": "https://www.youtube.com/watch?v=x"},
        {"creator": "Casey", "channel": "casey", "source": "https://www.twitch.tv/videos/9"},  # no Twitch id
        {"creator": "Casey", "channel": "@casey", "source": "https://evil.example/watch?v=x"},
        {"creator": "Casey", "source": "https://www.youtube.com/watch?v=x"},  # an old sidecar without id
    ):
        sidecar.write_text(json.dumps(meta), "utf-8")
        with pytest.raises(ContentError, match="nicht nachweislich"):
            s.desk._plan(clip, tiktok, "", "#ad Clip: Casey #casey", s.clock.now, "noah:abc", approved=False)


def test_campaign_rules_are_checked_again_when_the_post_goes_out(setup: Any) -> None:
    """Codex 16.05/16.06: planned inside the campaign is not enough — a retry after its last day, or a creator
    Noah took off the list meanwhile, never goes out (PC and core run the same ``publish_due``)."""
    from datetime import date

    from ace_core.social import campaign_problem, credits_of, origin_of

    casey = ClipCreator(
        "Casey", hashtag="casey", ad="#ad", until=date(2026, 10, 5), platforms=("tiktok",), youtube="casey"
    )
    here = origin_of("https://www.youtube.com/watch?v=x", "@casey")  # the creator's own channel
    settings = dataclasses.replace(SETTINGS, hashtags=("gta6", "casey", "ad"), clip_creators={"casey": casey})
    caption = "#ad Big jump Clip: Casey #casey #gta6"
    assert credits_of(caption) == ["Casey"] and credits_of("Clip: Jason The Ween") == ["Jason The Ween"]
    assert credits_of("Mein eigener Trade #trading") == []
    # Codex r2: a credit before a new line is read too (never an exemption), and each one counts
    assert credits_of("#ad Clip: Casey\nGreat jump #casey") == ["Casey"]
    assert credits_of("Clip: Casey #casey\nClip: Stranger") == ["Casey", "Stranger"]
    # Codex r3: a credit anywhere (in brackets too) counts, and an unreadable one is never „own clip“
    assert credits_of("#ad Big jump (Clip: Casey) #casey") == ["Casey"]
    assert "Creator-Liste" in campaign_problem("tiktok", "#ad (Clip: Casey) #casey", dataclasses.replace(
        settings, clip_creators={}), date(2026, 10, 5))  # fmt: skip
    for unclear in ("#ad clip: Casey #casey", "#ad Clip: #casey"):
        assert "Unklare" in campaign_problem("tiktok", unclear, settings, date(2026, 10, 5)), unclear
    assert "Creator-Liste" in campaign_problem("tiktok", "#ad Clip: Casey #casey\nClip: Stranger", settings,
                                               date(2026, 10, 5), here)  # fmt: skip
    assert campaign_problem("tiktok", caption, settings, date(2026, 10, 5), here) is None
    assert "endet am 05.10." in campaign_problem("tiktok", caption, settings, date(2026, 10, 6), here)
    # Codex 16.03 r3: the publisher itself checks the bound origin — none, broken or another channel: never
    for origin in ("", "kaputt", origin_of("https://www.youtube.com/watch?v=x", "@casey_reuploads")):
        assert "nachweislich" in campaign_problem("tiktok", caption, settings, date(2026, 10, 5), origin)
    gone = dataclasses.replace(settings, clip_creators={})
    assert "Creator-Liste" in campaign_problem("tiktok", caption, gone, date(2026, 10, 5))
    assert campaign_problem("tiktok", "Mein Trade #trading", gone, date(2026, 10, 6)) is None  # own clip

    s = setup
    s.desk.settings = dataclasses.replace(
        settings, clip_creators={"casey": dataclasses.replace(casey, platforms=("youtube",))}
    )
    clip_id = _clip(s)
    clip = s.desk.clip(clip_id)
    s.clock.now = datetime(2026, 10, 5, 10, 0, tzinfo=UTC)
    post = s.desk.posts.plan(
        channel=SETTINGS.channels["yt-main"], artifact=clip.id, artifact_sha=clip.sha256, title="Big jump",
        caption=caption,
        trigger="noah:abc", due_at=s.clock.now, approved=True,
    )  # fmt: skip
    s.clock.now = datetime(2026, 10, 5, 22, 30, tzinfo=UTC)
    s.desk.publish(lambda: True)
    after = s.desk.posts.get(post.id)
    assert after.state == "failed" and "endet am 05.10." in (after.error or "")

    # Codex r2: checked right before the upload — a review that crosses midnight (Berlin) still stops it
    s.clock.now = datetime(2026, 10, 5, 21, 50, tzinfo=UTC)  # 23:50 in Berlin, the last campaign day
    late = s.desk.posts.plan(
        channel=SETTINGS.channels["yt-main"], artifact=clip.id, artifact_sha=clip.sha256, title="Big jump",
        caption=caption, trigger="noah:abc", due_at=s.clock.now, approved=False,
    )  # fmt: skip

    def slow_review(post: Any) -> str:
        s.clock.now = datetime(2026, 10, 5, 22, 5, tzinfo=UTC)  # 00:05 in Berlin: the campaign is over
        return "ok"

    s.desk._reviewer = slow_review
    s.desk.publish(lambda: True)
    assert s.desk.posts.get(late.id).state == "failed" and s.youtube.uploads == []
    s.clock.now = datetime(2026, 10, 5, 10, 0, tzinfo=UTC)
    gone = s.desk.posts.plan(
        channel=SETTINGS.channels["yt-main"], artifact=clip.id, artifact_sha=clip.sha256, title="Big jump",
        caption=caption, trigger="noah:abc", due_at=s.clock.now, approved=True,
    )  # fmt: skip
    s.desk.settings = dataclasses.replace(s.desk.settings, clip_creators={})
    s.desk.publish(lambda: True)
    assert s.desk.posts.get(gone.id).state == "failed" and s.youtube.uploads == []
    s.desk.settings = SETTINGS  # his own hashtag list
    own = s.desk.posts.plan(
        channel=SETTINGS.channels["yt-main"], artifact=clip.id, artifact_sha=clip.sha256, title="Disziplin",
        caption="Kurz erklärt #trading", trigger="noah:abc", due_at=s.clock.now, approved=False,
    )  # fmt: skip
    s.desk._reviewer = lambda post: "ok"
    s.desk.publish(lambda: True)
    assert s.desk.posts.get(own.id).state == "published" and len(s.youtube.uploads) == 1
    with pytest.raises(ContentError, match="nur bei fremden Clips"):
        s.desk._plan(clip, SETTINGS.channels["yt-main"], "T", "Mein Clip: Einstieg #trading", s.clock.now,
                     "noah:abc", approved=False)  # fmt: skip


def test_the_best_clip_of_a_foreign_stream_carries_its_credit(setup: Any) -> None:
    """Codex 16.08: „plane den besten“ credits a foreign clip like every other path (and plans it at all)."""
    s = setup
    s.desk.settings = dataclasses.replace(
        SETTINGS,
        channels=CLIP_CHANNELS,
        hashtags=("trading", "gta6"),
        clip_creators={"xqc": ClipCreator("xQc", twitch="xqc")},
    )
    folder = s.root / "outputs" / "job123"
    folder.mkdir(parents=True, exist_ok=True)
    name = "v1_clip_01_moment.mp4"
    (folder / name).write_bytes(b"video-1")
    (folder / name).with_suffix(".json").write_text(json.dumps(
        {"title": "He jumped", "creator": "xQc", "channel": "xqc", "source": "https://www.twitch.tv/videos/1"}
    ), "utf-8")  # fmt: skip
    s.fake.clips = [{"index": 1, "filename": name, "title": "He jumped"}]
    s.fake.states = [{"status": "running"}]
    s.fake.running = True
    channel, due, _ = s.desk.auto_target("youtube", "heute", "19:00")
    s.desk.plan_best("job123", channel, due, "noah:cmd", lambda: True)
    (post,) = s.desk.posts.recent(5)
    assert "Clip: xQc" in post.caption and "#gta6" in post.caption and "#trading" not in post.caption


def test_creator_list_in_social_yaml_needs_a_source(tmp_path: Path) -> None:
    from ace_core.social import creator_key, load_social_settings

    base = _social_base()
    path = tmp_path / "social.yaml"
    rules = '    hashtag: gta\n    ad: "#ad"\n    until: 2026-12-15\n    platforms: [tiktok]\n'
    path.write_text(base.replace(
        "clip_creators: []",
        'clip_creators:\n  - name: "@xQc"\n    twitch: xqc\n    source: https://example.com/clips\n' + rules
        + '  - name: "foo_bar"\n    source: https://example.com/2\n' + rules,
    ), "utf-8")  # fmt: skip
    settings = load_social_settings(path)
    assert settings is not None and list(settings.clip_creators) == ["xqc", "foo_bar"]
    assert settings.watch_channels == ("xqc",) and creator_key("FooBar") not in settings.clip_creators
    real = load_social_settings(CONFIG / "social.yaml")
    assert real is not None and set(real.clip_creators) == {"casey"}
    path.write_text(base.replace("clip_creators: []", 'clip_creators:\n  - name: "xQc"'), "utf-8")
    assert load_social_settings(path) is None  # no source → fail closed, nothing posted
    path.write_text(base.replace("clips_per_day: 5", "clips_per_day: 500"), "utf-8")
    assert load_social_settings(path) is None
    campaign = (
        'clip_creators:\n  - name: "Casey"\n    source: https://contentrewards.com/x\n    hashtag: "#Casey"\n'
        '    ad: "#ad"\n    until: 2026-12-15\n    platforms: [tiktok, youtube]'
    )
    path.write_text(base.replace("clip_creators: []", campaign), "utf-8")
    settings = load_social_settings(path)
    assert settings is not None and {"casey", "ad"} <= set(
        settings.hashtags
    )  # the campaign's tags are allowed
    rule = settings.clip_creators["casey"]
    assert (rule.hashtag, rule.ad, str(rule.until), rule.platforms) == ("casey", "#ad", "2026-12-15",
                                                                        ("tiktok", "youtube"))  # fmt: skip
    for old, broken in (
        ("platforms: [tiktok, youtube]", "platforms: [tiktok, myspace]"),
        ("until: 2026-12-15", "until: morgen"),
        ("until: 2026-12-15", "untill: 2026-12-15"),  # Codex r2: a misspelt key never drops the rule
        ('ad: "#ad"', 'ads: "#ad"'),
        ('ad: "#ad"', "ad: #ad"),  # Codex r3: unquoted, YAML reads it as nothing
        ("    until: 2026-12-15\n", ""),  # every campaign needs its last day
        ("platforms: [tiktok, youtube]", "platforms: false"),
        ('hashtag: "#Casey"', 'hashtag: ""'),
    ):
        path.write_text(base.replace("clip_creators: []", campaign.replace(old, broken)), "utf-8")
        assert load_social_settings(path) is None  # a typo in a campaign's rules → nothing posted
    longer = campaign.replace('ad: "#ad"', 'ad: "#ad Werbung"')
    path.write_text(base.replace("clip_creators: []", longer), "utf-8")
    assert "ad" in load_social_settings(path).hashtags  # Codex r4: each tag of a longer disclosure
    twice = (
        campaign + '\n  - name: "casey"\n    source: https://contentrewards.com/y\n' + rules
    )  # same creator
    path.write_text(base.replace("clip_creators: []", twice), "utf-8")
    assert load_social_settings(path) is None  # Codex: never one entry silently overwriting the other
    # Codex 16.09: strictly fail-closed — every one of these disables posting
    for broken in (
        "clip_creators: false",
        "clip_creators: {}",
        campaign + "\n    twitch: false",
        campaign.replace("source: https://contentrewards.com/x", 'source: "https://"'),
        campaign.replace("source: https://contentrewards.com/x", "source: http://contentrewards.com/x"),
        campaign + "\n" + campaign.removeprefix("clip_creators:\n"),  # two EQUAL entries
        campaign + "\n    youtube: '@a b'",
    ):
        path.write_text(base.replace("clip_creators: []", broken), "utf-8")
        assert load_social_settings(path) is None, broken
    for broken in ("clip_creators: null", "clip_creators:"):  # Codex r2: present but empty is a typo
        path.write_text(base.replace("clip_creators: []", broken), "utf-8")
        assert load_social_settings(path) is None, broken
    other = campaign.removeprefix("clip_creators:\n").replace('"Casey"', '"Casey Clips"').replace("/x", "/z")
    shared = campaign + "\n    youtube: caseytv\n" + other + "\n    youtube: '@CaseyTV'"
    path.write_text(base.replace("clip_creators: []", shared), "utf-8")
    assert load_social_settings(path) is None  # Codex r2: one YouTube channel, one entry
    path.write_text(base.replace("clip_creators: []", campaign + "\n    youtube: '@CaseyTV'"), "utf-8")
    assert load_social_settings(path).clip_creators["casey"].youtube == "caseytv"  # Codex 16.03: the handle


def test_clips_are_recorded_once_with_their_fingerprint(setup: Any) -> None:
    s = setup
    clip_id = _clip(s)
    assert len(s.desk.register_clips()) == 1
    path, sha = s.desk.video_of(clip_id)
    assert path.parent.name == "staging" and sha == s.desk.clip(clip_id).sha256  # a private copy
    long = s.root / "outputs" / "job123" / "long_02.mp4"
    long.write_bytes(b"three minutes")
    assert len(s.desk.register_clips()) == 1  # not a valid <=120 s video -> never recorded


def test_planned_post_goes_out_at_its_time_and_a_swapped_file_never(setup: Any) -> None:
    """Acceptance M6d (PC part): clip → planned post → posted once at its time."""
    s = setup
    clip_id = _clip(s)
    when = (s.clock() + timedelta(hours=7)).isoformat()
    args = {
        "clip_id": clip_id,
        "channel": "yt-main",
        "title": "Disziplin",
        "caption": "Kurz erklärt #trading",
        "when": when,
    }
    planned = s.kernel.executor.execute("social.plan", args, _noah())
    assert planned.ok and "geplant" in str(planned.result)
    assert s.desk.publish(lambda: True) == [] and s.youtube.uploads == []  # not yet
    s.clock.now += timedelta(hours=7)
    (notice,) = s.desk.publish(lambda: True)
    assert "online" in notice.text and len(s.youtube.uploads) == 1
    assert s.desk.publish(lambda: True) == [] and len(s.youtube.uploads) == 1  # never twice
    # a second clip whose file is swapped after planning never goes out
    other = s.root / "outputs" / "job123" / "clip_02.mp4"
    other.write_bytes(b"original")
    second = next(c for c in s.desk.register_clips() if c.path.endswith("clip_02.mp4"))
    assert s.kernel.executor.execute("social.plan", args | {"clip_id": second.id, "when": ""}, _noah()).ok
    other.write_bytes(b"swapped!")
    (warn,) = s.desk.publish(lambda: True)
    assert "Blick" in warn.text and len(s.youtube.uploads) == 1


def test_a_bad_caption_asks_and_unknown_channels_are_blocked(setup: Any) -> None:
    s = setup
    clip_id = _clip(s)
    bad = s.kernel.executor.execute(
        "social.plan",
        {"clip_id": clip_id, "channel": "yt-main", "title": "x", "caption": "Kauf jetzt!"},
        _noah(),
    )
    assert bad.status == "needs_approval" and bad.approval["risk_text"].startswith("Post-Text")
    stranger = s.kernel.executor.execute(
        "social.plan", {"clip_id": clip_id, "channel": "fremd", "title": "x", "caption": "y"}, _noah()
    )
    assert stranger.status == "error" and stranger.error["code"] == "POLICY_BLOCKED"


def test_window_and_reflex(setup: Any) -> None:
    from ace_protocol.models import Window

    s = setup
    _clip(s)
    Window.model_validate(s.desk.window())
    assert parse_content("Mach aus https://youtu.be/abc 5 Clips").args == {
        "url": "https://youtu.be/abc",
        "count": 5,
    }
    assert parse_content("Schneid https://youtu.be/x in drei Clips").args["count"] == 3
    assert parse_content("Zeig mir den Content").tool == "content.overview"
    assert parse_content("Öffne YouTube") is None


def test_only_noahs_own_command_plans_a_post(setup: Any) -> None:
    s = setup
    clip_id = _clip(s)
    args = {"clip_id": clip_id, "channel": "yt-main", "title": "T", "caption": "x #trading"}
    with pytest.raises(ContentError, match="nur Noah"):
        s.desk.plan_post(clip_id, "yt-main", "T", "x #trading", "")  # no running context
    other = s.kernel.executor.execute("social.plan", args, ExecContext(actor="system", live=False))
    assert not other.ok


def test_kill_switch_stops_clipcutter_start(setup: Any) -> None:
    s = setup
    s.kernel.killswitch.trigger("test")
    out = s.kernel.executor.execute("content.make_clips", {"url": "https://youtu.be/abc"}, _noah())
    assert not out.ok and s.launched == []


def test_an_approved_caption_is_posted_exactly_as_approved(setup: Any) -> None:
    """Codex round 2: a caption that asked (e.g. a call to action) goes out after Noah's approval."""
    s = setup
    clip_id = _clip(s)
    ctx = _noah()
    args = {"clip_id": clip_id, "channel": "yt-main", "title": "T", "caption": "Kauf jetzt!"}
    asked = s.kernel.executor.execute("social.plan", args, ctx)
    assert asked.status == "needs_approval"
    request = asked.approval
    s.kernel.approvals.decide(
        approval_id=request["id"],
        decision="approved",
        decided_by="noah",
        nonce=request["nonce"],
        channel="hud",
    )
    ctx.approval_id = request["id"]
    assert s.kernel.executor.execute("social.plan", asked.approval_args, ctx).ok
    (notice,) = s.desk.publish(lambda: True)
    assert "online" in notice.text and len(s.youtube.uploads) == 1
    hidden = s.kernel.executor.execute(
        "social.plan", args | {"caption": "unsichtbar\u202e"}, _noah()
    )  # form errors are never approvable
    assert hidden.status == "error" and hidden.error["code"] == "POLICY_BLOCKED"


def test_a_video_the_platform_would_refuse_is_never_planned(setup: Any) -> None:
    """PLAN §12.3: type/duration/resolution checked in code before the post exists (no approval fixes it)."""
    s = setup
    clip_id = _clip(s)
    s.desk._probe_video = lambda path: VideoInfo("mov", "h264", 45.0, 160, 120, 30.0)  # noqa: SLF001
    args = {"clip_id": clip_id, "channel": "yt-main", "title": "T", "caption": "x #trading"}
    out = s.kernel.executor.execute("social.plan", args, _noah())
    assert not out.ok and s.desk.posts.recent(10) == []
    assert s.desk.plan_risk({"clip_id": clip_id, "channel": "yt-main"}) == "blocked"


def test_clipcutter_and_beat_sync_folders_come_from_paths_yaml(tmp_path: Path, monkeypatch: Any) -> None:
    """No user paths in code (paths.py): a new Windows account only changes config/paths.yaml."""
    import yaml
    from ace_desktop.content_desk import BeatSync

    (tmp_path / "config").mkdir()
    folders = {"clipcutter": str(tmp_path / "clips"), "beat_sync_editor": str(tmp_path / "editor")}
    (tmp_path / "config" / "paths.yaml").write_text(yaml.safe_dump(folders), "utf-8")
    monkeypatch.setenv("ACE_ROOT", str(tmp_path))
    assert ClipCutter().root == tmp_path / "clips"
    assert BeatSync().root == tmp_path / "editor"
    assert ClipCutter(tmp_path / "own").root == tmp_path / "own"


@pytest.mark.parametrize("paths_yaml", [None, "vault: C:\\x\n", "clipcutter: [unclosed\n", "- a list\n"])
def test_a_broken_paths_yaml_never_stops_startup_only_the_content_tool(
    tmp_path: Path, monkeypatch: Any, paths_yaml: str | None
) -> None:
    """Codex 2026-10-21: the folder is read on first use, so Ace still starts; the tool says what is wrong."""
    from ace_desktop.content_desk import BeatSync

    (tmp_path / "config").mkdir()
    if paths_yaml is not None:
        (tmp_path / "config" / "paths.yaml").write_text(paths_yaml, "utf-8")
    monkeypatch.setenv("ACE_ROOT", str(tmp_path))
    clipcutter, beat_sync = ClipCutter(), BeatSync()  # constructing never reads the file
    for tool in (clipcutter, beat_sync):
        with pytest.raises(ContentError, match="paths.yaml"):
            _ = tool.root


def test_a_visible_youtube_post_always_asks_noah(setup: Any) -> None:
    """1.84: after the audit a public/unlisted YouTube post is Noah's card, even with a clean caption."""
    s = setup
    clip_id = _clip(s)
    public = Channel("yt-main", "youtube", "Noah Trading", "public", "UCnoah123456")
    s.desk.settings = SocialSettings(enabled=True, channels={"yt-main": public}, hashtags=("trading",))
    args = {"clip_id": clip_id, "channel": "yt-main", "title": "T", "caption": "Disziplin #trading"}
    assert s.desk.plan_risk(args) == "rule:social.public_post"
    assert s.kernel.executor.execute("social.plan", args, _noah()).status == "needs_approval"


# --- „Mach aus <Link> 3 Clips, plane den besten heute 19 Uhr auf YouTube“ (PLAN §17, 1.107g) -------------


def _finished_job(s: Any, titles: dict[int, str]) -> None:
    folder = s.root / "outputs" / "job123"
    folder.mkdir(parents=True, exist_ok=True)
    s.fake.clips = []
    for index, title in titles.items():
        name = f"clip_{index:02d}_x.mp4"
        (folder / name).write_bytes(f"video-{index}".encode())
        s.fake.clips.append({"index": index, "filename": name, "title": title})
    s.fake.states = [{"status": "running"}, {"status": "running"}]
    s.fake.running = True


def test_the_sentence_becomes_one_call_with_platform_day_and_time() -> None:
    call = parse_content("Mach aus https://youtu.be/abc 3 Clips, plane den besten heute 19 Uhr auf YouTube")
    assert call is not None and call.tool == "social.clips_auto"
    assert call.args == {"url": "https://youtu.be/abc", "count": 3, "platform": "youtube", "day": "heute",
                         "time": "19:00"}  # fmt: skip
    plain = parse_content("Mach aus https://youtu.be/abc 3 Clips")
    assert plain is not None and plain.tool == "content.make_clips"


def test_the_best_clip_is_planned_at_noahs_time_once_clipcutter_is_done(setup: Any) -> None:
    s = setup
    _finished_job(s, {2: "Zweitbester", 1: "Disziplin schlägt Motivation"})  # clip 01 = ClipCutter's best
    args = {"url": "https://youtu.be/abc", "count": 3, "platform": "youtube", "day": "heute", "time": "19:00"}
    out = s.kernel.executor.execute("social.clips_auto", args, _noah())
    assert out.ok and "19:00" in str(out.result) and "Standardzeit" not in str(out.result)
    _wait_for_thread("clips-auto")
    (post,) = s.desk.posts.recent(5)
    assert (
        post.title == "Disziplin schlägt Motivation"
        and post.caption == "Disziplin schlägt Motivation #trading"
    )
    assert (
        post.due_at.startswith("2026-10-04T17:00") and post.trigger.startswith("noah:") and not post.approved
    )
    clip = s.desk.clip(post.artifact)
    assert clip is not None and clip.path.endswith("clip_01_x.mp4")
    (notice,) = (s.clock.__setattr__("now", s.clock.now + timedelta(hours=6)), s.desk.publish(lambda: True))[
        1
    ]
    assert "online" in notice.text and len(s.youtube.uploads) == 1


def test_the_sentence_plans_the_best_clip_of_the_newest_job_only_once(setup: Any) -> None:
    s = setup
    call = parse_content("Plane den neuesten Clip heute 19 Uhr auf YouTube")
    assert call is not None and call.tool == "social.plan_clip"
    assert call.args == {"platform": "youtube", "day": "heute", "time": "19:00"}
    assert parse_content("Was ist der neueste Clip?").tool == "content.overview"  # type: ignore[union-attr]
    _finished_job(s, {2: "x", 1: "y"})
    out = s.kernel.executor.execute("social.plan_clip", dict(call.args), _noah())
    assert out.ok and "04.10. 19:00" in str(out.result)
    (post,) = s.desk.posts.recent(5)
    assert post.title == "X" and post.trigger.startswith("noah:") and not post.approved
    assert s.desk.clip(post.artifact).path.endswith("clip_01_x.mp4")
    again = s.kernel.executor.execute("social.plan_clip", dict(call.args), _noah())
    assert not again.ok and len(s.desk.posts.recent(5)) == 1


def test_the_window_offers_only_free_clips_and_no_call_plans_without_a_clip(setup: Any) -> None:
    s = setup
    out = s.kernel.executor.execute("social.plan_clip", {}, _noah())
    assert not out.ok and "Noch kein fertiger Clip" in out.error["message_de"]
    clip_id = _clip(s)
    button = f"clip_post:{clip_id}"
    assert button in [a["id"] for a in s.desk.window()["actions"]]
    planned = s.kernel.executor.execute("social.plan_clip", {"clip_id": clip_id}, _noah())
    assert planned.ok and "Standardzeit" in str(planned.result)
    actions = [a["id"] for a in s.desk.window()["actions"]]
    assert button not in actions
    (post,) = s.desk.posts.recent(5)
    assert f"post_no:{post.id}" in actions  # a planned post can always be called off
    assert s.kernel.executor.execute("social.cancel", {"post_id": post.id}, _noah()).ok
    actions = [a["id"] for a in s.desk.window()["actions"]]
    assert f"post_no:{post.id}" not in actions and button in actions


def test_a_stranger_cannot_plan_a_clip(setup: Any) -> None:
    s = setup
    _clip(s)
    ctx = ExecContext(actor="ace", correlation_id=uuid.uuid4().hex)
    assert not s.kernel.executor.execute("social.plan_clip", {}, ctx).ok and not s.desk.posts.recent(5)


def test_without_a_time_ace_says_it_uses_its_default(setup: Any) -> None:
    s = setup
    _finished_job(s, {1: "Titel"})
    out = s.kernel.executor.execute("social.clips_auto", {"url": "https://youtu.be/abc"}, _noah())
    assert out.ok and "19:00" in str(out.result) and "Standardzeit" in str(out.result)
    _wait_for_thread("clips-auto")


def test_a_bad_title_is_replaced_and_nothing_starts_without_a_channel_or_in_the_past(setup: Any) -> None:
    s = setup
    _finished_job(s, {1: "Hol dir das auf evil.example/x"})
    channel, due, _ = s.desk.auto_target("youtube", "heute", "19:00")
    s.desk.plan_best("job123", channel, due, "noah:cmd", lambda: True)
    (post,) = s.desk.posts.recent(5)
    assert post.title == "Neuer Clip" and post.caption == "#trading"  # the foreign link never goes out
    with pytest.raises(ContentError, match="vorbei"):
        s.desk.auto_target("youtube", "heute", "08:00")  # 12:00 UTC now: 08:00 today is gone
    with pytest.raises(ContentError, match="welchen Kanal"):
        s.desk.auto_target("tiktok")
    before = len(s.fake.requests)
    out = s.kernel.executor.execute(
        "social.clips_auto", {"url": "https://youtu.be/abc", "platform": "tiktok"}, _noah()
    )
    assert out.status == "error" and len(s.fake.requests) == before  # ClipCutter never started


def test_the_kill_switch_stops_the_wait_before_anything_is_planned(setup: Any) -> None:
    s = setup
    _finished_job(s, {1: "Titel"})
    channel, due, _ = s.desk.auto_target("youtube")
    with pytest.raises(ContentError, match="Abgebrochen"):
        s.desk.plan_best("job123", channel, due, "noah:cmd", lambda: False)
    assert s.desk.posts.recent(5) == []


def _wait_for_thread(name: str) -> None:
    import threading

    for thread in threading.enumerate():
        if thread.name == name:
            thread.join(10)


def test_the_destination_never_comes_from_inside_the_link() -> None:
    call = parse_content(
        "Mach aus https://www.youtube.com/watch?v=abc 3 Clips, plane den besten heute 19 Uhr auf TikTok"
    )
    assert call is not None and call.args["platform"] == "tiktok"
    unnamed = parse_content("Mach aus https://www.youtube.com/watch?v=abc 3 Clips, plane den besten")
    assert (
        unnamed is not None and "platform" not in unnamed.args
    )  # → the one configured channel or a question


def test_a_visible_channel_holds_the_auto_post_for_noahs_click(setup: Any) -> None:
    s = setup
    _finished_job(s, {1: "Titel"})
    public = Channel("yt-main", "youtube", "Noah Trading", "public", "UCnoah123456")
    s.desk.settings = SocialSettings(enabled=True, channels={"yt-main": public}, hashtags=("trading",))
    channel, due, _ = s.desk.auto_target("youtube")
    said = s.desk.plan_best("job123", channel, due, "noah:cmd", lambda: True)
    (post,) = s.desk.posts.recent(5)
    assert "Freigabe" in said and post.state == "held" and not post.approved
    s.desk.approve_held(post.id)
    assert s.desk.posts.get(post.id).approved  # type: ignore[union-attr]


def test_a_stop_during_the_video_check_plans_nothing(setup: Any) -> None:
    s = setup
    _finished_job(s, {1: "Titel"})
    stopped: list[bool] = []

    def probe_then_stop(path: Path) -> VideoInfo:
        stopped.append(True)
        return VIDEO_OK

    s.desk._probe_video = probe_then_stop  # noqa: SLF001
    channel, due, _ = s.desk.auto_target("youtube")
    with pytest.raises(ContentError, match="Abgebrochen"):
        s.desk.plan_best("job123", channel, due, "noah:cmd", lambda: not stopped)
    assert s.desk.posts.recent(5) == []


class CoreDuties:
    def __init__(self, answer: bool | None = True) -> None:
        self.answer = answer
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.reported: list[str] = []

    def send(self, tool: str, args: dict[str, Any]) -> None:
        self.sent.append((tool, args))

    def permit(self, kind: str, key: str, left_s: float) -> bool | None:
        return self.answer

    def report(self, kind: str, key: str) -> None:
        self.reported.append(key)


def _planned(s: Any) -> Any:
    clip = _clip(s)
    s.desk.posts.plan(
        channel=SETTINGS.channels["yt-main"], artifact=clip, artifact_sha=s.desk.clip(clip).sha256,
        title="Clip", caption="Clip #trading", trigger="noah:plan", due_at=s.clock() + timedelta(hours=2),
    )  # fmt: skip
    return s.desk.posts.recent(1)[0]


def _hand_over(s: Any, verdict: str = "ok", answer: bool | None = True) -> tuple[CoreDuties, list[Path]]:
    core, uploaded = CoreDuties(answer), []
    s.desk._reviewer = lambda post: verdict
    s.desk.use_core(core, upload=lambda path, artifact, go: uploaded.append(path))
    return core, uploaded


def test_a_reviewed_post_is_handed_over_once(setup: Any) -> None:
    post = _planned(setup)
    core, uploaded = _hand_over(setup)
    setup.desk.publish(lambda: True)
    setup.desk.publish(lambda: True)
    assert [tool for tool, _ in core.sent] == ["post.mirror"] and len(uploaded) == 1
    args = core.sent[0][1]
    assert args["binding"] == post.binding and args["artifact"] == f"post-{post.artifact_sha[:24]}"


def test_a_tiktok_post_on_the_core_gets_its_access_token_once(setup: Any) -> None:
    """Noah 14.12.: TikTok with the PC off — the PC (the one renewer) hands the core the 24-h access token."""
    s = setup
    tiktok = Channel("tt-main", "tiktok", "TikTok", "private", "ttluke123456")
    s.desk.settings = dataclasses.replace(s.desk.settings, channels={**SETTINGS.channels, "tt-main": tiktok})
    clip = _clip(s)
    s.desk.posts.plan(
        channel=tiktok, artifact=clip, artifact_sha=s.desk.clip(clip).sha256, title="",
        caption="Clip #trading", trigger="noah:plan", due_at=s.clock() + timedelta(hours=2),
    )  # fmt: skip
    day = s.clock() + timedelta(hours=24)
    leases = iter([("act.one", day), ("act.one", day), ("act.two", day)])
    s.desk._tiktok_lease = lambda channel_id: next(leases)
    core, _ = _hand_over(s)
    s.desk.publish(lambda: True)
    s.desk.publish(lambda: True)  # same token: not sent again
    s.desk.publish(lambda: True)  # renewed: sent again
    tokens = [args for tool, args in core.sent if tool == "tiktok.token"]
    assert [a["token"] for a in tokens] == ["act.one", "act.two"] and tokens[0]["channel"] == "tt-main"
    tools = [tool for tool, _ in core.sent]
    assert tools.index("post.mirror") < tools.index("tiktok.token")


def test_no_token_leaves_the_pc_without_a_tiktok_post_on_the_core(setup: Any) -> None:
    _planned(setup)  # YouTube only
    setup.desk._tiktok_lease = lambda channel_id: ("act.one", setup.clock() + timedelta(hours=24))
    core, _ = _hand_over(setup)
    setup.desk.publish(lambda: True)
    assert all(tool != "tiktok.token" for tool, _ in core.sent)


def test_the_sentence_becomes_one_video_from_the_server_with_the_pc_off(setup: Any, tmp_path: Path) -> None:
    """PLAN §17 „3 Clips, plane den besten 19 Uhr, auch bei PC aus“, every step but the platforms real."""

    class Off:
        def is_set(self) -> bool:
            return False

    class Duties:
        owner: str | None = None

        def devices(self) -> list[str]:
            return ["pc"]

        def state(self, kind: str, key: str) -> str | None:
            return self.owner

        def take(self, kind: str, key: str, due: datetime) -> bool:
            self.owner = "taken"
            return True

        def finish(self, kind: str, key: str, state: str) -> None:
            self.owner = state

    class Artifacts:
        def chunks(self, artifact: str) -> Any:
            yield Path(s.desk.clip(post.artifact).path).read_bytes()

        def mark_posted(self, artifact: str) -> None:
            pass

    async def told(text: str) -> bool:
        said.append(text)
        return True

    s, said = setup, []
    _finished_job(s, {2: "Zweitbester", 1: "Disziplin schlägt Motivation"})  # clip 01 = ClipCutter's best
    core, _ = _hand_over(s)
    call = parse_content("Mach aus https://youtu.be/abc 3 Clips, plane den besten heute 19 Uhr auf YouTube")
    assert call is not None and s.kernel.executor.execute(call.tool, call.args, _noah()).ok
    _wait_for_thread("clips-auto")
    (post,) = s.desk.posts.recent(5)
    assert post.title == "Disziplin schlägt Motivation"
    s.desk.publish(lambda: True)
    ((tool, mirror),) = core.sent
    assert tool == MIRROR

    db = Database(tmp_path / "core.db")
    db.script(
        "CREATE TABLE core_inbox (device TEXT, envelope_id TEXT, kind TEXT, payload TEXT, handled_at TEXT)"
    )
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO core_inbox VALUES ('pc', 'e1', 'command', ?, NULL)",
            (json.dumps({"tool": tool, "args": mirror}),),
        )
    youtube = FakeYouTube()
    server = ServerPosts(
        db, PostStore(db, clock=s.clock), SETTINGS, {"youtube": youtube}, Artifacts(), Duties(), told,
        killswitch=Off(), clock=s.clock, workdir=tmp_path / "post-tmp",
    )  # fmt: skip
    s.clock.now = from_wire(post.due_at) + timedelta(minutes=3)
    asyncio.run(server.tick())
    asyncio.run(server.tick())  # the retry round
    assert len(youtube.uploads) == 1 and len(said) == 1 and "Server" in said[0]

    core.answer, s.youtube.found = False, "vid-1"  # the PC is back
    s.desk.publish(lambda: True)
    back = s.desk.posts.get(post.id)
    assert (back.state, back.remote_id) == ("published", "vid-1") and s.youtube.uploads == []


def test_a_doubted_post_never_leaves_the_pc(setup: Any) -> None:
    post = _planned(setup)
    core, uploaded = _hand_over(setup, verdict="Reviewer: Gewinnversprechen")
    notices = setup.desk.publish(lambda: True)
    assert core.sent == [] and uploaded == [] and setup.desk.posts.get(post.id).state == "held"
    assert any("Freigabe" in n.text for n in notices)


def test_a_cancelled_post_is_cancelled_on_the_core_too(setup: Any) -> None:
    post = _planned(setup)
    core, _ = _hand_over(setup)
    setup.desk.publish(lambda: True)
    setup.desk.cancel_post(post.id)
    assert core.sent[-1] == ("post.cancel", {"id": post.id})


@pytest.mark.parametrize(("answer", "state"), [(False, "on_server"), (None, "planned")])
def test_the_pc_asks_the_core_before_it_posts(setup: Any, answer: bool | None, state: str) -> None:
    post = _planned(setup)
    _hand_over(setup, answer=answer)
    setup.clock.now += timedelta(hours=3)
    setup.desk.publish(lambda: True)
    assert setup.desk.posts.get(post.id).state == state and setup.youtube.uploads == []


def test_a_post_the_core_took_gets_its_video_id_from_the_platform(setup: Any) -> None:
    post = _planned(setup)
    _hand_over(setup, answer=False)
    setup.clock.now += timedelta(hours=3)
    setup.desk.publish(lambda: True)
    assert setup.desk.posts.get(post.id).state == "on_server"
    setup.youtube.found = "vid-1"
    setup.clock.now += timedelta(hours=1)
    assert setup.desk.publish(lambda: True) == []
    assert setup.desk.posts.get(post.id).state == "published"
    assert [p.remote_id for p in setup.desk.posts.published("youtube")] == ["vid-1"]


def test_the_pc_looks_for_a_core_post_only_once_an_hour(setup: Any) -> None:
    _planned(setup)
    _hand_over(setup, answer=False)
    setup.clock.now += timedelta(hours=3)
    setup.desk.publish(lambda: True)
    setup.desk.publish(lambda: True)
    assert setup.youtube.finds == 1
    setup.clock.now += timedelta(minutes=59)
    setup.desk.publish(lambda: True)
    assert setup.youtube.finds == 1
    setup.clock.now += timedelta(minutes=1)
    setup.desk.publish(lambda: True)
    assert setup.youtube.finds == 2


def test_a_core_post_unconfirmed_a_day_later_needs_noahs_look_once(setup: Any) -> None:
    post = _planned(setup)
    _hand_over(setup, answer=False)
    setup.clock.now += timedelta(hours=3)
    setup.desk.publish(lambda: True)
    setup.clock.now += timedelta(days=1)
    notices = setup.desk.publish(lambda: True)
    assert any("Blick" in n.text for n in notices)
    assert setup.desk.posts.get(post.id).state == "on_server" and setup.youtube.uploads == []
    setup.clock.now += timedelta(hours=1)
    assert setup.desk.publish(lambda: True) == []
    setup.youtube.found = "vid-2"  # it showed up after all: nothing is lost
    setup.clock.now += timedelta(hours=1)
    setup.desk.publish(lambda: True)
    late = setup.desk.posts.get(post.id)
    assert (late.state, late.remote_id, late.error) == ("published", "vid-2", None)


def test_a_platform_that_cannot_look_still_reaches_noah(setup: Any) -> None:
    post = _planned(setup)
    _hand_over(setup, answer=False)
    setup.clock.now += timedelta(hours=3)
    setup.desk.publish(lambda: True)

    def no_lookup(_post: Post, _channel: Channel) -> str | None:
        raise SocialTransient("nicht nachschlagbar")

    setup.youtube.find = no_lookup
    setup.clock.now += timedelta(days=1)
    assert any("Blick" in n.text for n in setup.desk.publish(lambda: True))
    assert setup.desk.posts.get(post.id).state == "on_server"


def test_a_post_cancelled_during_its_upload_never_reaches_the_core(setup: Any) -> None:
    post = _planned(setup)
    core, _ = _hand_over(setup)
    setup.desk.use_core(core, upload=lambda path, artifact, go: setup.desk.cancel_post(post.id))
    setup.desk.publish(lambda: True)
    assert core.sent == []


def test_a_public_post_waits_for_noahs_card_before_it_is_handed_over(setup: Any) -> None:
    public = dataclasses.replace(SETTINGS.channels["yt-main"], visibility="public")
    setup.desk.settings = dataclasses.replace(SETTINGS, channels={"yt-main": public})
    post = _planned(setup)
    core, _ = _hand_over(setup)
    setup.desk.publish(lambda: True)
    assert core.sent == []
    setup.desk.posts.mark(post.id, "held", expect=("planned",))
    setup.desk.posts.release_held(post.id)
    setup.desk.publish(lambda: True)
    assert [tool for tool, _ in core.sent] == ["post.mirror"] and core.sent[0][1]["approved"] is True


def _public(s: Any, rule: str, reviewer: Any) -> None:
    s.kernel.policy.config.rules.update({"social.public_post": rule, "social.caption_unusual": rule})
    public = dataclasses.replace(SETTINGS.channels["yt-main"], visibility="public")
    s.desk.settings = dataclasses.replace(SETTINGS, channels={"yt-main": public})
    s.desk._reviewer = reviewer


def test_with_noahs_standing_yes_a_public_post_goes_out_after_the_codex_review(setup: Any) -> None:
    """Noah 2026-11-11: posting publicly no longer asks — the Codex review stands in for his card. Before,
    the core refused every such post ("Öffentlicher Post ohne Noahs Freigabe"; Codex audit round 6)."""
    s, reviewed = setup, []
    _public(s, "auto", lambda post: reviewed.append(post.id) or "ok")
    args = {"clip_id": _clip(s), "channel": "yt-main", "title": "Disziplin",
            "caption": "Kurz erklärt #trading", "when": ""}  # fmt: skip
    assert s.kernel.executor.execute("social.plan", args, _noah()).ok  # no card
    s.desk.publish(lambda: True)
    assert len(s.youtube.uploads) == 1 and len(reviewed) == 1  # reviewed once, then out


def test_a_doubting_review_or_a_rule_that_still_asks_never_posts_publicly(setup: Any) -> None:
    s = setup
    _public(s, "auto", lambda post: "Klingt nach Werbung")
    args = {"clip_id": _clip(s), "channel": "yt-main", "title": "Disziplin",
            "caption": "Kurz erklärt #trading", "when": ""}  # fmt: skip
    assert s.kernel.executor.execute("social.plan", args, _noah()).ok
    (notice,) = s.desk.publish(lambda: True)
    assert "Freigabe" in notice.text and s.youtube.uploads == []
    assert s.desk.posts.recent(1)[0].state == "held"
    _public(s, "ask", lambda post: "ok")  # a rule that still asks: the review never replaces his card
    post = _planned(s)
    assert s.desk._approve_by_review(lambda: True) == [] and s.desk.posts.get(post.id).approved is False


def test_a_stop_or_a_rule_turned_back_to_ask_during_the_review_approves_nothing(setup: Any) -> None:
    s, state = setup, {"go": True}

    def stop_while_reviewing(post: Any) -> str:
        state["go"] = False  # Not-Aus while Codex reads the post
        return "ok"

    _public(s, "auto", stop_while_reviewing)
    post = _planned(s)
    assert s.desk._approve_by_review(lambda: state["go"]) == []
    assert s.desk.posts.get(post.id).approved is False and s.desk.posts.get(post.id).state == "planned"

    def noah_switches_back(post: Any) -> str:
        s.kernel.policy.config.rules["social.public_post"] = "ask"  # Codex r1
        return "ok"

    _public(s, "auto", noah_switches_back)
    s.desk._approve_by_review(lambda: True)
    assert s.desk.posts.get(post.id).approved is False


def test_clipcutter_that_never_comes_up_is_told_and_the_next_call_tries_again(setup: Any) -> None:
    """Codex audit 9.09 (PLAN M6 Disconnect/Retry): a start that never answers ends honestly, nothing is
    left half-done, and the next call starts it again."""
    s = setup
    s.desk.clipcutter._launch = lambda path: s.launched.append(path)  # run.bat starts, no server answers
    with pytest.raises(ContentError, match="nicht erreichbar"):
        s.desk.start_clips("https://youtu.be/abc", 3, 60, 120)
    assert s.launched == [s.root] and s.fake.requests == []
    s.desk.clipcutter._launch = lambda path: (s.launched.append(path), setattr(s.fake, "running", True))
    assert s.desk.start_clips("https://youtu.be/abc", 3, 60, 120) == "job123"
    assert s.launched == [s.root, s.root]


def test_a_clipcutter_dropping_mid_call_is_an_honest_error_and_a_retry_works(setup: Any) -> None:
    s = setup
    s.fake.running = True
    dropped = {"left": 1}

    def flaky(request: Any, timeout: float = 0) -> Answer:
        if request.full_url.endswith("/api/process") and dropped["left"]:
            dropped["left"] -= 1
            raise ConnectionResetError("dropped")
        return s.fake(request, timeout)

    s.desk.clipcutter._open = flaky
    with pytest.raises(ContentError, match="antwortet nicht"):
        s.desk.start_clips("https://youtu.be/abc", 3, 60, 120)
    assert s.desk.start_clips("https://youtu.be/abc", 3, 60, 120) == "job123"


def test_the_content_window_says_which_tool_is_not_connected(setup: Any, tmp_path: Path) -> None:
    """Codex audit 9.09: ClipCutter/Beat-Sync folder gone → „nicht verbunden“ in the window, no start."""
    from ace_desktop.content_desk import BeatSync
    from ace_protocol.models import Window

    s = setup
    editor = tmp_path / "editor"
    (editor / ".venv" / "Scripts").mkdir(parents=True)
    (editor / ".venv" / "Scripts" / "python.exe").write_bytes(b"")
    s.desk.beat_sync = BeatSync(editor)
    titles = lambda: [i["title"] for i in s.desk.window()["data"]["items"]]  # noqa: E731
    assert not any("nicht verbunden" in t for t in titles())  # both present
    (s.root / "run.bat").unlink()  # the launcher alone gone (Codex): told, never launched
    assert "ClipCutter nicht verbunden" in titles()
    with pytest.raises(ContentError, match="run.bat fehlt"):
        s.desk.start_clips("https://youtu.be/abc", 3, 60, 120)
    (s.root / "backend" / "main.py").unlink()
    (editor / ".venv" / "Scripts" / "python.exe").unlink()
    assert {"ClipCutter nicht verbunden", "Beat-Sync nicht verbunden"} <= set(titles())
    Window.model_validate(s.desk.window())
    with pytest.raises(ContentError, match="nicht gefunden"):
        s.desk.start_clips("https://youtu.be/abc", 3, 60, 120)
    assert s.launched == []


def test_planned_foreign_posts_are_called_off_when_the_creator_list_no_longer_allows_them(setup: Any) -> None:
    """Codex 16.03 r2/r3: a creator's channel id changes in social.yaml after planning → every planned post of
    a clip from the old channel is called off — on the PC and (CANCEL) on the core."""
    s = setup
    xqc = ClipCreator("xQc", twitch="xqc")
    s.desk.settings = dataclasses.replace(
        SETTINGS, channels=CLIP_CHANNELS, hashtags=("trading", "gta6"), clip_creators={"xqc": xqc}
    )
    folder = s.root / "outputs" / "job123"
    folder.mkdir(parents=True, exist_ok=True)
    name = "v1_clip_01_moment.mp4"
    (folder / name).write_bytes(b"video-1")
    (folder / name).with_suffix(".json").write_text(json.dumps(
        {"title": "He jumped", "creator": "xQc", "channel": "xqc", "source": "https://www.twitch.tv/videos/1"}
    ), "utf-8")  # fmt: skip
    s.desk.register_clips()
    clip = next(c for c in s.desk.clips(10) if c.path.endswith(name))
    channel = CLIP_CHANNELS["yt-main"]
    later = s.clock.now + timedelta(days=1)
    post = s.desk._plan(clip, channel, "He jumped", "He jumped Clip: xQc #gta6", later, "noah:abc",
                        approved=False)  # fmt: skip
    assert s.desk._recheck_foreign(lambda: True) == []  # still allowed: nothing happens
    with s.desk._db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO social_handed_over (id) VALUES (?)", (post.id,))
    sent: list[tuple[str, Any]] = []
    s.desk._duties = type("Duties", (), {"send": lambda self, tool, args: sent.append((tool, args))})()
    s.desk.settings = dataclasses.replace(
        s.desk.settings, clip_creators={"xqc": dataclasses.replace(xqc, twitch="xqc_new")}
    )
    notices = s.desk._recheck_foreign(lambda: True)
    assert s.desk.posts.get(post.id).state == "cancelled" and len(notices) == 1
    assert [tool for tool, _ in sent] == ["post.cancel"] and sent[0][1] == {"id": post.id}


def test_a_planned_foreign_post_whose_text_the_rules_no_longer_allow_is_called_off(setup: Any) -> None:
    """Live 11.12.: #gta6 went on Casey clips (no GTA) and the Codex pass had approved them — taking the tag
    off the list in social.yaml must stop them, also on the core; Noah's own clips are not touched."""
    s = setup
    xqc = ClipCreator("xQc", twitch="xqc")
    s.desk.settings = dataclasses.replace(
        SETTINGS, channels=CLIP_CHANNELS, hashtags=("trading", "gta6"), clip_creators={"xqc": xqc}
    )
    folder = s.root / "outputs" / "job124"
    folder.mkdir(parents=True, exist_ok=True)
    name = "v1_clip_01_moment.mp4"
    (folder / name).write_bytes(b"video-2")
    (folder / name).with_suffix(".json").write_text(json.dumps(
        {"title": "He jumped", "creator": "xQc", "channel": "xqc", "source": "https://www.twitch.tv/videos/1"}
    ), "utf-8")  # fmt: skip
    s.desk.register_clips()
    clip = next(c for c in s.desk.clips(10) if c.path.endswith(name))
    later = s.clock.now + timedelta(days=1)
    post = s.desk._plan(clip, CLIP_CHANNELS["yt-main"], "He jumped", "He jumped Clip: xQc #gta6", later,
                        "noah:abc", approved=True)  # fmt: skip
    assert s.desk._recheck_foreign(lambda: True) == []  # the tag still allowed: nothing happens
    sent: list[tuple[str, Any]] = []
    s.desk._duties = type("Duties", (), {"send": lambda self, tool, args: sent.append((tool, args))})()
    with s.desk._db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO social_handed_over (id) VALUES (?)", (post.id,))
    s.desk.settings = dataclasses.replace(s.desk.settings, hashtags=("trading",))
    assert s.desk._recheck_foreign(lambda: True) == []
    with s.desk._db.transaction() as conn:  # … but this approval was only the Codex pass
        conn.execute("INSERT INTO social_reviewed (id) VALUES (?)", (post.id,))
    assert len(s.desk._recheck_foreign(lambda: True)) == 1
    assert s.desk.posts.get(post.id).state == "cancelled" and sent == [("post.cancel", {"id": post.id})]


def test_a_published_campaign_clip_tells_noah_the_link_and_the_30_minute_deadline(setup: Any) -> None:
    """Campaign rule: the post's link goes to Content Rewards within 30 min, by Noah's hand (11.12.)."""
    s = setup
    casey = ClipCreator("Casey", "casey", "#ad", None, ("youtube", "tiktok"), "casey", "caseyhimself")
    s.desk.settings = dataclasses.replace(SETTINGS, channels=CLIP_CHANNELS, clip_creators={"casey": casey})
    folder = s.root / "outputs" / "job125"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "v1_clip_01_x.mp4").write_bytes(b"video-3")
    (folder / "v1_clip_01_x.json").write_text(json.dumps(
        {"title": "Casey – Stream", "creator": "Casey", "channel": "@CaseyHimself",
         "source": "https://www.youtube.com/watch?v=-_VuoOZuvFU"}
    ), "utf-8")  # fmt: skip
    s.desk.register_clips()
    clip = next(c for c in s.desk.clips(10) if c.path.endswith("v1_clip_01_x.mp4"))
    later = s.clock.now + timedelta(days=1)
    yt = s.desk._plan(clip, CLIP_CHANNELS["yt-main"], "Casey – Stream", "#ad Casey – Stream Clip: Casey #casey",
                      later, "noah:abc", approved=True)  # fmt: skip
    with s.desk._db.transaction() as conn:
        conn.execute("UPDATE social_posts SET state='published', remote_id='abcdefghijk' WHERE id=?",
                     (yt.id,))  # fmt: skip
    now = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
    texts = [n.text for n in s.desk._campaign_reminders([yt.id, "gone"], now)]
    assert texts == [
        "Casey-Kampagne: Short ist online — Link bis 16:30 einreichen: https://youtube.com/shorts/abcdefghijk"
    ]


def test_the_clip_ramp_starts_small_and_raises_by_itself(setup: Any, tmp_path: Path) -> None:
    """Noah 6.12.: 2 clips a day per platform, +2 every 7 days, never above 20 — a later day holds more."""
    from datetime import date

    from ace_core.social import ClipsRamp, load_social_settings
    from ace_kernel.clock import to_wire

    ramp = ClipsRamp(since=date(2026, 12, 6), start=2, step=2, every_days=7, most=20)
    assert [ramp.on(date(2026, 12, d)) for d in (1, 6, 12, 13, 20)] == [2, 2, 2, 4, 6]
    assert ramp.on(date(2027, 6, 1)) == 20
    s = setup
    s.desk.settings = dataclasses.replace(SETTINGS, clips_ramp=ramp)
    s.clock.now = datetime(2026, 12, 12, 23, 0, tzinfo=UTC)
    assert s.desk.clips_today() == 4
    taken = [datetime(2026, 12, 13, h, m, tzinfo=UTC) for h, m in ((10, 0), (12, 30), (15, 0))]
    s.desk._db.query = lambda *_a, **_k: [{"due_at": to_wire(t)} for t in taken]  # type: ignore[method-assign]
    slot = s.desk.next_slot("youtube")
    assert slot.date() == date(2026, 12, 13) and slot not in taken
    # config: the real file holds the ramp; a broken ramp switches posting off (fail closed)
    real = load_social_settings(CONFIG / "social.yaml")
    assert real is not None and real.clips_ramp == ramp
    path = tmp_path / "social.yaml"
    base = _social_base()
    for bad in ("most: 20", "start: 2"):
        path.write_text(base.replace(bad, bad.split(":")[0] + ": 99"), "utf-8")
        assert load_social_settings(path) is None


def test_a_public_permission_needs_no_campaign_but_a_channel_id(tmp_path: Path) -> None:
    """Noah 6.12.: a creator who publicly allows clips (``permission: public`` + the https page) is posted
    without a campaign — but only from his own channel id; anything unclear posts nothing (fail closed)."""
    from datetime import date

    from ace_core.social import creator_key, load_social_settings

    base = _social_base()
    path = tmp_path / "social.yaml"

    def load(entry: str) -> Any:
        path.write_text(base.replace("clip_creators: []", "clip_creators:\n" + entry), "utf-8")
        return load_social_settings(path)

    ok = (
        '  - name: "Casey"\n    permission: public\n    source: https://x.com/casey/status/1\n'
        "    twitch: casey\n"
    )
    settings = load(ok)
    assert settings is not None
    rule = settings.clip_creators[creator_key("Casey")]
    assert rule.platforms == ("youtube", "instagram", "tiktok") and rule.ad == "" and rule.hashtag == ""
    assert rule.problem("tiktok", "Clip: Casey", date(2030, 1, 1)) is None  # no campaign rule, no end
    assert rule.owns("https://www.twitch.tv/videos/1", "casey") and not rule.owns(
        "https://www.twitch.tv/x", "n3on"
    )
    assert "casey" in settings.watch_channels
    # a public entry may still narrow itself (platforms, end, tag) — then those rules hold
    narrowed = load(ok + "    platforms: [youtube]\n    until: 2026-12-31\n    hashtag: casey\n")
    assert narrowed is not None
    assert narrowed.clip_creators["casey"].problem("tiktok", "Clip: Casey #casey", date(2026, 12, 10))
    for broken in (
        ok.replace("    twitch: casey\n", ""),  # no channel id: no clip could be proven his
        ok.replace("public", "publik"),  # a typo never means „public“
        ok.replace("https://", "http://"),
        '  - name: "Casey"\n    source: https://x.com/casey/status/1\n    twitch: casey\n',  # campaign w/o rules
        ok + "    hashtag: null\n",
        ok + "    until:\n",  # Codex r1: an empty end date is a typo, never „no end“
        ok + "    until: # 2026-12-31\n",
        ok + "    platforms:\n",
    ):
        assert load(broken) is None, broken


def test_a_campaign_clip_on_a_public_clip_channel_goes_out_after_the_codex_review(setup: Any) -> None:
    """Noah 2026-12-09 („Codex-Prüfer reicht“): with his standing yes a campaign clip on a public clip channel
    needs no card — but only while the code's own gate holds
    (clip channel, list, campaign, creator's channel);
    otherwise it waits for Noah and the reviewer is never asked."""
    from datetime import date

    s, reviewed = setup, []
    s.kernel.policy.config.rules.update({"social.public_post": "auto", "social.caption_unusual": "auto"})
    clip_yt = dataclasses.replace(CLIP_CHANNELS["yt-main"], visibility="public")
    casey = ClipCreator(
        "Casey", hashtag="casey", until=date(2026, 10, 9), platforms=("youtube",), twitch="casey"
    )
    s.desk.settings = dataclasses.replace(
        SETTINGS, channels={"yt-main": clip_yt}, hashtags=("gta6", "casey"), clip_creators={"casey": casey}
    )
    s.desk._reviewer = lambda post: reviewed.append(post.id) or "ok"
    folder = s.root / "outputs" / "job123"
    folder.mkdir(parents=True)
    s.fake.clips = []
    for n in (1, 2):
        name = f"v1_clip_{n:02d}_moment.mp4"
        (folder / name).write_bytes(f"video-{n}".encode())
        (folder / name).with_suffix(".json").write_text(json.dumps({
            "title": f"Moment {n}", "creator": "Casey", "channel": "casey",
            "source": "https://www.twitch.tv/videos/1",
        }))  # fmt: skip
        s.fake.clips.append({"index": n, "filename": name, "title": f"Moment {n}"})
    s.fake.running = True
    s.clock.now = datetime(2026, 10, 4, 0, 0, tzinfo=UTC)
    said = s.desk.plan_moments("job123", "noah:abc", lambda: True)
    first, second = sorted(s.desk.posts.recent(10), key=lambda p: p.due_at)
    assert said.startswith("2 GTA-Posts") and first.state == second.state == "planned"  # no card
    assert s.desk._approve_by_review(lambda: True) == []
    assert reviewed == [first.id, second.id] and s.desk.posts.get(first.id).approved is True
    assert {r["id"] for r in s.desk._db.query("SELECT id FROM social_reviewed")} == {first.id, second.id}
    for settings in (
        dataclasses.replace(
            s.desk.settings, clip_creators={"casey": dataclasses.replace(casey, until=date(2026, 10, 3))}
        ),
        dataclasses.replace(
            s.desk.settings, channels={"yt-main": dataclasses.replace(clip_yt, foreign_clips=False)}
        ),
    ):  # fmt: skip
        s.desk.settings, reviewed[:] = settings, []
        with s.desk._db.transaction() as conn:  # back to planned, unapproved
            conn.execute("UPDATE social_posts SET approved=0, state='planned' WHERE id=?", (first.id,))
        notices = s.desk._approve_by_review(lambda: True)
        assert reviewed == [] and s.desk.posts.get(first.id).state == "held" and notices


def test_a_posted_tiktok_draft_sends_its_link_and_deadline_once(setup: Any) -> None:
    """Noah 12.12.: after he posts the draft by hand, Ace finds the TikTok link — he only pastes it."""
    s = setup
    tt = dataclasses.replace(CLIP_CHANNELS["yt-main"], id="tt-clips", platform="tiktok", visibility="private")
    casey = ClipCreator("Casey", "casey", "#ad", None, ("youtube", "tiktok"), "casey", "caseyhimself")
    s.desk.settings = dataclasses.replace(SETTINGS, channels={"tt-clips": tt}, clip_creators={"casey": casey})
    folder = s.root / "outputs" / "job126"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "v1_clip_01_x.mp4").write_bytes(b"video-4")
    (folder / "v1_clip_01_x.json").write_text(json.dumps(
        {"title": "Hook", "creator": "Casey", "channel": "@CaseyHimself",
         "source": "https://www.youtube.com/watch?v=-_VuoOZuvFU"}
    ), "utf-8")  # fmt: skip
    s.desk.register_clips()
    clip = next(c for c in s.desk.clips(10) if c.path.endswith("v1_clip_01_x.mp4"))
    post = s.desk._plan(clip, tt, "", "#ad Clip: Casey #casey", s.clock.now + timedelta(days=1), "noah:abc",
                        approved=True)  # fmt: skip
    sent = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
    with s.desk._db.transaction() as conn:
        conn.execute(
            "UPDATE social_posts SET state='drafted', finished_at=? WHERE id=?", (to_wire(sent), post.id)
        )
    videos: list[tuple[str, int, str, str]] = [
        ("111", int(sent.timestamp()) - 3600, "https://www.tiktok.com/@clips/video/111", "#ad old #casey"),
        ("222", int(sent.timestamp()) + 600, "https://www.tiktok.com/@clips/video/222", "my own video"),
        ("444", int(sent.timestamp()) + 700, "https://www.tiktok.com/@clips/video/444", "#caseyfan edit"),
        (
            "555",
            int(sent.timestamp()) - 30,
            "https://www.tiktok.com/@clips/video/555",
            "#ad Clip: Casey #casey",
        ),
    ]
    looks: list[str] = []

    class Tik:
        def recent(self, channel: Any) -> list[tuple[str, int, str, str]]:
            looks.append(channel.id)
            return list(videos)

    s.desk.platforms = {**s.desk.platforms, "tiktok": Tik()}
    now = sent + timedelta(minutes=20)
    assert s.desk._tiktok_links(now) == []  # an older post and one without the tag are not it
    videos.append(
        (
            "333",
            int(sent.timestamp()) + 900,
            "https://www.tiktok.com/@clips/video/333",
            "#ad Clip: Casey #casey",
        )
    )
    assert s.desk._tiktok_links(now + timedelta(minutes=1)) == []  # looks at most every 2 minutes
    texts = [n.text for n in s.desk._tiktok_links(now + timedelta(minutes=3))]
    assert texts == [
        "Casey-Kampagne: TikTok ist online — Link bis 16:45 einreichen: https://www.tiktok.com/@clips/video/333"
    ]
    assert s.desk._tiktok_links(now + timedelta(minutes=10)) == [] and len(looks) == 2  # once; done → no look


def test_the_draft_notice_hands_noah_the_post_text_tiktok_cannot_take(setup: Any) -> None:
    """Noah 12.12.: the draft showed no text — TikTok's draft API takes none, so Ace sends it to paste."""
    from types import SimpleNamespace

    from ace_core.social import PublishReport

    s = setup
    post = SimpleNamespace(
        channel="tt-clips", caption="#ad Nobody expected this\nClip: Casey\n#casey #streamer"
    )
    tt = dataclasses.replace(CLIP_CHANNELS["yt-main"], id="tt-clips", platform="tiktok", label="TikTok Clips")
    s.desk.settings = dataclasses.replace(SETTINGS, channels={"tt-clips": tt})
    s.desk.posts.get = lambda _id: post  # type: ignore[method-assign]
    report = PublishReport(drafted=["p1"])
    import ace_desktop.content_desk as cd

    original = cd.publish_due
    cd.publish_due = lambda *a, **k: report  # type: ignore[assignment]
    try:
        texts = [n.text for n in s.desk.publish(lambda: True)]
    finally:
        cd.publish_due = original
    draft = next(t for t in texts if t.startswith("TikTok-Entwurf ist da (TikTok Clips)"))
    assert draft.endswith("Text zum Einfügen:\n#ad Nobody expected this\nClip: Casey\n#casey #streamer")


@pytest.mark.skipif(
    not Path("tools/roblox_video").exists(), reason="needs the video builder, which is not part of this repo"
)
def test_a_finished_roblox_video_is_planned_by_its_series_name_on_the_named_account(
    setup: Any, tmp_path: Path
) -> None:
    """Live 18.12.: „Plane die Roblox Videos Security Guard und Room 313 als TikTok-Entwurf auf 6demoboy7“
    built a NEW video. Now ``social.plan_clip`` finds the finished clip by series name / alias, the channel
    word picks the account, TikTok gets the hook as text and a Roblox story never gets the trading tag."""
    from ace_desktop.series_vote import SeriesVotes

    s = setup
    two = {
        "tt-main": Channel("tt-main", "tiktok", "TikTok Demo Clips", "private", "tt111111"),
        "tt-clips": Channel("tt-clips", "tiktok", "TikTok 6demoboy7", "private", "tt222222"),
    }
    s.desk.settings = dataclasses.replace(s.desk.settings, channels=two)
    with pytest.raises(ContentError, match="Auf welchen Kanal"):  # two TikTok accounts: never a guess
        s.desk.auto_target("tiktok")
    assert s.desk.auto_target("tiktok", channel="6demoboy7")[0].id == "tt-clips"
    folder = tmp_path / "videos"
    folder.mkdir()
    video = folder / "009-hd.mp4"  # the story id (stories/009.json: „The Camera Shows …“, aka Security Guard)
    video.write_bytes(b"roblox-video-bytes")
    clip = s.desk.add_clip(video, "roblox-video")
    SeriesVotes(tmp_path / "series_votes.json").promise("camera", 1, clip.sha256, ["A", "B"])
    ask = {"clip_id": "Zombie", "platform": "tiktok"}
    unknown = s.kernel.executor.execute("social.plan_clip", ask, _noah())
    assert not unknown.ok and "camera" in unknown.error["message_de"]  # honest list, no render, no guess
    args = {"clip_id": "Security Guard", "platform": "tiktok", "channel": "6demoboy7"}
    out = s.kernel.executor.execute("social.plan_clip", args, _noah())
    assert out.ok and str(out.result) == "Das Video geht sofort raus."
    (post,) = s.desk.posts.recent(5)
    assert post.channel == "tt-clips"  # the account is checked in the post, not read aloud
    assert post.caption == "The Camera Shows Someone Behind Me (Part 1)"  # hook only, no #trading
    assert post.artifact == clip.id and post.trigger.startswith("noah:")
    title, caption = s.desk._auto_text("Hook", "tiktok", "", tag_on=True)
    assert title == "" and caption == f"Hook #{s.desk.settings.hashtags[0]}"
    # Codex r2: a second pending part of the same series is asked, never silently the first one
    other = folder / "011-hd.mp4"
    other.write_bytes(b"other-roblox-video")
    second = s.desk.add_clip(other, "roblox-video")
    SeriesVotes(tmp_path / "series_votes.json").promise("camera", 2, second.sha256, ["C", "D"])
    both = {"clip_id": "camera", "platform": "tiktok", "channel": "6demo"}
    twice = s.kernel.executor.execute("social.plan_clip", both, _noah())
    assert not twice.ok and "mehrere" in twice.error["message_de"] and len(s.desk.posts.recent(5)) == 1
    # no exact series/alias match: ONE video whose title holds the words is taken, the exact one always wins
    by_title = {**both, "clip_id": "Only Exists"}
    assert s.kernel.executor.execute("social.plan_clip", by_title, _noah()).ok
    assert {p.artifact for p in s.desk.posts.recent(5)} == {clip.id, second.id}


def test_send_them_now_moves_planned_videos_and_a_garbled_platform_still_finds_the_account(
    setup: Any, tmp_path: Path
) -> None:
    """Noah 18.12. (4 attempts): „6:7“ landed in the platform slot („passend: keiner“), „schick sie jetzt“
    answered „schon geplant“, „beide“ was no clip. Now: platform words that are none become the account hint,
    a Roblox video prefers his own (non-campaign) account, „jetzt“ moves a planned post to now,
    „beide“ = all."""
    from ace_desktop.series_vote import SeriesVotes

    s = setup
    two = {
        "tt-main": Channel(
            "tt-main", "tiktok", "TikTok Demo Clips", "private", "tt111111", foreign_clips=True
        ),
        "tt-clips": Channel("tt-clips", "tiktok", "TikTok 6demoboy7", "private", "tt222222"),
    }
    s.desk.settings = dataclasses.replace(s.desk.settings, channels=two)
    folder = tmp_path / "videos"
    folder.mkdir()
    votes = SeriesVotes(tmp_path / "series_votes.json")
    clips = []
    for number, series in (("009", "camera"), ("011", "room313")):
        video = folder / f"{number}-hd.mp4"
        video.write_bytes(f"roblox-{number}".encode())
        clip = s.desk.add_clip(video, "roblox-video")
        votes.promise(series, 1, clip.sha256, ["A", "B"])
        clips.append(clip)
    # no account named at all: his own account wins over the campaign account (never asked)
    assert s.desk.auto_target("tiktok", own_story=True)[0].id == "tt-clips"
    with pytest.raises(ContentError, match="Auf welchen Kanal"):  # a campaign clip is still asked
        s.desk.auto_target("tiktok")
    for spoken in ("6:7", "6.0, 7.0", "sechs sieben", "S6de7"):
        assert s.desk.auto_target(spoken)[0].id == "tt-clips", spoken  # the platform slot held the account
    first = s.kernel.executor.execute(
        "social.plan_clip", {"clip_id": "camera", "platform": "tiktok", "time": "19:00"}, _noah()
    )
    assert first.ok and "19:00" in str(first.result)
    again = s.kernel.executor.execute(
        "social.plan_clip", {"clip_id": "camera", "platform": "tiktok", "time": "19:00"}, _noah()
    )
    assert not again.ok and "verschiebe" in again.error["message_de"]  # said once, with the way out
    now_args = {"clip_id": "beide", "platform": "6:7", "time": "jetzt"}
    out = s.kernel.executor.execute("social.plan_clip", now_args, _noah())
    assert out.ok and str(out.result) == "Beide Videos gehen sofort raus."  # short: no titles, ids
    planned = [p for p in s.desk.posts.recent(20) if p.state == "planned"]
    assert {p.artifact for p in planned} == {c.id for c in clips} and len(planned) == 2
    assert all(p.channel == "tt-clips" and datetime.fromisoformat(p.due_at) <= s.clock.now for p in planned)
    assert sum(p.state == "cancelled" for p in s.desk.posts.recent(20)) == 1  # the one planned for tomorrow
    # no time named for a Roblox draft on TikTok = now; asked again while it waits for the round = no error
    bare = s.kernel.executor.execute(
        "social.plan_clip", {"clip_id": "room313", "platform": "tiktok"}, _noah()
    )
    assert bare.ok and str(bare.result) == "Das Video geht sofort raus."


def test_a_failed_move_keeps_the_old_post_and_beide_means_exactly_two(setup: Any, tmp_path: Path) -> None:
    """Codex r3: replanning plans the NEW post first (a failure leaves the old one alone); with three waiting
    videos „beide“ is asked, never silently „all three“."""
    from ace_desktop.series_vote import SeriesVotes

    s = setup
    folder = tmp_path / "videos"
    folder.mkdir()
    votes = SeriesVotes(tmp_path / "series_votes.json")
    for number, series in (("009", "camera"), ("011", "room313"), ("012", "third")):
        video = folder / f"{number}-hd.mp4"
        video.write_bytes(f"roblox-{number}".encode())
        clip = s.desk.add_clip(video, "roblox-video")
        votes.promise(series, 1, clip.sha256, ["A", "B"])
    out = s.kernel.executor.execute("social.plan_clip", {"clip_id": "beide", "platform": "tiktok"}, _noah())
    assert not out.ok and "Welche Videos genau" in out.error["message_de"]
    assert not [p for p in s.desk.posts.recent(20) if p.state == "planned"]
