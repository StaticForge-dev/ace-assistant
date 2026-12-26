"""Posting (M6d, PLAN §12/§14): planned posts of Noah's clips to his OWN channels — deterministic, no model.

* **Channels are an allowlist** (``config/social.yaml``, protected): only there can Ace post; YouTube stays
  ``private`` until the Google audit, TikTok only as a draft that Noah publishes himself.
* **Post binding** (PLAN §12 transformation rule): a post binds the artifact's SHA-256, the hash of the final
  caption + hashtags, the target channel and the trigger (Noah's own command or a routine he created). Any
  later change of video, caption or target breaks the binding → no post (re-check needed).
* **Deterministic caption checks** (all must pass): no links except allowlisted domains, no @mentions except
  the allowlist, no phone numbers or e-mail addresses, platform length limits, hashtags only from the
  allowlist, no banned words (shadowban guardrails, profit promises), no instructions to third parties.
* **Never posted twice:** before an upload the post is journalled as ``uploading`` with its own marker; an
  answer that gets lost makes it ``uncertain`` — settled only by looking on the platform for that marker,
  never by uploading again ("rather once uncertain than twice on the channel", like mail).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import unicodedata
import urllib.parse
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import yaml
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from loguru import logger

PLATFORMS = ("youtube", "instagram", "tiktok")
#: Caption/title limits per platform (characters).
LIMITS = {
    "youtube": {"title": 100, "caption": 5000, "hashtags": 15},
    "instagram": {"title": 0, "caption": 2200, "hashtags": 30},
    "tiktok": {"title": 0, "caption": 2200, "hashtags": 30},
}
#: PLAN §12.3: „Dateityp/Dauer/Auflösung passen zur Plattform“ — the publishing APIs' documented limits
#: (Instagram Graph API Reels, TikTok Content Posting API, YouTube upload), plus Ace's floor for YouTube
#: (shorter side ≥ 240 px). A clip that misses them would be refused by the platform: no approval fixes that.
VIDEO_RULES: dict[str, dict[str, Any]] = {
    # YouTube accepts almost any format (MOV, MP4, AVI, WebM, ProRes …): only readable, ≥ 1 s and Ace's own
    # quality floor (shorter side ≥ 240 px) — no invented limits (Codex round 1)
    "youtube": {"seconds": (1.0, 43_200.0), "short_side_min": 240, "bytes_max": 256 * 2**30},
    # Instagram Reels (Graph API): MOV/MP4, H.264/HEVC, 4:2:0, AAC audio (or none), 3 s–15 min, 23–60 fps,
    # width ≤ 1920, aspect 0.01:1–10:1
    "instagram": {"families": ("mov",), "codecs": ("h264", "hevc"), "pix_fmts": ("yuv420p", "yuvj420p"),
                  "audio": ("", "aac"), "seconds": (3.0, 900.0), "fps": (23.0, 60.0), "width_max": 1920,
                  "aspect": (0.01, 10.0), "audio_hz_max": 48_000, "audio_channels": (1, 2),
                  "bytes_max": 2**30, "bitrate_max": 25_000_000},
    # TikTok Content Posting API: MP4/WebM/MOV, H.264/H.265/VP8/VP9, sides 360–4096 px, 23–60 fps, ≤ 10 min
    "tiktok": {"families": ("mov", "webm"), "codecs": ("h264", "hevc", "vp8", "vp9"), "seconds": (3.0, 600.0),
               "fps": (23.0, 60.0), "side": (360, 4096), "bytes_max": 4 * 2**30},
}  # fmt: skip


@dataclass(frozen=True)
class VideoInfo:
    family: str  # what the bytes ARE (ffprobe's demuxer): "mov" (MP4/MOV), "webm", "matroska", "avi" …
    codec: str  # ffprobe codec_name of the first video stream
    seconds: float
    width: int
    height: int
    fps: float
    pix_fmt: str = ""
    audio: str = ""  # codec of the first audio stream, "" = no sound
    audio_hz: int = 0
    audio_channels: int = 0
    size: int = 0  # bytes of the file


def video_problem(platform: str, video: VideoInfo | None) -> str | None:
    """German reason why ``platform`` would refuse this video — None if it fits. Unknown → refused."""
    rules = VIDEO_RULES.get(platform)
    if rules is None or video is None or video.width <= 0 or video.height <= 0:
        return "Video passt nicht: nicht lesbar oder Plattform unbekannt"
    short = min(video.width, video.height)
    lo_s, hi_s = rules["seconds"]
    checks: list[tuple[bool, str]] = [(lo_s <= video.seconds <= hi_s, f"Dauer {video.seconds:.0f} s")]
    if "families" in rules:
        checks.append((video.family in rules["families"], f"Dateiformat {video.family or '?'}"))
    if "codecs" in rules:
        checks.append((video.codec in rules["codecs"], f"Codec {video.codec or '?'}"))
    if "pix_fmts" in rules:
        checks.append(
            (video.pix_fmt in rules["pix_fmts"], f"Farbformat {video.pix_fmt or '?'} (nötig 4:2:0)")
        )
    if "audio" in rules:
        checks.append((video.audio in rules["audio"], f"Ton {video.audio} (nötig AAC)"))
    if "audio_hz_max" in rules and video.audio:
        checks.append((0 < video.audio_hz <= rules["audio_hz_max"], f"Ton {video.audio_hz} Hz (max. 48 kHz)"))
        lo, hi = rules["audio_channels"]
        checks.append((lo <= video.audio_channels <= hi, f"Ton {video.audio_channels} Kanäle (1–2)"))
    if "bytes_max" in rules:
        checks.append((0 < video.size <= rules["bytes_max"], f"Dateigröße {video.size // 2**20} MB"))
    if (
        "bitrate_max" in rules
    ):  # average over the whole file (video + audio): never under the video's own rate
        rate = video.size * 8 / video.seconds if video.seconds > 0 else float("inf")
        checks.append((rate <= rules["bitrate_max"], f"Bitrate {rate / 1e6:.0f} Mbit/s (max. 25)"))
    if "fps" in rules:
        checks.append((rules["fps"][0] <= video.fps <= rules["fps"][1], f"Bildrate {video.fps:.0f} fps"))
    if "short_side_min" in rules:
        checks.append((short >= rules["short_side_min"], f"Auflösung {video.width}×{video.height}"))
    if "side" in rules:
        lo, hi = rules["side"]
        fits = all(lo <= side <= hi for side in (video.width, video.height))
        checks.append((fits, f"Auflösung {video.width}×{video.height}"))
    if "width_max" in rules:
        checks.append((video.width <= rules["width_max"], f"Breite {video.width} px"))
    if "aspect" in rules:
        ratio = video.width / video.height
        checks.append((rules["aspect"][0] <= ratio <= rules["aspect"][1], "Seitenverhältnis"))
    for ok, what in checks:
        if not ok:
            return f"Video passt nicht zu {platform}: {what}"
    return None


POST_STATES = (
    "planned", "held", "uploading", "published", "drafted", "uncertain", "failed", "cancelled", "on_server"
)  # fmt: skip
REVIEW_TIMEOUT_S = 90.0
DRAFT_ONLY = frozenset({"tiktok"})
UPLOAD_LEASE = timedelta(minutes=30)  # a video upload may take a while
SETTLE_WINDOW = timedelta(hours=2)  # far longer than an upload's lease
#: Codex 30.05/30.07: a due post that cannot go (no login, platform not built, token revoked) is told once
STUCK_AFTER = timedelta(hours=1)
SERVER_WINDOW = timedelta(days=1)  # the core posts within minutes of the due time
_URL = re.compile(r"(?:https?://|www\.)[^\s<>()\"']+|\b(?:[a-z0-9-]+\.)+[a-z]{2,24}\b(?:/\S*)?", re.I)
_MENTION = re.compile(r"(?<![\w.])@([A-Za-z0-9_.]{1,30})")
_HASHTAG = re.compile(r"#([\wÄÖÜäöüß]{1,60})")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
#: 7+ digits only separated by spaces / - / . () — "0171 23 45 678", "202-555-0123", "+49 30 1234567"
_PHONE = re.compile(r"(?<![\w.,])(?:\+|00)?\(?\d(?:[\s/().-]{0,2}\d){6,}(?![\w])")
#: Instructions to third parties (PLAN §12: "klick", "schick", "kauf" …).
_INSTRUCTION = re.compile(
    r"\b(?:klick\w*|click\w*|schick\w*|send\w*|kauf\w*|buy\w*|überweis\w*|ueberweis\w*|bestell\w*|"
    r"dm\s+me|schreib\s+mir|link\s+in\s+(?:der\s+)?bio|melde?\s+dich)\b",
    re.I,
)
#: Profit promises / shadowban guardrails (trading content!).
_BANNED = re.compile(
    r"\b(?:garantiert\w*|guaranteed|risikolos\w*|risk[- ]?free|sicherer?\s+gewinn\w*|passives?\s+einkommen|"
    r"reich\s+werden|get\s+rich|\d+\s?%\s*(?:rendite|profit|gewinn)|100\s?x|follow\s*4\s*follow|f4f|l4l)\b",
    re.I,
)


class SocialError(RuntimeError):
    """Message is German and goes to Noah as is."""


class SocialTransient(SocialError):
    """Network, rate limit, 5xx — for an upload the outcome is unclear (→ settle, never re-upload blindly)."""


class SocialNotStarted(SocialError):
    """Nothing reached the platform (e.g. the login failed first) — the post waits for the next round."""


class SocialRejected(SocialError):
    """The platform PROVABLY did not take it (refused input, no access)."""


# --- configuration ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Channel:
    id: str
    platform: str
    label: str
    #: youtube: private | unlisted | public — only with ``youtube_audit_passed: true`` (Google dropped
    #: the audit lock 2026-11), else forced private; the reviewer approves each public post (plan-audit 1.84)
    visibility: str = "private"
    #: the platform's own id of the account (YouTube channel id "UC…", TikTok open_id) — checked against the
    #: logged-in account right before every upload and part of the post binding (Codex review M6d)
    account_id: str = ""
    foreign_clips: bool = False

    @property
    def key(self) -> str:
        shown = "" if self.visibility == "private" else f"/{self.visibility}"
        return f"{self.id}@{self.platform}:{self.account_id}{shown}"


@dataclass(frozen=True)
class SocialSettings:
    enabled: bool = False
    channels: dict[str, Channel] = field(default_factory=dict)
    allowed_link_domains: tuple[str, ...] = ()
    allowed_mentions: tuple[str, ...] = ()
    hashtags: tuple[str, ...] = ()  # the only hashtags Ace may use (lower case, without "#")
    banned_words: tuple[str, ...] = ()
    clip_creators: dict[str, ClipCreator] = field(default_factory=dict)
    watch_channels: tuple[str, ...] = ()  # their Twitch logins: ClipCutter's chat watcher follows them
    clips_per_day: int = 5
    clips_ramp: ClipsRamp | None = None

    def clips_on(self, day: date) -> int:
        """Foreign clips per platform on ``day`` — the ramp's value for that day, else the fixed number."""
        return self.clips_ramp.on(day) if self.clips_ramp else self.clips_per_day


