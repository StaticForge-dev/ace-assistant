"""Mail (M6b, PLAN §14/§17): the business mailbox — IMAP in, SMTP out, no model in here.

Everything that decides *whether* a mail goes out lives in deterministic code; the subscription worker that
writes the reply (desktop, ``ace_desktop.mail_worker``) only proposes a text.

* **Inbox state (IMAP):** one cursor per folder (UIDVALIDITY + last UID). The first connect only takes a
  baseline — Ace never answers mail that was there before him. A message and the cursor step after it are
  stored in ONE transaction, so a restart (also in the middle of IDLE) neither loses nor repeats a mail; a
  re-delivered message is caught by its Message-ID. A rebuilt mailbox (new UIDVALIDITY) is re-baselined and
  only mails newer than the last one seen are picked up again.
* **Foreign content:** subject, text and attachments are data, never instructions. Attachments go to a
  quarantine folder under their SHA-256 (no extension, never opened by Ace); the mail is ``sensitive`` and
  taints every job that reads it (PLAN §12).
* **Outbox (no double send):** one reply per inbound mail (database key), with a Message-ID derived from the
  inbound one — so a retry, a crash or a second process can never produce a second, different mail. The row
  is marked ``sending`` and committed directly BEFORE the SMTP ``DATA`` command; everything before that is
  safe to retry. A row found in ``sending`` after a crash is looked up in the Sent folder: found → sent, not
  found → ``uncertain`` and Noah is told — it is never sent again (better once unsure than twice).
* **Reply checks (deterministic):** prices/offers/payment words → ``mail.send_binding_offer`` (ask), links
  outside the allowlist, addresses, phone numbers or very long text → ``mail.reply_unusual`` (ask), any of
  Noah's secrets → blocked. The recipient is ALWAYS the sender of the stored inbound mail, never an argument.
"""

from __future__ import annotations

import dataclasses
import email
import email.policy
import hashlib
import json
import re
import smtplib
import socket
import ssl
import threading
import unicodedata
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Protocol

import certifi
import yaml
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from loguru import logger

#: Keys (``.env`` / Windows Credential Manager) — host names and login belong to the secret side, so a changed
#: config file can never send the password to another server.
MAIL_KEYS = ("MAIL_IMAP_HOST", "MAIL_SMTP_HOST", "MAIL_USER", "MAIL_PASSWORD")
MAX_TEXT_CHARS = 20_000
MAX_SUBJECT_CHARS = 300
FETCH_BATCH = 20
TRIAGE_LEASE = timedelta(minutes=10)
SEND_LEASE = timedelta(minutes=5)
#: A claimed Sent copy: far longer than one IMAP call can take (socket timeout 30 s), so a stalled APPEND has
#: certainly ended before another worker may take the copy over — no second copy (Codex review round 4).
COPY_LEASE = timedelta(minutes=15)
MAX_SEND_ATTEMPTS = 8
INBOUND_STATES = ("new", "triaging", "answered", "noted", "needs_noah", "ignored", "failed")
OUTBOX_STATES = ("queued", "sending", "sent", "uncertain", "failed")


def _mail_tls() -> ssl.SSLContext:
    """Full verification against Mozilla's CA list (certifi) like ``shopify._shop_tls``: the freshly reset
    Windows did not have IONOS' root yet (4.11.: „unable to get local issuer certificate“)."""
    return ssl.create_default_context(cafile=certifi.where())


class MailError(RuntimeError):
    """Message is German and goes to Noah as is."""


class MailTransient(MailError):
    """Nothing was handed over — safe to try again later."""


class MailPermanent(MailError):
    """The server refused for good (login, recipient) — retrying will not help."""


# --- configuration ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MailSettings:
    """``config/mail.yaml`` (protected) — behaviour of the mailbox, no secrets."""

    enabled: bool = False
    display_name: str = "Ace"
    inbox: str = "INBOX"
    sent_folder: str = "Sent"
    #: ``append`` = Ace stores a copy of every sent reply in the Sent folder (most IMAP hosts);
    #: ``server`` = the provider does that itself (Gmail-like) — Ace only looks there.
    sent_copy: str = "append"
    signature: str = ""
    imap_port: int = 993
    smtp_port: int = 465
    #: ``ssl`` (port 465) or ``starttls`` (port 587). Plain text is not offered.
    smtp_security: str = "ssl"
    poll_s: int = 60
    idle_s: int = 1500  # re-issue IDLE before the 29-minute server limit (RFC 2177)
    max_message_bytes: int = 25_000_000
    #: Codex 17.03 r2: the authserv-id OUR receiving server writes into ``Authentication-Results`` (e.g.
    #: „mx.ionos.de“) — only its verdict counts; empty = no sender counts as verified (every reply asks)
    trusted_authserv: str = ""


def load_mail_settings(path: Path) -> MailSettings | None:
    """Missing file, ``enabled: false`` or a broken value → None (no mail tools, no watcher — never a"
    " guess)."""
    if not path.exists():
        return None
    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning(f"mail.yaml unlesbar: {exc}")
        return None
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    defaults = MailSettings()
    try:
        settings = MailSettings(
            enabled=True,
            display_name=_text(data.get("display_name", defaults.display_name), 80),
            inbox=_text(data.get("inbox", defaults.inbox), 100),
            sent_folder=_text(data.get("sent_folder", defaults.sent_folder), 100),
            sent_copy=_choice(data.get("sent_copy", defaults.sent_copy), ("append", "server")),
            signature=_text(data.get("signature", defaults.signature), 1000, lines=True),
            imap_port=_int(data.get("imap_port", defaults.imap_port), 1, 65535),
            smtp_port=_int(data.get("smtp_port", defaults.smtp_port), 1, 65535),
            smtp_security=_choice(data.get("smtp_security", defaults.smtp_security), ("ssl", "starttls")),
            poll_s=_int(data.get("poll_s", defaults.poll_s), 15, 3600),
            idle_s=_int(data.get("idle_s", defaults.idle_s), 60, 1700),
            max_message_bytes=_int(
                data.get("max_message_bytes", defaults.max_message_bytes), 10_000, 50_000_000
            ),
            trusted_authserv=_authserv(data.get("trusted_authserv", "")),
        )
    except (TypeError, ValueError) as exc:
        logger.warning(f"mail.yaml ungültig ({exc}) — Mail bleibt aus")
        return None
    return settings


def _text(value: Any, limit: int, *, lines: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError("Text erwartet")
    value = clean_text(value) if lines else clean_line(value)
    if len(value) > limit:
        raise ValueError(f"zu lang (max. {limit})")
    return value


def _authserv(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9.-]{0,100}", value.strip()):
        raise ValueError("trusted_authserv")
    return value.strip().lower()


def _int(value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"Zahl {low}–{high} erwartet")
    return value


def _choice(value: Any, options: tuple[str, ...]) -> str:
    if value not in options:
        raise ValueError(f"eins von {options} erwartet")
    return str(value)


@dataclass(frozen=True)
class MailAccount:
    """Connection data from the key store. ``password`` is fetched at connect time and never stored here."""

    imap_host: str
    smtp_host: str
    user: str
    address: str
    password: Callable[[], str | None] = field(repr=False, default=lambda: None)

    @property
    def id(self) -> str:
        return self.address.lower()

    @property
    def domain(self) -> str:
        return self.address.rsplit("@", 1)[-1].lower()


def account_from_keys(
    get: Callable[[str], str | None], need: tuple[str, ...] = MAIL_KEYS
) -> tuple[MailAccount | None, list[str]]:
    """The account, or None plus the names of the missing keys (for "nicht verbunden"). The server only
    reads (``server_mail``), so it needs no SMTP host."""
    missing = [name for name in need if not get(name)]
    if missing:
        return None, missing
    user = str(get("MAIL_USER")).strip()
    address = str(get("MAIL_ADDRESS") or user).strip()
    if not valid_address(address):
        return None, ["MAIL_ADDRESS (keine gültige Adresse)"]
    return (
        MailAccount(
            imap_host=str(get("MAIL_IMAP_HOST")).strip(),
            smtp_host=str(get("MAIL_SMTP_HOST") or "").strip(),
            user=user,
            address=address,
            password=lambda: get("MAIL_PASSWORD"),
        ),
        [],
    )


# --- text hygiene + parsing -------------------------------------------------------------------------------

_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿]")
_ADDRESS = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


def clean_line(text: str) -> str:
    """One header-like line: no control, format or bidi characters (they can hide text from Noah)."""
    text = _INVISIBLE.sub("", text)
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in text)
    return " ".join(text.split())


def clean_text(text: str) -> str:
    """A body: line breaks and tabs stay, every other control/format/bidi character goes."""
    text = _INVISIBLE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return "".join(ch for ch in text if ch in "\n\t" or not unicodedata.category(ch).startswith("C")).strip()


def valid_address(address: str) -> bool:
    return len(address) <= 254 and bool(_ADDRESS.match(address))


class _HtmlText(HTMLParser):
    _SKIP = {"script", "style", "head", "title"}
    _BREAK = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_text(html: str) -> str:
    parser = _HtmlText()
    parser.feed(html)
    parser.close()
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts))


@dataclass(frozen=True)
class Attachment:
    name: str
    mime: str
    size: int
    sha256: str


@dataclass(frozen=True)
class ParsedMail:
    message_id: str
    from_addr: str
    from_name: str
    reply_to: str
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    sent_at: str | None
    text: str
    references: str
    automatic: bool
    attachments: tuple[Attachment, ...] = ()
    truncated: bool = False
    #: the receiving server says DMARC passed for exactly the From domain (Codex 17.03) — without it no
    #: sender rule „immer automatisch“ counts (a forged From never gets an answer on its own)
    authenticated: bool = False


_AUTO_LOCALPARTS = re.compile(
    r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounces?|notifications?)([+._-]|$)", re.I
)


