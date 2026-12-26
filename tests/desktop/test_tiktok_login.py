"""TikTok login (``ace tiktok login``) and the 24-h token renewal — TikTok itself is faked."""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ace_core.social import SocialTransient
from ace_core.social_platforms import TikTokTokens
from ace_desktop import tiktok_login

KEYS = {"TIKTOK_CLIENT_KEY": "ck", "TIKTOK_CLIENT_SECRET": "cs", "TIKTOK_REFRESH_TOKEN": "r1"}


def _answer(payload: dict[str, Any], status: int = 200) -> Any:
    sent: list[dict[str, str]] = []

    def request(method: str, url: str, body: Any, headers: dict[str, str], timeout: float) -> Any:
        sent.append(dict(urllib.parse.parse_qsl(body.decode("ascii"))))
        return status, {}, json.dumps(payload).encode()

    request.sent = sent  # type: ignore[attr-defined]
    return request


def test_the_access_token_is_renewed_and_kept_for_its_lifetime() -> None:
    now = [datetime(2026, 11, 4, tzinfo=UTC)]
    request = _answer({"access_token": "a1", "expires_in": 86400, "refresh_token": "r1"})
    tokens = TikTokTokens(KEYS.get, request=request, clock=lambda: now[0])
    assert tokens.get("TIKTOK_ACCESS_TOKEN") == "a1" and tokens.get("TIKTOK_ACCESS_TOKEN") == "a1"
    assert len(request.sent) == 1 and request.sent[0]["grant_type"] == "refresh_token"
    now[0] += timedelta(hours=24)
    tokens.get("TIKTOK_ACCESS_TOKEN")
    assert len(request.sent) == 2  # expired: renewed again


def test_a_rotated_refresh_token_is_stored_at_once() -> None:
    stored: dict[str, str] = {}
    request = _answer({"access_token": "a1", "expires_in": 86400, "refresh_token": "r2"})
    TikTokTokens(KEYS.get, stored.__setitem__, request=request).get("TIKTOK_ACCESS_TOKEN")
    assert stored == {"TIKTOK_REFRESH_TOKEN": "r2"}


def test_a_failed_renewal_reads_as_not_connected_never_a_stale_token() -> None:
    tokens = TikTokTokens(KEYS.get, request=_answer({"error": "invalid_grant"}, status=400))
    assert tokens.get("TIKTOK_ACCESS_TOKEN") is None
    without_store = TikTokTokens(
        KEYS.get, request=_answer({"access_token": "a", "expires_in": 1, "refresh_token": "r2"})
    )
    try:
        without_store._access()  # noqa: SLF001 — a rotation that cannot be kept is an error, not silence
    except SocialTransient:
        pass
    else:
        raise AssertionError("rotation without a store must fail")


def test_other_names_and_the_old_fixed_token_pass_through() -> None:
    legacy = {"TIKTOK_ACCESS_TOKEN": "fixed"}
    assert TikTokTokens(legacy.get).get("TIKTOK_ACCESS_TOKEN") == "fixed"  # no login keys: unchanged
    assert TikTokTokens(KEYS.get).get("TIKTOK_CLIENT_KEY") == "ck"


def test_pkce_challenge_is_hex_as_tiktok_desktop_requires() -> None:
    verifier, challenge = tiktok_login.pkce_pair()
    assert 43 <= len(verifier) <= 128 and challenge == hashlib.sha256(verifier.encode()).hexdigest()
    query = dict(
        urllib.parse.parse_qsl(urllib.parse.urlsplit(tiktok_login.auth_url("ck", "st", challenge)).query)
    )
    assert query["redirect_uri"] == "http://localhost:8793/callback"  # exactly the registered one
    assert query["scope"] == "user.info.basic,user.info.stats,video.list,video.upload"
    assert query["code_challenge_method"] == "S256" and query["state"] == "st"


def test_login_stores_only_the_verified_refresh_token(tmp_path: Path) -> None:
    vault: dict[str, str] = {}
    said: list[str] = []
    request = _answer({"refresh_token": "r9", "open_id": "oid-1", "access_token": "a"})

    def browser(url: str) -> bool:
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
        callback = f"http://127.0.0.1:8793/callback?code=c0de&state={state}"
        threading.Timer(0.2, lambda: urllib.request.urlopen(callback, timeout=5).read()).start()
        return True

    code = tiktok_login.login(keys_get=KEYS.get, store=vault.__setitem__, read_back=vault.get,
                              open_browser=browser, request=request, timeout_s=10,
                              say=said.append)  # fmt: skip
    assert code == 0 and vault == {"TIKTOK_REFRESH_TOKEN": "r9"}
    assert request.sent[0]["code"] == "c0de" and request.sent[0]["grant_type"] == "authorization_code"
    assert "code_verifier" in request.sent[0] and any('"oid-1"' in line for line in said)
    assert not any("r9" in line for line in said)  # the token is never shown


def test_login_without_app_keys_starts_nothing() -> None:
    said: list[str] = []
    assert tiktok_login.login(keys_get={}.get, open_browser=lambda url: (_ for _ in ()).throw(AssertionError),
                              say=said.append) == 1  # fmt: skip
    assert "TIKTOK_CLIENT_KEY" in said[0]


def test_a_vault_failure_on_rotation_reads_as_not_connected() -> None:
    def broken(name: str, value: str) -> None:
        raise OSError("backend says r2")  # its text could echo the token

    request = _answer({"access_token": "a1", "expires_in": 86400, "refresh_token": "r2"})
    assert TikTokTokens(KEYS.get, broken, request=request).get("TIKTOK_ACCESS_TOKEN") is None
    # stored but not read back (a backend that „succeeds“ without keeping it): also no token
    assert TikTokTokens(KEYS.get, lambda n, v: None, request=request).get("TIKTOK_ACCESS_TOKEN") is None


def test_a_new_login_drops_the_cached_token() -> None:
    vault = dict(KEYS)
    request = _answer({"access_token": "a1", "expires_in": 86400, "refresh_token": "r1"})
    tokens = TikTokTokens(vault.get, request=request)
    tokens.get("TIKTOK_ACCESS_TOKEN")
    vault["TIKTOK_REFRESH_TOKEN"] = "r-new-account"  # `ace tiktok login` with another account
    request2 = _answer({"access_token": "a2", "expires_in": 86400, "refresh_token": "r-new-account"})
    tokens._request = request2  # noqa: SLF001
    assert tokens.get("TIKTOK_ACCESS_TOKEN") == "a2" and len(request.sent) == 1


def test_a_login_during_a_renewal_is_never_overwritten() -> None:
    vault = dict(KEYS)
    stored: dict[str, str] = {}

    def request(method: str, url: str, body: Any, headers: dict[str, str], timeout: float) -> Any:
        vault["TIKTOK_REFRESH_TOKEN"] = "r-login"  # `ace tiktok login` finished while TikTok answered
        return (
            200,
            {},
            json.dumps({"access_token": "a", "expires_in": 86400, "refresh_token": "r1-rot"}).encode(),
        )

    assert TikTokTokens(vault.get, stored.__setitem__, request=request).get("TIKTOK_ACCESS_TOKEN") is None
    assert stored == {} and vault["TIKTOK_REFRESH_TOKEN"] == "r-login"
