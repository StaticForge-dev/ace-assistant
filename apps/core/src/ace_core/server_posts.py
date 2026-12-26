"""Planned posts go out with the PC off.

* **The PC checks, the core posts exactly that.** Codex may not run here (G2), so the PC reviews a post when
  it plans it, uploads the video to the artifact store and hands the post over (``post.mirror``). There is no
  second review on the core; ``publish_due`` still runs every code check, and the binding (video, text,
  channel, trigger) must hold on this machine too. A post the reviewer doubted is never handed over.
* **Who posts** — the same rule as the briefings (``duties.py``, kind ``post``, key = the post's id): the PC
  asks before it posts. The core takes a post only if nobody has it and no PC has been connected since it was
  due, after ``GRACE``, and only once its platform is connected: without a token on the server it never takes
  one, and the PC posts it when it is back. A post the PC took is cancelled here.
* The video is decrypted into a temporary file only for the round that uploads it. No key on the server, or
  ``social.yaml`` off → no clock at all. Nothing moves while the Not-Aus holds.

What is left, said exactly: a PC that cannot reach the core posts on its own after a short wait; the shared
marker lets the second upload be found, but not prevented. The PC only learns that the core took a post, not
its platform id: it looks the video up by the marker (``social.settle_server_posts``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import shutil
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ace_kernel.clock import from_wire, to_wire
from loguru import logger

from .duties import PC_STATES
from .social import Post, PostStore, SocialSettings, binding_of, publish_due, settle_uploads
from .social_platforms import channel_key

MIRROR, CANCEL = "post.mirror", "post.cancel"
TOKEN = "tiktok.token"
TOKEN_BASE = "TIKTOK_ACCESS_TOKEN__"
TOKEN_MARGIN = timedelta(minutes=15)  # an upload must not start on a token about to expire
TOKEN_MAX_LIFE = timedelta(hours=25)
_TOKEN_TEXT = re.compile(r"[\x21-\x7e]{10,512}")  # printable, no whitespace: never a broken header
KIND = "post"
GRACE = timedelta(minutes=2)
SERVER_NOTE = "(Vom Server — der PC ist aus.)"
_ID = re.compile(r"[0-9a-f]{20}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


class PcTokens:
    """The access tokens the PC handed over, in the core's (encrypted) database. ``get`` stands in for the
    key lookup of ``TikTokDraft``: only a channel's own, unexpired token; everything else → ``fallback``."""

    def __init__(self, db: Any, clock: Callable[[], datetime], fallback: Callable[[str], str | None]) -> None:
        self._db, self._clock, self._fallback = db, clock, fallback
        with db.transaction() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pc_tokens (name TEXT PRIMARY KEY, value TEXT NOT NULL,"
                " until TEXT NOT NULL)"
            )

    def put(self, name: str, value: str, until: datetime) -> None:
        now = self._clock()
        if not name.startswith(TOKEN_BASE) or not _TOKEN_TEXT.fullmatch(value):
            raise ValueError("token")
        if not now + TOKEN_MARGIN < until <= now + TOKEN_MAX_LIFE:  # Codex: never one it would not use
            raise ValueError("until")
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM pc_tokens WHERE until <= ?", (to_wire(now),))  # expired ones never stay
            conn.execute(  # a late, older lease never replaces a newer one (Codex)
                "INSERT INTO pc_tokens (name, value, until) VALUES (?, ?, ?) ON CONFLICT(name) DO UPDATE"
                " SET value = excluded.value, until = excluded.until WHERE excluded.until > pc_tokens.until",
                (name, value, to_wire(until)),
            )

    def get(self, name: str) -> str | None:
        if not name.startswith(TOKEN_BASE):
            return self._fallback(name)
        rows = self._db.query(
            "SELECT value FROM pc_tokens WHERE name = ? AND until > ?",
            (name, to_wire(self._clock() + TOKEN_MARGIN)),
        )
        return rows[0]["value"] if rows else self._fallback(name)