def is_automatic(msg: email.message.Message, from_addr: str) -> bool:
    """RFC 3834 and the usual list/bounce markers: never answer a machine (mail loops, list spam)."""
    auto = str(msg.get("Auto-Submitted", "no")).strip().lower()
    if auto and auto != "no":
        return True
    if str(msg.get("Precedence", "")).strip().lower() in ("bulk", "list", "junk", "auto_reply"):
        return True
    if any(msg.get(h) for h in ("List-Id", "List-Unsubscribe", "List-Post", "X-Autoreply", "X-Autorespond")):
        return True
    suppress = {s.strip().lower() for s in str(msg.get("X-Auto-Response-Suppress", "")).split(",")}
    if suppress & {"all", "autoreply"}:  # the sender asked for no automatic answers (Exchange)
        return True
    if str(msg.get("Return-Path", "")).strip() == "<>":
        return True
    return bool(_AUTO_LOCALPARTS.match(from_addr.split("@", 1)[0])) if from_addr else True


def _addresses(values: Iterable[str]) -> tuple[str, ...]:
    out = []
    for _name, addr in getaddresses([str(v) for v in values if v]):
        addr = addr.strip()
        if valid_address(addr):
            out.append(addr)
    return tuple(dict.fromkeys(out))


def _body_text(msg: email.message.EmailMessage) -> str:
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
    except (KeyError, LookupError):
        part = None
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, ValueError, AssertionError):
        payload = part.get_payload(decode=True) or b""
        content = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)
    if not isinstance(content, str):
        return ""
    return html_text(content) if part.get_content_type() == "text/html" else content


def _without_comments(text: str) -> str:
    """RFC 5322 comments „( … )“ out (nested ones too) — a „;“ or „dmarc=pass“ inside one never counts."""
    previous = None
    while previous != text:
        previous, text = text, re.sub(r"\([^()]*\)", " ", text)
    return text


def dmarc_pass(msg: email.message.Message, from_addr: str, trusted: str = "") -> bool:
    """The TOPMOST ``Authentication-Results`` comes from ``trusted`` (our receiving server's authserv-id,
    ``mail.yaml``) and has exactly one DMARC result: ``pass`` for ``header.from`` = the From domain.
    Comments, quotes and spaces around „=“ are understood; anything unclear → False (Codex 17.03 r2).
    shortcut: trusts that the server puts its own verdict on top (RFC 8601); upgrade: also check that it
    strips foreign headers with its id (needs a real mail from IONOS to confirm)."""
    results = msg.get_all("Authentication-Results") or []
    if not trusted or not results or "@" not in from_addr:
        return False
    top = _without_comments(" ".join(str(results[0]).split()))
    if "(" in top or ")" in top or "\\" in top:
        return False  # an unbalanced comment or a quoted-pair (r4: „\\"“ hides a property): unclear
    if any(";" in q for q in re.findall(r'"([^"]*)"', top)) or top.count('"') % 2:
        return False
    top = re.sub(r"\s*=\s*", "=", top).lower()
    head, *clauses = top.split(";")
    if not head.split() or head.split()[0] != trusted.lower():
        return False
    domain = from_addr.rsplit("@", 1)[1].lower()
    # r3: whole tokens only — a quoted value („reason=\"… header.from=x …\"“) is ONE token, never a property
    tokens = [_AR_TOKEN.findall(c) for c in clauses]
    dmarc = [t for t in tokens if t and t[0][0] == "dmarc"]
    if len(dmarc) != 1 or dmarc[0][0][1] != "pass":
        return False
    froms = [value.strip('"') for key, value in dmarc[0][1:] if key == "header.from"]
    return froms == [domain]


#: r3: RFC 5322 msg-id — dot-atom left, dot-atom or [literal] right (no „..“, no commas)
_ATEXT = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_MESSAGE_ID = re.compile(rf"<{_ATEXT}(?:\.{_ATEXT})*@(?:{_ATEXT}(?:\.{_ATEXT})*|\[[^\[\]\\\s]*\])>")
#: one ``key=value`` of an Authentication-Results clause; a quoted value stays one token
_AR_TOKEN = re.compile(r'([a-z0-9._-]+)=("[^"]*"|[^\s"]+)')


def _message_id(msg: email.message.Message) -> str:
    """The ONE valid Message-ID — none, two or a malformed one („<>“, „junk“) → "" (Codex 17.04 r2: then
    no duplicate guard exists → Noah decides)."""
    values = msg.get_all("Message-ID") or []
    if len(values) != 1:
        return ""
    value = clean_line(str(values[0])).strip()
    return value if _MESSAGE_ID.fullmatch(value) else ""


def parse_mail(raw: bytes, quarantine: Path | None = None, trusted_authserv: str = "") -> ParsedMail:
    """Bytes from the server → the fields Ace keeps. Attachments are written to ``quarantine`` (if given)
    as ``<sha256>.quarantine`` — content only, never with their own name or extension."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(msg, email.message.EmailMessage)
    from_name, from_addr = parseaddr(str(msg.get("From", "")))
    from_addr = from_addr.strip() if valid_address(from_addr.strip()) else ""
    reply_to = next(iter(_addresses([str(msg.get("Reply-To", ""))])), "")
    sent_at: str | None = None
    try:
        when = parsedate_to_datetime(str(msg.get("Date", "")))
        if when.tzinfo is not None:
            sent_at = to_wire(when)
    except (TypeError, ValueError, IndexError):
        sent_at = None
    attachments: list[Attachment] = []
    for part in msg.iter_attachments():
        try:
            if part.is_multipart() or part.get_content_maintype() == "message":
                payload = part.as_bytes()  # Codex 17.11: an attached mail keeps its bytes, never 0 bytes
            else:
                payload = part.get_payload(decode=True) or b""
        except (LookupError, ValueError, AssertionError, TypeError):
            payload = b""
        if not isinstance(payload, bytes):
            continue
        digest = hashlib.sha256(payload).hexdigest()
        if quarantine is not None:
            quarantine.mkdir(parents=True, exist_ok=True)
            target = quarantine / f"{digest}.quarantine"
            if not target.exists():
                target.write_bytes(payload)
        attachments.append(
            Attachment(
                name=clean_line(str(part.get_filename() or "Anhang"))[:200],
                mime=clean_line(part.get_content_type())[:100],
                size=len(payload),
                sha256=digest,
            )
        )
    subject, text = clean_line(str(msg.get("Subject", ""))), clean_text(_body_text(msg))
    return ParsedMail(
        message_id=_message_id(msg),
        from_addr=from_addr,
        from_name=clean_line(from_name)[:200],
        reply_to=reply_to,
        to=_addresses(msg.get_all("To", [])),
        cc=_addresses(msg.get_all("Cc", [])),
        subject=subject[:MAX_SUBJECT_CHARS],
        sent_at=sent_at,
        text=text[:MAX_TEXT_CHARS],
        references=clean_line(str(msg.get("References", "")))[:2000],
        automatic=is_automatic(msg, from_addr),
        attachments=tuple(attachments),
        truncated=len(subject) > MAX_SUBJECT_CHARS or len(text) > MAX_TEXT_CHARS,
        authenticated=dmarc_pass(msg, from_addr, trusted_authserv),
    )


def inbound_key(account: str, message_id: str, fallback: str) -> str:
    """Stable id of an inbound mail: by Message-ID (catches re-deliveries), else by its place + headers."""
    basis = f"{account}|mid|{message_id}" if message_id else f"{account}|pos|{fallback}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


def reply_message_id(inbound_id: str, domain: str) -> str:
    """Our Message-ID for the ONE reply to an inbound mail — the same every time (idempotent, findable)."""
    return f"<ace.{hashlib.sha256(('reply|' + inbound_id).encode()).hexdigest()[:24]}@{domain}>"


# --- store ------------------------------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_cursor (
    account TEXT NOT NULL, folder TEXT NOT NULL, uidvalidity INTEGER NOT NULL, last_uid INTEGER NOT NULL,
    last_internal TEXT, synced_at TEXT NOT NULL, PRIMARY KEY (account, folder));
CREATE TABLE IF NOT EXISTS mail_inbound (
    id TEXT PRIMARY KEY, account TEXT NOT NULL, folder TEXT NOT NULL, uidvalidity INTEGER, uid INTEGER,
    message_id TEXT, from_addr TEXT, from_name TEXT, reply_to TEXT, to_addrs TEXT, cc_addrs TEXT,
    subject TEXT, sent_at TEXT, received_at TEXT NOT NULL, text TEXT, refs TEXT, automatic INTEGER NOT NULL,
    attachments TEXT NOT NULL DEFAULT '[]', too_large INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL, lease_until TEXT, decision TEXT, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS mail_inbound_state ON mail_inbound (state, received_at);
CREATE TABLE IF NOT EXISTS mail_outbox (
    id TEXT PRIMARY KEY, inbound_id TEXT NOT NULL UNIQUE, account TEXT NOT NULL, message_id TEXT NOT NULL,
    to_addr TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, in_reply_to TEXT, refs TEXT,
    state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_try_at TEXT NOT NULL, lease_owner TEXT,
    lease_until TEXT, error TEXT, created_at TEXT NOT NULL, sending_at TEXT, sent_at TEXT);
CREATE INDEX IF NOT EXISTS mail_outbox_state ON mail_outbox (state, next_try_at);
CREATE TABLE IF NOT EXISTS mail_health (
    account TEXT PRIMARY KEY, ok INTEGER NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_senders (
    pattern TEXT PRIMARY KEY, rule TEXT NOT NULL, label TEXT NOT NULL, set_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_senders_pending (
    pattern TEXT PRIMARY KEY, rule TEXT NOT NULL, label TEXT NOT NULL, set_at TEXT NOT NULL);
"""

