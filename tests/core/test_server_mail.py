"""New mail with the PC off (PLAN §14, plan-audit 3.06): the core says that a mail came, never who or what."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path

import imapclient
import pytest
from ace_core.mail import ImapMailbox, MailPermanent, MailSettings, MailStore
from ace_core.serve import _server_mail
from ace_core.server_mail import SERVER_NOTE, ServerMail, mail_text
from ace_desktop.cli import MAIL_SERVER_KEYS
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitch
from imapclient.exceptions import LoginError
from loguru import logger

from .mail_fakes import ACCOUNT, FakeMailbox, make_mail

ROOT = Path(__file__).resolve().parents[2]


class Box(FakeMailbox):
    """The server never fetches a mail — not even headers (sender/subject are ``sensitive``)."""

    def __init__(self) -> None:
        super().__init__()
        self.on_select: Callable[[], None] = lambda: None

    def select(self, folder, *, readonly=False):  # noqa: ANN001, ANN201
        state = super().select(folder, readonly=readonly)
        self.on_select()
        return state

    def fetch(self, uids, *, headers_only=False):  # noqa: ANN001, ANN201
        raise AssertionError("der Server holt nie eine Mail")


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.box = Box()
        self.store = MailStore(Database(tmp_path / "core.db"))
        self.sent: list[str] = []
        self.paired = True
        self.pc = False
        self.kill = KillSwitch(tmp_path / "STOP")
        self.mail = ServerMail(
            self.store, ACCOUNT.id, "INBOX", lambda: self.box, self.send,
            pc_here=lambda: self.pc, killswitch=self.kill, poll_s=0.01,
        )  # fmt: skip

    async def send(self, text: str) -> bool:
        if self.paired:
            self.sent.append(text)
        return self.paired

    def tick(self) -> int:
        return asyncio.run(self.mail.tick())

    def arrive(self, **kwargs: object) -> None:
        self.box.folders["INBOX"].add(make_mail(**kwargs))  # type: ignore[arg-type]

    def last_uid(self) -> int | None:
        cursor = self.store.cursor(ACCOUNT.id, "INBOX")
        return None if cursor is None else cursor.last_uid


@pytest.fixture
def world(tmp_path: Path) -> World:
    w = World(tmp_path)
    w.arrive(subject="alt")
    w.tick()  # baseline: what was there before is never announced
    return w


def test_a_mail_with_the_pc_off_comes_once_without_sender_or_subject(world: World) -> None:
    world.arrive(sender="Kunde Klaus <klaus@kunde.test>", subject="Preisfrage")
    assert world.tick() == 1 and world.sent == [mail_text(1)]
    text = world.sent[0]
    assert "klaus" not in text.lower() and "Preis" not in text and SERVER_NOTE in text
    assert world.tick() == 0 and len(world.sent) == 1
    assert world.box.readonly is True  # never touches the PC's flags


def test_the_baseline_never_announces_old_mail(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.arrive()
    w.arrive()
    assert w.tick() == 0 and w.tick() == 0 and w.sent == []


def test_several_mails_are_one_message(world: World) -> None:
    world.arrive(message_id="<a@x.test>")
    world.arrive(sender="news@shop.test", headers={"List-Id": "<news.shop.test>"})  # counted too (no headers)
    assert world.tick() == 2 and world.sent == [mail_text(2)]


def test_a_connected_pc_says_it_itself_and_nothing_comes_later(world: World) -> None:
    world.pc = True
    world.arrive()
    assert world.tick() == 0
    world.pc = False
    assert world.tick() == 0 and world.sent == []


def test_not_paired_tells_next_round(world: World) -> None:
    world.paired = False
    world.arrive()
    assert world.tick() == 0
    world.paired = True
    world.arrive(message_id="<b@x.test>")
    assert world.tick() == 2 and world.sent == [mail_text(2)]


def test_not_aus_fetches_nothing_and_tells_afterwards(world: World) -> None:
    world.kill.trigger("test")
    world.arrive()
    world.box.fail = AssertionError("im Not-Aus wird nichts geholt")
    assert world.tick() == 0 and world.sent == []
    world.kill.clear("noah")
    world.box.fail = None
    assert world.tick() == 1


def test_not_aus_during_the_round_moves_and_says_nothing(world: World) -> None:
    before = world.last_uid()
    world.arrive()
    world.box.on_select = lambda: world.kill.trigger("test")
    assert world.tick() == 0 and world.sent == [] and world.last_uid() == before
    world.kill.clear("noah")
    world.box.on_select = lambda: None
    assert world.tick() == 1


def test_not_aus_while_connecting_selects_nothing(world: World) -> None:
    world.box.readonly = None

    def connect() -> Box:
        world.kill.trigger("test")
        return world.box

    world.mail._connect = connect  # noqa: SLF001
    world.arrive()
    assert world.tick() == 0 and world.box.readonly is None and world.sent == []


def test_not_aus_while_reading_the_cursor_searches_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = world.store.cursor

    def cursor_then_stop(*args: str) -> object:
        world.kill.trigger("test")
        return read(*args)

    monkeypatch.setattr(world.store, "cursor", cursor_then_stop)
    monkeypatch.setattr(world.box, "uids_after", lambda last: pytest.fail("im Not-Aus gesucht"))
    world.arrive()
    assert world.tick() == 0 and world.sent == []


def test_not_aus_during_the_baseline_sets_no_cursor(tmp_path: Path) -> None:
    w = World(tmp_path)
    w.arrive()
    w.box.on_select = lambda: w.kill.trigger("test")
    assert w.tick() == 0 and w.last_uid() is None


def test_not_aus_right_after_telling_keeps_the_cursor(world: World) -> None:
    before = world.last_uid()
    world.arrive()

    async def send_then_stop(text: str) -> bool:
        world.sent.append(text)
        world.kill.trigger("test")
        return True

    world.mail._send = send_then_stop  # noqa: SLF001
    assert world.tick() == 0 and world.last_uid() == before  # at worst said once more after the Not-Aus


def test_a_rebuilt_mailbox_starts_a_new_baseline(world: World) -> None:
    world.box.folders["INBOX"].uidvalidity = 7
    world.arrive()
    assert world.tick() == 0
    world.arrive()
    assert world.tick() == 1


def test_a_rejected_login_stops_the_clock_and_logs_no_text(world: World) -> None:
    world.box.fail = MailPermanent("Anmeldung abgelehnt: pw-geheim-123")
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)))
    try:
        asyncio.run(
            asyncio.wait_for(world.mail.run(), 2)
        )  # returns by itself: never hammers a wrong password
    finally:
        logger.remove(sink)
    assert lines and not any("pw-geheim-123" in line for line in lines)


def test_a_login_error_is_permanent_whatever_its_wording(monkeypatch: pytest.MonkeyPatch) -> None:
    class Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def login(self, user: str, password: str) -> None:
            raise LoginError("Invalid credentials pw-geheim-123")

    monkeypatch.setattr(imapclient, "IMAPClient", Client)
    with pytest.raises(MailPermanent) as caught:
        ImapMailbox(ACCOUNT, MailSettings(enabled=True))
    assert "pw-geheim-123" not in str(caught.value)


def test_only_with_mail_on_and_a_login_on_the_server(tmp_path: Path) -> None:
    db = Database(tmp_path / "core.db")
    kill = KillSwitch(tmp_path / "STOP")
    login = {"MAIL_IMAP_HOST": "imap.example.test", "MAIL_USER": "ace@noah.test", "MAIL_PASSWORD": "pw"}

    async def send(text: str) -> bool:
        return True

    config = ROOT / "config"
    assert _server_mail(db, send, kill, config, None, lambda: False) is None
    assert _server_mail(db, send, kill, config, {"MAIL_IMAP_HOST": "x"}.get, lambda: False) is None
    assert _server_mail(db, send, kill, config, login.get, lambda: False) is not None  # no SMTP needed
    assert _server_mail(db, send, kill, tmp_path, login.get, lambda: False) is None  # no mail.yaml


def test_the_pipe_commands_match_what_the_server_accepts() -> None:
    settable = re.search(
        r"^CRED_SETTABLE='\^\((.+?)\)\$'", (ROOT / "deploy/vps/setup.sh").read_text("utf-8"), re.M
    )
    assert settable is not None
    for _name, cred in MAIL_SERVER_KEYS.values():
        assert cred in settable.group(1).split("|")
