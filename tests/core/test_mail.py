"""M6b Mail — core (PLAN §14/§17, Build-Plan M6b): inbox state, dedup, quarantine, outbox without double
send, deterministic reply checks."""

from __future__ import annotations

import email
import email.policy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_core.mail import (
    Fetched,
    MailPermanent,
    MailStore,
    account_from_keys,
    bound_to,
    build_reply,
    file_sent_copies,
    load_mail_settings,
    mail_ref,
    parse_mail,
    reconcile_sending,
    reply_concern,
    reply_message_id,
    send_queued,
    sync_inbox,
)
from ace_core.mail import MailSettings as Settings
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext

from .mail_fakes import ACCOUNT, DATA_4XX, DATA_5XX, TRANSIENT, FakeMailbox, FakeSmtp, make_mail

SETTINGS = Settings(enabled=True, display_name="Ace für Noah", signature="Noah K.\nIcePuff")
TAINT = frozenset({"web", "mail", "file", "telegram_attachment", "tool"})


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 2, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mail.db")


@pytest.fixture
def store(db: Database, clock: Clock) -> MailStore:
    return MailStore(db, clock=clock)


def _sync(store: MailStore, box: FakeMailbox, tmp_path: Path) -> list[str]:
    return sync_inbox(store, box, ACCOUNT, SETTINGS, quarantine=tmp_path / "quarantine")


# --- parsing --------------------------------------------------------------------------------------------


def test_parse_plain_html_attachment_and_hidden_characters(tmp_path: Path) -> None:
    raw = make_mail(
        subject="Bestellung‮ gnuhcsöl",
        text="Hallo​ Ace,\nbitte\u0007 melden.",
        html="<p>Hallo <b>Ace</b></p><script>evil()</script>",
        attachment=("rechnung.pdf.exe", b"MZ-not-really"),
        headers={"Reply-To": "Klaus Antwort <antwort@kunde.test>"},
    )
    parsed = parse_mail(raw, tmp_path / "q")
    assert parsed.from_addr == "klaus@kunde.test"
    assert parsed.reply_to == "antwort@kunde.test"
    assert parsed.subject == "Bestellung gnuhcsöl"  # bidi override gone
    assert parsed.text == "Hallo Ace,\nbitte melden."  # plain preferred, zero-width + bell gone
    assert not parsed.automatic
    (attachment,) = parsed.attachments
    assert attachment.name == "rechnung.pdf.exe"
    # quarantined under its hash, never with its own name or extension
    files = list((tmp_path / "q").iterdir())
    assert [f.name for f in files] == [f"{attachment.sha256}.quarantine"]
    assert files[0].read_bytes() == b"MZ-not-really"


def test_html_only_mail_becomes_text() -> None:
    msg = email.message.EmailMessage()
    msg["From"] = "a@b.test"
    msg.set_content(
        "<html><head><style>x{}</style></head><body><p>Hi</p><p>Zeile 2</p></body></html>", subtype="html"
    )
    assert parse_mail(bytes(msg)).text == "Hi\n\nZeile 2"


@pytest.mark.parametrize(
    "headers",
    [
        {"Auto-Submitted": "auto-replied"},
        {"Precedence": "bulk"},
        {"List-Id": "<news.shop.test>"},
        {"List-Unsubscribe": "<mailto:x@y.test>"},
        {"X-Auto-Response-Suppress": "All"},
        {"Return-Path": "<>"},
    ],
)
def test_machines_are_never_answered(headers: dict[str, str]) -> None:
    assert parse_mail(make_mail(headers=headers)).automatic


@pytest.mark.parametrize(
    "sender", ["noreply@shop.test", "no-reply@x.test", "MAILER-DAEMON@x.test", "bounce+1@x.test"]
)
def test_robot_senders(sender: str) -> None:
    assert parse_mail(make_mail(sender=sender)).automatic


def test_auto_submitted_no_is_a_person() -> None:
    assert not parse_mail(make_mail(headers={"Auto-Submitted": "no"})).automatic


# --- inbox state -------------------------------------------------------------------------------------------


