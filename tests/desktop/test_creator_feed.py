"""Noah 2026-12-11: a campaign creator's new long YouTube video → moments clips → posts, by itself."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from ace_core.social import ClipCreator, SocialSettings, load_social_settings
from ace_desktop.creator_feed import TRIGGER, CreatorFeedClock, parse_feed
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitch

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
LACY = ClipCreator(
    "Casey", "casey", "#ad", date(2026, 12, 21), ("youtube",), "casey", "caseyhimself", "UC" + "a" * 22
)


def _feed(*entries: tuple[str, datetime, bool]) -> bytes:
    body = "".join(
        f"<entry><yt:videoId>{vid}</yt:videoId>"
        f'<link rel="alternate" href="https://www.youtube.com/{"shorts/" if short else "watch?v="}{vid}"/>'
        f"<published>{at.isoformat()}</published></entry>"
        for vid, at, short in entries
    )
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
        f"{body}</feed>"
    ).encode()


class Desk:
    def __init__(self, creators: dict[str, ClipCreator]) -> None:
        self.settings = SocialSettings(enabled=True, clip_creators=creators)
        self.jobs: list[tuple[str, int]] = []
        self.triggers: list[str] = []

    def clips_today(self) -> int:
        return 2

    def start_clips(self, url: str, count: int, min_len: int, max_len: int, moments: bool = False) -> str:
        assert moments and (min_len, max_len) == (60, 120)
        self.jobs.append((url, count))
        return f"job{len(self.jobs)}"

    def plan_moments(self, job: str, trigger: str, allowed: Any, platform: str = "") -> str:
        self.triggers.append(trigger)
        return "2 GTA-Posts geplant."


def _clock(
    tmp_path: Path, feed: bytes, desk: Desk, now: list[datetime], kill: KillSwitch | None = None
) -> Any:
    return CreatorFeedClock(
        desk, Database(tmp_path / "d.db"), killswitch=kill or KillSwitch(), fetch=lambda _cid: feed,
        clock=lambda: now[0],
    )  # fmt: skip


def test_the_feed_skips_shorts_and_broken_entries() -> None:
    xml = _feed(("aaaaaaaaaaa", NOW, False), ("bbbbbbbbbbb", NOW, True), ("bad id!", NOW, False))
    assert [v.url for v in parse_feed(xml)] == ["https://www.youtube.com/watch?v=aaaaaaaaaaa"]


def test_the_newest_long_video_is_cut_once_a_day_with_noahs_standing_trigger(tmp_path: Path) -> None:
    feed = _feed(
        ("old00000000", NOW - timedelta(days=5), False),  # too old
        ("fresh000000", NOW - timedelta(hours=1), False),  # too young: no „most replayed“ yet
        ("aaaaaaaaaaa", NOW - timedelta(hours=20), False),
        ("bbbbbbbbbbb", NOW - timedelta(hours=8), False),  # newest in the window
        ("short000000", NOW - timedelta(hours=7), True),
    )
    desk = Desk({"casey": LACY})
    now = [NOW]
    clock = _clock(tmp_path, feed, desk, now)
    assert len(clock.look()) == 1
    assert desk.jobs == [("https://www.youtube.com/watch?v=bbbbbbbbbbb", 2)] and desk.triggers == [TRIGGER]
    assert TRIGGER.startswith("noah:")  # the publisher's gate (social.py) posts only noah: triggers
    assert clock.look() == []  # one video a creator a day
    now[0] = NOW + timedelta(days=1)
    clock.look()
    assert desk.jobs[-1][0].endswith("fresh000000")  # next day it is old enough; never bbb again
    assert len(desk.jobs) == 2


def test_no_feed_without_channel_id_after_the_campaign_or_after_not_aus(tmp_path: Path) -> None:
    feed = _feed(("aaaaaaaaaaa", NOW - timedelta(hours=8), False))
    plain = ClipCreator("X", "x", "#ad", date(2026, 12, 21), ("youtube",), "", "xx")
    ended = ClipCreator("Y", "y", "#ad", date(2026, 12, 10), ("youtube",), "", "yy", "UC" + "b" * 22)
    desk = Desk({"x": plain, "y": ended})
    assert _clock(tmp_path, feed, desk, [NOW]).look() == [] and desk.jobs == []
    kill = KillSwitch()
    kill.event.set()
    desk = Desk({"casey": LACY})
    assert _clock(tmp_path, feed, desk, [NOW], kill).look() == [] and desk.jobs == []


def test_a_revoked_epoch_during_the_fetch_cuts_and_marks_nothing(tmp_path: Path) -> None:
    feed = _feed(("aaaaaaaaaaa", NOW - timedelta(hours=8), False))
    gate = [True]

    def fetch(_cid: str) -> bytes:
        gate[0] = False  # the core withdraws its OK while the feed loads
        return feed

    desk = Desk({"casey": LACY})
    db = Database(tmp_path / "d.db")
    clock = CreatorFeedClock(
        desk, db, killswitch=KillSwitch(), allowed=lambda: gate[0], fetch=fetch, clock=lambda: NOW
    )
    assert clock.look() == [] and desk.jobs == []
    assert db.query("SELECT * FROM creator_feed_seen") == []


def test_two_overlapping_rounds_cut_a_video_only_once(tmp_path: Path) -> None:
    feed = _feed(
        ("aaaaaaaaaaa", NOW - timedelta(hours=8), False), ("bbbbbbbbbbb", NOW - timedelta(hours=9), False)
    )
    desk = Desk({"casey": LACY})
    first, second = _clock(tmp_path, feed, desk, [NOW]), _clock(tmp_path, feed, desk, [NOW])
    picked = first.pick(LACY.youtube_id, NOW)  # both rounds already chose before either claimed
    assert picked is not None and second.pick(LACY.youtube_id, NOW) == picked
    second.pick = lambda *_a: picked  # the second round still holds its stale choice
    second._fresh = False  # noqa: SLF001 — two rounds of ONE running clock, not a new start
    first.look()
    second.look()
    assert len(desk.jobs) == 1


def test_the_agents_board_can_measure_the_round(tmp_path: Path) -> None:
    """Live 11.12.: the board wraps ``round`` as a coroutine — a plain function crashed every round."""
    import asyncio
    import inspect

    from ace_desktop.agents import AgentBoard

    feed = _feed(("aaaaaaaaaaa", NOW - timedelta(hours=8), False))
    desk = Desk({"casey": LACY})
    clock = _clock(tmp_path, feed, desk, [NOW])
    assert inspect.iscoroutinefunction(clock.round)
    AgentBoard(Database(tmp_path / "board.db")).watch("producer", "Creator-Videos", clock)
    asyncio.run(clock.round())
    assert len(desk.jobs) == 1


def test_social_yaml_youtube_id_needs_the_handle_and_a_real_id(tmp_path: Path) -> None:
    path = tmp_path / "social.yaml"
    base = (
        "enabled: true\nchannels:\n  yt: {platform: youtube, account_id: UCnoah123456, foreign_clips: true}\n"
        "clip_creators:\n  - {name: Casey, source: https://reachclipping.com/Casey, hashtag: casey, ad: '#ad',"
        " until: 2026-12-21, platforms: [youtube], twitch: casey, "
    )
    path.write_text(base + "youtube: caseyhimself, youtube_id: UCexampleChannel00000003}\n", "utf-8")
    settings = load_social_settings(path)
    assert settings is not None and settings.clip_creators["casey"].youtube_id == "UCexampleChannel00000003"
    path.write_text(base + "youtube_id: UCexampleChannel00000003}\n", "utf-8")  # no @handle → no proof
    assert load_social_settings(path) is None
    path.write_text(base + "youtube: caseyhimself, youtube_id: casey}\n", "utf-8")
    assert load_social_settings(path) is None


class BrokenDesk(Desk):
    def __init__(self, creators: dict[str, ClipCreator], error: str) -> None:
        super().__init__(creators)
        self.error = error

    def plan_moments(self, job: str, trigger: str, allowed: Any, platform: str = "") -> str:
        raise RuntimeError(self.error)


def _posts(db: Database, origin: str = "") -> None:
    db.script("CREATE TABLE IF NOT EXISTS social_posts (id TEXT, origin TEXT);")
    if origin:
        with db.transaction() as conn:
            conn.execute("INSERT INTO social_posts VALUES ('p1', ?)", (origin,))


def test_a_broken_cut_is_tried_again_a_few_times_but_never_a_video_without_moments(tmp_path: Path) -> None:
    """Noah 12.12.: a cut broke (ClipCutter gone) and the day stayed claimed → no clip that day."""
    import pytest
    from ace_desktop.creator_feed import RETRIES

    feed = _feed(("aaaaaaaaaaa", NOW - timedelta(hours=8), False))
    desk = BrokenDesk({"casey": LACY}, "ClipCutter: dauert zu lange — kein Post geplant.")
    clock = _clock(tmp_path, feed, desk, [NOW])
    _posts(clock._db)  # noqa: SLF001
    for _ in range(RETRIES + 2):
        with pytest.raises(RuntimeError):
            clock.look()
        if len(desk.jobs) >= RETRIES:
            break
    assert len(desk.jobs) == RETRIES
    assert clock.look() == []  # the last failure keeps the claim: no endless cutting
    restarted = CreatorFeedClock(desk, clock._db, killswitch=KillSwitch(), fetch=lambda _c: feed,  # noqa: SLF001
                                 clock=lambda: NOW)  # fmt: skip
    assert restarted.look() == [] and len(desk.jobs) == RETRIES  # a restart never starts the tries again

    desk2 = BrokenDesk({"casey": LACY}, "ClipCutter: Keine Momente gefunden — kein Post geplant.")
    clock2 = _clock(tmp_path / "b", feed, desk2, [NOW]) if (tmp_path / "b").mkdir() is None else None
    _posts(clock2._db)  # noqa: SLF001
    with pytest.raises(RuntimeError):
        clock2.look()
    assert clock2.look() == [] and len(desk2.jobs) == 1
    restarted2 = CreatorFeedClock(desk2, clock2._db, killswitch=KillSwitch(), fetch=lambda _c: feed,  # noqa: SLF001
                                  clock=lambda: NOW)  # fmt: skip
    assert restarted2.look() == [] and len(desk2.jobs) == 1  # no moments stays no moments


def test_a_start_frees_todays_unfinished_cut_but_never_one_with_posts(tmp_path: Path) -> None:
    feed = _feed(("aaaaaaaaaaa", NOW - timedelta(hours=8), False))
    db = Database(tmp_path / "d.db")
    _posts(db)
    first = CreatorFeedClock(Desk({"casey": LACY}), db, killswitch=KillSwitch(), fetch=lambda _c: feed,
                             clock=lambda: NOW)  # fmt: skip
    with db.transaction() as conn:  # Ace was stopped mid-cut: claimed, no posts
        conn.execute(
            "INSERT INTO creator_feed_seen VALUES ('aaaaaaaaaaa', ?, '2026-12-11', 'x')", (LACY.youtube_id,)
        )
    del first
    desk = Desk({"casey": LACY})
    again = CreatorFeedClock(desk, db, killswitch=KillSwitch(), fetch=lambda _c: feed, clock=lambda: NOW)
    assert len(again.look()) == 1 and len(desk.jobs) == 1  # cut again

    _posts(db, '{"source": "https://www.youtube.com/watch?v=aaaaaaaaaaa"}')
    desk3 = Desk({"casey": LACY})
    third = CreatorFeedClock(desk3, db, killswitch=KillSwitch(), fetch=lambda _c: feed, clock=lambda: NOW)
    assert third.look() == [] and desk3.jobs == []  # posts exist: never twice