class ServerPosts:
    def __init__(
        self,
        db: Any,
        posts: PostStore,
        settings: SocialSettings,
        platforms: dict[str, Any],
        artifacts: Any,
        duties: Any,
        send: Callable[[str], Awaitable[bool]],
        *,
        killswitch: Any,
        clock: Callable[[], datetime],
        workdir: Path,
        every_s: float = 60.0,
        reload: Callable[[], SocialSettings | None] | None = None,
        policy_ok: Callable[[], bool] = lambda: True,
        tokens: PcTokens | None = None,
    ) -> None:
        self._db = db
        self._tokens = tokens  # the PC's TikTok access tokens (``TOKEN``); None → such a command is dropped
        self._posts = posts
        self._settings = settings
        self._platforms = platforms
        self._artifacts = artifacts
        self._duties = duties
        self._send = send
        self._kill = killswitch
        self._clock = clock
        self._workdir = workdir
        self._every_s = every_s
        self._stop = asyncio.Event()
        self._reload = reload
        #: Codex 30.02 r1: ``social.publish`` in the server's policy.yaml still „auto“ — else the PC decides
        self._policy_ok = policy_ok
        self._off = False
        self._outbox: list[str] = []
        self._told: set[str] = set()  # stuck posts already told (30.05/30.07)
        self._broken = 0  # unreadable handovers since the last round (30.10)

    # --- what the PC hands over ---------------------------------------------------------------------------
    def handle(self) -> int:
        """The PC's ``post.mirror`` / ``post.cancel``, in order. A broken one is used up with a log line."""
        if self._kill.is_set():
            return 0
        rows = self._db.query(
            "SELECT device, envelope_id, payload FROM core_inbox WHERE handled_at IS NULL"
            " AND kind = 'command'"
            " AND json_extract(payload, '$.tool') IN (?, ?, ?) ORDER BY rowid",
            (MIRROR, CANCEL, TOKEN),
        )
        for row in rows:
            if row["device"] in self._duties.devices():
                try:
                    payload = json.loads(row["payload"]) or {}
                    self._apply(str(payload.get("tool")), payload.get("args") or {})
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    logger.warning(f"Post vom PC unlesbar — verworfen ({type(exc).__name__})")
                    self._broken += 1
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE core_inbox SET handled_at = ? WHERE device = ? AND envelope_id = ?",
                    (to_wire(self._clock()), row["device"], row["envelope_id"]),
                )
                # a token never stays in the inbox once handled (it lives on in ``pc_tokens`` until expiry)
                conn.execute(
                    "UPDATE core_inbox SET payload = json_object('tool', ?) WHERE device = ?"
                    " AND envelope_id = ? AND json_extract(payload, '$.tool') = ?",
                    (TOKEN, row["device"], row["envelope_id"], TOKEN),
                )
        return len(rows)

    def _apply(self, tool: str, args: dict[str, Any]) -> None:
        if tool == TOKEN:  # only for a TikTok channel of social.yaml, under its own key
            channel = self._settings.channels.get(str(args.get("channel")))
            try:
                if channel is None or channel.platform != "tiktok" or self._tokens is None:
                    raise ValueError("channel")
                until = from_wire(str(args["until"]))
                self._tokens.put(channel_key("TIKTOK_ACCESS_TOKEN", channel.id), str(args["token"]), until)
            except (KeyError, TypeError, ValueError) as exc:  # no post is lost: the PC posts TikTok itself
                logger.warning(f"TikTok-Zugang vom PC nicht übernommen ({type(exc).__name__})")
            return
        post_id = str(args["id"])
        if not _ID.fullmatch(post_id):
            raise ValueError("id")
        if tool == CANCEL:
            self._posts.cancel(post_id)
            return
        channel = self._settings.channels[str(args["channel"])]
        sha, title, caption, trigger = (str(args[k]) for k in ("artifact_sha", "title", "caption", "trigger"))
        origin = args.get("origin", "")  # a foreign clip's bound source + uploader (Codex 16.03 r3)
        if not isinstance(origin, str) or len(origin) > 1000:
            raise ValueError("origin")
        binding = binding_of(sha, channel.key, title, caption, trigger, origin)
        if not _HEX64.fullmatch(sha) or binding != args["binding"] or not trigger.startswith("noah:"):
            raise ValueError("binding")
        self._posts.adopt(
            post_id=post_id, channel=channel, artifact=str(args["artifact"]), artifact_sha=sha, title=title,
            caption=caption, trigger=trigger, binding=binding, due_at=from_wire(str(args["due_at"])),
            approved=args["approved"] is True, origin=origin,
        )  # fmt: skip

    # --- the round ----------------------------------------------------------------------------------------
    # shortcut: the PC may still post a mirrored post itself while it cannot reach the core (split brain,
    # Codex 41.03) — the shared marker lets each side find the other's upload, it does not prevent one; and
    # a cancel reaches the core only with its next inbox round (41.04). Upgrade: a durable ownership lease
    # the PC must hold before every upload + a cancel outbox with acknowledgement, if a double post shows.
    def _may(self, post: Post) -> bool:
        if self._duties.state(KIND, post.id) in PC_STATES:
            self._posts.cancel(post.id)  # the PC posted it
            return False
        due = from_wire(post.due_at)
        return self._clock() - due >= GRACE and self._duties.take(KIND, post.id, due)

    def _video_of(self, artifact: str) -> tuple[Path, str] | None:
        """The verified clip as a file, and the fingerprint of exactly that file."""
        target = self._workdir / f"{uuid.uuid4().hex}.mp4"
        digest = hashlib.sha256()
        try:
            with target.open("xb") as fh:
                for chunk in self._artifacts.chunks(artifact):
                    digest.update(chunk)
                    fh.write(chunk)
        except Exception as exc:  # noqa: BLE001 — no video: the binding fails, the post is marked failed
            logger.warning(f"Clip für den Post nicht lesbar ({type(exc).__name__})")
            target.unlink(missing_ok=True)
            return None
        with target.open(
            "rb"
        ) as fh:  # Codex 41.11: the suffix (→ upload MIME type) from the bytes themselves
            head = fh.read(12)
        if head.startswith(b"\x1a\x45\xdf\xa3"):
            target = target.rename(target.with_suffix(".webm"))
        elif head[4:8] == b"ftyp" and head[8:10] == b"qt":
            target = target.rename(target.with_suffix(".mov"))
        return target, digest.hexdigest()

    def _round(self) -> list[str]:
        """→ the messages for Noah. Temporary clips never outlive the round."""
        if self._off:
            return []  # posting switched off (social.yaml, policy, or a broken file): nothing goes out
        shutil.rmtree(self._workdir, ignore_errors=True)  # a crash may have left one
        self._workdir.mkdir(parents=True, mode=0o700, exist_ok=True)
        allowed = lambda: not self._kill.is_set() and self._still_on()  # noqa: E731
        try:
            settled = settle_uploads(self._posts, self._settings, self._platforms, clock=self._clock)
            report = publish_due(
                self._posts, self._settings, self._platforms, self._video_of, allowed=allowed,
                owner="core", may=self._may, current=self._reload, clock=self._clock,
            )  # fmt: skip
        finally:
            shutil.rmtree(self._workdir, ignore_errors=True)
        online = report.published + report.drafted + settled.published
        for post_id in online:
            self._duties.finish(KIND, post_id, "sent")
            post = self._posts.get(post_id)
            if post is not None:
                self._artifacts.mark_posted(post.artifact)
        trouble = report.failed + settled.failed
        for post_id in trouble:
            self._duties.finish(KIND, post_id, "missed")
        stuck = []
        for post_id in report.stuck:
            if self._duties.state(KIND, post_id) in PC_STATES:
                self._posts.cancel(post_id)  # the PC posted it: nothing waits here
            elif post_id not in self._told:
                self._told.add(post_id)
                stuck.append(post_id)
        messages = []
        if len(report.published) + len(settled.published):
            messages.append("Ein geplanter Clip ist online.")
        if report.drafted:  # Codex 30.11: a TikTok draft is NOT online yet
            # Codex 41.07: TikTok took the bytes — its processing is not confirmed (no status poll yet)
            messages.append(
                "TikTok hat einen Entwurf angenommen — er landet in deiner TikTok-Inbox, sobald TikTok ihn"
                " verarbeitet hat; bitte dort veröffentlichen."
            )
        if trouble or report.uncertain:
            messages.append("Ein Post braucht deinen Blick, sobald der PC an ist.")
        if stuck:
            messages.append(
                "Ein geplanter Post hängt seit über einer Stunde (Plattform nicht verbunden oder Anmeldung "
                "abgelehnt) — Details im Content-Fenster, sobald der PC an ist."
            )
        return messages

    def _still_on(self) -> bool:
        """Codex 41.14: right before EACH upload — Noah may have switched posting off (social.yaml) or set
        the policy to ask while an earlier upload of this round ran an hour. Unreadable = off (fail-closed).
        The creator list/campaigns of NOW are checked in ``publish_due`` (``current=self._reload``)."""
        try:
            fresh = self._reload() if self._reload is not None else self._settings
            return fresh is not None and fresh.enabled and bool(self._policy_ok())
        except Exception:  # noqa: BLE001
            return False

    async def tick(self) -> None:
        if self._kill.is_set():
            return
        fresh = self._reload() if self._reload is not None else self._settings
        if fresh is not None:
            self._settings = fresh
        try:
            policy_ok = self._policy_ok()
        except Exception:  # noqa: BLE001 — unreadable policy: nothing goes out (fail-closed)
            policy_ok = False
        self._off = fresh is None or not fresh.enabled or not policy_ok
        await asyncio.to_thread(self.handle)
        if self._broken:  # Codex 30.10: the core cannot take it — the PC posts it itself once it is on
            self._broken = 0
            self._outbox.append(
                "Ein Post vom PC kam hier unlesbar an — der PC postet ihn selbst, sobald er an ist."
            )
        self._outbox += await asyncio.to_thread(self._round)
        waiting, self._outbox = self._outbox, []
        for text in waiting:
            try:
                sent = await self._send(f"{text}\n\n{SERVER_NOTE}")
            except Exception:  # noqa: BLE001 — told next round
                sent = False
            if not sent:
                self._outbox.append(text)
        del self._outbox[:-20]  # bounded: a dead channel never grows it for ever

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — a broken round never ends the clock
                logger.warning(f"Post-Runde auf dem Server gestört ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._every_s)

    def stop(self) -> None:
        self._stop.set()