def test_first_connect_is_a_baseline_never_answers_old_mail(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    box.folders["INBOX"].add(make_mail(message_id="<alt@x.test>"))
    assert _sync(store, box, tmp_path) == []
    assert store.recent() == []
    box.folders["INBOX"].add(make_mail(message_id="<neu@x.test>"))
    (new_id,) = _sync(store, box, tmp_path)
    mail = store.get(new_id)
    assert mail is not None and mail.state == "new" and mail.message_id == "<neu@x.test>"


def test_restart_neither_loses_nor_repeats(db: Database, clock: Clock, tmp_path: Path) -> None:
    box = FakeMailbox()
    first = MailStore(db, clock=clock)
    _sync(first, box, tmp_path)
    for n in range(3):
        box.folders["INBOX"].add(make_mail(message_id=f"<m{n}@x.test>"))
    assert len(_sync(first, box, tmp_path)) == 3
    # "restart": a new store on the same database (e.g. Ace crashed in IDLE) — nothing again
    second = MailStore(db, clock=clock)
    assert _sync(second, box, tmp_path) == []
    box.folders["INBOX"].add(make_mail(message_id="<m3@x.test>"))
    assert len(_sync(second, box, tmp_path)) == 1
    assert len(second.recent()) == 4


def test_redelivered_message_id_is_kept_once(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail(message_id="<same@x.test>"))
    box.folders["INBOX"].add(make_mail(message_id="<same@x.test>"))  # copied/moved back by a client
    assert len(_sync(store, box, tmp_path)) == 1
    cursor = store.cursor(ACCOUNT.id, "INBOX")
    assert cursor is not None and cursor.last_uid == 2  # the cursor still moved past both


def test_new_uidvalidity_picks_up_only_newer_mail(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail(message_id="<a@x.test>"))
    _sync(store, box, tmp_path)
    # the server rebuilds the mailbox: new UIDVALIDITY, all UIDs new, plus one really new mail
    rebuilt = FakeMailbox()
    rebuilt.folders["INBOX"].uidvalidity = 99
    rebuilt.folders["INBOX"].add(make_mail(message_id="<a@x.test>"), datetime(2026, 10, 2, 8, 1, tzinfo=UTC))
    rebuilt.folders["INBOX"].add(make_mail(message_id="<b@x.test>"), datetime(2026, 10, 2, 9, 0, tzinfo=UTC))
    rebuilt.folders["INBOX"].add(
        make_mail(message_id="<old@x.test>"), datetime(2026, 9, 30, 9, 0, tzinfo=UTC)
    )
    stored = _sync(store, rebuilt, tmp_path)
    assert [store.get(i).message_id for i in stored] == ["<b@x.test>"]  # type: ignore[union-attr]
    cursor = store.cursor(ACCOUNT.id, "INBOX")
    assert cursor is not None and (cursor.uidvalidity, cursor.last_uid) == (99, 3)


def test_stopped_uidvalidity_recovery_keeps_the_old_cursor_and_finishes_later(
    store: MailStore, tmp_path: Path
) -> None:
    """Codex review 2026-10-03: a stop half way must not commit the new baseline over unfetched mail."""
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail(message_id="<a@x.test>"))
    _sync(store, box, tmp_path)
    rebuilt = FakeMailbox()
    rebuilt.folders["INBOX"].uidvalidity = 99
    for n in range(25):  # two fetch batches, all newer than <a>
        rebuilt.folders["INBOX"].add(
            make_mail(message_id=f"<n{n}@x.test>"), datetime(2026, 10, 2, 9, n, tzinfo=UTC)
        )
    # stop after the first batch: one look before it + two before each of its 20 writes (Codex 17.13 r2/r3)
    rounds = iter([True] * 41)
    first = sync_inbox(
        store, rebuilt, ACCOUNT, SETTINGS, quarantine=tmp_path / "q", keep_going=lambda: next(rounds, False)
    )
    assert len(first) == 20
    assert store.cursor(ACCOUNT.id, "INBOX").uidvalidity == 1  # type: ignore[union-attr]
    second = _sync(store, rebuilt, tmp_path)
    assert len(second) == 5  # the rest — the first 20 drop out by Message-ID
    cursor = store.cursor(ACCOUNT.id, "INBOX")
    assert cursor is not None and (cursor.uidvalidity, cursor.last_uid) == (99, 25)


def test_uidvalidity_recovery_keeps_a_mail_from_the_same_second(store: MailStore, tmp_path: Path) -> None:
    """Codex review 2026-10-03: same INTERNALDATE as the last mail seen ≠ already seen; without a
    Message-ID it cannot be told apart from it → Noah, never an automatic answer."""
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    t = datetime(2026, 10, 2, 8, 30, tzinfo=UTC)
    box.folders["INBOX"].add(make_mail(message_id="<a@x.test>"), t)
    _sync(store, box, tmp_path)
    rebuilt = FakeMailbox()
    rebuilt.folders["INBOX"].uidvalidity = 99
    rebuilt.folders["INBOX"].add(make_mail(message_id="<a@x.test>"), t)
    rebuilt.folders["INBOX"].add(make_mail(message_id="<b@x.test>"), t)
    rebuilt.folders["INBOX"].add(make_mail(message_id=""), t)
    stored = [store.get(i) for i in _sync(store, rebuilt, tmp_path)]
    assert [(m.message_id, m.state) for m in stored] == [("<b@x.test>", "new"), ("", "needs_noah")]  # type: ignore[union-attr]