@dataclass(frozen=True)
class ClipsRamp:
    """``start`` clips a day from ``since``, ``step`` more every ``every_days`` days, never above ``most``.
    shortcut: raises by the calendar, not by measured reach; upgrade: hold the step when performance.py
    shows the views falling (Noah lowers ``most`` by hand until then)."""

    since: date
    start: int
    step: int
    every_days: int
    most: int

    def on(self, day: date) -> int:
        steps = max(0, (day - self.since).days) // self.every_days
        return min(self.most, self.start + self.step * steps)


def _clips_ramp(raw: Any) -> ClipsRamp | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("clips_ramp")
    since = raw.get("since")
    if isinstance(since, str):
        since = date.fromisoformat(since)
    raw_numbers = [raw.get(k) for k in ("start", "step", "every_days", "most")]
    if type(since) is not date or not all(type(n) is int for n in raw_numbers):  # a datetime is no day
        raise ValueError("clips_ramp (since, start, step, every_days, most)")
    start, step, every_days, most = (int(n or 0) for n in raw_numbers)
    if not (1 <= start <= most <= 50 and 0 <= step and 1 <= every_days):
        raise ValueError("clips_ramp (1 ≤ start ≤ most ≤ 50, step ≥ 0, every_days ≥ 1)")
    return ClipsRamp(since, start, step, every_days, most)


