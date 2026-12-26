"""In-memory stand-ins for the mailbox and SMTP (M6b tests). The protocol-level fakes are in
``mail_servers``."""

from __future__ import annotations

import email
import email.policy
import smtplib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage

from ace_core.mail import Fetched, FolderState, MailAccount, MailError, MailTransient
from ace_kernel.clock import to_wire

ACCOUNT = MailAccount(
    imap_host="imap.example.test",
    smtp_host="smtp.example.test",
    user="ace@noah.test",
    address="ace@noah.test",
    password=lambda: "pw-geheim-123",
)


def make_mail(
    *,
    sender: str = "Kunde Klaus <klaus@kunde.test>",
    subject: str = "Frage zur Lieferung",
    text: str = "Hallo, wann kommt meine Bestellung?",
    message_id: str | None = "<m1@kunde.test>",
    headers: dict[str, str] | None = None,
    html: str | None = None,
    attachment: tuple[str, bytes] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ACCOUNT.address
    msg["Subject"] = subject
    msg["Date"] = "Fri, 02 Oct 2026 10:00:00 +0200"
    if message_id:
        msg["Message-ID"] = message_id
    for key, value in (headers or {}).items():
        msg[key] = value
    msg.set_content(text)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    if attachment is not None:
        msg.add_attachment(
            attachment[1], maintype="application", subtype="octet-stream", filename=attachment[0]
        )
    return bytes(msg)


@dataclass
class Folder:
    uidvalidity: int = 1
    uidnext: int = 1
    messages: dict[int, tuple[bytes, datetime]] = field(default_factory=dict)

    def add(self, raw: bytes, internal: datetime | None = None) -> int:
        uid = self.uidnext
        self.messages[uid] = (
            raw,
            internal or datetime(2026, 10, 2, 8, 0, tzinfo=UTC) + timedelta(minutes=uid),
        )
        self.uidnext += 1
        return uid


class FakeMailbox:
    def __init__(self) -> None:
        self.folders: dict[str, Folder] = {"INBOX": Folder(), "Sent": Folder()}
        self.selected = "INBOX"
        self.fail: Exception | None = None
        self.fetches: list[list[int]] = []
        self.readonly: bool | None = None

    def _check(self) -> None:
        if self.fail is not None:
            raise self.fail

    def select(self, folder: str, *, readonly: bool = False) -> FolderState:
        self._check()
        self.selected = folder
        self.readonly = readonly
        f = self.folders[folder]
        return FolderState(f.uidvalidity, f.uidnext)

    def uids_after(self, last_uid: int) -> list[int]:
        self._check()
        uids = sorted(self.folders[self.selected].messages)
        # like IMAP "n:*": the highest UID is always part of the answer
        return sorted({u for u in uids if u > last_uid} | ({uids[-1]} if uids else set()))

    def uids_since(self, day: date) -> list[int]:
        self._check()
        return sorted(u for u, (_r, t) in self.folders[self.selected].messages.items() if t.date() >= day)

    def sizes(self, uids: list[int]) -> dict[int, int]:
        self._check()
        return {u: len(self.folders[self.selected].messages[u][0]) for u in uids}

    def fetch(self, uids: list[int], *, headers_only: bool = False) -> dict[int, Fetched]:
        self._check()
        self.fetches.append(list(uids))
        out = {}
        for u in uids:
            raw, internal = self.folders[self.selected].messages[u]
            body = raw.split(b"\n\n", 1)[0] + b"\n\n" if headers_only else raw
            out[u] = Fetched(raw=body, internal=to_wire(internal), size=len(raw))
        return out

    def has_message_id(self, folder: str, message_id: str) -> bool:
        self._check()
        for raw, _t in self.folders[folder].messages.values():
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            if str(msg.get("Message-ID", "")).strip() == message_id:
                return True
        return False

    def append(self, folder: str, raw: bytes) -> None:
        self._check()
        self.folders[folder].add(raw)

    def wait(self, seconds: float, keep_going: Callable[[], bool]) -> bool:
        return False

    def close(self) -> None:
        pass


class FakeSession:
    def __init__(self, smtp: FakeSmtp) -> None:
        self._smtp = smtp

    def data(self, raw: bytes) -> None:
        if self._smtp.data_error is not None:
            raise self._smtp.data_error
        self._smtp.sent.append(raw)
        if self._smtp.mailbox is not None and self._smtp.server_copies:
            self._smtp.mailbox.append("Sent", raw)

    def close(self) -> None:
        self._smtp.closed += 1


class FakeSmtp:
    def __init__(self, mailbox: FakeMailbox | None = None, *, server_copies: bool = False) -> None:
        self.sent: list[bytes] = []
        self.opened: list[tuple[str, list[str]]] = []
        self.open_error: MailError | None = None
        self.data_error: Exception | None = None
        self.closed = 0
        self.mailbox = mailbox
        self.server_copies = server_copies

    def open(self, sender: str, recipients: list[str]) -> FakeSession:
        if self.open_error is not None:
            raise self.open_error
        self.opened.append((sender, recipients))
        return FakeSession(self)


TRANSIENT = MailTransient("Netz weg")
DATA_4XX = smtplib.SMTPDataError(451, b"try later")
DATA_5XX = smtplib.SMTPDataError(554, b"rejected")