def test_too_large_mail_goes_to_noah_with_headers_only(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail(text="x" * 20_000))
    small = Settings(enabled=True, max_message_bytes=10_000)
    (new_id,) = sync_inbox(store, box, ACCOUNT, small, quarantine=tmp_path / "q")
    mail = store.get(new_id)
    assert mail is not None and mail.too_large and mail.state == "needs_noah" and mail.text == ""
    assert mail.subject == "Frage zur Lieferung"


def test_robot_mail_is_stored_but_ignored(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail(headers={"Auto-Submitted": "auto-generated"}))
    (new_id,) = _sync(store, box, tmp_path)
    assert store.get(new_id).state == "ignored"  # type: ignore[union-attr]
    assert store.claim_new() == []


def test_unreadable_mail_does_not_block_the_next(store: MailStore, tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    import ace_core.mail as mail_module

    box = FakeMailbox()
    _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail(message_id="<kaputt@x.test>"))
    box.folders["INBOX"].add(make_mail(message_id="<gut@x.test>"))
    real = mail_module.parse_mail

    def picky(raw: bytes, quarantine: Path | None = None, trusted_authserv: str = ""):  # noqa: ANN202
        if b"kaputt" in raw:
            raise ValueError("defekt")
        return real(raw, quarantine, trusted_authserv)

    monkeypatch.setattr(mail_module, "parse_mail", picky)
    stored = _sync(store, box, tmp_path)
    states = sorted(store.get(i).state for i in stored)  # type: ignore[union-attr]
    assert states == ["needs_noah", "new"]


def test_disconnect_mid_round_resumes_after_the_last_stored_mail(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    for n in range(25):  # two fetch batches
        box.folders["INBOX"].add(make_mail(message_id=f"<n{n}@x.test>"))
    calls = {"n": 0}
    real_fetch = box.fetch

    def flaky(uids: list[int], *, headers_only: bool = False):  # noqa: ANN202
        calls["n"] += 1
        if calls["n"] == 2:
            raise TRANSIENT
        return real_fetch(uids, headers_only=headers_only)

    box.fetch = flaky  # type: ignore[method-assign]
    with pytest.raises(type(TRANSIENT)):
        _sync(store, box, tmp_path)
    assert store.cursor(ACCOUNT.id, "INBOX").last_uid == 20  # type: ignore[union-attr]
    box.fetch = real_fetch  # type: ignore[method-assign]
    assert len(_sync(store, box, tmp_path)) == 5
    assert len(store.recent(100)) == 25


def test_claim_and_crash_recovery(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail())
    _sync(store, box, tmp_path)
    (claimed,) = store.claim_new()
    assert store.claim_new() == []  # leased
    clock.now += timedelta(minutes=11)  # the triage crashed: the lease runs out
    (again,) = store.claim_new()
    assert again.id == claimed.id
    store.finish(again.id, "noted", {"summary": "x"})
    assert store.claim_new() == []
    with pytest.raises(ValueError):
        store.finish(again.id, "triaging")


# --- outbox ----------------------------------------------------------------------------------------------


def _inbound(store: MailStore, box: FakeMailbox, tmp_path: Path, **kwargs):  # noqa: ANN001, ANN202
    if store.cursor(ACCOUNT.id, "INBOX") is None:
        _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail(**kwargs))
    (new_id,) = _sync(store, box, tmp_path)
    return store.get(new_id)


def test_reply_is_bound_to_the_mail_and_idempotent(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    box = FakeMailbox()
    mail = _inbound(
        store, box, tmp_path, headers={"Reply-To": "antwort@kunde.test", "References": "<r0@x.test>"}
    )
    first = store.queue_reply(mail, ACCOUNT, "Guten Tag, die Bestellung ist unterwegs.")
    second = store.queue_reply(mail, ACCOUNT, "ein ganz anderer Text")
    assert second == first  # one reply per mail, the first text stays
    assert first.to_addr == "antwort@kunde.test"
    assert first.message_id == reply_message_id(mail.id, "noah.test")
    raw = build_reply(first, ACCOUNT, SETTINGS, now=clock())
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert msg["To"] == "antwort@kunde.test"
    assert msg["Subject"] == "Re: Frage zur Lieferung"
    assert msg["In-Reply-To"] == "<m1@kunde.test>"
    assert msg["References"] == "<r0@x.test> <m1@kunde.test>"
    assert msg["Auto-Submitted"] == "auto-replied"
    assert msg["Message-ID"] == first.message_id
    assert "Ace für Noah" in msg["From"]
    assert msg.get_content().replace("\r\n", "\n").endswith("-- \nNoah K.\nIcePuff\n")
    assert b"\n" not in raw.replace(b"\r\n", b"")  # SMTP wants CRLF only — no bare LF (Codex review)


def test_send_success_appends_a_copy_to_sent(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    box = FakeMailbox()
    smtp = FakeSmtp()
    mail = _inbound(store, box, tmp_path)
    out = store.queue_reply(mail, ACCOUNT, "Hallo")
    report = send_queued(
        store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, mailbox=box, clock=clock
    )
    assert report.sent == [out.id]
    assert smtp.opened == [(ACCOUNT.address, ["klaus@kunde.test"])]
    assert box.has_message_id("Sent", out.message_id)
    assert store.reply_for(mail.id).state == "sent"  # type: ignore[union-attr]
    # nothing left: a second round sends nothing
    assert (
        send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock).sent == []
    )
    assert len(smtp.sent) == 1


def test_failures_before_data_are_retried_with_backoff(
    store: MailStore, clock: Clock, tmp_path: Path
) -> None:
    box = FakeMailbox()
    smtp = FakeSmtp()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    smtp.open_error = TRANSIENT
    report = send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock)
    assert report.retry and not smtp.sent
    smtp.open_error = None
    assert (
        send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock).sent == []
    )
    clock.now += timedelta(minutes=2)
    assert (
        len(send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock).sent)
        == 1
    )