def creator_key(name: str) -> str:
    """„@xQc“ / „xqc“ → „xqc“: how a clip's credit is matched against the creator list — exact up to case,
    blanks and a leading @ (Codex r1: „foo_bar“ stays apart from „foobar“).
    shortcut: the display name the platform reports, not an account id — Noah picks the links himself;
    upgrade: match the channel id from the clip's source once ClipCutter writes it into the sidecar."""
    return " ".join(name.split()).lstrip("@#").casefold()  # the same stripping as the clip's sidecar


@dataclass(frozen=True)
class ClipCreator:
    """One creator whose clips Noah may post — the rules of the clipping campaign he joined, or
    the creator's own public permission to clip."""

    name: str
    hashtag: str = (
        ""  # the campaign's own tag (lower case, without "#"), e.g. „casey“ → „#casey“ in every post
    )
    ad: str = ""  # the disclosure the campaign wants at the START of the caption, e.g. „#ad“
    until: date | None = None  # the campaign's last day (Berlin): nothing planned for or posted after it
    platforms: tuple[str, ...] = ()  # the apps the campaign names (required, never empty)
    #: the creator's own channel ids (Codex 16.03: a display name proves nothing) — a clip counts only when
    #: its source channel is exactly one of these; a site without an id here gets no clip of this creator
    twitch: str = ""  # Twitch login, lower case
    youtube: str = ""  # YouTube handle, lower case without „@“
    youtube_id: str = ""

    def owns(self, source: str, channel: str) -> bool:
        """Is the clip's source (its URL) a video of THIS creator's own channel (``channel`` = the
        uploader id ClipCutter read from the video)? Unknown site, no id or another channel → no."""
        host = (urllib.parse.urlsplit(source).hostname or "").lower() if source.startswith("https://") else ""
        got = channel.strip().lstrip("@").casefold()
        if host == "twitch.tv" or host.endswith(".twitch.tv"):
            return bool(self.twitch) and got == self.twitch
        if host in ("youtu.be", "youtube.com") or host.endswith(".youtube.com"):
            return bool(self.youtube) and got == self.youtube
        return False

    def problem(self, platform: str, caption: str, due: date) -> str | None:
        """Why a post breaks the campaign's rules — None when it keeps them all."""
        if self.platforms and platform not in self.platforms:
            return f"Die Kampagne von {self.name} gilt nicht für {platform}"
        if self.until is not None and due > self.until:
            return f"Die Kampagne von {self.name} endet am {self.until:%d.%m.}"
        if self.ad and caption != self.ad and not caption.startswith(self.ad + " "):  # never #adventure
            return f"Werbe-Kennzeichnung „{self.ad}“ fehlt am Textanfang"
        if self.hashtag and f"#{self.hashtag}" not in caption.lower().split():
            return f"Pflicht-Hashtag #{self.hashtag} fehlt"
        return None


_CREATOR_KEYS = {
    "name",
    "twitch",
    "youtube",
    "youtube_id",
    "source",
    "hashtag",
    "ad",
    "until",
    "platforms",
    "permission",
}


