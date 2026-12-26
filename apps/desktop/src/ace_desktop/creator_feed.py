"""Campaign clips without Noah's link each time: every 30 min the public
YouTube feed of each campaign creator with a ``youtube_id`` (social.yaml) is read; a new long video (no Short,
6 h–3 days old, so YouTube's „most replayed“ exists) becomes a moments job → clips → posts on the clip
channels, through the same ``plan_moments`` gate as Noah's „Mach GTA-Clips aus …“ (creator list, campaign
rules, Codex review, ramp).

At most one video per creator and Berlin day, marked seen BEFORE the cut (a crash never cuts it twice).
The feed is the official public Atom feed — no Twitch, no key, nothing sent but the channel id.
shortcut: YouTube uploads only, not Twitch VODs (Twitch's video list needs a Helix app = Noah's account);
upgrade: Helix ``/videos?type=archive`` once Noah registers a Twitch dev app.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger

from .agents import should_stop
from .reflex.reminders import BERLIN

FEED = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
_NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
MIN_AGE = timedelta(hours=6)  # „most replayed“ needs views first
MAX_AGE = timedelta(days=3)
MAX_FEED_BYTES = 2_000_000
TRIGGER = "noah:standing-2026-12-11-creator-feed"
RETRIES = 3
NO_MOMENTS = "Keine Momente"  # ClipCutter's own words: the video has nothing to clip, trying again is useless
_SCHEMA = """
CREATE TABLE IF NOT EXISTS creator_feed_seen (
    video TEXT PRIMARY KEY, channel TEXT NOT NULL, day TEXT NOT NULL, at TEXT NOT NULL,
    UNIQUE (channel, day));
"""


@dataclass(frozen=True)
class Video:
    id: str
    published: datetime

    @property
    def url(self) -> str:  # built from the id, never the feed's own link
        return f"https://www.youtube.com/watch?v={self.id}"


def parse_feed(xml: bytes) -> list[Video]:
    """The feed's videos without Shorts; a broken entry is skipped, a broken feed raises."""
    videos = []
    for entry in ET.fromstring(xml).findall("a:entry", _NS):
        vid = entry.findtext("yt:videoId", "", _NS).strip()
        link = entry.find("a:link", _NS)
        href = link.get("href", "") if link is not None else ""
        try:
            published = datetime.fromisoformat(entry.findtext("a:published", "", _NS).strip())
        except ValueError:
            continue
        if _VIDEO_ID.fullmatch(vid) and "/shorts/" not in href and published.tzinfo is not None:
            videos.append(Video(vid, published))
    return videos


def fetch_feed(channel_id: str, timeout_s: float = 20.0) -> bytes:
    with urllib.request.urlopen(FEED.format(channel_id), timeout=timeout_s) as answer:  # noqa: S310 — fixed https
        return answer.read(MAX_FEED_BYTES + 1)[:MAX_FEED_BYTES]