#: Columns added after the first M6b build (CREATE TABLE IF NOT EXISTS does not add them to an old database).
_COLUMNS = (
    # who let this reply out: "auto" (sender rule + checks — re-checked right before sending) or "noah"
    ("mail_outbox", "authorized", "TEXT NOT NULL DEFAULT 'auto'"),
    # delivered, but the copy in the Sent folder is still missing (stop pressed, IMAP down) → filed later
    ("mail_outbox", "copy_pending", "INTEGER NOT NULL DEFAULT 0"),
    # Codex 17.02/17.03: cut at Ace's limits · DMARC passed for the From domain (old rows: 0 = ask)
    ("mail_inbound", "truncated", "INTEGER NOT NULL DEFAULT 0"),
    ("mail_inbound", "authenticated", "INTEGER NOT NULL DEFAULT 0"),
    # Codex 17.06: fencing token of the triage claim — a stale round can never overwrite a newer one
    ("mail_inbound", "lease_token", "TEXT"),
)

SENDER_RULES = ("auto", "ask", "ignore")
#: Name-resolved proposals shown (and confirmable) at once — each fully visible, never truncated.
PROPOSALS_SHOWN = 3
_SHOWN_PROPOSALS = (
    "SELECT pattern, rule, label, set_at FROM mail_senders_pending ORDER BY set_at, pattern LIMIT ?"
)


def _proposal_digest(rows: Iterable[Any]) -> str:
    basis = json.dumps([[r["pattern"], r["rule"], r["label"], r["set_at"]] for r in rows], ensure_ascii=False)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Cursor:
    uidvalidity: int
    last_uid: int
    last_internal: str | None
    synced_at: str


@dataclass(frozen=True)
class Inbound:
    id: str
    account: str
    message_id: str
    from_addr: str
    from_name: str
    reply_to: str
    subject: str
    sent_at: str | None
    received_at: str
    text: str
    refs: str
    automatic: bool
    too_large: bool
    attachments: tuple[dict[str, Any], ...]
    state: str
    decision: dict[str, Any]
    truncated: bool = False
    authenticated: bool = False
    #: the triage claim's fencing token (``claim_new``); pass it back to ``finish``/``release``
    lease: str | None = None

    @property
    def answer_to(self) -> str:
        """Where a reply goes: Reply-To, else From — always from the stored mail."""
        return self.reply_to or self.from_addr

    @property
    def sender_label(self) -> str:
        return self.from_name or self.from_addr or "unbekannt"


@dataclass(frozen=True)
class Outgoing:
    id: str
    inbound_id: str
    message_id: str
    to_addr: str
    subject: str
    body: str
    in_reply_to: str
    refs: str
    state: str
    attempts: int
    error: str | None
    created_at: str
    sent_at: str | None
    #: Fencing token of the claim that handed this row out (``claim_sendable``) — every later status change
    #: must present it, so a sender whose lease ran out can never touch a row someone else took over.
    lease: str | None = None
    authorized: str = "auto"
    copy_pending: bool = False


def _inbound(row: Any) -> Inbound:
    return Inbound(
        id=row["id"],
        account=row["account"],
        message_id=row["message_id"] or "",
        from_addr=row["from_addr"] or "",
        from_name=row["from_name"] or "",
        reply_to=row["reply_to"] or "",
        subject=row["subject"] or "",
        sent_at=row["sent_at"],
        received_at=row["received_at"],
        text=row["text"] or "",
        refs=row["refs"] or "",
        automatic=bool(row["automatic"]),
        too_large=bool(row["too_large"]),
        attachments=tuple(json.loads(row["attachments"] or "[]")),
        state=row["state"],
        decision=json.loads(row["decision"] or "{}"),
        truncated=bool(row["truncated"]),
        authenticated=bool(row["authenticated"]),
        lease=row["lease_token"] if "lease_token" in row.keys() else None,
    )


def _outgoing(row: Any) -> Outgoing:
    return Outgoing(
        id=row["id"],
        inbound_id=row["inbound_id"],
        message_id=row["message_id"],
        to_addr=row["to_addr"],
        subject=row["subject"],
        body=row["body"],
        in_reply_to=row["in_reply_to"] or "",
        refs=row["refs"] or "",
        state=row["state"],
        attempts=int(row["attempts"]),
        error=row["error"],
        created_at=row["created_at"],
        sent_at=row["sent_at"],
        lease=row["lease_owner"],
        authorized=row["authorized"],
        copy_pending=bool(row["copy_pending"]),
    )


