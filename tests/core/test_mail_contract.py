"""M6b Mail — contract tests: the real ``imapclient`` / ``smtplib`` adapters against TLS fake servers, plus an
opt-in smoke test against Noah's real mailbox (only with keys and ``ACE_MAIL_SMOKE=1``, read-only)."""

from __future__ import annotations

import email
import email.policy
import os
import socket
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_core.mail import (
    ImapMailbox,
    MailAccount,
    MailPermanent,
    MailSettings,
    MailStore,
    MailTransient,
    SmtpTransport,
    send_queued,
    sync_inbox,
)
from ace_kernel.db import Database

from .mail_fakes import make_mail
from .mail_servers import PASSWORD, USER, ImapServer, SmtpServer, client_context, make_certificate


@pytest.fixture(scope="module")
def certs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    return make_certificate(tmp_path_factory.mktemp("certs"))


@pytest.fixture
def imap(certs: tuple[Path, Path]) -> Iterator[ImapServer]:
    server = ImapServer(*certs).start()
    yield server
    server.stop()


@pytest.fixture
def smtp(certs: tuple[Path, Path]) -> Iterator[SmtpServer]:
    server = SmtpServer(*certs).start()
    yield server
    server.stop()


def _account(password: str = PASSWORD) -> MailAccount:
    return MailAccount(
        imap_host="localhost", smtp_host="localhost", user=USER, address=USER, password=lambda: password
    )


def _settings(imap: ImapServer | None = None, smtp: SmtpServer | None = None) -> MailSettings:
    return MailSettings(
        enabled=True,
        imap_port=imap.port if imap else 993,
        smtp_port=smtp.port if smtp else 465,
        signature="Noah",
    )


def _mailbox(imap: ImapServer, certs: tuple[Path, Path], password: str = PASSWORD) -> ImapMailbox:
    return ImapMailbox(_account(password), _settings(imap), timeout_s=5, ssl_context=client_context(certs[0]))


def test_imap_sync_fetch_idle_append_search(
    imap: ImapServer, certs: tuple[Path, Path], tmp_path: Path
) -> None:
    inbox = imap.state.folders["INBOX"]
    inbox.add(make_mail(message_id="<alt@x.test>"))
    box = _mailbox(imap, certs)
    store = MailStore(Database(tmp_path / "m.db"))
    account, settings = _account(), _settings(imap)
    try:
        assert sync_inbox(store, box, account, settings, quarantine=tmp_path / "q") == []  # baseline
        inbox.add(make_mail(message_id="<neu@x.test>", attachment=("a.bin", b"\x00\x01")))
        # IDLE: the server reports the new mail → wait returns early with "changed"
        assert box.wait(10, lambda: True) is True
        (new_id,) = sync_inbox(store, box, account, settings, quarantine=tmp_path / "q")
        mail = store.get(new_id)
        assert mail is not None and mail.message_id == "<neu@x.test>" and mail.text.startswith("Hallo")
        assert mail.received_at == "2026-10-02T10:02:00.000Z"  # INTERNALDATE kept in UTC, not local time
        assert len(list((tmp_path / "q").iterdir())) == 1
        assert sync_inbox(store, box, account, settings, quarantine=tmp_path / "q") == []
        assert all("BODY[]" not in c.replace("BODY.PEEK[]", "") for c in imap.state.commands)
        box.append("Sent", make_mail(message_id="<ace.1@noah.test>"))
        assert box.has_message_id("Sent", "<ace.1@noah.test>")
        assert not box.has_message_id("Sent", "<ace.2@noah.test>")
        # the inbox is selected again after looking into Sent
        inbox.add(make_mail(message_id="<danach@x.test>"))
        assert len(sync_inbox(store, box, account, settings, quarantine=tmp_path / "q")) == 1
    finally:
        box.close()


def test_imap_too_large_fetches_headers_only(
    imap: ImapServer, certs: tuple[Path, Path], tmp_path: Path
) -> None:
    box = _mailbox(imap, certs)
    store = MailStore(Database(tmp_path / "m.db"))
    settings = MailSettings(enabled=True, imap_port=imap.port, max_message_bytes=10_000)
    try:
        sync_inbox(store, box, _account(), settings, quarantine=tmp_path / "q")
        imap.state.folders["INBOX"].add(make_mail(text="y" * 30_000))
        (new_id,) = sync_inbox(store, box, _account(), settings, quarantine=tmp_path / "q")
        assert store.get(new_id).too_large  # type: ignore[union-attr]
        assert any("BODY.PEEK[HEADER]" in c for c in imap.state.commands)
    finally:
        box.close()


def test_imap_wrong_password_and_unreachable_server(imap: ImapServer, certs: tuple[Path, Path]) -> None:
    with pytest.raises(MailPermanent):
        _mailbox(imap, certs, password="falsch")
    with socket.socket() as probe:  # a port nobody listens on
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    settings = MailSettings(enabled=True, imap_port=free)
    with pytest.raises(MailTransient):
        ImapMailbox(_account(), settings, timeout_s=2, ssl_context=client_context(certs[0]))