def test_permanent_refusal_is_not_retried(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    box = FakeMailbox()
    smtp = FakeSmtp()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    smtp.open_error = MailPermanent("Empfänger abgelehnt")
    assert send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock).failed
    assert store.reply_for(mail.id).state == "failed"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (DATA_4XX, "queued"),
        (DATA_5XX, "failed"),
        (TimeoutError("still"), "uncertain"),
        (OSError("weg"), "uncertain"),
    ],
)
def test_data_outcomes(store: MailStore, clock: Clock, tmp_path: Path, error: Exception, state: str) -> None:
    box = FakeMailbox()
    smtp = FakeSmtp()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    smtp.data_error = error
    send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock)
    assert store.reply_for(mail.id).state == state  # type: ignore[union-attr]
    smtp.data_error = None
    clock.now += timedelta(hours=2)
    send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock)
    # only "the server said later" is ever sent again; unknown outcomes never are
    assert len(smtp.sent) == (1 if state == "queued" else 0)


def test_kill_switch_stops_before_connecting_and_before_data(
    store: MailStore, clock: Clock, tmp_path: Path
) -> None:
    box = FakeMailbox()
    smtp = FakeSmtp()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    assert (
        send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: False, clock=clock).sent == []
    )
    assert smtp.opened == []
    answers = iter([True, False])  # stop pressed after connecting, before DATA
    send_queued(store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: next(answers, False), clock=clock)
    assert smtp.opened and not smtp.sent
    assert store.reply_for(mail.id).state == "queued"  # type: ignore[union-attr]


@pytest.mark.parametrize("copied", [True, False])
def test_crash_during_send_is_never_sent_twice(
    db: Database, clock: Clock, tmp_path: Path, copied: bool
) -> None:
    """Acceptance M6b: restart while sending → no second mail. Found in Sent → sent, else uncertain."""
    box = FakeMailbox()
    store = MailStore(db, clock=clock)
    mail = _inbound(store, box, tmp_path)
    out = store.queue_reply(mail, ACCOUNT, "Hallo")
    (claimed,) = store.claim_sendable("alter-prozess")
    assert store.mark_sending(claimed.id, claimed.lease)
    if copied:  # the server took the mail (and filed it) — then the process died
        box.folders["Sent"].add(build_reply(out, ACCOUNT, SETTINGS, now=clock()))
    # restart: new store, new sender; the dead process's lease has run out
    clock.now += timedelta(minutes=6)
    restarted = MailStore(db, clock=clock)
    smtp = FakeSmtp()
    report = reconcile_sending(restarted, box, SETTINGS)
    assert (report.sent, report.uncertain) == (([out.id], []) if copied else ([], [out.id]))
    send_queued(
        restarted, smtp, ACCOUNT, SETTINGS, owner="neu", allowed=lambda: True, mailbox=box, clock=clock
    )
    assert smtp.sent == []
    assert restarted.reply_for(mail.id).state == ("sent" if copied else "uncertain")  # type: ignore[union-attr]


def test_reconcile_waits_without_mailbox_and_while_a_sender_holds_the_lease(
    store: MailStore, clock: Clock, tmp_path: Path
) -> None:
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    (claimed,) = store.claim_sendable("a")
    store.mark_sending(claimed.id, claimed.lease)
    assert reconcile_sending(store, box, SETTINGS).uncertain == []  # lease still running: it is being sent
    clock.now += timedelta(minutes=6)
    assert reconcile_sending(store, None, SETTINGS).uncertain == []  # no mailbox: no guess
    box.fail = TRANSIENT
    assert reconcile_sending(store, box, SETTINGS).uncertain == []
    assert store.reply_for(mail.id).state == "sending"  # type: ignore[union-attr]