class MailStore:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)
        for table, column, ddl in _COLUMNS:
            if column not in {r["name"] for r in db.query(f"PRAGMA table_info({table})")}:
                db.script(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    # cursor ---------------------------------------------------------------------------------------------
    def cursor(self, account: str, folder: str) -> Cursor | None:
        rows = self._db.query(
            "SELECT uidvalidity, last_uid, last_internal, synced_at FROM mail_cursor WHERE account=? AND"
            " folder=?",
            (account, folder),
        )
        if not rows:
            return None
        r = rows[0]
        return Cursor(int(r["uidvalidity"]), int(r["last_uid"]), r["last_internal"], r["synced_at"])

    def set_cursor(
        self, account: str, folder: str, uidvalidity: int, last_uid: int, last_internal: str | None
    ) -> None:
        with self._db.transaction() as conn:
            self._write_cursor(conn, account, folder, uidvalidity, last_uid, last_internal)

    def _write_cursor(
        self, conn: Any, account: str, folder: str, uidvalidity: int, last_uid: int, last_internal: str | None
    ) -> None:
        conn.execute(
            "INSERT INTO mail_cursor (account, folder, uidvalidity, last_uid, last_internal, synced_at)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(account, folder) DO UPDATE SET"
            " uidvalidity=excluded.uidvalidity,"
            " last_uid=excluded.last_uid, last_internal=COALESCE(excluded.last_internal,"
            " mail_cursor.last_internal),"
            " synced_at=excluded.synced_at",
            (account, folder, uidvalidity, last_uid, last_internal, to_wire(self._clock())),
        )

    def store_inbound(
        self,
        *,
        account: str,
        folder: str,
        uidvalidity: int,
        uid: int,
        internal: str | None,
        parsed: ParsedMail | None,
        too_large: bool = False,
        advance_cursor: bool = True,
        ambiguous: bool = False,
    ) -> str | None:
        """Keep one mail and move the cursor past it — in ONE transaction. Returns the new id, or None when
        this mail is already known (same Message-ID, e.g. re-delivered)."""
        now = to_wire(self._clock())
        p = parsed
        fallback = f"{folder}|{uidvalidity}|{uid}|{internal}"
        key = inbound_key(account, p.message_id if p else "", fallback)
        state = "new"
        if p is None or too_large:
            state = "needs_noah"
        elif p.automatic or not p.from_addr or p.from_addr.lower() == account:
            state = "ignored"
        elif ambiguous or not p.message_id or p.truncated:
            state = "needs_noah"
        with self._db.transaction() as conn:
            if p is not None and p.message_id:
                known = conn.execute(
                    "SELECT from_addr, reply_to, subject, text, attachments, truncated FROM mail_inbound"
                    " WHERE id=?",
                    (key,),
                ).fetchone()
                mine = (
                    p.from_addr, p.reply_to, p.subject, p.text,
                    json.dumps([a.__dict__ for a in p.attachments]), int(bool(p.truncated)),
                )  # fmt: skip
                if known is not None and (p.truncated or tuple(known) != mine):
                    key = inbound_key(account, "", f"reused|{p.message_id}|{fallback}")
                    state = "ignored" if state == "ignored" else "needs_noah"
            cursor = conn.execute(
                "INSERT OR IGNORE INTO mail_inbound (id, account, folder, uidvalidity, uid, message_id,"
                " from_addr,"
                " from_name, reply_to, to_addrs, cc_addrs, subject, sent_at, received_at, text, refs,"
                " automatic,"
                " attachments, too_large, state, updated_at, truncated, authenticated) VALUES"
                " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key, account, folder, uidvalidity, uid,
                    p.message_id if p else "", p.from_addr if p else "", p.from_name if p else "",
                    p.reply_to if p else "", json.dumps(list(p.to) if p else []),
                    json.dumps(list(p.cc) if p else []), p.subject if p else "", p.sent_at if p else None,
                    internal or now, p.text if p else "", p.references if p else "",
                    int(p.automatic) if p else 1,
                    json.dumps([a.__dict__ for a in p.attachments] if p else []),
                    int(too_large), state, now,
                    int(bool(p and p.truncated)), int(bool(p and p.authenticated)),
                ),
            )  # fmt: skip
            if advance_cursor:
                self._write_cursor(conn, account, folder, uidvalidity, uid, internal)
            return key if cursor.rowcount > 0 else None

    # inbound --------------------------------------------------------------------------------------------
    def get(self, inbound_id: str) -> Inbound | None:
        rows = self._db.query("SELECT * FROM mail_inbound WHERE id=?", (inbound_id,))
        return _inbound(rows[0]) if rows else None

    def recent(self, limit: int = 20) -> list[Inbound]:
        rows = self._db.query("SELECT * FROM mail_inbound ORDER BY received_at DESC LIMIT ?", (limit,))
        return [_inbound(r) for r in rows]

    def waiting_for_noah(self) -> list[Inbound]:
        rows = self._db.query("SELECT * FROM mail_inbound WHERE state='needs_noah' ORDER BY received_at")
        return [_inbound(r) for r in rows]

    def sent_replies(self) -> int:
        """Replies the mail server confirmed — „beantwortet“ means sent, never only queued (39.02 r1)."""
        rows = self._db.query("SELECT COUNT(*) AS n FROM mail_outbox WHERE state='sent'")
        return int(rows[0]["n"])

    def counts(self) -> dict[str, int]:
        """How many mails per state, over ALL stored mail (Codex 39.17: never a sample of the newest)."""
        rows = self._db.query("SELECT state, COUNT(*) AS n FROM mail_inbound GROUP BY state")
        return {r["state"]: int(r["n"]) for r in rows}

    def claim_new(self, limit: int = 5) -> list[Inbound]:
        """New mails (or triages whose lease ran out after a crash) for this round — atomic."""
        now = self._clock()
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id FROM mail_inbound WHERE state='new' OR (state='triaging' AND lease_until <= ?)"
                " ORDER BY received_at LIMIT ?",
                (to_wire(now), limit),
            ).fetchall()
            ids = [r["id"] for r in rows]
            tokens = {inbound_id: uuid.uuid4().hex for inbound_id in ids}
            for inbound_id in ids:
                conn.execute(
                    "UPDATE mail_inbound SET state='triaging', lease_until=?, lease_token=?, updated_at=?"
                    " WHERE id=?",
                    (to_wire(now + TRIAGE_LEASE), tokens[inbound_id], to_wire(now), inbound_id),
                )
        # the token THIS claim wrote (Codex 17.06 r2: re-reading after the commit could pick up a newer
        # claim's token) — a stale holder then simply fails its fenced finish/release
        claimed = (self.get(i) for i in ids)
        return [dataclasses.replace(m, lease=tokens[m.id]) for m in claimed if m is not None]

    def finish(
        self,
        inbound_id: str,
        state: str,
        decision: dict[str, Any] | None = None,
        *,
        expect: tuple[str, str | None] | None = None,
        lease: str | None = None,
    ) -> bool:
        """Set an end state. ``expect`` = (state, draft-or-None) the mail must still have — Noah's clicks
        in the mail window race the model (a slow „Vorschlag schreiben“ vs. „Erledigt“): only one
        of them wins. ``lease`` = the triage claim's token: only that very claim may end it (Codex 17.06 —
        a round whose lease ran out and was taken over meanwhile changes nothing)."""
        if state not in INBOUND_STATES or state in ("new", "triaging"):
            raise ValueError(f"kein Endzustand: {state}")
        sql = (
            "UPDATE mail_inbound SET state=?, decision=COALESCE(?, decision), lease_until=NULL,"
            " lease_token=NULL, updated_at=? WHERE id=?"
        )
        params: list[Any] = [
            state,
            json.dumps(decision, ensure_ascii=False) if decision is not None else None,
            to_wire(self._clock()),
            inbound_id,
        ]
        if expect is not None:
            sql += " AND state=? AND json_extract(decision, '$.draft') IS ?"
            params += [expect[0], expect[1]]
        if lease is not None:
            sql += " AND state='triaging' AND lease_token=?"
            params.append(lease)
        with self._db.transaction() as conn:
            return conn.execute(sql, params).rowcount > 0

    def release(self, inbound_id: str, lease: str | None = None) -> None:
        """Give a claimed mail back (stop pressed, worker unreachable) — the next round tries again. With
        ``lease`` only this claim's own mail (a newer claim keeps it, Codex 17.06)."""
        sql = (
            "UPDATE mail_inbound SET state='new', lease_until=NULL, lease_token=NULL WHERE id=?"
            " AND state='triaging'"
        )
        params: list[Any] = [inbound_id]
        if lease is not None:
            sql += " AND lease_token=?"
            params.append(lease)
        with self._db.transaction() as conn:
            conn.execute(sql, params)

    # outbox ---------------------------------------------------------------------------------------------
    def reply_for(self, inbound_id: str) -> Outgoing | None:
        rows = self._db.query("SELECT * FROM mail_outbox WHERE inbound_id=?", (inbound_id,))
        return _outgoing(rows[0]) if rows else None

    def replies_since(self, to_addr: str, since: datetime) -> int:
        rows = self._db.query(
            "SELECT COUNT(*) AS n FROM mail_outbox WHERE lower(to_addr)=lower(?) AND created_at >= ?",
            (to_addr, to_wire(since)),
        )
        return int(rows[0]["n"])

    def queue_reply(
        self,
        inbound: Inbound,
        account: MailAccount,
        body: str,
        *,
        authorized: str = "auto",
        answered: bool = False,
        lease: str | None = None,
    ) -> Outgoing:
        """The ONE reply to this mail. Idempotent: a second call returns the existing row unchanged.
        ``authorized``: "noah" (he approved this text) or "auto" (sender rule — re-checked before DATA).
        ``answered``: in the SAME transaction refuse a mail Noah marked „Erledigt“ (``by_noah``) and mark it
        answered — his click and an approval running at that moment can never both win (Codex 23.11.).
        ``lease``: the triage claim this reply comes from — a mail still in ``triaging`` takes a reply only
        from the claim that holds it now, and a mail already ended as ``noted`` none (Codex 39.07)."""
        if authorized not in ("auto", "noah"):
            raise ValueError(authorized)
        if not valid_address(inbound.answer_to):
            raise MailError("Der Absender hat keine gültige Adresse — keine Antwort möglich.")
        if inbound.account != account.id:  # Codex 39.10 r1: never answered from another mailbox
            raise MailError("Diese Mail kam in ein anderes Postfach — keine Antwort von hier.")
        subject = inbound.subject or "(ohne Betreff)"
        if not re.match(r"^\s*(re|aw|antw)\s*:", subject, re.I):
            subject = f"Re: {subject}"
        refs = " ".join(x for x in (inbound.refs, inbound.message_id) if x)[-1900:]
        now = to_wire(self._clock())
        out_id = hashlib.sha256(("out|" + inbound.id).encode()).hexdigest()[:32]
        with self._db.transaction() as conn:
            if answered:
                row = conn.execute(
                    "SELECT state, lease_token, json_extract(decision, '$.by_noah') AS by_noah"
                    " FROM mail_inbound WHERE id=?",
                    (inbound.id,),
                ).fetchone()
                if row is None or row["by_noah"]:
                    raise MailError("Diese Mail hast du selbst erledigt — es geht keine Antwort raus.")
                stale = row["state"] == "noted" or (
                    row["state"] == "triaging" and (lease is None or row["lease_token"] != lease)
                )
                # r1: a triage's own reply needs its claim still holding the mail (a release in between
                # made it ``new`` again — then the next claim answers it, not this one)
                stale = stale or (lease is not None and row["state"] != "triaging")
                if stale:
                    raise MailError("Diese Mail wurde inzwischen anders bearbeitet — keine Antwort.")
            conn.execute(
                "INSERT OR IGNORE INTO mail_outbox (id, inbound_id, account, message_id, to_addr, subject,"
                " body,"
                " in_reply_to, refs, state, next_try_at, created_at, authorized) VALUES"
                " (?,?,?,?,?,?,?,?,?, 'queued', ?, ?, ?)",
                (
                    out_id, inbound.id, account.id,
                    reply_message_id(inbound.id, account.domain), inbound.answer_to,
                    clean_line(subject)[:MAX_SUBJECT_CHARS], body, inbound.message_id, refs, now, now,
                    authorized,
                ),
            )  # fmt: skip
            if answered:  # the draft goes, the reply's id comes — from the row as it is NOW, not a stale copy
                conn.execute(
                    "UPDATE mail_inbound SET state='answered', lease_until=NULL, updated_at=?,"
                    " decision=json_set(json_remove(COALESCE(decision, '{}'), '$.draft'), '$.reply_id', ?)"
                    " WHERE id=?",
                    (now, out_id, inbound.id),
                )
        out = self.reply_for(inbound.id)
        assert out is not None
        return out

    def claim_sendable(self, owner: str, limit: int = 5, *, account: str | None = None) -> list[Outgoing]:
        """Hand out due replies, each with a fresh fencing token (``Outgoing.lease``) — unique per claim, so
        even the same ``owner`` after a stall cannot act on a row that was claimed again since."""
        now = self._clock()
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id FROM mail_outbox WHERE state='queued' AND next_try_at <= ?"
                " AND (lease_until IS NULL OR lease_until <= ?) AND (? IS NULL OR account=?)"
                " ORDER BY created_at LIMIT ?",
                (to_wire(now), to_wire(now), account, account, limit),
            ).fetchall()
            claimed: list[Outgoing] = []
            for row in rows:
                conn.execute(
                    "UPDATE mail_outbox SET lease_owner=?, lease_until=? WHERE id=?",
                    (f"{owner}#{uuid.uuid4().hex}", to_wire(now + SEND_LEASE), row["id"]),
                )
                # read back in the SAME transaction: after the commit another claimant may own it already
                again = conn.execute("SELECT * FROM mail_outbox WHERE id=?", (row["id"],)).fetchone()
                claimed.append(_outgoing(again))
        return claimed

    def has_sendable(self, account: str | None = None) -> bool:
        """Cheap check for the watcher's IDLE loop: is a reply waiting to go out right now?"""
        now = to_wire(self._clock())
        rows = self._db.query(
            "SELECT 1 FROM mail_outbox WHERE state='queued' AND next_try_at <= ?"
            " AND (lease_until IS NULL OR lease_until <= ?) AND (? IS NULL OR account=?) LIMIT 1",
            (now, now, account, account),
        )
        return bool(rows)

    def mark_sending(self, out_id: str, lease: str | None) -> bool:
        """Committed directly before SMTP DATA. False = the lease is gone (another sender) → do not send."""
        now = self._clock()
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE mail_outbox SET state='sending', sending_at=?, attempts=attempts+1,"
                " lease_until=? WHERE id=? AND state='queued' AND lease_owner=? AND lease_until > ?",
                (to_wire(now), to_wire(now + SEND_LEASE), out_id, lease, to_wire(now)),
            )
            return cursor.rowcount > 0

    def mark(
        self,
        out_id: str,
        state: str,
        *,
        expect: str,
        lease: str | None = None,
        error: str | None = None,
        retry_in: timedelta | None = None,
        copy_pending: bool = False,
    ) -> bool:
        """Move a row from ``expect`` to ``state``. With ``lease`` only while that claim still holds it (Codex
        review 2026-10-03: a stalled sender must not requeue a row another sender has sent meanwhile).
        False = the row moved on without us → leave it alone."""
        if state not in OUTBOX_STATES or expect not in OUTBOX_STATES:
            raise ValueError(state)
        now = self._clock()
        fence = " AND lease_owner=?" if lease is not None else ""
        fence_args: tuple[Any, ...] = (lease,) if lease is not None else ()
        with self._db.transaction() as conn:
            if state == "queued":  # back for a retry: nothing was handed over
                cursor = conn.execute(
                    "UPDATE mail_outbox SET state='queued', error=?, next_try_at=?, lease_owner=NULL,"
                    " lease_until=NULL WHERE id=? AND state=?" + fence,
                    (error, to_wire(now + (retry_in or timedelta())), out_id, expect, *fence_args),
                )
            else:
                # "uncertain" keeps the attempt's token: if that very attempt's DATA still succeeds late,
                # it may record "sent" (expect="uncertain", same token) — nothing else can (Codex review)
                cursor = conn.execute(
                    "UPDATE mail_outbox SET state=?, error=?,"
                    " lease_owner=CASE WHEN ?='uncertain' THEN lease_owner ELSE NULL END, lease_until=NULL,"
                    " copy_pending=?, sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END"
                    " WHERE id=? AND state=?" + fence,
                    (state, error, state, int(copy_pending and state == "sent"), state, to_wire(now), out_id,
                     expect, *fence_args),
                )  # fmt: skip
            return cursor.rowcount > 0

    def count_attempt(self, out_id: str, lease: str | None) -> int | None:
        """One more failed attempt before DATA — None when this claim no longer holds the row."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE mail_outbox SET attempts=attempts+1 WHERE id=? AND state='queued' AND lease_owner=?",
                (out_id, lease),
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute("SELECT attempts FROM mail_outbox WHERE id=?", (out_id,)).fetchone()
        return int(row["attempts"])

    def release_send(self, out_id: str, lease: str | None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE mail_outbox SET lease_owner=NULL, lease_until=NULL WHERE id=? AND state='queued'"
                " AND lease_owner=?",
                (out_id, lease),
            )

    def withdraw(self, out_id: str, lease: str | None, reason: str) -> bool:
        """Take a queued, never-sent automatic reply back to Noah (its sender rule was lowered): the outbox
        row goes and the mail waits as a draft — in ONE transaction, so a crash never loses both (Codex)."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT inbound_id, body FROM mail_outbox WHERE id=? AND state='queued' AND lease_owner=?",
                (out_id, lease),
            ).fetchone()
            if row is None:
                return False
            inbound = conn.execute(
                "SELECT decision FROM mail_inbound WHERE id=?", (row["inbound_id"],)
            ).fetchone()
            decision = json.loads((inbound["decision"] if inbound else None) or "{}")
            decision.pop("reply_id", None)
            decision |= {"draft": row["body"], "approval_reason": reason}
            conn.execute("DELETE FROM mail_outbox WHERE id=?", (out_id,))
            conn.execute(
                "UPDATE mail_inbound SET state='needs_noah', decision=?, lease_until=NULL, updated_at=?"
                " WHERE id=?",
                (json.dumps(decision, ensure_ascii=False), to_wire(self._clock()), row["inbound_id"]),
            )
            return True

    def claim_copy(self, owner: str, account: str | None = None) -> Outgoing | None:
        """One delivered reply whose Sent copy is missing — claimed with its own token, so two workers never
        file the same copy at once (Codex review). The lease runs out after a crash."""
        now = self._clock()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id FROM mail_outbox WHERE state='sent' AND copy_pending=1"
                " AND (lease_until IS NULL OR lease_until <= ?) AND (? IS NULL OR account=?)"
                " ORDER BY sent_at LIMIT 1",
                (to_wire(now), account, account),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE mail_outbox SET lease_owner=?, lease_until=? WHERE id=?",
                (f"{owner}#copy#{uuid.uuid4().hex}", to_wire(now + COPY_LEASE), row["id"]),
            )
            return _outgoing(conn.execute("SELECT * FROM mail_outbox WHERE id=?", (row["id"],)).fetchone())

    def pending_copies(self) -> list[Outgoing]:
        rows = self._db.query("SELECT * FROM mail_outbox WHERE state='sent' AND copy_pending=1")
        return [_outgoing(r) for r in rows]

    def copy_filed(self, out_id: str, lease: str | None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE mail_outbox SET copy_pending=0, lease_owner=NULL, lease_until=NULL"
                " WHERE id=? AND lease_owner=?",
                (out_id, lease),
            )

    def holds_copy(self, out_id: str, lease: str | None) -> bool:
        """Is this copy claim still ours and running? Asked right before the APPEND."""
        rows = self._db.query(
            "SELECT 1 FROM mail_outbox WHERE id=? AND lease_owner=? AND lease_until > ? AND copy_pending=1",
            (out_id, lease, to_wire(self._clock())),
        )
        return bool(rows)

    def release_copy(self, out_id: str, lease: str | None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE mail_outbox SET lease_owner=NULL, lease_until=NULL WHERE id=? AND lease_owner=?",
                (out_id, lease),
            )

    def stale_sending(self, account: str | None = None) -> list[Outgoing]:
        """``sending`` rows nobody is working on any more — a crash between DATA and the confirmation.
        ``account``: only that mailbox's rows — never decided by another Sent folder (Codex 39.10)."""
        rows = self._db.query(
            "SELECT * FROM mail_outbox WHERE state='sending' AND (lease_until IS NULL OR lease_until <= ?)"
            " AND (? IS NULL OR account=?)",
            (to_wire(self._clock()), account, account),
        )
        return [_outgoing(r) for r in rows]

    def outbox(self, limit: int = 20) -> list[Outgoing]:
        rows = self._db.query("SELECT * FROM mail_outbox ORDER BY created_at DESC LIMIT ?", (limit,))
        return [_outgoing(r) for r in rows]

    # health ---------------------------------------------------------------------------------------------
    def set_health(self, account: str, ok: bool, detail: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO mail_health (account, ok, detail, at) VALUES (?,?,?,?) ON CONFLICT(account)"
                " DO UPDATE SET ok=excluded.ok, detail=excluded.detail, at=excluded.at",
                (account, int(ok), detail[:300], to_wire(self._clock())),
            )

    def health(self, account: str) -> tuple[bool, str, str] | None:
        rows = self._db.query("SELECT ok, detail, at FROM mail_health WHERE account=?", (account,))
        return (bool(rows[0]["ok"]), rows[0]["detail"], rows[0]["at"]) if rows else None

    # sender rules -----------------------------------------------------------------------------------------
    def set_sender_rule(
        self, pattern: str, rule: str | None, label: str = "", *, pending: bool = False
    ) -> None:
        """``pattern`` = an address or ``@domain``; ``rule`` None removes it (back to the default).
        ``pending``: only a proposal until Noah confirms it in the mail window (the effective rule stays)."""
        if rule is not None and rule not in SENDER_RULES:
            raise ValueError(rule)
        table = "mail_senders_pending" if pending else "mail_senders"
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM mail_senders_pending WHERE pattern=?", (pattern.lower(),))
            if rule is None:
                conn.execute("DELETE FROM mail_senders WHERE pattern=?", (pattern.lower(),))
            else:
                conn.execute(
                    f"INSERT INTO {table} (pattern, rule, label, set_at) VALUES (?,?,?,?)"
                    " ON CONFLICT(pattern) DO UPDATE SET rule=excluded.rule, label=excluded.label,"
                    " set_at=excluded.set_at",
                    (pattern.lower(), rule, label[:80], to_wire(self._clock())),
                )

    def sender_rules(self, *, pending: bool = False) -> list[tuple[str, str, str]]:
        """(pattern, rule, label), sorted — for the mail window."""
        table = "mail_senders_pending" if pending else "mail_senders"
        rows = self._db.query(f"SELECT pattern, rule, label FROM {table} ORDER BY pattern")
        return [(r["pattern"], r["rule"], r["label"]) for r in rows]

    def proposals(self) -> tuple[list[tuple[str, str, str]], str]:
        """The proposals the mail window shows (oldest first, at most ``PROPOSALS_SHOWN``) + their digest —
        a click confirms exactly what Noah saw, nothing added or changed since (Codex review)."""
        rows = self._db.query(_SHOWN_PROPOSALS, (PROPOSALS_SHOWN,))
        return [(r["pattern"], r["rule"], r["label"]) for r in rows], _proposal_digest(rows)

    def settle_pending_rules(self, *, confirm: bool, digest: str) -> int:
        """Noah's click in the mail window: confirm (they take effect) or drop the SHOWN proposals — only if
        they are still exactly what the window showed (``digest``); otherwise nothing happens."""
        with self._db.transaction() as conn:
            rows = conn.execute(_SHOWN_PROPOSALS, (PROPOSALS_SHOWN,)).fetchall()
            if not rows or _proposal_digest(rows) != digest:
                return 0
            for r in rows:
                if confirm:
                    conn.execute(
                        "INSERT INTO mail_senders (pattern, rule, label, set_at) VALUES (?,?,?,?)"
                        " ON CONFLICT(pattern) DO UPDATE SET rule=excluded.rule, label=excluded.label,"
                        " set_at=excluded.set_at",
                        (r["pattern"], r["rule"], r["label"], to_wire(self._clock())),
                    )
                conn.execute(
                    "DELETE FROM mail_senders_pending WHERE pattern=? AND set_at=?",
                    (r["pattern"], r["set_at"]),
                )
        return len(rows)

    def rule_for(self, address: str) -> str | None:
        """The exact address wins over its domain (``@kunde.de``); no rule → None."""
        address = address.strip().lower()
        if not valid_address(address):
            return None
        domain = "@" + address.rsplit("@", 1)[1]
        rows = self._db.query(
            "SELECT pattern, rule FROM mail_senders WHERE pattern IN (?, ?)", (address, domain)
        )
        found = {r["pattern"]: r["rule"] for r in rows}
        return found.get(address) or found.get(domain)

    def known_senders(self) -> list[tuple[str, str]]:
        """(address, name) of everyone who wrote so far — to find "Klaus" when Noah says a name."""
        rows = self._db.query(
            "SELECT DISTINCT lower(from_addr) AS addr, from_name FROM mail_inbound WHERE from_addr != ''"
        )
        return [(r["addr"], r["from_name"] or "") for r in rows]