def _clip_creators(data: dict[str, Any]) -> tuple[dict[str, ClipCreator], tuple[str, ...], tuple[str, ...]]:
    """(creators by key, Twitch logins, campaign hashtags). Every entry needs a name and the https source
    where the creator allows clips (Noah confirms each) — anything broken is a typo, and the whole file then
    posts nothing."""
    # Codex 16.09: only a missing key is „no creators“ — `false`/`{}`/an empty `clip_creators:` are typos
    entries = data["clip_creators"] if "clip_creators" in data else []
    if not isinstance(entries, list):
        raise ValueError("clip_creators")
    rules: dict[str, ClipCreator] = {}
    handles: set[str] = set()  # Codex 16.09 r2: one YouTube channel, one entry
    logins: list[str] = []
    tags: list[str] = []
    for raw in entries:
        if not isinstance(raw, dict) or not isinstance(raw.get("source"), str):
            raise ValueError("clip_creators: name + source (https) nötig")
        source = urllib.parse.urlsplit(raw["source"].strip())
        if source.scheme != "https" or not source.hostname or "." not in source.hostname:
            raise ValueError(
                "clip_creators: source muss eine https-Seite sein"
            )  # Codex 16.09: not „https://“
        if set(raw) - _CREATOR_KEYS:  # Codex: a misspelt rule („untill“) never silently drops the rule
            raise ValueError(f"clip_creators: unbekannt {sorted(set(raw) - _CREATOR_KEYS)}")
        permission = raw.get("permission", "campaign")
        if permission not in ("campaign", "public"):
            raise ValueError(f"clip_creators: {raw.get('name')!r}: permission campaign|public")
        public = permission == "public"
        name, ad, hashtag = (raw.get(k, "" if public else None) for k in ("name", "ad", "hashtag"))
        # only a MISSING key is „no end“ — `until:` (null) or a commented-out date is a typo (Codex r1)
        until = raw["until"] if "until" in raw else (date.max if public else None)
        platforms = raw.get("platforms", list(PLATFORMS) if public else None)
        login, handle, feed = raw.get("twitch", ""), raw.get("youtube", ""), raw.get("youtube_id", "")
        if isinstance(until, str):
            until = date.fromisoformat(until)
        needed = (name,) if public else (name, ad, hashtag)
        if (
            not all(isinstance(v, str) and v.strip() for v in needed)
            or not all(isinstance(v, str) for v in (ad, hashtag))
            or not all(
                isinstance(v, str)
                for v in (login, handle, feed)  # Codex 16.09: `twitch: false` is a typo, not „none“
            )
        ):
            raise ValueError(f"clip_creators: {raw.get('name')!r}: name, ad, hashtag nötig")
        name, ad = " ".join(str(name).split()), " ".join(str(ad).split())
        key, login, handle = creator_key(name), login.strip().lower(), handle.strip().lstrip("@").lower()
        hashtag = str(hashtag).strip().lstrip("#").lower()
        if (
            not key
            or (login and not re.fullmatch(r"[a-z0-9_]{3,25}", login))
            or (handle and not re.fullmatch(r"[a-z0-9._-]{3,30}", handle))
            or (hashtag or not public)
            and not re.fullmatch(r"\w{2,40}", hashtag)
            or (public and not (login or handle))  # no channel id: no clip could ever be proven his
            or (
                feed and (not handle or not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", feed))
            )  # clips need the @handle
            or len(ad) > 40
            or type(until) is not date
            or not isinstance(platforms, list)
            or not platforms
            or any(p not in PLATFORMS for p in platforms)
        ):
            raise ValueError(f"clip_creators: {raw.get('name')!r}")
        rule = ClipCreator(name, hashtag, ad, until, tuple(platforms), login, handle, feed)
        for k in {key, creator_key(login) if login else ""} - {""}:
            if k in rules:  # Codex 16.09: one creator, one entry — even two equal entries are a typo
                raise ValueError(f"clip_creators: {name!r} doppelt")
            rules[k] = rule
        if handle in handles:
            raise ValueError(f"clip_creators: YouTube @{handle} doppelt")
        handles |= {handle} - {""}
        if login:
            logins.append(login)
        tags += [hashtag] if hashtag else []
        tags += [w[1:].lower() for w in ad.split() if w.startswith("#") and len(w) > 1]  # „#ad Werbung“ → ad
    return rules, tuple(dict.fromkeys(logins)), tuple(dict.fromkeys(tags))


def load_social_settings(path: Path) -> SocialSettings | None:
    """Missing file, ``enabled: false`` or anything broken → None (no posting at all — never a guess)."""
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning(f"social.yaml unlesbar: {exc}")
        return None
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    audited = data.get("youtube_audit_passed") is True
    try:
        channels: dict[str, Channel] = {}
        for cid, raw in (data.get("channels") or {}).items():
            if not re.fullmatch(r"[a-z0-9_-]{2,32}", str(cid)) or not isinstance(raw, dict):
                raise ValueError(cid)
            platform = str(raw.get("platform", ""))
            visibility = str(raw.get("visibility", "private"))
            if platform not in PLATFORMS or visibility not in ("private", "unlisted", "public"):
                raise ValueError(cid)
            if platform != "youtube" or not audited:
                if visibility != "private" and platform == "youtube":
                    logger.warning(f"social.yaml: {cid} bleibt privat — YouTube-Audit nicht bestanden")
                visibility = "private"  # only YouTube has a visibility; before the audit it is always private
            account = str(raw.get("account_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{6,80}", account):
                raise ValueError(f"{cid}: account_id fehlt")
            label = str(raw.get("label") or cid)[:60]
            clips = raw.get("foreign_clips", False)
            if type(clips) is not bool:
                raise ValueError(f"{cid}: foreign_clips (true/false)")
            if any(c.replace("-", "_") == str(cid).replace("-", "_") for c in channels):  # Codex r1
                raise ValueError(f"{cid}: zu ähnlich wie ein anderer Kanal (eigener Schlüssel je Kanal)")
            channels[str(cid)] = Channel(str(cid), platform, label, visibility, account, clips)

        def words(key: str) -> tuple[str, ...]:
            values = data.get(key) or []
            if not isinstance(values, list):
                raise ValueError(key)
            return tuple(str(v).strip().lower().lstrip("#@") for v in values if str(v).strip())

        creators, logins, campaign_tags = _clip_creators(data)
        per_day = data.get("clips_per_day", 5)
        if type(per_day) is not int or not 1 <= per_day <= 50:
            raise ValueError("clips_per_day (1–50)")
        return SocialSettings(
            enabled=True,
            channels=channels,
            allowed_link_domains=words("allowed_link_domains"),
            allowed_mentions=words("allowed_mentions"),
            hashtags=tuple(dict.fromkeys(words("hashtags") + campaign_tags)),
            banned_words=words("banned_words"),
            clip_creators=creators,
            watch_channels=logins,
            clips_per_day=per_day,
            clips_ramp=_clips_ramp(data.get("clips_ramp")),
        )
    except (TypeError, ValueError) as exc:
        logger.warning(f"social.yaml ungültig ({exc}) — Posten bleibt aus")
        return None


# --- deterministic caption checks ------------------------------------------------------------------------


def caption_problem(platform: str, title: str, caption: str, settings: SocialSettings) -> str | None:
    """None = every check passed; otherwise the German reason (the post is NOT autonomous)."""
    limits = LIMITS[platform]
    if limits["title"] == 0 and title:
        return "Diese Plattform hat keinen Titel."
    if len(title) > limits["title"] and limits["title"]:
        return f"Titel zu lang (max. {limits['title']} Zeichen)."
    if len(caption) > limits["caption"]:
        return f"Text zu lang (max. {limits['caption']} Zeichen)."
    if platform == "youtube" and not title.strip():
        return "YouTube braucht einen Titel."
    text = f"{title}\n{caption}"
    # Codex 41.16: every control/format character (Cc, Cf: U+2060, U+FEFF, bidi …), not a hand-picked list
    if any(ch not in "\t\n\r" and unicodedata.category(ch) in ("Cc", "Cf") for ch in text):
        return "Unsichtbare Steuerzeichen im Text."
    text = unicodedata.normalize("NFKC", text)  # the checks below read what the viewer reads
    if _EMAIL.search(text):
        return "E-Mail-Adresse im Text."
    dates = re.compile(r"\d{1,2}\.\d{1,2}\.(?:\d{2}|\d{4})")  # 04.10.2026 is a date, not a number to call
    if any(not dates.fullmatch(m.group(0).strip()) for m in _PHONE.finditer(text)):
        return "Telefonnummer im Text."
    for match in _URL.finditer(text):
        link = match.group(0)
        host = (urllib.parse.urlsplit(link if "://" in link else f"https://{link}").hostname or "").lower()
        host = host.removeprefix("www.")
        if not host or not any(host == d or host.endswith("." + d) for d in settings.allowed_link_domains):
            return f"Link auf eine nicht erlaubte Seite ({host})."
    for mention in _MENTION.findall(text):
        if mention.lower() not in settings.allowed_mentions:
            return f"@-Erwähnung außerhalb der Liste (@{mention})."
    tags = [t.lower() for t in _HASHTAG.findall(text)]
    if len(tags) > limits["hashtags"]:
        return f"Zu viele Hashtags (max. {limits['hashtags']})."
    for tag in tags:
        if tag not in settings.hashtags:
            return f"Hashtag nicht auf der Liste (#{tag})."
    if _BANNED.search(text) or any(w and w in text.lower() for w in settings.banned_words):
        return "Gesperrtes Wort (Gewinnversprechen/Shadowban-Risiko)."
    if _INSTRUCTION.search(text):
        return "Aufforderung an Zuschauer (klicken/kaufen/schreiben)."
    return None


_HARD = (
    "Diese Plattform hat keinen Titel",
    "Titel zu lang",
    "Text zu lang",
    "YouTube braucht",
    "Video passt nicht",
    "Unsichtbare",
)


def hard_problem(problem: str | None) -> bool:
    """Form errors no approval can fix (the platform would refuse, or hidden characters) — the rest
    (link, @, number, hashtag, word, call to action) Noah may approve for exactly this text."""
    return problem is not None and problem.startswith(_HARD)


#: „Clip: <creator>“ — the credit of every foreign clip (``_auto_text``): up to the next hashtag or the end
#: anywhere in the text (Codex r3: „(Clip: Casey)“ counts too) — a name ends at „#“, a bracket or a new line
_CREDIT = re.compile(r"Clip:[ \t]*([^\n#()\[\]]+?)(?=[ \t]*(?:[#()\[\]]|\n|$))")
BERLIN = ZoneInfo("Europe/Berlin")


def credits_of(caption: str) -> list[str]:
    """Every „Clip: <creator>“ credit in a caption, whole names (Codex 16.07: „Ann“ ≠ „Annette“)."""
    return [name for m in _CREDIT.findall(caption) if (name := " ".join(m.split()))]  # never an empty name


def origin_of(source: str, channel: str) -> str:
    """A foreign clip's origin as the post keeps it (bound): its source URL and the uploader id."""
    return json.dumps({"channel": channel.strip(), "source": source.strip()}, sort_keys=True)


def campaign_problem(
    platform: str, caption: str, settings: SocialSettings, day: date, origin: str = ""
) -> str | None:
    """A post crediting a foreign creator, checked against the creator list AS IT IS NOW and the Berlin
    ``day`` it really goes out (Codex 16.05/16.06: planning alone let a late retry post after the campaign's
    end, and a creator Noah removed was still posted). No credit = Noah's own clip → None."""
    names = credits_of(caption)
    if "clip:" in caption.casefold() and len(names) != caption.casefold().count("clip:"):
        return "Unklare Creator-Nennung („Clip:“ ohne lesbaren Namen)"  # Codex r3: never read as „own clip“
    for name in names:
        rule = settings.clip_creators.get(creator_key(name))
        if rule is None:
            return f"„{name[:60]}“ steht nicht (mehr) auf der Creator-Liste"
        broken = rule.problem(platform, caption, day)
        if broken:
            return broken
        try:  # Codex 16.03 r3: the publisher itself checks the creator's OWN channel (PC and core)
            where = json.loads(origin) if origin else None
            owned = isinstance(where, dict) and rule.owns(str(where["source"]), str(where["channel"]))
        except (ValueError, KeyError, TypeError):
            owned = False
        if not owned:
            return f"Der Clip stammt nicht (mehr) nachweislich vom Kanal von {rule.name}"
    return None


def binding_of(
    artifact_sha: str, channel: str, title: str, caption: str, trigger: str, origin: str = ""
) -> str:
    """The post binding (PLAN §12): any change of video, text, target, trigger or (foreign clip) its origin
    gives another value. ``origin`` empty = Noah's own clip, the binding of before."""
    parts = [artifact_sha, channel, title, caption, trigger] + ([origin] if origin else [])
    basis = json.dumps(parts, ensure_ascii=False)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


# --- platform adapters (real ones in ace_core.social_platforms; tests bring fakes) -----------------------


class Platform(Protocol):
    def connected(self, channel_id: str = "") -> bool: ...

    def upload(self, post: Post, video: Path, channel: Channel, allowed: Callable[[], bool]) -> str:
        """Upload; returns the platform's id. ``SocialRejected`` = provably not posted; anything else after
        the request started = unknown outcome."""
        ...

    def find(self, post: Post, channel: Channel) -> str | None:
        """Look for THIS post on the platform by its marker — its id, or None when it is provably not
        there (raise ``SocialTransient`` when the platform cannot be asked)."""
        ...


# --- store ------------------------------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS social_posts (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL, platform TEXT NOT NULL, artifact TEXT NOT NULL,
    artifact_sha TEXT NOT NULL, title TEXT NOT NULL, caption TEXT NOT NULL, trigger TEXT NOT NULL,
    binding TEXT NOT NULL, marker TEXT NOT NULL UNIQUE, due_at TEXT NOT NULL, state TEXT NOT NULL,
    remote_id TEXT, lease TEXT, lease_until TEXT, started_at TEXT, error TEXT, created_at TEXT NOT NULL,
    finished_at TEXT, approved INTEGER NOT NULL DEFAULT 0, origin TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS social_posts_due ON social_posts (state, due_at);
CREATE UNIQUE INDEX IF NOT EXISTS social_posts_once ON social_posts (binding) WHERE state != 'cancelled';
"""


@dataclass(frozen=True)
class Post:
    id: str
    channel: str
    platform: str
    artifact: str
    artifact_sha: str
    title: str
    caption: str
    trigger: str
    binding: str
    marker: str
    due_at: str
    state: str
    remote_id: str | None
    lease: str | None
    started_at: str | None
    error: str | None
    approved: bool = False
    origin: str = ""


def _post(row: Any) -> Post:
    return Post(
        row["id"], row["channel"], row["platform"], row["artifact"], row["artifact_sha"], row["title"],
        row["caption"], row["trigger"], row["binding"], row["marker"], row["due_at"], row["state"],
        row["remote_id"], row["lease"], row["started_at"], row["error"], bool(row["approved"]),
        str(row["origin"] or ""),
    )  # fmt: skip


@dataclass
class PublishReport:
    published: list[str] = field(default_factory=list)
    drafted: list[str] = field(default_factory=list)
    uncertain: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    retry: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    stuck: list[str] = field(default_factory=list)  # still planned an hour after it was due (30.05/30.07)


class PostStore:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)
        columns = {r["name"] for r in db.query("PRAGMA table_info(social_posts)")}
        if "approved" not in columns:
            db.script("ALTER TABLE social_posts ADD COLUMN approved INTEGER NOT NULL DEFAULT 0")
        if "origin" not in columns:
            db.script("ALTER TABLE social_posts ADD COLUMN origin TEXT NOT NULL DEFAULT ''")

    def plan(
        self, *, channel: Channel, artifact: str, artifact_sha: str, title: str, caption: str, trigger: str,
        due_at: datetime, approved: bool = False, origin: str = "",
    ) -> Post:  # fmt: skip
        """The ONE post of this binding (same video + text + channel + trigger again → the existing one)."""
        binding = binding_of(artifact_sha, channel.key, title, caption, trigger, origin)
        now = to_wire(self._clock())
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM social_posts WHERE binding=? AND state != 'cancelled'", (binding,)
            ).fetchone()
            if row is not None:
                if approved and row["state"] == "planned":
                    conn.execute("UPDATE social_posts SET approved=1 WHERE id=?", (row["id"],))
                    row = conn.execute("SELECT * FROM social_posts WHERE id=?", (row["id"],)).fetchone()
                return _post(row)
            post_id = uuid.uuid4().hex[:20]
            conn.execute(
                "INSERT INTO social_posts (id, channel, platform, artifact, artifact_sha, title, caption,"
                " trigger,"
                " binding, marker, due_at, state, created_at, approved, origin)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?, 'planned', ?, ?, ?)",
                (post_id, channel.id, channel.platform, artifact, artifact_sha, title, caption, trigger,
                 binding,
                 f"ace-{post_id}", to_wire(due_at), now, int(approved), origin),
            )  # fmt: skip
            return _post(conn.execute("SELECT * FROM social_posts WHERE id=?", (post_id,)).fetchone())

    def adopt(
        self, *, post_id: str, channel: Channel, artifact: str, artifact_sha: str, title: str, caption: str,
        trigger: str, binding: str, due_at: datetime, approved: bool, origin: str = "",
    ) -> None:  # fmt: skip
        """A post the PC checked and handed over (``server_posts``): its id and marker stay, so the platform
        search finds it whoever uploaded. Handed over twice → the first one stands."""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO social_posts (id, channel, platform, artifact, artifact_sha, title,"
                " caption, trigger, binding, marker, due_at, state, created_at, approved, origin)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?, 'planned', ?, ?, ?)",
                (post_id, channel.id, channel.platform, artifact, artifact_sha, title, caption, trigger,
                 binding, f"ace-{post_id}", to_wire(due_at), to_wire(self._clock()), int(approved), origin),
            )  # fmt: skip

    def release_held(self, post_id: str) -> bool:
        """Noah's approval of a held post: back to planned, approved for exactly this (unchanged) binding."""
        with self._db.transaction() as conn:
            done = conn.execute(
                "UPDATE social_posts SET state='planned', approved=1, error=NULL, lease=NULL,"
                " lease_until=NULL WHERE id=? AND state='held'",
                (post_id,),
            )
            return done.rowcount == 1

    def get(self, post_id: str) -> Post | None:
        rows = self._db.query("SELECT * FROM social_posts WHERE id=?", (post_id,))
        return _post(rows[0]) if rows else None

    def published_between(self, start_utc: str, end_utc: str) -> int:
        """Posts that really went online in [start, end) — by their publication time, the whole journal."""
        rows = self._db.query(
            "SELECT COUNT(*) AS n FROM social_posts WHERE state='published' AND finished_at >= ?"
            " AND finished_at < ?",
            (start_utc, end_utc),
        )
        return int(rows[0]["n"])

    def published(self, platform: str, limit: int = 500, offset: int = 0) -> list[Post]:
        """The posts of ``platform`` that are online (with their platform id), newest first — a stable order,
        so ``offset`` pages through all of them."""
        rows = self._db.query(
            "SELECT * FROM social_posts WHERE state='published' AND platform=? AND remote_id IS NOT NULL"
            " ORDER BY finished_at DESC, id LIMIT ? OFFSET ?",
            (platform, limit, offset),
        )
        return [_post(r) for r in rows]

    def recent(self, limit: int = 20) -> list[Post]:
        rows = self._db.query("SELECT * FROM social_posts ORDER BY due_at DESC LIMIT ?", (limit,))
        return [_post(r) for r in rows]

    def unapproved(self) -> list[Post]:
        """Every planned post without Noah's approval (due or not), the next one first."""
        rows = self._db.query(
            "SELECT * FROM social_posts WHERE state='planned' AND approved=0 ORDER BY due_at"
        )
        return [_post(r) for r in rows]

    def approve_reviewed(self, post_id: str, binding: str) -> bool:
        """Noah's standing yes + a passed Codex review stand in for his
        card — for exactly this binding; a post changed since the review is not approved."""
        with self._db.transaction() as conn:
            done = conn.execute(
                "UPDATE social_posts SET approved=1"
                " WHERE id=? AND binding=? AND state='planned' AND approved=0",
                (post_id, binding),
            )
            return done.rowcount == 1

    def waiting(self) -> list[Post]:
        """Every planned post that is not due yet, the next one first."""
        rows = self._db.query(
            "SELECT * FROM social_posts WHERE state='planned' AND due_at > ? ORDER BY due_at",
            (to_wire(self._clock()),),
        )
        return [_post(r) for r in rows]

    def claim_due(self, owner: str, platforms: Collection[str] | None = None) -> list[Post]:
        """Due posts with a fresh lease token each, read back in the same transaction. ``platforms``: only
        those (the connected ones) — five posts that cannot go never block a ready one behind them (30.06)."""
        now = self._clock()
        only = "" if platforms is None else f" AND platform IN ({','.join('?' for _ in platforms) or 'NULL'})"
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id FROM social_posts WHERE state='planned' AND due_at <= ?"  # noqa: S608 — fixed marks
                " AND (lease_until IS NULL OR lease_until <= ?)"
                + only
                # fair rotation (Codex r2): never tried first, then the one tried longest ago
                + " ORDER BY COALESCE(started_at, ''), due_at LIMIT 5",
                (to_wire(now), to_wire(now), *(platforms or ())),
            ).fetchall()
            claimed = []
            for row in rows:
                conn.execute(
                    "UPDATE social_posts SET lease=?, lease_until=? WHERE id=?",
                    (f"{owner}#{uuid.uuid4().hex}", to_wire(now + UPLOAD_LEASE), row["id"]),
                )
                claimed.append(
                    _post(conn.execute("SELECT * FROM social_posts WHERE id=?", (row["id"],)).fetchone())
                )
            return claimed

    def start(self, post_id: str, lease: str | None) -> bool:
        """Journalled directly before the upload: from here on an unclear outcome is never re-uploaded."""
        now = self._clock()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE social_posts SET state='uploading', started_at=?, lease_until=? WHERE id=?"
                " AND state='planned' AND lease=? AND lease_until > ?",
                (to_wire(now), to_wire(now + UPLOAD_LEASE), post_id, lease, to_wire(now)),
            )
            return cursor.rowcount > 0

    def mark(
        self, post_id: str, state: str, *, expect: tuple[str, ...], lease: str | None = None,
        remote_id: str | None = None, error: str | None = None,
    ) -> bool:  # fmt: skip
        if state not in POST_STATES:
            raise ValueError(state)
        fence = " AND lease=?" if lease is not None else ""
        args: tuple[Any, ...] = (lease,) if lease is not None else ()
        marks = ",".join("?" for _ in expect)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE social_posts SET state=?, remote_id=COALESCE(?, remote_id), error=?, finished_at=?"
                f" WHERE id=? AND state IN ({marks})" + fence,
                (state, remote_id, error, to_wire(self._clock()), post_id, *expect, *args),
            )
            return cursor.rowcount > 0

    def release(self, post_id: str, lease: str | None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE social_posts SET lease=NULL, lease_until=NULL WHERE id=? AND state='planned'"
                " AND lease=?",
                (post_id, lease),
            )

    def overdue(self, before: datetime) -> list[str]:
        """Planned posts due before ``before`` — they should have gone long ago."""
        rows = self._db.query(
            "SELECT id FROM social_posts WHERE state='planned' AND due_at <= ? ORDER BY due_at",
            (to_wire(before),),
        )
        return [r["id"] for r in rows]

    def unsettled(self) -> list[Post]:
        """Uploads whose outcome is unknown: ``uncertain``, or ``uploading`` whose lease ran out (crash)."""
        rows = self._db.query(
            "SELECT * FROM social_posts WHERE state='uncertain' OR (state='uploading' AND lease_until <= ?)",
            (to_wire(self._clock()),),
        )
        return [_post(r) for r in rows]

    def on_server(self) -> list[Post]:
        """Posts the core took: the PC does not know yet whether they really went online."""
        return [_post(r) for r in self._db.query("SELECT * FROM social_posts WHERE state='on_server'")]

    def cancel(self, post_id: str) -> bool:
        return self.mark(post_id, "cancelled", expect=("planned", "held"))