def test_second_sender_cannot_take_a_leased_reply(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    (claimed,) = store.claim_sendable("a")
    assert store.claim_sendable("b") == []
    assert not store.mark_sending(claimed.id, "b")


def test_stalled_sender_cannot_requeue_what_another_sender_sent(
    store: MailStore, clock: Clock, tmp_path: Path
) -> None:
    """Codex review 2026-10-03: A stalls in smtp.open() past its lease, B claims + sends, then A's connection
    error arrives — A must not put the sent reply back into the queue (that would send it twice)."""
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    clock_b = {"done": False}
    smtp_b = FakeSmtp()

    class StallingSmtp(FakeSmtp):
        def open(self, sender: str, recipients: list[str]):  # noqa: ANN202
            if not clock_b["done"]:  # while A hangs: lease runs out, B sends the same reply (same owner name)
                clock.now += timedelta(minutes=6)
                assert send_queued(store, smtp_b, ACCOUNT, SETTINGS, owner="desktop", allowed=lambda: True,
                                   clock=clock).sent  # fmt: skip
                clock_b["done"] = True
            raise TRANSIENT

    report = send_queued(
        store, StallingSmtp(), ACCOUNT, SETTINGS, owner="desktop", allowed=lambda: True, clock=clock
    )
    assert report.retry == [] and report.failed == []
    assert store.reply_for(mail.id).state == "sent"  # type: ignore[union-attr]
    clock.now += timedelta(hours=2)
    send_queued(store, smtp_b, ACCOUNT, SETTINGS, owner="desktop", allowed=lambda: True, clock=clock)
    assert len(smtp_b.sent) == 1  # never twice


def test_stop_during_data_skips_the_sent_copy(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    """Codex review 2026-10-03: after Noah's stop no further remote change (IMAP APPEND) happens."""
    box = FakeMailbox()
    smtp = FakeSmtp()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    answers = iter([True, True, False])  # before connecting, before DATA, then the stop during DATA
    append = Settings(enabled=True, sent_copy="append")
    send_queued(
        store,
        smtp,
        ACCOUNT,
        append,
        owner="t",
        allowed=lambda: next(answers, False),
        mailbox=box,
        clock=clock,
    )
    assert len(smtp.sent) == 1 and box.folders["Sent"].messages == {}
    assert store.reply_for(mail.id).state == "sent"  # type: ignore[union-attr]
    # Codex re-review: the skipped copy is kept and filed later — once, and without sending again
    assert [o.id for o in store.pending_copies()] == [store.reply_for(mail.id).id]  # type: ignore[union-attr]
    assert file_sent_copies(store, box, ACCOUNT, append, allowed=lambda: False) == 0
    assert file_sent_copies(store, box, ACCOUNT, append, allowed=lambda: True) == 1
    assert file_sent_copies(store, box, ACCOUNT, append, allowed=lambda: True) == 0
    assert len(box.folders["Sent"].messages) == 1 and len(smtp.sent) == 1


def test_copy_already_in_sent_is_not_filed_twice(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    box = FakeMailbox()
    smtp = FakeSmtp(box, server_copies=True)  # the provider files it (APPEND done, bookkeeping lost)
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    answers = iter([True, True, False])
    append = Settings(enabled=True, sent_copy="append")
    send_queued(
        store,
        smtp,
        ACCOUNT,
        append,
        owner="t",
        allowed=lambda: next(answers, False),
        mailbox=box,
        clock=clock,
    )
    assert file_sent_copies(store, box, ACCOUNT, append, allowed=lambda: True) == 1
    assert len(box.folders["Sent"].messages) == 1 and store.pending_copies() == []


def test_reconcile_never_overwrites_a_newer_attempt(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    """Codex re-review: reconcile inspected attempt A; meanwhile A got a 4xx, B claimed and is sending —
    the late verdict for A must not touch B's attempt."""
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    (a,) = store.claim_sendable("a")
    assert store.mark_sending(a.id, a.lease)
    clock.now += timedelta(minutes=6)

    class Interleaving(FakeMailbox):
        def has_message_id(self, folder: str, message_id: str) -> bool:
            assert store.mark(a.id, "queued", expect="sending", lease=a.lease, error="4xx")
            (b,) = store.claim_sendable("b")
            assert store.mark_sending(b.id, b.lease)
            return False

    box.__class__ = Interleaving
    assert reconcile_sending(store, box, SETTINGS).uncertain == []
    assert store.reply_for(mail.id).state == "sending"  # type: ignore[union-attr]


def test_claimed_token_is_the_one_in_the_database(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    (claimed,) = store.claim_sendable("a")
    assert claimed.lease and claimed.lease == store.reply_for(mail.id).lease  # type: ignore[union-attr]


def test_lowered_rule_holds_an_automatic_reply_but_not_an_approved_one(
    store: MailStore, clock: Clock, tmp_path: Path
) -> None:
    """Codex re-review: a queued automatic reply is re-checked right before sending."""
    box = FakeMailbox()
    smtp = FakeSmtp()
    auto = _inbound(store, box, tmp_path, message_id="<auto@x.test>")
    approved = _inbound(store, box, tmp_path, message_id="<noah@x.test>")
    store.queue_reply(auto, ACCOUNT, "Automatisch")
    store.queue_reply(approved, ACCOUNT, "Von Noah freigegeben", authorized="noah")
    report = send_queued(
        store, smtp, ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock, still_ok=lambda o: False
    )
    assert [o.inbound_id for o in report.held] == [auto.id] and store.reply_for(auto.id) is None
    assert len(smtp.sent) == 1 and b"Von Noah freigegeben" in smtp.sent[0]
    held = store.get(auto.id)
    assert held.state == "needs_noah" and held.decision["draft"] == "Automatisch"  # type: ignore[union-attr]


def test_late_success_after_reconcile_called_it_uncertain(
    store: MailStore, clock: Clock, tmp_path: Path
) -> None:
    """Codex round 3: DATA hangs past the lease, reconcile says "uncertain", then DATA succeeds — the same
    attempt records "sent" and still owes its Sent copy."""
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    append = Settings(enabled=True, sent_copy="append")

    class Hanging(FakeSmtp):
        def open(self, sender: str, recipients: list[str]):  # noqa: ANN202
            session = super().open(sender, recipients)
            real = session.data

            def slow(raw: bytes) -> None:
                clock.now += timedelta(minutes=6)
                assert reconcile_sending(store, box, append).uncertain  # the watcher's verdict meanwhile
                real(raw)

            session.data = slow  # type: ignore[method-assign]
            return session

    report = send_queued(
        store, Hanging(), ACCOUNT, append, owner="t", allowed=lambda: True, mailbox=box, clock=clock
    )
    out = store.reply_for(mail.id)
    assert report.sent and out.state == "sent"  # type: ignore[union-attr]
    assert len(box.folders["Sent"].messages) == 1 and store.pending_copies() == []


@pytest.mark.parametrize(("error", "state"), [(DATA_4XX, "queued"), (DATA_5XX, "failed")])
def test_late_server_answer_after_uncertain_counts(
    store: MailStore, clock: Clock, tmp_path: Path, error: Exception, state: str
) -> None:
    """Codex round 4: a definitive (late) 4xx/5xx for the same attempt replaces the "uncertain" verdict."""
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")

    class Hanging(FakeSmtp):
        def open(self, sender: str, recipients: list[str]):  # noqa: ANN202
            session = super().open(sender, recipients)

            def slow(raw: bytes) -> None:
                clock.now += timedelta(minutes=6)
                assert reconcile_sending(store, box, SETTINGS).uncertain
                raise error

            session.data = slow  # type: ignore[method-assign]
            return session

    send_queued(store, Hanging(), ACCOUNT, SETTINGS, owner="t", allowed=lambda: True, clock=clock)
    assert store.reply_for(mail.id).state == state  # type: ignore[union-attr]


def test_copy_claim_outlives_any_imap_call(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    """Codex round 4: a stalled APPEND (IMAP timeout 30 s) has ended long before another worker may take
    the copy over."""
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    append = Settings(enabled=True, sent_copy="append")
    answers = iter([True, True, False])
    send_queued(
        store, FakeSmtp(), ACCOUNT, append, owner="t", allowed=lambda: next(answers, False), clock=clock
    )
    assert store.claim_copy("a") is not None
    clock.now += timedelta(minutes=10)
    assert store.claim_copy("b") is None
    clock.now += timedelta(minutes=6)
    assert store.claim_copy("b") is not None  # crashed worker: the copy is not lost


def test_paused_filer_never_appends_a_second_copy(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    """Codex round 5: A looks up (no copy yet) and pauses past its claim; a second filer meanwhile finds the
    copy busy. A must not APPEND on a lost claim — exactly one copy in the end."""
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    append = Settings(enabled=True, sent_copy="append")
    answers = iter([True, True, False])
    send_queued(
        store, FakeSmtp(), ACCOUNT, append, owner="t", allowed=lambda: next(answers, False), clock=clock
    )
    second: list[int] = []

    class Pausing(FakeMailbox):
        def has_message_id(self, folder: str, message_id: str) -> bool:
            found = super().has_message_id(folder, message_id)
            clock.now += timedelta(minutes=16)  # A stalls past COPY_LEASE
            second.append(file_sent_copies(store, plain, ACCOUNT, append, allowed=lambda: True))
            return found

    plain = box
    paused = Pausing()
    paused.folders = box.folders
    assert file_sent_copies(store, paused, ACCOUNT, append, allowed=lambda: True) == 0
    assert (
        second == [0] and box.folders["Sent"].messages == {}
    )  # busy → B waits; A's claim ran out → no APPEND
    assert file_sent_copies(store, box, ACCOUNT, append, allowed=lambda: True) == 1
    assert len(box.folders["Sent"].messages) == 1


def test_two_workers_never_file_the_same_copy(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    box = FakeMailbox()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    append = Settings(enabled=True, sent_copy="append")
    answers = iter([True, True, False])
    send_queued(
        store, FakeSmtp(), ACCOUNT, append, owner="t", allowed=lambda: next(answers, False), clock=clock
    )
    first = store.claim_copy("a")
    assert first is not None and store.claim_copy("b") is None  # the second worker finds nothing to do


def test_stop_during_the_sent_lookup_skips_the_append(store: MailStore, clock: Clock, tmp_path: Path) -> None:
    """Codex round 3: the lookup can block — a stop pressed meanwhile prevents the APPEND."""
    stop = {"pressed": False}

    class SlowLookup(FakeMailbox):
        def has_message_id(self, folder: str, message_id: str) -> bool:
            stop["pressed"] = True
            return super().has_message_id(folder, message_id)

    box = SlowLookup()
    mail = _inbound(store, box, tmp_path)
    store.queue_reply(mail, ACCOUNT, "Hallo")
    append = Settings(enabled=True, sent_copy="append")
    send_queued(
        store,
        FakeSmtp(),
        ACCOUNT,
        append,
        owner="t",
        allowed=lambda: not stop["pressed"],
        mailbox=box,
        clock=clock,
    )
    assert box.folders["Sent"].messages == {} and len(store.pending_copies()) == 1
    stop["pressed"] = False
    box.__class__ = FakeMailbox
    assert file_sent_copies(store, box, ACCOUNT, append, allowed=lambda: True) == 1


# --- deterministic checks --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "Das kostet 49 €.",
        "Wir geben Ihnen 20 % Rabatt.",
        "Gern mache ich Ihnen ein Angebot.",
        "Der Preis bleibt gleich.",
        "Bitte überweisen Sie auf DE89 3704 0044 0532 0130 00.",
        "That would be $30.",
        "Wir erstatten den Betrag.",
    ],
)
def test_prices_and_offers_ask(body: str) -> None:
    assert reply_concern(body, allowed_link_domains=[]) == "rule:mail.send_binding_offer"


@pytest.mark.parametrize(
    "body",
    [
        "Schauen Sie auf https://evil.test/login nach.",
        "Infos unter www.irgendwas.de",
        "Siehe phishing.com",
        "Siehe evil.test",
        "Login: konto-sicherheit.xyz/login",
        "Schreiben Sie an chef@firma.test",
        "Rufen Sie an: +49 171 2345678",
        "x" * 1300,
    ],
)
def test_links_addresses_numbers_and_long_text_ask(body: str) -> None:
    assert reply_concern(body, allowed_link_domains=["icepuff.shop"]) == "rule:mail.reply_unusual"


def test_allowlisted_links_and_plain_answers_pass() -> None:
    assert (
        reply_concern("Alles Weitere auf https://icepuff.shop/faq.", allowed_link_domains=["icepuff.shop"])
        is None
    )
    assert reply_concern("Shop: www.icepuff.shop", allowed_link_domains=["icepuff.shop"]) is None
    assert (
        reply_concern("Guten Tag, Ihre Bestellung ist unterwegs. Viele Grüße", allowed_link_domains=[])
        is None
    )


def test_secrets_and_empty_replies_are_blocked() -> None:
    assert (
        reply_concern("Das Passwort ist pw-geheim-123", allowed_link_domains=[], secrets=["pw-geheim-123"])
        == "blocked"
    )
    assert reply_concern("   ", allowed_link_domains=[]) == "blocked"


def test_binding_only_for_exactly_the_tainting_mail() -> None:
    ctx = ExecContext(actor="system", live=False)
    assert not bound_to("m1", ctx, TAINT)  # nothing foreign read: no binding needed, none granted
    ctx.add_provenance("mail", ref=mail_ref("m1"))
    assert bound_to("m1", ctx, TAINT)
    assert not bound_to("m2", ctx, TAINT)
    ctx.add_provenance("web", ref="https://x.test")
    assert not bound_to("m1", ctx, TAINT)  # a web page went into the job too
    other = ExecContext(actor="system", live=False)
    other.add_provenance("mail", ref=mail_ref("m1"))
    other.add_provenance("mail", ref=mail_ref("m2"))
    assert not bound_to("m1", other, TAINT)


# --- configuration ----------------------------------------------------------------------------------------


def test_settings_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "mail.yaml"
    assert load_mail_settings(path) is None
    path.write_text("enabled: false\n", encoding="utf-8")
    assert load_mail_settings(path) is None
    path.write_text("enabled: true\nsmtp_security: plain\n", encoding="utf-8")
    assert load_mail_settings(path) is None
    path.write_text("enabled: true\nimap_port: '993'\n", encoding="utf-8")
    assert load_mail_settings(path) is None
    path.write_text("enabled: true\nsignature: |\n  Noah\n  IcePuff\nsent_copy: server\n", encoding="utf-8")
    settings = load_mail_settings(path)
    assert settings is not None and settings.signature == "Noah\nIcePuff" and settings.sent_copy == "server"


def test_account_names_missing_keys() -> None:
    keys = {"MAIL_IMAP_HOST": "imap.x.test", "MAIL_USER": "ace@x.test"}
    account, missing = account_from_keys(keys.get)
    assert account is None and missing == ["MAIL_SMTP_HOST", "MAIL_PASSWORD"]
    keys |= {"MAIL_SMTP_HOST": "smtp.x.test", "MAIL_PASSWORD": "pw"}
    account, missing = account_from_keys(keys.get)
    assert account is not None and missing == [] and account.domain == "x.test"
    assert "pw" not in repr(account)


def test_codex_17_09_a_mail_the_server_did_not_deliver_is_never_skipped(
    store: MailStore, tmp_path: Path
) -> None:
    """A FETCH answer without UID 2 (or with empty bytes) must not move the cursor past it."""

    class Gappy(FakeMailbox):
        drop: set[int] = {2}

        def fetch(self, uids: list[int], *, headers_only: bool = False) -> dict[int, Fetched]:
            out = super().fetch(uids, headers_only=headers_only)
            return {u: f for u, f in out.items() if u not in self.drop}

    box = Gappy()
    _sync(store, box, tmp_path)  # baseline: an empty inbox
    for n in (1, 2, 3):
        box.folders["INBOX"].add(make_mail(subject=f"Mail {n}", message_id=f"<g{n}@kunde.test>"))
    first = _sync(store, box, tmp_path)
    assert [store.get(i).subject for i in first] == ["Mail 1"]  # stops before the gap
    box.drop = set()  # the server answers fully again
    second = _sync(store, box, tmp_path)
    assert [store.get(i).subject for i in second] == ["Mail 2", "Mail 3"]


def test_codex_17_r2_a_uid_that_never_comes_is_kept_for_noah_and_the_rest_flows(
    store: MailStore, tmp_path: Path
) -> None:
    """A UID the server never answers must neither block every later mail nor vanish: after a few rounds it is
    kept as unreadable (Noah) and the mails after it arrive."""
    from ace_core.mail import GAP_ROUNDS

    class NeverTwo(FakeMailbox):
        def fetch(self, uids: list[int], *, headers_only: bool = False) -> dict[int, Fetched]:
            return {u: f for u, f in super().fetch(uids, headers_only=headers_only).items() if u != 2}

    box = NeverTwo()
    _sync(store, box, tmp_path)
    for n in (1, 2, 3):
        box.folders["INBOX"].add(make_mail(subject=f"Mail {n}", message_id=f"<nv{n}@kunde.test>"))
    got: list[str] = []
    for _ in range(GAP_ROUNDS):
        got += _sync(store, box, tmp_path)
    subjects = sorted((store.get(i).subject, store.get(i).state) for i in got)
    assert subjects == [("", "needs_noah"), ("Mail 1", "new"), ("Mail 3", "new")]


def test_codex_17_06_a_stale_triage_cannot_overwrite_the_newer_round(
    store: MailStore, clock: Clock, tmp_path: Path
) -> None:
    box = FakeMailbox()
    _sync(store, box, tmp_path)
    box.folders["INBOX"].add(make_mail())
    _sync(store, box, tmp_path)
    (slow,) = store.claim_new()
    clock.now += timedelta(minutes=11)  # the slow round's lease runs out, a new round takes over
    (fresh,) = store.claim_new()
    assert slow.lease and fresh.lease and slow.lease != fresh.lease
    assert store.finish(fresh.id, "needs_noah", {"summary": "neu"}, lease=fresh.lease)
    # the slow round finally comes back: it changes nothing, not even a release
    assert not store.finish(slow.id, "noted", {"summary": "alt"}, lease=slow.lease)
    store.release(slow.id, slow.lease)
    mail = store.get(fresh.id)
    assert mail is not None and mail.state == "needs_noah" and mail.decision["summary"] == "neu"
