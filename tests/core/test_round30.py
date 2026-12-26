"""Codex round 30 (social posting, M6d): no starving queue, nothing stuck or unsettled quietly, a draft is no
post, Noah's social.yaml counts at once, a lost Telegram message is sent again."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.server_posts import MIRROR
from ace_core.social import (
    SETTLE_WINDOW,
    STUCK_AFTER,
    Channel,
    PublishReport,
    SocialTransient,
    publish_due,
    settle_uploads,
)
from ace_core.social_platforms import YouTube

from .test_server_posts import NOW, POST_ID, SETTINGS, World, mirrored


def test_posts_that_cannot_go_never_block_a_ready_one(tmp_path: Path) -> None:  # 30.06
    w = World(tmp_path)
    tt = replace(SETTINGS.channels["yt-main"], id="tt-main", platform="tiktok")
    for n in range(6):  # six earlier TikTok posts, TikTok not connected
        w.store.adopt(
            post_id=f"{n:020d}", channel=tt, artifact="a", artifact_sha="0" * 64, title="t", caption="c",
            trigger="noah:x", binding=f"b{n}", due_at=NOW - timedelta(minutes=30 - n), approved=False,
        )  # fmt: skip
    w.message(MIRROR, mirrored())
    w.tick()
    assert w.state() == "published"


def test_a_post_that_hangs_is_told_once(tmp_path: Path) -> None:  # 30.05 / 30.07
    w = World(tmp_path)
    w.platform.online = False  # e.g. Instagram not built, or the login revoked
    w.message(MIRROR, mirrored())
    w.tick(STUCK_AFTER + timedelta(minutes=5))
    w.tick(STUCK_AFTER + timedelta(minutes=6))
    assert sum("hängt seit über einer Stunde" in s for s in w.sent) == 1 and w.state() == "planned"


def test_a_lost_message_is_sent_again(tmp_path: Path) -> None:  # 30.09
    w = World(tmp_path)
    answers = [False, True]

    async def flaky(text: str) -> bool:
        w.sent.append(text)
        return answers.pop(0) if answers else True

    w.posts._send = flaky
    w.message(MIRROR, mirrored())
    w.tick()
    w.tick(timedelta(minutes=4))
    assert [s for s in w.sent if "online" in s] == [w.sent[0], w.sent[1]]
    assert w.posts._outbox == []


def test_a_broken_handover_is_told(tmp_path: Path) -> None:  # 30.10
    w = World(tmp_path)
    w.message(MIRROR, mirrored(channel="gibt-es-nicht"))
    w.tick()
    assert any("unlesbar" in s for s in w.sent)


def test_social_off_on_the_server_posts_nothing(tmp_path: Path) -> None:  # 30.02 / 30.03
    w = World(tmp_path)
    w.posts._reload = lambda: replace(SETTINGS, enabled=False)
    w.message(MIRROR, mirrored())
    w.tick()
    assert w.platform.uploads == [] and w.state() == "planned"
    w.posts._reload = lambda: None  # a broken file: nothing either
    w.tick(timedelta(minutes=4))
    assert w.platform.uploads == []


def test_an_unsettled_upload_that_cannot_be_looked_up_reaches_noah(tmp_path: Path) -> None:  # 30.08
    w = World(tmp_path)

    def broken_find(post: Any, channel: Any) -> str | None:
        raise SocialTransient("kaputt")

    w.platform.find = broken_find  # type: ignore[method-assign]
    w.message(MIRROR, mirrored())
    w.store.mark(POST_ID, "uncertain", expect=("planned",))
    with w.db.transaction() as conn:
        conn.execute("UPDATE social_posts SET started_at=? WHERE id=?", ("2026-11-01T18:00:00.000Z", POST_ID))
    w.clock.now = NOW + timedelta(minutes=30)
    assert settle_uploads(w.store, SETTINGS, {"youtube": w.platform}, clock=w.clock).failed == []
    w.clock.now = NOW + SETTLE_WINDOW + timedelta(minutes=1)
    assert settle_uploads(w.store, SETTINGS, {"youtube": w.platform}, clock=w.clock).failed == [POST_ID]


def test_a_google_login_without_a_channel_never_crashes_the_round() -> None:  # 30.13
    def request(method: str, url: str, body: Any, headers: dict[str, str], timeout: float) -> Any:
        if "oauth2" in url:
            return 200, {}, b'{"access_token": "t", "expires_in": 3600}'
        return 200, {}, b'{"items": []}'

    yt = YouTube(lambda name: "x", request=request)
    with pytest.raises(SocialTransient):
        yt.find(object(), Channel("yt-main", "youtube", "L", "private", "UCnoah123456"))  # type: ignore[arg-type]


def test_a_draft_is_not_called_online(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # 30.11
    from ace_core import server_posts

    w = World(tmp_path)
    monkeypatch.setattr(server_posts, "publish_due", lambda *a, **k: PublishReport(drafted=["x"]))
    w.tick()
    assert any("TikTok-Inbox" in s for s in w.sent) and not any("online" in s for s in w.sent)


def test_publish_due_reports_only_what_is_still_planned(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.message(MIRROR, mirrored())
    w.clock.now = NOW + STUCK_AFTER + timedelta(hours=1)
    w.workdir.mkdir(parents=True)  # the round makes it; here publish_due runs alone
    report = publish_due(
        w.store, SETTINGS, {"youtube": w.platform}, w.posts._video_of, allowed=lambda: True, clock=w.clock,
    )  # fmt: skip
    assert report.published == [POST_ID] and report.stuck == []


def test_policy_ask_on_the_server_posts_nothing(tmp_path: Path) -> None:  # 30.02 r1
    w = World(tmp_path)
    w.posts._policy_ok = lambda: False
    w.message(MIRROR, mirrored())
    w.tick()
    assert w.platform.uploads == [] and w.state() == "planned"


def test_a_channel_noah_just_added_is_known_to_its_first_mirror(tmp_path: Path) -> None:  # r1
    w = World(tmp_path)
    w.posts._settings = replace(SETTINGS, channels={})
    w.posts._reload = lambda: SETTINGS
    with w.db.transaction() as conn:
        conn.execute(
            "INSERT INTO core_inbox VALUES ('pc', 'e0', 'command', ?, NULL)",
            (json.dumps({"tool": MIRROR, "args": mirrored()}),),
        )
    w.tick()
    assert w.state() == "published"


def test_posts_that_keep_failing_rotate_behind_the_others(tmp_path: Path) -> None:  # 30.06 r2
    w = World(tmp_path)
    for n in range(6):  # six earlier YouTube posts, all tried before and still waiting
        w.store.adopt(
            post_id=f"{n:020d}", channel=SETTINGS.channels["yt-main"], artifact="a", artifact_sha="0" * 64,
            title="t", caption="c", trigger="noah:x", binding=f"b{n}", due_at=NOW - timedelta(minutes=30 - n),
            approved=False,
        )  # fmt: skip
    with w.db.transaction() as conn:
        conn.execute("UPDATE social_posts SET started_at=?", ("2026-11-01T17:59:00.000Z",))
    w.message(MIRROR, mirrored())
    w.clock.now = NOW + timedelta(minutes=3)
    with w.db.transaction() as conn:
        conn.execute("UPDATE social_posts SET started_at=? WHERE id=?", ("2026-11-01T17:30:00.000Z", POST_ID))
    claimed = [p.id for p in w.store.claim_due("core", ["youtube"])]
    assert claimed[0] == POST_ID  # tried longest ago: first in line


def test_the_server_reads_the_repo_policy_as_auto(tmp_path: Path) -> None:
    """14.12.: ``{repo}`` in policy.yaml made the server's check raise → read as „off“ → it never posted."""
    from ace_core.serve import publish_auto

    assert publish_auto(Path(__file__).resolve().parents[2] / "config") is True
    (tmp_path / "policy.yaml").write_text(
        (Path(__file__).resolve().parents[2] / "config" / "policy.yaml")
        .read_text("utf-8")
        .replace("social.publish: auto", "social.publish: ask"),
        "utf-8",
    )
    assert publish_auto(tmp_path) is False
