"""M6d posting core (PLAN §12/§14/§17): caption checks, post binding, planned posts, never posted twice."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.social import (
    Channel,
    Post,
    PostStore,
    SocialRejected,
    SocialSettings,
    SocialTransient,
    caption_problem,
    load_social_settings,
    publish_due,
    settle_uploads,
)
from ace_kernel.db import Database

YT = Channel("yt-main", "youtube", "Noah Trading", "private", "UCnoah123456")
SETTINGS = SocialSettings(
    enabled=True,
    channels={"yt-main": YT, "tt": Channel("tt", "tiktok", "TikTok", "private", "open-noah-1")},
    allowed_link_domains=("noah.de",),
    allowed_mentions=("noah",),
    hashtags=("trading", "bitcoin", "mindset"),
)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class FakePlatform:
    """Remembers what is on the channel; ``fail`` = how the next upload answers."""

    def __init__(self) -> None:
        self.posted: dict[str, str] = {}  # marker → remote id
        self.uploads = 0
        self.fail: Exception | None = None
        self.apply_then_fail = False
        self.online = True

    def connected(self, channel_id: str = "") -> bool:
        return True

    def upload(self, post: Post, video: Path, channel: Channel, allowed: Any = None) -> str:
        self.uploads += 1
        if self.fail is not None and not self.apply_then_fail:
            raise self.fail
        remote = f"vid{self.uploads}"
        self.posted[post.marker] = remote
        if self.fail is not None:
            raise self.fail  # it IS on the channel, but the answer got lost
        return remote

    def find(self, post: Post, channel: Channel) -> str | None:
        if not self.online:
            raise SocialTransient("offline")
        return self.posted.get(post.marker)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock) -> PostStore:
    return PostStore(Database(tmp_path / "social.db"), clock=clock)


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"fake video")
    return path


def _plan(
    store: PostStore, clock: Clock, caption: str = "Disziplin schlägt Motivation. #trading", **kw: Any
) -> Post:
    return store.plan(
        channel=kw.get("channel", YT), artifact="art-1", artifact_sha=kw.get("sha", "sha-1"),
        title=kw.get("title", "Warum die meisten Trader verlieren"), caption=caption, trigger="noah:cmd-1",
        due_at=kw.get("due", clock() - timedelta(minutes=1)),
    )  # fmt: skip


def _publish(
    store: PostStore, platform: FakePlatform, video: Path, sha: str = "sha-1", allowed: bool = True
) -> Any:
    return publish_due(
        store, SETTINGS, {"youtube": platform, "tiktok": platform}, lambda art: (video, sha),
        allowed=lambda: allowed,
    )  # fmt: skip


# --- caption checks ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("caption", "problem"),
    [
        ("Disziplin schlägt Motivation. #trading #bitcoin", None),
        ("Mehr auf noah.de/kurs", None),
        ("Folgt @noah", None),
        ("Hol dir das auf evil.example/x", "Link"),
        ("https://evil.example?x=.noah.de", "Link"),
        ("Kontakt: 0171 23 45 678", "Telefonnummer"),
        ("Kontakt: 202-555-0123", "Telefonnummer"),
        ("Live am 04.10.2026 #trading", None),
        ("Danke @fremder_account", "@-Erwähnung"),
        ("Ruf an: 0171 2345678", "Telefonnummer"),
        ("Schreib an a@b.de", "E-Mail"),
        ("#trading #crypto", "Hashtag nicht auf der Liste"),
        ("Garantiert 300 % Rendite", "Gesperrtes Wort"),
        ("Klick jetzt auf den Link in der Bio", "Aufforderung"),
        ("Unsichtbar‮umgedreht", "Steuerzeichen"),
    ],
)
def test_caption_checks(caption: str, problem: str | None) -> None:
    found = caption_problem("youtube", "Titel", caption, SETTINGS)
    assert (found is None) if problem is None else (found is not None and problem in found)


def test_platform_limits() -> None:
    assert "Titel zu lang" in caption_problem("youtube", "x" * 101, "", SETTINGS)  # type: ignore[operator]
    assert "keinen Titel" in caption_problem("tiktok", "Titel", "", SETTINGS)  # type: ignore[operator]
    assert caption_problem("youtube", "", "text", SETTINGS) == "YouTube braucht einen Titel."
    assert "Text zu lang" in caption_problem("instagram", "", "x" * 2201, SETTINGS)  # type: ignore[operator]


def test_settings_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "social.yaml"
    assert load_social_settings(path) is None
    path.write_text("enabled: true\nchannels:\n  yt: {platform: myspace}\n", "utf-8")
    assert load_social_settings(path) is None
    path.write_text("enabled: true\nchannels:\n  yt: {platform: youtube}\n", "utf-8")
    assert load_social_settings(path) is None  # no account id → which account? never a guess
    path.write_text(
        "enabled: true\nchannels:\n  yt: {platform: youtube, account_id: UCnoah123456}\n"
        "hashtags: ['#Trading']\n",
        "utf-8",
    )
    settings = load_social_settings(path)
    assert (
        settings is not None
        and settings.channels["yt"].visibility == "private"
        and settings.hashtags == ("trading",)
        and not settings.channels["yt"].foreign_clips
    )
    path.write_text(
        "enabled: true\nchannels:\n  yt: {platform: youtube, account_id: UCnoah123456, "
        "foreign_clips: yes!}\n",
        "utf-8",
    )
    assert load_social_settings(path) is None  # anything but true/false → nothing posts
    path.write_text(
        "enabled: true\nchannels:\n  yt: {platform: youtube, account_id: UCnoah123456, "
        "foreign_clips: true}\n",
        "utf-8",
    )
    assert load_social_settings(path).channels["yt"].foreign_clips  # type: ignore[union-attr]


# --- planning, binding, publishing --------------------------------------------------------------------------


def test_planned_post_goes_out_once_at_its_time(store: PostStore, clock: Clock, video: Path) -> None:
    later = _plan(store, clock, due=clock() + timedelta(hours=7))
    platform = FakePlatform()
    assert _publish(store, platform, video).published == [] and platform.uploads == 0  # not yet due
    clock.now += timedelta(hours=7)
    assert _publish(store, platform, video).published == [later.id]
    assert _publish(store, platform, video).published == [] and platform.uploads == 1
    assert store.get(later.id).state == "published"  # type: ignore[union-attr]
    assert _plan(store, clock, due=clock()).id == later.id  # the same binding again is the same post


def test_a_changed_video_or_unallowed_channel_breaks_the_binding(
    store: PostStore, clock: Clock, video: Path
) -> None:
    post = _plan(store, clock)
    platform = FakePlatform()
    report = _publish(store, platform, video, sha="sha-OTHER")  # the file was swapped after planning
    assert report.failed == [post.id] and platform.uploads == 0
    assert "Bindung" in store.get(post.id).error  # type: ignore[operator,union-attr]
    stranger = _plan(
        store,
        clock,
        channel=Channel("fremd", "youtube", "Fremd", "private", "UCstranger99"),
        caption="x #mindset",
    )
    assert _publish(store, platform, video).failed == [stranger.id] and platform.uploads == 0


def test_a_bad_caption_never_goes_out(store: PostStore, clock: Clock, video: Path) -> None:
    post = _plan(store, clock, caption="Kauf jetzt! #trading")
    platform = FakePlatform()
    assert _publish(store, platform, video).failed == [post.id] and platform.uploads == 0


def test_kill_switch_holds_the_post(store: PostStore, clock: Clock, video: Path) -> None:
    post = _plan(store, clock)
    platform = FakePlatform()
    _publish(store, platform, video, allowed=False)
    assert platform.uploads == 0 and store.get(post.id).state == "planned"  # type: ignore[union-attr]


def test_a_paused_round_asks_nobody_and_copies_nothing(store: PostStore, clock: Clock, video: Path) -> None:
    post = _plan(store, clock)
    seen: list[str] = []
    publish_due(
        store, SETTINGS, {"youtube": FakePlatform()}, lambda art: seen.append("video"),
        allowed=lambda: False, reviewer=lambda p: seen.append("review") or "ok",
        may=lambda p: seen.append("may") or True,
    )  # fmt: skip
    assert seen == [] and store.get(post.id).lease is None  # type: ignore[union-attr]


def test_a_refused_upload_fails_a_lost_answer_is_never_reuploaded(
    store: PostStore, clock: Clock, video: Path
) -> None:
    """Acceptance M6d: "kein Doppel-Post nach Retry"."""
    platform = FakePlatform()
    refused = _plan(store, clock, caption="a #trading")
    platform.fail = SocialRejected("Format abgelehnt")
    assert _publish(store, platform, video).failed == [refused.id]
    lost = _plan(store, clock, caption="b #trading")
    platform.fail, platform.apply_then_fail = TimeoutError("Antwort weg"), True
    assert _publish(store, platform, video).uncertain == [lost.id]
    platform.fail, platform.apply_then_fail = None, False
    _publish(store, platform, video)  # a retry round: the uncertain post is NOT uploaded again
    assert platform.uploads == 2
    settled = settle_uploads(store, SETTINGS, {"youtube": platform}, clock=clock)
    assert settled.published == [lost.id] and store.get(lost.id).remote_id == "vid2"  # type: ignore[union-attr]


def test_unclear_and_not_found_waits_then_goes_to_noah(store: PostStore, clock: Clock, video: Path) -> None:
    platform = FakePlatform()
    post = _plan(store, clock)
    platform.fail = TimeoutError("weg, nichts angekommen")
    _publish(store, platform, video)
    platform.fail = None
    platform.online = False
    assert (
        settle_uploads(store, SETTINGS, {"youtube": platform}, clock=clock).failed == []
    )  # cannot ask: wait
    platform.online = True
    assert settle_uploads(store, SETTINGS, {"youtube": platform}, clock=clock).failed == []  # too early
    clock.now += timedelta(hours=3)
    assert settle_uploads(store, SETTINGS, {"youtube": platform}, clock=clock).failed == [post.id]
    assert "nie neu" in store.get(post.id).error and platform.uploads == 1  # type: ignore[operator,union-attr]


def test_a_crash_during_upload_is_settled_not_repeated(store: PostStore, clock: Clock, video: Path) -> None:
    platform = FakePlatform()
    post = _plan(store, clock)
    (claimed,) = store.claim_due("old")
    assert store.start(claimed.id, claimed.lease)
    platform.posted[post.marker] = "vid-from-the-dead-process"  # it reached YouTube, then Ace died
    clock.now += timedelta(minutes=31)
    _publish(store, platform, video)
    assert platform.uploads == 0
    assert settle_uploads(store, SETTINGS, {"youtube": platform}, clock=clock).published == [post.id]


def test_only_noahs_trigger_is_ever_posted(store: PostStore, clock: Clock, video: Path) -> None:
    post = store.plan(
        channel=YT,
        artifact="art-1",
        artifact_sha="sha-1",
        title="T",
        caption="x #trading",
        trigger="system:x",
        due_at=clock() - timedelta(minutes=1),
    )
    platform = FakePlatform()
    assert _publish(store, platform, video).failed == [post.id] and platform.uploads == 0


def test_tiktok_delivers_a_draft_not_a_post(store: PostStore, clock: Clock, video: Path) -> None:
    post = _plan(store, clock, channel=SETTINGS.channels["tt"], title="", caption="x #trading")
    report = _publish(store, FakePlatform(), video)
    assert report.drafted == [post.id] and store.get(post.id).state == "drafted"  # type: ignore[union-attr]


# --- reviewer (PLAN §12.4, M6i acceptance) -----------------------------------------------------------------


def _review_publish(
    store: PostStore, platform: FakePlatform, video: Path, reviewer: Any, timeout: float = 5
) -> Any:
    return publish_due(
        store, SETTINGS, {"youtube": platform}, lambda art: (video, "sha-1"), allowed=lambda: True,
        reviewer=reviewer, review_timeout=timeout,
    )  # fmt: skip


def test_reviewer_doubts_error_or_timeout_hold_the_post_for_noah(
    store: PostStore, clock: Clock, video: Path
) -> None:
    import time

    platform = FakePlatform()
    calls: list[str] = []

    def ok(post: Post) -> str:
        calls.append(post.id)
        return "ok"

    fine = _plan(store, clock)
    assert _review_publish(store, platform, video, ok).published == [fine.id]
    doubt = _plan(store, clock, caption="Bald wird alles anders. #trading")
    report = _review_publish(store, platform, video, lambda p: "Reviewer: klingt nach Versprechen")
    assert report.held == [doubt.id] and platform.uploads == 1
    assert store.get(doubt.id).state == "held"  # type: ignore[union-attr]
    for word, bad in (("Fehler", lambda p: 1 / 0), ("Warten", lambda p: time.sleep(3) or "ok")):
        post = _plan(store, clock, caption=f"Text {word} #trading")
        assert _review_publish(store, platform, video, bad, timeout=0.5).held == [post.id]
    assert platform.uploads == 1  # nothing held went out
    assert store.release_held(doubt.id)
    before = len(calls)
    assert _review_publish(store, platform, video, ok).published == [doubt.id]
    assert len(calls) == before
    assert not store.release_held(doubt.id)  # only held posts


def test_reviewer_never_overrides_the_code_checks(store: PostStore, clock: Clock, video: Path) -> None:
    platform = FakePlatform()
    bad = _plan(store, clock, caption="Kauf jetzt! #trading")
    assert (
        _review_publish(store, platform, video, lambda p: "ok").failed == [bad.id] and platform.uploads == 0
    )


def test_caption_changed_after_binding_blocks_the_post(store: PostStore, clock: Clock, video: Path) -> None:
    post = _plan(store, clock)
    store._db.query("SELECT 1")  # noqa: SLF001
    with store._db.transaction() as conn:  # noqa: SLF001 — someone edits the stored text afterwards
        conn.execute("UPDATE social_posts SET caption=? WHERE id=?", ("Neuer Text #trading", post.id))
    platform = FakePlatform()
    assert _publish(store, platform, video).failed == [post.id] and platform.uploads == 0


# --- YouTube visibility after the audit (plan-audit 1.84) ---------------------------------------------------

PUBLIC_YT = Channel("yt-main", "youtube", "Noah Trading", "public", "UCnoah123456")


def _publish_to(store: PostStore, channel: Channel, platform: FakePlatform, video: Path) -> Any:
    settings = SocialSettings(enabled=True, channels={channel.id: channel}, hashtags=SETTINGS.hashtags)
    return publish_due(
        store, settings, {"youtube": platform}, lambda art: (video, "sha-1"), allowed=lambda: True
    )


def test_youtube_stays_private_until_noah_marks_the_audit_passed(tmp_path: Path) -> None:
    path = tmp_path / "social.yaml"
    channels = (
        "channels:\n  yt: {platform: youtube, account_id: UCnoah123456, visibility: public}\n"
        "  ig: {platform: instagram, account_id: '1784140', visibility: public}\n"
    )
    path.write_text("enabled: true\n" + channels, "utf-8")
    settings = load_social_settings(path)
    assert settings is not None and settings.channels["yt"].visibility == "private"  # no audit → private
    assert settings.channels["ig"].visibility == "private"  # only YouTube has a visibility
    path.write_text("enabled: true\nyoutube_audit_passed: true\n" + channels, "utf-8")
    settings = load_social_settings(path)
    assert settings is not None and settings.channels["yt"].visibility == "public"
    path.write_text("enabled: true\nyoutube_audit_passed: 'yes'\n" + channels, "utf-8")
    assert load_social_settings(path).channels["yt"].visibility == "private"  # type: ignore[union-attr]


def test_a_public_post_needs_noahs_card_and_a_private_plan_never_goes_out_public(
    store: PostStore, clock: Clock, video: Path
) -> None:
    platform = FakePlatform()
    private = _plan(store, clock)  # planned while the channel was private …
    assert _publish_to(store, PUBLIC_YT, platform, video).failed == [private.id]
    assert platform.uploads == 0
    unapproved = _plan(store, clock, channel=PUBLIC_YT, title="Ohne Karte")
    report = _publish_to(store, PUBLIC_YT, platform, video)
    assert report.failed == [unapproved.id] and "Freigabe" in store.get(unapproved.id).error  # type: ignore[operator,union-attr]
    approved = store.plan(
        channel=PUBLIC_YT, artifact="art-1", artifact_sha="sha-1", title="Mit Karte",
        caption="Disziplin schlägt Motivation. #trading", trigger="noah:cmd-2", due_at=clock(), approved=True,
    )  # fmt: skip
    assert _publish_to(store, PUBLIC_YT, platform, video).published == [approved.id] and platform.uploads == 1


def test_two_channels_that_would_share_one_secret_are_refused(tmp_path: Path) -> None:
    """Codex r1: yt-clips and yt_clips map to the same vault key."""
    path = tmp_path / "social.yaml"
    path.write_text(
        "enabled: true\nchannels:\n  yt-clips: {platform: youtube, account_id: UCnoah123456}\n"
        "  yt_clips: {platform: youtube, account_id: UCother123456}\n",
        "utf-8",
    )
    assert load_social_settings(path) is None