# --- publishing -------------------------------------------------------------------------------------------


def publish_due(
    store: PostStore,
    settings: SocialSettings,
    platforms: dict[str, Platform],
    video_of: Callable[[str], tuple[Path, str] | None],
    *,
    allowed: Callable[[], bool],
    owner: str = "desktop",
    reviewer: Callable[[Post], str] | None = None,
    review_timeout: float = REVIEW_TIMEOUT_S,
    require_review: bool = False,
    may: Callable[[Post], bool] = lambda _post: True,
    current: Callable[[], SocialSettings | None] | None = None,
    clock: Clock = system_clock,
) -> PublishReport:
    """Post what is due. ``video_of(artifact)`` = (file, its CURRENT sha256) — a changed video breaks the
    binding. ``allowed`` = the kill switch, asked right before every upload. ``reviewer(post)`` (Codex/LLM)
    runs only AFTER every code check passed and can never allow what they refused; anything but "ok" —
    doubts, an error, a timeout — holds the post for Noah ("Freigabe statt Post", PLAN §12.4). A post Noah
    approved for exactly this text is not reviewed again."""
    report = PublishReport()
    if not allowed():  # stopped or paused: no reviewer run and no copy of the clip every minute
        return report
    ready = [
        name
        for name, platform in platforms.items()
        if any(platform.connected(c.id) for c in settings.channels.values() if c.platform == name)
    ]
    for post in store.claim_due(owner, ready):
        channel = settings.channels.get(post.channel)
        platform = platforms.get(post.platform)
        if channel is None or channel.platform != post.platform:
            store.mark(
                post.id, "failed", expect=("planned",), lease=post.lease, error="Kanal nicht (mehr) erlaubt"
            )
            report.failed.append(post.id)
            continue
        if platform is None or not platform.connected(channel.id):
            store.release(post.id, post.lease)  # waits until the platform is connected
            continue
        if not may(post):  # PC or core: only the one that holds the job posts (``server_posts``)
            store.release(post.id, post.lease)
            continue
        video = video_of(post.artifact)
        problem = caption_problem(post.platform, post.title, post.caption, settings)
        sha = video[1] if video else ""
        if (
            video is None
            or (problem is not None and (hard_problem(problem) or not post.approved))
            or binding_of(sha, channel.key, post.title, post.caption, post.trigger, post.origin)
            != post.binding
            or not post.trigger.startswith("noah:")
            or (channel.visibility != "private" and not post.approved)
        ):
            why = problem or (
                "Öffentlicher Post ohne Noahs Freigabe"
                if channel.visibility != "private" and not post.approved
                else "Video oder Text geändert — Bindung ungültig"
            )
            store.mark(post.id, "failed", expect=("planned",), lease=post.lease, error=why)
            report.failed.append(post.id)
            continue
        if not post.approved and (reviewer is not None or require_review):
            verdict = (
                _review(reviewer, post, review_timeout)
                if reviewer is not None
                else "Kein Prüfer erreichbar — bitte selbst freigeben."
            )
            if verdict != "ok":
                store.mark(post.id, "held", expect=("planned",), lease=post.lease, error=verdict[:200])
                report.held.append(post.id)
                continue
        today = clock().astimezone(BERLIN).date()
        # Codex 41.14: ``current()`` = social.yaml as it is NOW (the core's round may run an hour)
        live = current() if current is not None else settings
        if live is None or not live.enabled:  # switched off or unreadable meanwhile: it waits, never fails
            store.release(post.id, post.lease)
            continue
        campaign = campaign_problem(post.platform, post.caption, live, today, post.origin)
        target = live.channels.get(post.channel)
        if (
            not campaign
            and (post.origin or credits_of(post.caption))
            and not (target and target.foreign_clips)
        ):
            campaign = "Fremde Clips nur auf Clip-Kanälen (foreign_clips: true in social.yaml)"
        if campaign:
            store.mark(post.id, "failed", expect=("planned",), lease=post.lease, error=campaign[:200])
            report.failed.append(post.id)
            continue
        if not allowed() or not store.start(post.id, post.lease):
            store.release(post.id, post.lease)
            continue
        try:
            remote = platform.upload(post, video[0], channel, allowed)
        except SocialNotStarted as exc:
            store.mark(post.id, "planned", expect=("uploading",), lease=post.lease, error=str(exc)[:200])
            store.release(post.id, post.lease)
            report.retry.append(post.id)
            continue
        except SocialRejected as exc:
            store.mark(post.id, "failed", expect=("uploading",), lease=post.lease, error=str(exc)[:200])
            report.failed.append(post.id)
            continue
        except Exception as exc:  # noqa: BLE001 — unknown outcome: never re-uploaded, settled by looking
            store.mark(post.id, "uncertain", expect=("uploading",), lease=post.lease, error=str(exc)[:200])
            report.uncertain.append(post.id)
            continue
        # also when a settle gave up on it meanwhile (same lease = this very upload): it IS on the channel
        done = ("uploading", "uncertain", "failed")
        final = "drafted" if post.platform in DRAFT_ONLY else "published"
        store.mark(post.id, final, expect=done, lease=post.lease, remote_id=remote)
        (report.drafted if final == "drafted" else report.published).append(post.id)
    report.stuck = store.overdue(clock() - STUCK_AFTER)  # what is STILL planned after this round
    return report


