"""Noah 14.12.: TikTok with the PC off — the PC hands the core only the access token, never the login."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from ace_core.server_posts import TOKEN, PcTokens
from ace_core.social_platforms import TikTokTokens
from ace_kernel.clock import to_wire

from .test_server_posts import NOW, SETTINGS, World

TT = replace(SETTINGS.channels["yt-main"], id="tt-main", platform="tiktok", account_id="")
TT_SETTINGS = replace(SETTINGS, channels={**SETTINGS.channels, "tt-main": TT})


def world(tmp_path: Path) -> tuple[World, PcTokens]:
    w = World(tmp_path)
    tokens = PcTokens(w.db, w.clock, lambda name: None)
    w.posts._settings = TT_SETTINGS
    w.posts._tokens = tokens
    return w, tokens


def test_the_core_keeps_a_handed_token_until_shortly_before_it_expires(tmp_path: Path) -> None:
    w, tokens = world(tmp_path)
    w.clock.now = NOW
    day = to_wire(NOW + timedelta(hours=24))
    w.message(TOKEN, {"channel": "tt-main", "token": "act.abc123!x", "until": day})
    assert tokens.get("TIKTOK_ACCESS_TOKEN__TT_MAIN") == "act.abc123!x"
    late = {"channel": "tt-main", "token": "act.older!x", "until": to_wire(NOW + timedelta(hours=2))}
    w.message(TOKEN, late)  # an older lease arriving late never replaces the newer one
    w.message(TOKEN, {**late, "until": to_wire(NOW + timedelta(minutes=10))})  # inside the margin: refused
    assert tokens.get("TIKTOK_ACCESS_TOKEN__TT_MAIN") == "act.abc123!x"
    w.clock.now = NOW + timedelta(hours=23, minutes=50)  # inside the margin: not started any more
    assert tokens.get("TIKTOK_ACCESS_TOKEN__TT_MAIN") is None
    # the inbox keeps no copy of the token once handled
    assert "act.abc123" not in json.dumps([dict(r) for r in w.db.query("SELECT payload FROM core_inbox")])
    assert not w.sent


def test_a_bad_token_message_changes_nothing(tmp_path: Path) -> None:
    w, tokens = world(tmp_path)
    w.clock.now = NOW
    good = {"channel": "tt-main", "token": "act.abc123!x", "until": to_wire(NOW + timedelta(hours=24))}
    for bad in (
        {**good, "channel": "yt-main"},  # not a TikTok channel
        {**good, "channel": "fremd"},
        {**good, "token": "with space in it"},
        {**good, "until": to_wire(NOW + timedelta(days=3))},  # longer than TikTok ever gives
        {**good, "until": to_wire(NOW - timedelta(minutes=1))},
        {"channel": "tt-main"},
    ):
        w.message(TOKEN, bad)
    assert tokens.get("TIKTOK_ACCESS_TOKEN__TT_MAIN") is None and not w.sent
    assert tokens.get("TIKTOK_ACCESS_TOKEN__YT_MAIN") is None


def test_other_keys_pass_through_to_the_servers_own(tmp_path: Path) -> None:
    w = World(tmp_path)
    t = PcTokens(w.db, w.clock, lambda name: f"own:{name}")
    assert t.get("YOUTUBE_CLIENT_ID") == "own:YOUTUBE_CLIENT_ID"
    assert t.get("TIKTOK_ACCESS_TOKEN__TT_MAIN") == "own:TIKTOK_ACCESS_TOKEN__TT_MAIN"


def test_the_lease_is_the_renewed_token_of_the_channels_login() -> None:
    keys = {"TIKTOK_CLIENT_KEY": "k", "TIKTOK_CLIENT_SECRET": "s", "TIKTOK_REFRESH_TOKEN": "r1",
            "TIKTOK_REFRESH_TOKEN__TT_CLIPS": "c1"}  # fmt: skip
    calls: list[str] = []

    def request(method: str, url: str, body: bytes, headers: dict[str, str], timeout: float) -> Any:
        calls.append(body.decode())
        refresh = "r1" if "refresh_token=r1" in body.decode() else "c1"
        return 200, {}, json.dumps({"access_token": f"act.{refresh}", "expires_in": 86400,
                                    "refresh_token": refresh}).encode()  # fmt: skip

    tokens = TikTokTokens(keys.get, request=request, clock=lambda: NOW)
    assert tokens.lease("tt-main") == ("act.r1", NOW + timedelta(seconds=86400))  # plain login, as the draft
    assert tokens.lease("tt-clips") == ("act.c1", NOW + timedelta(seconds=86400))  # its own login
    assert tokens.lease("tt-main") is not None and len(calls) == 2  # cached: no second renewal
    fixed = TikTokTokens({"TIKTOK_ACCESS_TOKEN": "fixed"}.get, request=request, clock=lambda: NOW)
    assert fixed.lease("tt-main") is None  # no known expiry: never handed over