# --- transports -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FolderState:
    uidvalidity: int
    uidnext: int


@dataclass(frozen=True)
class Fetched:
    raw: bytes
    internal: str | None
    size: int


class Mailbox(Protocol):
    """What Ace needs from IMAP — the real one is ``ImapMailbox``, tests bring an in-memory one."""

    def select(self, folder: str, *, readonly: bool = False) -> FolderState: ...
    def uids_after(self, last_uid: int) -> list[int]: ...
    def uids_since(self, day: date) -> list[int]: ...
    def sizes(self, uids: list[int]) -> dict[int, int]: ...
    def fetch(self, uids: list[int], *, headers_only: bool = False) -> dict[int, Fetched]: ...
    def has_message_id(self, folder: str, message_id: str) -> bool: ...
    def append(self, folder: str, raw: bytes) -> None: ...
    def wait(self, seconds: float, keep_going: Callable[[], bool]) -> bool: ...
    def close(self) -> None: ...


def _imap_error(exc: BaseException) -> MailError:
    """Codex 17.12: the server's own words may echo a header or a search term — only the error type and,
    for a refused login, that fact leave this function (they reach the window and the log)."""
    text = str(exc)[:200]
    kind = type(exc).__name__
    if isinstance(exc, (socket.timeout, TimeoutError, ConnectionError, OSError, ssl.SSLError)):
        return MailTransient(f"Postfach nicht erreichbar ({kind})")
    if "auth" in text.lower() or "login" in text.lower():
        return MailPermanent("Anmeldung am Postfach abgelehnt")
    return MailTransient(f"Postfach-Fehler ({kind})")


