"""`ace youtube login` — loopback OAuth with PKCE; the refresh token only ever reaches the vault (PLAN §16).

The callback goes to the real loopback server on 127.0.0.1; Google is faked (no network).
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from ace_core.social import load_social_settings
from ace_desktop import cli, keys, youtube_login
from ace_desktop.youtube_login import SCOPES, login, yaml_snippet

# test values only, never real keys
CLIENT_ID = "1234-fakeclient.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-fake-secret-abcdef"
REFRESH = "1//fake-refresh-token-0123456789abcdefghijklmnop"
ACCESS = "ya29.fake-access-token-0123456789abcdefghijklmnop"
CODE = "4/fake-auth-code-0123456789abcdef"
CHANNEL = "UC" + "a" * 22

_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get(url: str) -> tuple[int, str]:
    try:
        with _direct.open(url, timeout=5) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except OSError:  # URLError or reset: the server is gone
        return 0, ""


class Browser:
    """Plays Google's redirect: calls the loopback address with whatever query the test wants.

    ``drip`` first opens a connection that sends half a request line and then stays silent.
    """

    def __init__(self, *queries: dict[str, str] | str, drip: bool = False) -> None:
        self.queries = queries
        self.drip = drip
        self.url = ""
        self.statuses: list[int] = []
        self.pages: list[str] = []
        self.thread: threading.Thread | None = None
        self.slow: socket.socket | None = None

    def __call__(self, url: str) -> bool:
        self.url = url
        params = self.params
        redirect = params["redirect_uri"]
        if self.drip:
            port = urllib.parse.urlsplit(redirect).port
            self.slow = socket.create_connection(("127.0.0.1", port or 0), timeout=5)
            self.slow.sendall(b"GET /?state=")

        def visit() -> None:
            for query in self.queries:
                if isinstance(query, str):  # a raw path such as "favicon.ico" or "?code=…"
                    status, page = _get(redirect + query)
                else:
                    values = {"state": params["state"], "code": CODE} | query
                    status, page = _get(redirect + "?" + urllib.parse.urlencode(values))
                self.statuses.append(status)
                self.pages.append(page)

        self.thread = threading.Thread(target=visit, daemon=True)
        self.thread.start()
        return True

    @property
    def params(self) -> dict[str, str]:
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.url).query).items()}


class Google:
    def __init__(
        self, token_status: int = 200, token: dict[str, Any] | None = None, channels: bytes | None = None
    ) -> None:
        self.token_status = token_status
        self.token = (
            token
            if token is not None
            else {
                "access_token": ACCESS,
                "refresh_token": REFRESH,
                "expires_in": 3599,
                "scope": " ".join(SCOPES),
                "token_type": "Bearer",
            }
        )
        items = [{"id": CHANNEL, "snippet": {"title": 'Noah "Trading"'}}]
        self.channels = channels if channels is not None else json.dumps({"items": items}).encode()
        self.calls: list[tuple[str, str, bytes | None, dict[str, str]]] = []

    def __call__(
        self, method: str, url: str, body: Any, headers: dict[str, str], timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        self.calls.append((method, url, body, headers))
        if url == youtube_login.TOKEN_URL:
            return self.token_status, {}, json.dumps(self.token).encode()
        if url.startswith("https://www.googleapis.com/youtube/v3/channels"):
            assert headers["Authorization"] == f"Bearer {ACCESS}"
            return 200, {}, self.channels
        raise AssertionError(url)

    def token_forms(self) -> list[dict[str, str]]:
        bodies = [b for _m, u, b, _h in self.calls if u == youtube_login.TOKEN_URL]
        return [{k: v[0] for k, v in urllib.parse.parse_qs(b.decode()).items()} for b in bodies]


class Vault:
    def __init__(self, broken: bool = False, forgetful: bool = False) -> None:
        self.data: dict[str, str] = {}
        self.broken = broken
        self.forgetful = forgetful

    def set(self, name: str, value: str) -> None:
        if self.broken:
            raise RuntimeError(f"Tresor kaputt: {value}")  # an error that would echo the value
        self.data[name] = value

    def get(self, name: str) -> str | None:
        if self.forgetful:
            raise RuntimeError(f"Lesen kaputt: {self.data.get(name)}")
        return self.data.get(name)


def run(
    browser: Browser,
    google: Google,
    vault: Vault,
    *,
    have: tuple[str, ...] = ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET"),
    shadowed: Any = None,
    **kwargs: Any,
) -> tuple[int, str]:
    known = {"YOUTUBE_CLIENT_ID": CLIENT_ID, "YOUTUBE_CLIENT_SECRET": CLIENT_SECRET}
    lines: list[str] = []
    code = login(
        keys_get=lambda name: known[name] if name in have else None,
        store=vault.set,
        read_back=vault.get,
        open_browser=browser,
        request=google,
        shadowed=shadowed or (lambda _name: []),
        say=lines.append,
        **kwargs,
    )
    if browser.thread:
        browser.thread.join(5)
    if browser.slow:
        browser.slow.close()
    return code, "\n".join(lines)


def assert_no_secrets(text: str) -> None:
    for secret in (REFRESH, ACCESS, CODE, CLIENT_SECRET):
        assert secret not in text


def test_consent_stores_the_refresh_token_in_the_vault_and_prints_only_the_channel(
    capsys: pytest.CaptureFixture[str],
) -> None:
    browser, google, vault = Browser({}), Google(), Vault()
    code, out = run(browser, google, vault)
    assert code == 0
    assert vault.data == {"YOUTUBE_REFRESH_TOKEN": REFRESH}
    assert browser.statuses == [200]
    assert CHANNEL in out and "account_id: " + CHANNEL in out
    assert_no_secrets(out)
    captured = capsys.readouterr()
    assert_no_secrets(captured.out + captured.err)  # the server logs nothing (request line has the code)
    # the page wipes code + state from the address bar and claims nothing before the terminal knows
    assert 'history.replaceState(null, "", "/")' in browser.pages[0]
    assert "Terminal" in browser.pages[0] and "verbunden" not in browser.pages[0]
    # the auth request: offline + consent, all scopes, PKCE S256 that matches the verifier sent later
    params = browser.params
    assert params["access_type"] == "offline" and params["prompt"] == "consent"
    assert params["scope"].split() == list(SCOPES)
    assert params["code_challenge_method"] == "S256"
    assert params["redirect_uri"].startswith("http://127.0.0.1:")
    (form,) = google.token_forms()
    assert form["grant_type"] == "authorization_code" and form["code"] == CODE
    assert form["redirect_uri"] == params["redirect_uri"]
    digest = hashlib.sha256(form["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == params["code_challenge"]


def test_wrong_or_missing_state_is_refused_and_changes_nothing() -> None:
    forged, no_state = {"state": "forged", "code": "4/forged-code"}, "?code=4/no-state-code"
    browser, google, vault = Browser(forged, no_state, {}), Google(), Vault()
    code, _out = run(browser, google, vault)
    assert code == 0
    assert browser.statuses == [400, 400, 200]
    assert [f["code"] for f in google.token_forms()] == [CODE]  # only the real callback was exchanged


def test_a_wrong_state_alone_never_gets_exchanged() -> None:
    browser, google, vault = Browser({"state": "forged"}), Google(), Vault()
    code, out = run(browser, google, vault, timeout_s=0.5)
    assert code == 1 and "Keine Antwort" in out
    assert google.calls == [] and vault.data == {}


def test_other_paths_are_ignored_and_only_one_callback_is_accepted() -> None:
    browser, google, vault = Browser("favicon.ico", {}, {"code": "4/second-code"}), Google(), Vault()
    code, _out = run(browser, google, vault)
    assert code == 0
    assert browser.statuses[:2] == [404, 200]
    assert len(browser.statuses) == 3 and browser.statuses[2] != 200  # refused or gone after the first
    assert [f["code"] for f in google.token_forms()] == [CODE]


def test_a_dripping_client_holds_back_neither_the_callback_nor_the_deadline() -> None:
    browser, google, vault = Browser({}, drip=True), Google(), Vault()
    code, _out = run(browser, google, vault)
    assert code == 0 and vault.data == {"YOUTUBE_REFRESH_TOKEN": REFRESH}
    started = time.monotonic()
    code, out = run(Browser(drip=True), Google(), Vault(), timeout_s=0.5)
    assert code == 1 and "Keine Antwort" in out
    assert time.monotonic() - started < 3


def test_missing_client_id_or_secret_names_what_to_do_and_opens_nothing() -> None:
    browser, google, vault = Browser({}), Google(), Vault()
    code, out = run(browser, google, vault, have=("YOUTUBE_CLIENT_ID",))
    assert code == 1
    assert "YOUTUBE_CLIENT_SECRET" in out and "keys import" in out
    assert browser.url == "" and google.calls == [] and vault.data == {}


def test_no_answer_in_time_ends_with_a_german_message() -> None:
    browser, google, vault = Browser(), Google(), Vault()
    code, out = run(browser, google, vault, timeout_s=0.3)
    assert code == 1
    assert "Keine Antwort" in out and "nichts gespeichert" in out
    assert google.calls == [] and vault.data == {}


def test_declined_consent_stores_nothing() -> None:
    browser, google, vault = Browser({"error": "access_denied", "code": ""}), Google(), Vault()
    code, out = run(browser, google, vault)
    assert code == 1 and "abgelehnt" in out
    assert google.calls == [] and vault.data == {}


def test_unticked_scopes_store_nothing() -> None:
    token = Google().token | {"scope": SCOPES[1]}
    browser, google, vault = Browser({}), Google(token=token), Vault()
    code, out = run(browser, google, vault)
    assert code == 1
    assert "youtube.upload" in out and "yt-analytics.readonly" in out
    assert vault.data == {}
    assert_no_secrets(out)


def test_a_google_refusal_shows_only_its_error_code() -> None:
    token = {"error": "invalid_grant", "error_description": f"bad {CODE} {REFRESH}"}
    browser, google, vault = Browser({}), Google(token_status=400, token=token), Vault()
    code, out = run(browser, google, vault)
    assert code == 1 and "invalid_grant" in out
    assert vault.data == {}
    assert_no_secrets(out)


@pytest.mark.parametrize("vault", [Vault(broken=True), Vault(forgetful=True)])
def test_an_unverified_vault_write_fails_and_never_echoes_the_token(vault: Vault) -> None:
    code, out = run(Browser({}), Google(), vault)
    assert code == 1 and "nicht bestätigt gespeichert" in out
    assert_no_secrets(out)


def test_only_the_read_back_decides_even_if_the_store_raised_after_writing() -> None:
    class LateError(Vault):
        def set(self, name: str, value: str) -> None:
            self.data[name] = value
            raise RuntimeError(f"danach kaputt: {value}")

    vault = LateError()
    code, out = run(Browser({}), Google(), vault)
    assert code == 0 and vault.data == {"YOUTUBE_REFRESH_TOKEN": REFRESH}
    assert_no_secrets(out)


def test_malformed_requests_get_a_fixed_page_that_echoes_nothing() -> None:
    answers: list[bytes] = []

    def browser(url: str) -> bool:
        redirect = urllib.parse.urlsplit(
            dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["redirect_uri"]
        )
        for raw in (
            f"GARBAGE /?code={CODE}\r\n\r\n".encode(),
            f"POST /?code={CODE} HTTP/1.1\r\n\r\n".encode(),
        ):
            with socket.create_connection(("127.0.0.1", redirect.port or 0), timeout=5) as conn:
                conn.sendall(raw)
                answer = b""
                while chunk := conn.recv(65536):  # the server closes after the error page
                    answer += chunk
                answers.append(answer)
        return True

    lines: list[str] = []
    login(keys_get=lambda name: "x-" + name, open_browser=browser, timeout_s=0.3, say=lines.append)
    assert len(answers) == 2
    for answer in answers:
        assert CODE.encode() not in answer and b"history.replaceState" in answer
        assert b"Cache-Control: no-store" in answer


def test_a_broken_output_never_raises() -> None:
    def say(_text: str) -> None:
        raise RuntimeError(f"Konsole kaputt {REFRESH}")

    assert login(keys_get=lambda name: None, say=say) == 1


@pytest.mark.parametrize(
    "answer",
    [b"not json", b"[]", b'{"items": "x"}', b'{"items": [1, {"id": 5}]}', b'{"items": [{"id": "UCshort"}]}'],
)
def test_a_broken_channel_answer_keeps_the_stored_token_and_asks_for_the_id(answer: bytes) -> None:
    browser, google, vault = Browser({}), Google(channels=answer), Vault()
    code, out = run(browser, google, vault)
    assert code == 0 and vault.data == {"YOUTUBE_REFRESH_TOKEN": REFRESH}
    assert "account_advanced" in out


def test_a_non_object_snippet_still_names_the_channel() -> None:
    answer = json.dumps({"items": [{"id": CHANNEL, "snippet": "x"}]}).encode()
    code, out = run(Browser({}), Google(channels=answer), Vault())
    assert code == 0 and f"account_id: {CHANNEL}" in out


def test_an_old_token_in_env_is_named_because_it_would_win() -> None:
    code, out = run(Browser({}), Google(), Vault(), shadowed=lambda _name: [".env"])
    assert code == 0
    assert "YOUTUBE_REFRESH_TOKEN steht auch in .env" in out


def test_no_failure_anywhere_leaks_as_a_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: Any) -> Any:
        raise RuntimeError(f"kaputt {REFRESH} {CLIENT_SECRET}")

    code, out = run(Browser({}), Google(), Vault(), shadowed=boom)  # after storing: still a success
    assert code == 0 and CHANNEL in out
    lines: list[str] = []
    assert login(keys_get=boom, say=lines.append) == 1  # credential lookup itself fails
    assert lines == [youtube_login._FALLBACK]  # noqa: SLF001
    monkeypatch.setattr(keys, "redact", boom)  # and even the redaction fails
    lines.clear()
    assert login(keys_get=lambda name: None, say=lines.append) == 1
    assert lines == [youtube_login._FALLBACK]  # noqa: SLF001


def test_the_printed_snippet_is_accepted_by_the_social_loader(tmp_path: Path) -> None:
    path = tmp_path / "social.yaml"
    title = 'Noah "Trading": 1\\ #x\n  evil: true'
    path.write_text(yaml_snippet(CHANNEL, title), encoding="utf-8")
    settings = load_social_settings(path)
    assert settings is not None and list(settings.channels) == ["yt-main"]
    channel = settings.channels["yt-main"]
    assert (channel.platform, channel.visibility, channel.account_id) == ("youtube", "private", CHANNEL)
    assert channel.label == title[:60]


def test_cli_runs_the_login(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(youtube_login, "login", lambda channel="": 7 if channel == "" else 8)
    assert cli.main(["youtube", "login"]) == 7
    assert cli.main(["youtube", "login", "--channel", "yt-clips"]) == 8


def test_a_further_channel_keeps_its_token_under_its_own_name() -> None:
    """Noah 2026-12-09: `ace youtube login --channel yt-clips` never replaces the first account's token."""
    vault = Vault()
    vault.data["YOUTUBE_REFRESH_TOKEN"] = "the-first-account"
    code, out = run(Browser({}), Google(), vault, channel="yt-clips")
    assert code == 0 and vault.data == {
        "YOUTUBE_REFRESH_TOKEN": "the-first-account",
        "YOUTUBE_REFRESH_TOKEN__YT_CLIPS": REFRESH,
    }
    assert "  yt-clips:\n" in out and "yt-main" not in out
    bad, said = run(Browser({}), Google(), Vault(), channel="Yt Clips!")
    assert bad == 1 and "Kanal-Name" in said