def _review(reviewer: Callable[[Post], str], post: Post, timeout: float) -> str:
    """ "ok" or the German reason the post waits for Noah. Runs in a thread so a hanging reviewer cannot
    hold the post clock; a late answer is ignored."""
    import threading

    answer: dict[str, str] = {}

    def run() -> None:
        try:
            answer["v"] = str(reviewer(post))
        except Exception:
            answer["v"] = "Reviewer-Fehler — bitte selbst freigeben."

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive() or "v" not in answer:
        return "Reviewer antwortet nicht — bitte selbst freigeben."
    verdict = answer["v"].strip()
    return "ok" if verdict == "ok" else (verdict or "Reviewer bedenklich — bitte selbst freigeben.")


def settle_uploads(
    store: PostStore, settings: SocialSettings, platforms: dict[str, Platform], *, clock: Clock = system_clock
) -> PublishReport:
    """Unclear uploads: found on the platform → published; provably not there after ``SETTLE_WINDOW`` →
    failed with a note for Noah (NEVER uploaded again by Ace); otherwise wait."""
    report = PublishReport()
    for post in store.unsettled():
        channel = settings.channels.get(post.channel)
        platform = platforms.get(post.platform)
        started = from_wire(post.started_at) if post.started_at else clock()
        overdue = clock() - started >= SETTLE_WINDOW
        try:
            if channel is None or platform is None or not platform.connected(channel.id):
                raise SocialTransient("Plattform nicht verbunden")
            found = platform.find(post, channel)
        except Exception as exc:  # noqa: BLE001 — cannot look (30.13: never aborts the round)
            if overdue and store.mark(
                post.id, "failed", expect=("uploading", "uncertain"),
                error=f"Upload unklar, nicht prüfbar ({type(exc).__name__}) — bitte selbst prüfen",
            ):  # fmt: skip
                report.failed.append(post.id)
            continue
        if found:
            if store.mark(post.id, "published", expect=("uploading", "uncertain"), remote_id=found):
                report.published.append(post.id)
            continue
        if overdue and store.mark(
            post.id, "failed", expect=("uploading", "uncertain"),
            error="Upload unklar, nicht auf der Plattform gefunden — bitte prüfen (Ace lädt nie neu hoch)",
        ):  # fmt: skip
            report.failed.append(post.id)
    return report