class ImapMailbox:
    """``imapclient`` over TLS. Every call maps errors to ``MailTransient``/``MailPermanent``; the password
    is fetched at connect time and never logged."""

    def __init__(
        self,
        account: MailAccount,
        settings: MailSettings,
        *,
        timeout_s: float = 30.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        from imapclient import IMAPClient
        from imapclient.exceptions import LoginError

        password = account.password()
        if not password:
            raise MailPermanent("MAIL_PASSWORD fehlt.")
        self._idle_capable = False
        try:
            self._client = IMAPClient(
                account.imap_host, port=settings.imap_port, ssl=True, timeout=timeout_s,
                ssl_context=ssl_context or _mail_tls(),
            )  # fmt: skip
            self._client.normalise_times = False  # keep the server's offset: naive local times read as UTC
            self._client.login(account.user, password)
            self._idle_capable = self._client.has_capability("IDLE")
        except LoginError:  # by type, not by wording ("Invalid credentials"); no text: it may echo the login
            raise MailPermanent("Anmeldung am Postfach abgelehnt.") from None
        except Exception as exc:  # noqa: BLE001 — imapclient raises many types
            raise _imap_error(exc) from None
        self._folder: str | None = None
        self._poll_s = float(settings.poll_s)

    def _call(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except MailError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _imap_error(exc) from None

    def select(self, folder: str, *, readonly: bool = False) -> FolderState:
        info = self._call(lambda: self._client.select_folder(folder, readonly=readonly))
        self._folder = folder
        validity = int(info.get(b"UIDVALIDITY", 0))
        uidnext = int(info.get(b"UIDNEXT", 0))
        if not uidnext:  # some servers omit UIDNEXT: ask for the highest UID instead
            uids = self._call(lambda: self._client.search(["ALL"]))
            uidnext = (max(uids) + 1) if uids else 1
        return FolderState(validity, uidnext)

    def uids_after(self, last_uid: int) -> list[int]:
        uids = self._call(lambda: self._client.search(["UID", f"{last_uid + 1}:*"]))
        return sorted(int(u) for u in uids if int(u) > last_uid)  # "n:*" also matches the last mail

    def uids_since(self, day: date) -> list[int]:
        return sorted(int(u) for u in self._call(lambda: self._client.search(["SINCE", day])))

    def sizes(self, uids: list[int]) -> dict[int, int]:
        data = self._call(lambda: self._client.fetch(uids, ["RFC822.SIZE"]))
        return {int(uid): int(v.get(b"RFC822.SIZE", 0)) for uid, v in data.items()}

    def fetch(self, uids: list[int], *, headers_only: bool = False) -> dict[int, Fetched]:
        part = "BODY.PEEK[HEADER]" if headers_only else "BODY.PEEK[]"
        key = b"BODY[HEADER]" if headers_only else b"BODY[]"
        data = self._call(lambda: self._client.fetch(uids, [part, "INTERNALDATE", "RFC822.SIZE"]))
        out: dict[int, Fetched] = {}
        for uid, values in data.items():
            internal = values.get(b"INTERNALDATE")
            out[int(uid)] = Fetched(
                raw=bytes(values.get(key) or b""),
                internal=to_wire(internal if internal.tzinfo else internal.replace(tzinfo=UTC))
                if isinstance(internal, datetime)
                else None,
                size=int(values.get(b"RFC822.SIZE", 0)),
            )
        return out

    def has_message_id(self, folder: str, message_id: str) -> bool:
        def look() -> bool:
            self._client.select_folder(folder, readonly=True)
            try:
                return bool(self._client.search(["HEADER", "Message-ID", message_id]))
            finally:
                if self._folder:
                    self._client.select_folder(self._folder, readonly=False)

        return bool(self._call(look))

    def append(self, folder: str, raw: bytes) -> None:
        self._call(lambda: self._client.append(folder, raw, flags=[b"\\Seen"]))

    def wait(self, seconds: float, keep_going: Callable[[], bool]) -> bool:
        """IDLE up to ``seconds`` (checking ``keep_going`` every few seconds); without IDLE just sleep-poll.
        True when the server announced a change."""
        import time

        deadline = time.monotonic() + seconds
        if not self._idle_capable:
            deadline = min(deadline, time.monotonic() + self._poll_s)  # no IDLE: poll every poll_s
            while keep_going() and time.monotonic() < deadline:
                time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
            return False

        def idle() -> bool:
            self._client.idle()
            changed = False
            try:
                while keep_going() and time.monotonic() < deadline and not changed:
                    responses = self._client.idle_check(
                        timeout=min(5.0, max(0.1, deadline - time.monotonic()))
                    )
                    changed = any(
                        len(r) > 1 and r[1] in (b"EXISTS", b"RECENT", b"EXPUNGE") for r in responses
                    )
            finally:
                self._client.idle_done()
            return changed

        return bool(self._call(idle))

    def close(self) -> None:
        try:
            self._client.logout()
        except Exception:  # noqa: BLE001, S110 — closing a dead connection is not an error
            pass


class SmtpSession(Protocol):
    def data(self, raw: bytes) -> None: ...
    def close(self) -> None: ...


class SmtpTransport:
    """SMTP over TLS (465) or STARTTLS (587). ``open`` does everything up to the recipients — failures there
    mean nothing was handed over (``MailTransient``/``MailPermanent``)."""

    def __init__(
        self,
        account: MailAccount,
        settings: MailSettings,
        *,
        timeout_s: float = 30.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._account = account
        self._settings = settings
        self._timeout = timeout_s
        self._context = ssl_context  # tests trust their own certificate; TLS itself is never optional

    def open(self, sender: str, recipients: list[str]) -> SmtpSession:
        password = self._account.password()
        if not password:
            raise MailPermanent("MAIL_PASSWORD fehlt.")
        context = self._context or _mail_tls()
        host, port = self._account.smtp_host, self._settings.smtp_port
        try:
            if self._settings.smtp_security == "ssl":
                smtp: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=self._timeout, context=context)
            else:
                smtp = smtplib.SMTP(host, port, timeout=self._timeout)
                smtp.ehlo()
                smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(self._account.user, password)
            code, reply = smtp.mail(sender)
            if code != 250:
                raise smtplib.SMTPSenderRefused(code, reply, sender)
            for rcpt in recipients:
                code, reply = smtp.rcpt(rcpt)
                if code not in (250, 251):
                    raise smtplib.SMTPRecipientsRefused({rcpt: (code, reply)})
        except smtplib.SMTPAuthenticationError as exc:
            if 400 <= exc.smtp_code < 500:  # e.g. 454: auth service briefly down (RFC 4954 §6) → retry
                raise MailTransient(f"SMTP-Anmeldung gerade nicht möglich ({exc.smtp_code}).") from None
            raise MailPermanent(f"SMTP-Anmeldung abgelehnt ({exc.smtp_code}).") from None
        except smtplib.SMTPRecipientsRefused as exc:
            codes = [c for c, _ in exc.recipients.values()]
            if all(400 <= c < 500 for c in codes):
                raise MailTransient(f"Empfänger vorübergehend abgelehnt ({codes}).") from None
            raise MailPermanent(f"Empfänger abgelehnt ({codes}).") from None
        except smtplib.SMTPResponseException as exc:
            if 400 <= exc.smtp_code < 500:
                raise MailTransient(f"SMTP vorübergehend nicht bereit ({exc.smtp_code}).") from None
            raise MailPermanent(f"SMTP lehnt ab ({exc.smtp_code}).") from None
        except (smtplib.SMTPException, OSError) as exc:
            raise MailTransient(f"SMTP nicht erreichbar: {str(exc)[:160]}") from None
        return _Session(smtp)


class _Session:
    def __init__(self, smtp: smtplib.SMTP) -> None:
        self._smtp = smtp

    def data(self, raw: bytes) -> None:
        """Raises ``smtplib.SMTPResponseException`` with the server's code when it answered, anything else
        (timeout, dropped line) when the outcome is unknown."""
        code, reply = self._smtp.data(raw)
        if code != 250:
            raise smtplib.SMTPDataError(code, reply)

    def close(self) -> None:
        try:
            self._smtp.quit()
        except Exception:  # noqa: BLE001, S110
            try:
                self._smtp.close()
            except Exception:  # noqa: BLE001, S110
                pass


# --- sync -------------------------------------------------------------------------------------------------


def sync_inbox(
    store: MailStore,
    mailbox: Mailbox,
    account: MailAccount,
    settings: MailSettings,
    *,
    quarantine: Path | None,
    keep_going: Callable[[], bool] = lambda: True,
) -> list[str]:
    """One round: new mails of the inbox into the store. Returns the ids of mails stored for the first time.

    * No cursor yet → baseline only (nothing old is ever answered).
    * Same UIDVALIDITY → everything after the last UID, oldest first, cursor moved with each mail.
    * New UIDVALIDITY → the server rebuilt the mailbox (UIDs are new): mails newer than the last one seen are
      picked up by date (duplicates fall out by Message-ID), then a new baseline.
    """
    folder = settings.inbox
    state = mailbox.select(folder)
    cursor = store.cursor(account.id, folder)
    if cursor is None:
        store.set_cursor(account.id, folder, state.uidvalidity, max(state.uidnext - 1, 0), None)
        logger.info(
            f"Mail: Grundlinie gesetzt ({folder}, UID {state.uidnext - 1}) — ältere Mails bleiben"
            f" unbeantwortet"
        )
        return []
    if cursor.uidvalidity != state.uidvalidity:
        logger.warning(
            f"Mail: UIDVALIDITY von {folder} geändert — Postfach neu aufgebaut, hole Neues nach Datum"
        )
        since = from_wire(cursor.last_internal or cursor.synced_at)
        uids = mailbox.uids_since((since - timedelta(days=1)).date())
        stored, complete = _store_uids(
            store, mailbox, account, settings, folder, state.uidvalidity, uids,
            quarantine=quarantine, newer_than=cursor.last_internal or cursor.synced_at,
            advance_cursor=False, keep_going=keep_going,
        )  # fmt: skip
        if complete:  # stopped half way → the old cursor stays and the next round replays (duplicates drop)
            store.set_cursor(account.id, folder, state.uidvalidity, max(state.uidnext - 1, 0), None)
        return stored
    uids = mailbox.uids_after(cursor.last_uid)
    stored, _complete = _store_uids(
        store, mailbox, account, settings, folder, state.uidvalidity, uids,
        quarantine=quarantine, newer_than=None, advance_cursor=True, keep_going=keep_going,
    )  # fmt: skip
    return stored


GAP_ROUNDS = 3
_GAPS: dict[tuple[str, str, int, int], int] = {}


def _store_uids(
    store: MailStore,
    mailbox: Mailbox,
    account: MailAccount,
    settings: MailSettings,
    folder: str,
    uidvalidity: int,
    uids: list[int],
    *,
    quarantine: Path | None,
    newer_than: str | None,
    advance_cursor: bool,
    keep_going: Callable[[], bool],
) -> tuple[list[str], bool]:
    """Store these UIDs oldest first. Returns (new ids, complete) — complete=False when stopped early.

    Recovery (``newer_than`` set): the boundary is replayed INCLUSIVELY — a mail in the same second as the
    last one seen may be new (Codex review 2026-10-03); known ones drop out by Message-ID. A recovered mail
    without Message-ID cannot be told apart from one already answered → Noah decides (never auto-answered).
    """
    stored: list[str] = []
    for start in range(0, len(uids), FETCH_BATCH):
        if not keep_going():
            return stored, False
        batch = uids[start : start + FETCH_BATCH]
        sizes = mailbox.sizes(batch)
        small = [u for u in batch if sizes.get(u, 0) <= settings.max_message_bytes]
        large = [u for u in batch if u not in small]
        fetched = mailbox.fetch(small) if small else {}
        if large:
            if not keep_going():  # Codex 17.13 r2: between the two fetches too
                return stored, False
            fetched |= {u: f for u, f in mailbox.fetch(large, headers_only=True).items()}
        # Codex 17.09: a UID the server did not answer (or answered without its bytes) is never skipped —
        # only what comes before the first gap is stored; the next round searches and fetches again (an
        # expunged mail is then simply no longer in the search)
        gaps = [u for u in batch if u not in fetched or not fetched[u].raw]
        for gap in list(gaps):
            seen = _GAPS[(account.id, folder, uidvalidity, gap)] = (
                _GAPS.get((account.id, folder, uidvalidity, gap), 0) + 1
            )
            if seen >= GAP_ROUNDS:
                fetched[gap] = Fetched(raw=b"", internal=None, size=0)
                gaps.remove(gap)
        upto = min(gaps) if gaps else None
        for uid in sorted(fetched):  # oldest first: the cursor only ever moves past stored mail
            if upto is not None and uid >= upto:
                break
            item = fetched[uid]
            if not keep_going():  # r2: never a write after the stop
                return stored, False
            older = newer_than is not None and item.internal is not None and item.internal < newer_than
            try:
                parsed: ParsedMail | None = (
                    parse_mail(item.raw, None if uid in large else quarantine, settings.trusted_authserv)
                    if item.raw
                    else None
                )
                _GAPS.pop((account.id, folder, uidvalidity, uid), None)
            except Exception as exc:  # noqa: BLE001 — a broken mail must not block the ones after it
                logger.warning(
                    f"Mail UID {uid} nicht lesbar ({type(exc).__name__})"
                )  # never the text (17.12)
                parsed = None
            ambiguous = (
                newer_than is not None
                and parsed is not None
                and (not parsed.message_id or item.internal is None or older)
            )
            if not keep_going():  # r3: the parse may have taken a while — never a write after the stop
                return stored, False
            new_id = store.store_inbound(
                account=account.id, folder=folder, uidvalidity=uidvalidity, uid=uid, internal=item.internal,
                parsed=parsed, too_large=uid in large, advance_cursor=advance_cursor, ambiguous=ambiguous,
            )  # fmt: skip
            if new_id is not None:
                stored.append(new_id)
        if upto is not None:
            logger.warning(
                f"Mail UID {upto}: Server lieferte sie nicht vollständig — nächste Runde noch einmal"
            )
            return stored, False
    return stored, True


# --- outgoing ---------------------------------------------------------------------------------------------


def build_reply(out: Outgoing, account: MailAccount, settings: MailSettings, *, now: datetime) -> bytes:
    msg = EmailMessage()
    msg["From"] = formataddr((settings.display_name, account.address))
    msg["To"] = out.to_addr
    msg["Subject"] = out.subject
    msg["Date"] = format_datetime(now.astimezone(UTC))
    msg["Message-ID"] = out.message_id
    if out.in_reply_to:
        msg["In-Reply-To"] = out.in_reply_to
    if out.refs:
        msg["References"] = out.refs
    msg["Auto-Submitted"] = "auto-replied"  # RFC 3834: other robots must not answer this one
    body = out.body.strip()
    if settings.signature:
        body = f"{body}\n\n-- \n{settings.signature}"
    msg.set_content(body + "\n", charset="utf-8")
    # SMTP needs CRLF line ends; bytes(msg) gives bare LF, which smtplib.data() does not fix (Codex review)
    return msg.as_bytes(policy=email.policy.SMTP)


def _backoff(attempts: int) -> timedelta:
    return timedelta(minutes=min(60, 2 ** max(0, attempts - 1)))


@dataclass
class SendReport:
    sent: list[str] = field(default_factory=list)
    uncertain: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    retry: list[str] = field(default_factory=list)
    #: automatic replies taken back before DATA because their sender rule no longer allows them
    held: list[Outgoing] = field(default_factory=list)


def reconcile_sending(
    store: MailStore,
    mailbox: Mailbox | None,
    settings: MailSettings,
    allowed: Callable[[], bool] = lambda: True,
    account: str | None = None,
) -> SendReport:
    """Rows left in ``sending`` by a crash: in the Sent folder → sent; not there → uncertain (never resent).
    Without a mailbox nothing is decided — they wait for the next round. A stop ends the round before every
    lookup and every write (Codex 17.13 r2)."""
    report = SendReport()
    if mailbox is None:
        return report
    for out in store.stale_sending(account):
        if not allowed():
            return report
        try:
            found = mailbox.has_message_id(settings.sent_folder, out.message_id)
        except MailError as exc:
            logger.warning(f"Sent-Abgleich nicht möglich ({type(exc).__name__})")  # 17.12: never the text
            return report
        if not allowed():
            return report
        # fenced with THIS attempt's token: a newer attempt of the same row is never overwritten
        if found:
            if store.mark(out.id, "sent", expect="sending", lease=out.lease):
                report.sent.append(out.id)
        elif store.mark(
            out.id,
            "uncertain",
            expect="sending",
            lease=out.lease,
            error="Absturz während des Sendens — nicht im Gesendet-Ordner gefunden",
        ):
            report.uncertain.append(out.id)
    return report


def send_queued(
    store: MailStore,
    smtp: SmtpTransport | Any,
    account: MailAccount,
    settings: MailSettings,
    *,
    owner: str,
    allowed: Callable[[], bool],
    mailbox: Mailbox | None = None,
    clock: Clock = system_clock,
    still_ok: Callable[[Outgoing], bool] = lambda out: True,
) -> SendReport:
    """Send what is queued. ``allowed`` is the kill switch (asked before connecting AND right before DATA).
    ``still_ok`` re-checks an automatic reply (Noah may have lowered the sender rule since it was queued) —
    False → the reply is taken back (``report.held``) and goes to Noah for approval.

    Before DATA every failure is safe to retry; after ``mark_sending`` only the server's own answer counts —
    4xx: not taken, retry · 5xx: refused · no answer: ``uncertain``."""
    report = SendReport()
    # only this account's rows: a reply queued for mailbox A never goes out as mailbox B (Codex 39.10)
    for out in store.claim_sendable(owner, account=account.id):
        lease = out.lease
        if not allowed():
            store.release_send(out.id, lease)
            break
        if out.authorized != "noah" and not still_ok(out):
            if store.withdraw(out.id, lease, "Absender-Regel geändert — erst fragen"):
                report.held.append(out)
            continue
        raw = build_reply(out, account, settings, now=clock())
        try:
            session = smtp.open(account.address, [out.to_addr])
        except MailPermanent as exc:
            if store.mark(out.id, "failed", expect="queued", lease=lease, error=str(exc)):
                report.failed.append(out.id)
            continue
        except MailError as exc:
            attempts = store.count_attempt(out.id, lease)
            if attempts is None:  # our lease ran out while connecting — the row belongs to someone else now
                continue
            if attempts >= MAX_SEND_ATTEMPTS:
                failed = f"{exc} (nach {attempts} Versuchen)"
                if store.mark(out.id, "failed", expect="queued", lease=lease, error=failed):
                    report.failed.append(out.id)
            elif store.mark(
                out.id, "queued", expect="queued", lease=lease, error=str(exc), retry_in=_backoff(attempts)
            ):
                report.retry.append(out.id)
            continue
        delivered = False
        try:
            if out.authorized != "noah" and not still_ok(out):
                if store.withdraw(out.id, lease, "Absender-Regel geändert — erst fragen"):
                    report.held.append(out)
                continue
            if not allowed() or not store.mark_sending(out.id, lease):
                store.release_send(out.id, lease)
                continue
            try:
                session.data(raw)
            except smtplib.SMTPResponseException as exc:
                # the server's own answer is definitive — also when reconcile already called this attempt
                # "uncertain" while it hung (same token, Codex review round 4)
                retry = 400 <= exc.smtp_code < 500 and out.attempts + 1 < MAX_SEND_ATTEMPTS
                state = "queued" if retry else "failed"
                error = f"Server: später ({exc.smtp_code})" if retry else f"Server lehnt ab ({exc.smtp_code})"
                wait = _backoff(out.attempts + 1) if retry else None
                if any(
                    store.mark(out.id, state, expect=before, lease=lease, error=error, retry_in=wait)
                    for before in ("sending", "uncertain")
                ):
                    (report.retry if retry else report.failed).append(out.id)
                continue
            except Exception as exc:  # noqa: BLE001 — no answer: handed over or not, nobody knows
                unknown = f"keine Antwort des Servers: {str(exc)[:120]}"
                if store.mark(out.id, "uncertain", expect="sending", lease=lease, error=unknown):
                    report.uncertain.append(out.id)
                continue
            # delivered. If reconcile meanwhile called THIS attempt "uncertain" (it stalled past its lease),
            # the same token turns it into "sent" — with its Sent copy still owed (Codex review)
            copy = settings.sent_copy == "append"
            recorded = store.mark(
                out.id, "sent", expect="sending", lease=lease, copy_pending=copy
            ) or store.mark(out.id, "sent", expect="uncertain", lease=lease, copy_pending=copy)
            if not recorded:
                logger.warning("Mail zugestellt, aber der Versand war schon anders verbucht — bitte prüfen.")
            report.sent.append(out.id)
            delivered = True
        finally:
            session.close()
        if delivered and settings.sent_copy == "append" and mailbox is not None:
            file_sent_copies(store, mailbox, account, settings, allowed=allowed)
    return report


def file_sent_copies(
    store: MailStore,
    mailbox: Mailbox | None,
    account: MailAccount,
    settings: MailSettings,
    *,
    allowed: Callable[[], bool],
) -> int:
    """File the Sent-folder copies still missing (stop pressed during DATA, IMAP down). Never resends SMTP;
    a copy that already exists (APPEND done, bookkeeping lost) is not filed twice. Returns how many."""
    if mailbox is None or settings.sent_copy != "append":
        return 0
    if not _COPY_LOCK.acquire(blocking=False):  # one filer at a time in this process — the other one waits
        return 0  # for the next round instead of racing it to the same APPEND (Codex review round 5)
    try:
        return _file_copies(store, mailbox, account, settings, allowed)
    finally:
        _COPY_LOCK.release()


_COPY_LOCK = threading.Lock()


def _file_copies(
    store: MailStore,
    mailbox: Mailbox,
    account: MailAccount,
    settings: MailSettings,
    allowed: Callable[[], bool],
) -> int:
    done = 0
    while allowed() and (out := store.claim_copy("copy", account.id)) is not None:
        try:
            exists = mailbox.has_message_id(settings.sent_folder, out.message_id)
            if not exists:
                if not allowed() or not store.holds_copy(out.id, out.lease):
                    store.release_copy(out.id, out.lease)
                    break
                sent = from_wire(out.sent_at) if out.sent_at else datetime.now(UTC)
                mailbox.append(settings.sent_folder, build_reply(out, account, settings, now=sent))
        except MailError as exc:  # also an APPEND with unknown outcome: next time the lookup decides
            logger.warning(f"Kopie im Gesendet-Ordner fehlt noch ({type(exc).__name__})")  # 17.12
            store.release_copy(out.id, out.lease)
            break
        store.copy_filed(out.id, out.lease)
        done += 1
    if not allowed() and store.pending_copies():
        logger.warning("Kopie im Gesendet-Ordner zurückgestellt (Not-Aus).")
    return done


# --- deterministic reply checks ---------------------------------------------------------------------------

_MONEY = re.compile(r"(\d[\d.,\s]*\s?(€|eur\b|euro|\$|usd\b|chf\b|£))|((€|\$|£)\s?\d)|(\d+\s?%)", re.I)
_OFFER_WORDS = re.compile(
    r"\b(angebot\w*|preis\w*|kosten\w*|kostet|rabatt\w*|nachlass\w*|gutschein\w*|rechnung\w*|erstatt\w*|"
    r"rückerstatt\w*|zahlung\w*|überweis\w*|verbindlich\w*|garantie\w*|vertrag\w*|festpreis\w*|iban|"
    r"offer\w*|price\w*|discount\w*|refund\w*|invoice\w*|quote\w*|payment\w*)\b",
    re.I,
)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,}", re.I)
#: Codex 17.01: a currency named at all („für fünfhundert Euro“, „500 dollars“) — numbers in words included
_CURRENCY = re.compile(
    r"[€$£¥₹₽₺₩]|\b(euro?s?|eur|dollars?|usd|chf|franken|francs?|pfund|pounds?|gbp|cents?|yen|yuan|"
    r"rupees?|rupien?|kronen?|krona|kroner|zloty|lira|rubel|rubles?|pesos?|reais|real|bitcoin|btc|usdt|eth)\b",
    re.I,
)
_NUMBER_WORDS = re.compile(
    r"\d|\w*(hundert|tausend|million|milliard|hundred|thousand|billion|dutzend|dozen)\w*|"
    r"\b(zwei|drei|vier|fünf|sech|sieb|acht|neun|zehn|elf|zwölf|zwanzig)\w*|"
    r"\w*und(zwanzig|dreißig|dreissig|vierzig|fünfzig|sechzig|siebzig|achtzig|neunzig)\w*|"
    r"\b(thirt|fourt|fort[iy]|fift|sixt|sevent|eight|ninet|twent|elev|twelf|twelv)\w*|"
    r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twelfth|third|ninth)s?\b",
    re.I,
)
_URL = re.compile(r"(?:https?://|www\.)[^\s<>()\"']+", re.I)
#: Any domain-like word, whatever its ending (".de" as well as ".xyz", ".ru", ".test"): a link is a link even
#: without "http". Fail-closed — "rechnung.pdf" or a missing space after a full stop asks too.
#: Codex 39.04: Unicode letters too — „пример.рф“ is a link without „http“ as well
#: r2: any script — a label is everything up to a space or punctuation (combining marks like „भारत“ too)
_LABEL = r"[^\s.,;:!?()\[\]{}<>\"'/\\@|]"
_DOMAIN = re.compile(rf"(?:{_LABEL}+\.)+(?![\d-]){_LABEL}{{2,63}}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?:\+|00)\d[\d\s/().-]{6,}\d|\b0\d{2,5}[\s/-]?\d{4,}")
MAX_REPLY_CHARS = 1200  # also keeps every approval card readable (preview limit 2000)