class CreatorFeedClock:
    def __init__(
        self,
        desk: Any,
        db: Any,
        *,
        killswitch: Any,
        allowed: Callable[[], bool] = lambda: True,
        quiet: Callable[[str], Awaitable[Any]] | None = None,
        fetch: Callable[[str], bytes] = fetch_feed,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        every_s: float = 1800.0,
    ) -> None:
        self._desk, self._db, self._kill, self._allowed = desk, db, killswitch, allowed
        self._quiet, self._fetch, self._clock, self._every = quiet, fetch, clock, every_s
        self._stop = asyncio.Event()
        self._tries: dict[str, int] = {}
        self._fresh = True  # the first round after a start frees what a stopped Ace left half done
        db.script(_SCHEMA)

    def _release(self, video: str, day: str) -> bool:
        """Frees a claimed video for the next round — only while no post of it exists (a second cut would
        post the same moments twice)."""
        with self._db.transaction() as conn:
            if conn.execute("SELECT 1 FROM social_posts WHERE origin LIKE ?", (f"%{video}%",)).fetchone():
                return False
            return bool(
                conn.execute("DELETE FROM creator_feed_seen WHERE video=? AND day=?", (video, day)).rowcount
            )

    def _go(self) -> bool:
        return not self._kill.is_set() and not should_stop() and self._allowed()

    def pick(self, channel_id: str, now: datetime) -> Video | None:
        """The newest unseen long video in the age window — None when this creator had one today."""
        day = now.astimezone(BERLIN).date().isoformat()
        if self._db.query("SELECT 1 FROM creator_feed_seen WHERE channel=? AND day=?", (channel_id, day)):
            return None
        fresh = [v for v in parse_feed(self._fetch(channel_id)) if MIN_AGE <= now - v.published <= MAX_AGE]
        seen = {
            r["video"]
            for r in self._db.query("SELECT video FROM creator_feed_seen WHERE channel=?", (channel_id,))
        }
        fresh = [v for v in fresh if v.id not in seen]
        return max(fresh, key=lambda v: v.published) if fresh else None

    def look(self) -> list[str]:
        """One look at every feed; returns what was said (for the log and Noah's quiet channel)."""
        said: list[str] = []
        settings = self._desk.settings
        now = self._clock()
        today = now.astimezone(BERLIN).date()
        creators = {id(c): c for c in settings.clip_creators.values()}.values()  # one rule, several keys
        if self._fresh:  # Ace stopped while a cut ran: today's claim has no posts → cut again
            self._fresh = False
            rows = self._db.query(
                "SELECT video FROM creator_feed_seen WHERE day=? AND at NOT LIKE 'done:%'",
                (today.isoformat(),),
            )
            for row in rows:
                if self._release(row["video"], today.isoformat()):
                    logger.warning(f"Creator-Feed: {row['video']} war unfertig — wird neu geschnitten")
        for creator in creators:
            if (
                not creator.youtube_id
                or (creator.until is not None and creator.until < today)
                or not self._go()
            ):
                continue
            try:
                video = self.pick(creator.youtube_id, now)
            except Exception as exc:  # noqa: BLE001 — feed down/broken: the next round tries again
                logger.warning(f"Creator-Feed {creator.name}: {exc}")
                continue
            if video is None:
                continue
            with self._db.transaction() as conn:
                self._kill.ensure_allowed()
                if not self._go():  # Codex r1: the epoch may have been revoked during the slow fetch
                    return said
                claimed = conn.execute(
                    "INSERT OR IGNORE INTO creator_feed_seen (video, channel, day, at) VALUES (?,?,?,?)",
                    (video.id, creator.youtube_id, today.isoformat(), now.isoformat()),
                ).rowcount
            if not claimed:  # Codex r2: another round took this video or this creator's day first
                continue
            count = max(1, min(30, self._desk.clips_today()))
            try:
                job = self._desk.start_clips(video.url, count, 60, 120, True)
                text = self._desk.plan_moments(job, TRIGGER, self._go)
            except Exception as exc:
                tries = self._tries.get(video.id, 0) + 1
                self._tries[video.id] = tries
                if (
                    NO_MOMENTS not in str(exc)
                    and tries < RETRIES
                    and self._release(video.id, today.isoformat())
                ):
                    logger.warning(
                        f"Creator-Feed {creator.name}: Versuch {tries} brach ab — nächste Runde neu"
                    )
                else:  # for good: a later start never frees it again
                    with self._db.transaction() as conn:
                        conn.execute(
                            "UPDATE creator_feed_seen SET at='done:' || at"
                            " WHERE video=? AND at NOT LIKE 'done:%'",
                            (video.id,),
                        )
                raise
            said.append(f"Neues Video von {creator.name}: {text}")
        return said

    async def round(self) -> list[str]:
        """What the agents board measures (and skips while the producer is paused)."""
        return await asyncio.to_thread(self.look)

    async def run(self) -> None:
        while not self._stop.is_set():
            ran = self._go()  # right after a start the core's OK is not in yet: look again in a minute
            if ran:
                try:
                    for text in await self.round() or []:  # a paused board skips the round (None)
                        logger.info(text)
                        if self._quiet is not None:
                            await self._quiet(text)
                except Exception as exc:  # noqa: BLE001 — a bug must not end the clock for good
                    logger.exception(f"Creator-Feed-Runde abgebrochen: {exc}")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._every if ran else min(60.0, self._every))

    def stop(self) -> None:
        self._stop.set()