def settle_server_posts(
    store: PostStore, settings: SocialSettings, platforms: dict[str, Platform], *, clock: Clock = system_clock
) -> PublishReport:
    """On the PC: the video id of a post the core took comes from the platform (its marker), so the numbers
    count it. Unconfirmed a day after it was due → Noah looks, once; the PC keeps looking and never uploads
    it (not found proves nothing, the core's own outcome does not reach the PC). ``finished_at`` is then
    when the PC found it, not the upload."""
    report = PublishReport()
    for post in store.on_server():
        channel = settings.channels.get(post.channel)
        platform = platforms.get(post.platform)
        found = None
        if channel is not None and platform is not None and platform.connected(channel.id):
            with contextlib.suppress(SocialError):
                found = platform.find(post, channel)
        if found:
            if store.mark(post.id, "published", expect=("on_server",), remote_id=found):
                report.published.append(post.id)
        elif (
            post.error is None
            and clock() - from_wire(post.due_at) >= SERVER_WINDOW
            and store.mark(
                post.id,
                "on_server",
                expect=("on_server",),
                error="Der Server hat den Post übernommen, die Veröffentlichung ist bisher nicht"
                " bestätigt — bitte prüfen",
            )  # fmt: skip
        ):
            report.failed.append(post.id)
    return report
