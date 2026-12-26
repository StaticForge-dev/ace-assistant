"""Codex round 39 — Mail (M6b) + Shop (M6c): the fixes, each pinned by a test (docs/plan-audit-gaps-39.md)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ace_core.mail import MailError, MailStore, reply_concern, sync_inbox
from ace_core.mail import MailSettings as Settings
from ace_core.shop_pipeline import ShopPipeline
from ace_core.shopify import ShopStore
from ace_kernel.db import Database

from .mail_fakes import ACCOUNT, FakeMailbox, make_mail

SETTINGS = Settings(enabled=True, display_name="Ace", signature="Noah")


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def store(tmp_path: Path) -> MailStore:
    return MailStore(Database(tmp_path / "mail.db"), clock=Clock())


def _arrive(store: MailStore, box: FakeMailbox, tmp_path: Path, **kwargs: object) -> list[str]:
    if store.cursor(ACCOUNT.id, "INBOX") is None:
        sync_inbox(store, box, ACCOUNT, SETTINGS, quarantine=tmp_path / "q")
    box.folders["INBOX"].add(make_mail(**kwargs))  # type: ignore[arg-type]
    return sync_inbox(store, box, ACCOUNT, SETTINGS, quarantine=tmp_path / "q")


@pytest.mark.parametrize(
    "body",
    ["Lieferung in vierzig Tagen.", "It takes eleven days.", "in thirty days", "siehe пример.рф"],
)
def test_39_03_04_number_words_and_unicode_domains_ask(body: str) -> None:
    assert reply_concern(body, allowed_link_domains=[]) == "rule:mail.reply_unusual"


@pytest.mark.parametrize("body", ["Danke, ich melde mich bald.", "Thanks for your message, talk soon."])
def test_39_03_plain_replies_still_go(body: str) -> None:
    assert reply_concern(body, allowed_link_domains=[]) is None


def test_39_08_a_reused_message_id_with_other_content_is_kept_for_noah(
    store: MailStore, tmp_path: Path
) -> None:
    box = FakeMailbox()
    (first,) = _arrive(store, box, tmp_path, text="Erste Frage")
    (second,) = _arrive(store, box, tmp_path, text="Ganz andere Frage")  # same Message-ID
    assert first != second and store.get(second).state == "needs_noah"
    assert _arrive(store, box, tmp_path, text="Erste Frage") == []  # a true re-delivery still drops


def test_39_07_a_stale_triage_cannot_queue_a_reply(store: MailStore, tmp_path: Path) -> None:
    (mail_id,) = _arrive(store, FakeMailbox(), tmp_path)
    (claimed,) = store.claim_new()
    with pytest.raises(MailError):
        store.queue_reply(claimed, ACCOUNT, "Hallo", answered=True, lease="fremder-claim")
    store.queue_reply(claimed, ACCOUNT, "Hallo", answered=True, lease=claimed.lease)
    assert store.get(mail_id).state == "answered"


def test_39_07_a_mail_ended_as_noted_takes_no_reply(store: MailStore, tmp_path: Path) -> None:
    _arrive(store, FakeMailbox(), tmp_path)
    (claimed,) = store.claim_new()
    assert store.finish(claimed.id, "noted", {}, lease=claimed.lease)
    with pytest.raises(MailError):
        store.queue_reply(claimed, ACCOUNT, "Hallo", answered=True)
    assert store.reply_for(claimed.id) is None


def test_39_10_a_reply_queued_for_another_account_is_never_claimed(store: MailStore, tmp_path: Path) -> None:
    _arrive(store, FakeMailbox(), tmp_path)
    (claimed,) = store.claim_new()
    store.queue_reply(claimed, ACCOUNT, "Hallo")
    other = dataclasses.replace(ACCOUNT, address="neu@anders.test", user="neu@anders.test")
    assert store.claim_sendable("a", account=other.id) == []
    assert not store.has_sendable(other.id)
    assert len(store.claim_sendable("a", account=ACCOUNT.id)) == 1


def test_39_17_counts_cover_every_mail(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    for n in range(3):
        _arrive(store, box, tmp_path, message_id=f"<c{n}@kunde.test>")
    assert store.counts() == {"new": 3}


def test_39_14_shopifys_own_yes_beats_a_recovery_guess(tmp_path: Path) -> None:
    shop = ShopStore(Database(tmp_path / "shop.db"), clock=Clock())
    op = shop.prepare(
        "price", "gid://shopify/ProductVariant/1", "Preis", {"price": "10"}, {"price": "9"}, "ace"
    )
    assert shop.finish(op.id, "failed")  # recovery: a stalled writer, the shop still showed "before"
    assert not shop.finish(op.id, "applied")  # an unproven late answer changes nothing
    assert shop.finish(op.id, "applied", proven=True)  # Shopify said it took it
    assert shop.change(op.id).state == "applied"


def test_39_16_a_recorded_order_counts_as_open() -> None:
    pipeline = ShopPipeline.__new__(ShopPipeline)
    pipeline.stages = lambda: {"o1": "erfasst"}  # type: ignore[method-assign]
    assert pipeline.summary() == "Aufträge: 1 neu erfasst."


# --- r1 -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body", ["Das dauert einundzwanzig Tage.", "siehe пример\u3002рф", "siehe пример．рф"]
)
def test_39_r1_compound_numbers_and_wide_dots_ask(body: str) -> None:
    assert reply_concern(body, allowed_link_domains=[]) == "rule:mail.reply_unusual"


def test_39_08_r1_another_reply_to_is_another_mail(store: MailStore, tmp_path: Path) -> None:
    box = FakeMailbox()
    _arrive(store, box, tmp_path)
    (second,) = _arrive(store, box, tmp_path, headers={"Reply-To": "dieb@boese.test"})
    assert store.get(second).state == "needs_noah"


def test_39_07_r1_a_triage_reply_needs_its_claim_still_holding_the_mail(
    store: MailStore, tmp_path: Path
) -> None:
    _arrive(store, FakeMailbox(), tmp_path)
    (claimed,) = store.claim_new()
    store.release(claimed.id, claimed.lease)  # stop pressed: the mail is ``new`` again
    with pytest.raises(MailError):
        store.queue_reply(claimed, ACCOUNT, "Hallo", answered=True, lease=claimed.lease)


def test_39_10_r1_a_mail_of_another_mailbox_is_never_answered_from_this_one(
    store: MailStore, tmp_path: Path
) -> None:
    _arrive(store, FakeMailbox(), tmp_path)
    (claimed,) = store.claim_new()
    other = dataclasses.replace(ACCOUNT, address="neu@anders.test", user="neu@anders.test")
    with pytest.raises(MailError):
        store.queue_reply(claimed, other, "Hallo")


@pytest.mark.parametrize(
    "body", ["on the fifteenth", "the twentieth day", "siehe example.\u092d\u093e\u0930\u0924"]
)
def test_39_r2_ordinals_and_combining_scripts_ask(body: str) -> None:
    assert reply_concern(body, allowed_link_domains=[]) == "rule:mail.reply_unusual"


@pytest.mark.parametrize("body", ["z.B. morgen früh.", "It was fortunate, talk soon."])
def test_39_r2_ordinary_words_still_go(body: str) -> None:
    assert reply_concern(body, allowed_link_domains=[]) is None