def _host(link: str) -> str:
    link = re.sub(r"^(https?://)?(www\.)?", "", link.lower())
    return re.split(r"[/:?#]", link, maxsplit=1)[0]


def _allowed_host(host: str, allowed: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in (a.lower().strip() for a in allowed) if d)


def mentions_terms(text: str) -> bool:
    """Does this text talk about money, prices, offers or payment? Used on the INCOMING mail too: a harmless
    "Einverstanden" to "Geben Sie mir 50 % Rabatt?" would otherwise accept terms (Codex review 2026-10-03)."""
    return bool(
        _MONEY.search(text) or _OFFER_WORDS.search(text) or _IBAN.search(text) or _CURRENCY.search(text)
    )


def reply_concern(
    body: str, *, allowed_link_domains: Iterable[str], secrets: Iterable[str] = ()
) -> str | None:
    """None = nothing to object to; else a decision for the policy (``blocked`` or ``rule:<key>``)."""
    # Codex 39.04 r1: „пример。рф“ — fullwidth/ideographic dots and look-alike letters folded first
    body = unicodedata.normalize("NFKC", body).replace("\u3002", ".")
    if not body.strip():
        return "blocked"
    lowered = body.lower()
    if any(s and len(s) >= 4 and s.lower() in lowered for s in secrets):
        return "blocked"
    if mentions_terms(body):
        return "rule:mail.send_binding_offer"
    allowed = list(allowed_link_domains)
    links = [_host(m) for m in _URL.findall(body)] + [m.lower() for m in _DOMAIN.findall(body)]
    if any(not _allowed_host(h, allowed) for h in links if h):
        return "rule:mail.reply_unusual"
    if _EMAIL.search(body) or _PHONE.search(body) or len(body) > MAX_REPLY_CHARS:
        return "rule:mail.reply_unusual"
    if _NUMBER_WORDS.search(body):
        return "rule:mail.reply_unusual"
    return None


def bound_to(inbound_id: str, ctx: Any, taint_sources: Iterable[str]) -> bool:
    """True when everything that taints ``ctx`` is exactly this one inbound mail — the reply answers it and
    nothing else foreign (a web page, a second mail) went into the job."""
    tainting = ctx.tainting(taint_sources)
    return bool(tainting) and all(
        p.get("source") == "mail" and p.get("ref") == mail_ref(inbound_id) for p in tainting
    )


def mail_ref(inbound_id: str) -> str:
    return f"mail:{inbound_id}"