def test_imap_needs_tls(imap: ImapServer) -> None:
    """Without trusting the certificate there is no connection — TLS is never skipped."""
    with pytest.raises(MailTransient):
        ImapMailbox(_account(), _settings(imap), timeout_s=5)


def _queued(tmp_path: Path) -> tuple[MailStore, str]:
    store = MailStore(Database(tmp_path / "m.db"))
    from .mail_fakes import ACCOUNT, FakeMailbox

    box = FakeMailbox()
    sync_inbox(store, box, ACCOUNT, MailSettings(enabled=True), quarantine=None)
    box.folders["INBOX"].add(make_mail())
    (new_id,) = sync_inbox(store, box, ACCOUNT, MailSettings(enabled=True), quarantine=None)
    mail = store.get(new_id)
    assert mail is not None
    store.queue_reply(mail, _account(), "Guten Tag, die Ware ist unterwegs.")
    return store, new_id


def test_smtp_sends_over_tls(smtp: SmtpServer, certs: tuple[Path, Path], tmp_path: Path) -> None:
    store, inbound_id = _queued(tmp_path)
    transport = SmtpTransport(
        _account(), _settings(smtp=smtp), timeout_s=5, ssl_context=client_context(certs[0])
    )
    report = send_queued(store, transport, _account(), _settings(smtp=smtp), owner="t", allowed=lambda: True)
    assert len(report.sent) == 1
    ((sender, recipients, body),) = smtp.state.received
    assert (sender, recipients) == (USER, ["klaus@kunde.test"])
    msg = email.message_from_bytes(body, policy=email.policy.default)
    assert msg["In-Reply-To"] == "<m1@kunde.test>" and msg["Auto-Submitted"] == "auto-replied"
    assert store.reply_for(inbound_id).state == "sent"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("rcpt", "data", "state", "received"),
    [
        (550, 250, "failed", 0),  # recipient refused for good
        (450, 250, "queued", 0),  # recipient busy: later
        (250, 451, "queued", 0),  # server: try later
        (250, 554, "failed", 0),  # server refuses the content
        (250, None, "uncertain", 0),  # line dropped after the data: never sent again
    ],
)
def test_smtp_outcomes(
    smtp: SmtpServer,
    certs: tuple[Path, Path],
    tmp_path: Path,
    rcpt: int,
    data: int | None,
    state: str,
    received: int,
) -> None:
    smtp.state.rcpt_code, smtp.state.data_code = rcpt, data
    store, inbound_id = _queued(tmp_path)
    transport = SmtpTransport(
        _account(), _settings(smtp=smtp), timeout_s=5, ssl_context=client_context(certs[0])
    )
    send_queued(store, transport, _account(), _settings(smtp=smtp), owner="t", allowed=lambda: True)
    assert store.reply_for(inbound_id).state == state  # type: ignore[union-attr]
    assert len(smtp.state.received) == received


def test_smtp_wrong_password_is_permanent(smtp: SmtpServer, certs: tuple[Path, Path]) -> None:
    transport = SmtpTransport(
        _account("falsch"), _settings(smtp=smtp), timeout_s=5, ssl_context=client_context(certs[0])
    )
    with pytest.raises(MailPermanent):
        transport.open(USER, ["a@b.test"])


def test_smtp_auth_454_is_temporary_and_the_reply_waits(
    smtp: SmtpServer, certs: tuple[Path, Path], tmp_path: Path
) -> None:
    """Codex review 2026-10-03: a brief auth outage (RFC 4954 §6) must not abandon the reply for good."""
    smtp.state.auth_code = 454
    store, inbound_id = _queued(tmp_path)
    transport = SmtpTransport(
        _account(), _settings(smtp=smtp), timeout_s=5, ssl_context=client_context(certs[0])
    )
    with pytest.raises(MailTransient):
        transport.open(USER, ["a@b.test"])
    report = send_queued(store, transport, _account(), _settings(smtp=smtp), owner="t", allowed=lambda: True)
    assert report.retry and store.reply_for(inbound_id).state == "queued"  # type: ignore[union-attr]


@pytest.mark.skipif(
    os.environ.get("ACE_MAIL_SMOKE") != "1", reason="echter Postfach-Test nur mit ACE_MAIL_SMOKE=1"
)
def test_real_mailbox_smoke() -> None:
    """Read-only: log in, select the inbox, look at the newest UID. Sends nothing."""
    from ace_core.mail import account_from_keys, load_mail_settings
    from ace_desktop import keys
    from ace_desktop.paths import repo_root

    account, missing = account_from_keys(keys.get)
    settings = load_mail_settings(repo_root() / "config" / "mail.yaml")
    if account is None or settings is None:
        pytest.skip(f"Postfach nicht eingerichtet: {missing or 'mail.yaml aus'}")
    box = ImapMailbox(account, settings)
    try:
        state = box.select(settings.inbox)
        assert state.uidvalidity > 0
        assert isinstance(box.uids_since((datetime.now(UTC) - timedelta(days=1)).date()), list)
    finally:
        box.close()
