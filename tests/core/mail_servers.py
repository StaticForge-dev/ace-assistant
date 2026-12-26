"""Tiny TLS IMAP + SMTP servers for the M6b contract tests: the real ``imapclient``/``smtplib`` talk to them.

Only what Ace uses is implemented (LOGIN, SELECT, UID SEARCH/FETCH, IDLE, APPEND; EHLO, AUTH PLAIN, MAIL,
RCPT, DATA). Certificates are generated per test session; the clients trust exactly that certificate.
"""

from __future__ import annotations

import base64
import datetime as dt
import email
import email.policy
import re
import socketserver
import ssl
import threading
from dataclasses import dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

USER = "ace@noah.test"
PASSWORD = "pw-geheim-123"


def make_certificate(directory: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.UTC)
    import ipaddress

    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return cert_path, key_path


def client_context(cert: Path) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=str(cert))


class _TlsServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, handler: type, cert: Path, key: Path) -> None:
        super().__init__(("127.0.0.1", 0), handler)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(str(cert), str(key))

    def get_request(self):  # noqa: ANN201
        sock, addr = super().get_request()
        return self.context.wrap_socket(sock, server_side=True), addr

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    def start(self) -> _TlsServer:
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


# --- IMAP -------------------------------------------------------------------------------------------------


@dataclass
class ImapFolder:
    uidvalidity: int = 7
    uidnext: int = 1
    messages: dict[int, tuple[bytes, dt.datetime]] = field(default_factory=dict)

    def add(self, raw: bytes, when: dt.datetime | None = None) -> int:
        uid = self.uidnext
        self.messages[uid] = (
            raw,
            when or dt.datetime(2026, 10, 2, 10, 0, tzinfo=dt.UTC) + dt.timedelta(minutes=uid),
        )
        self.uidnext += 1
        return uid


_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|\((.*?)\)|(\S+)')


def _tokens(text: str) -> list[str]:
    return [m.group(1) if m.group(1) is not None else (m.group(2) if m.group(2) is not None else m.group(3))
            for m in _TOKEN.finditer(text)]  # fmt: skip


def _message_id(raw: bytes) -> str:
    return str(email.message_from_bytes(raw, policy=email.policy.default).get("Message-ID", "")).strip()


def _uids(spec: str, folder: ImapFolder) -> list[int]:
    out: set[int] = set()
    top = max(folder.messages, default=0)
    for part in spec.split(","):
        if ":" in part:
            a, b = part.split(":")
            lo, hi = int(a), (top if b == "*" else int(b))
            lo, hi = min(lo, hi), max(lo, hi)
            out |= {u for u in folder.messages if lo <= u <= hi}
        else:
            out |= {int(part)} & set(folder.messages)
    return sorted(out)


class ImapHandler(socketserver.StreamRequestHandler):
    server: ImapServer

    def _send(self, text: str | bytes) -> None:
        self.wfile.write(text.encode() if isinstance(text, str) else text)
        self.wfile.flush()

    def _read_command(self) -> tuple[str, list[bytes]] | None:
        """One command line; literals ``{n}`` are read (after a continuation) and replaced by markers."""
        literals: list[bytes] = []
        text = ""
        while True:
            line = self.rfile.readline()
            if not line:
                return None
            chunk = line.decode("utf-8", "replace").rstrip("\r\n")
            m = re.search(r"\{(\d+)(\+?)\}$", chunk)
            if not m:
                return text + chunk, literals
            if not m.group(2):
                self._send("+ go ahead\r\n")
            literals.append(self.rfile.read(int(m.group(1))))
            text += chunk[: m.start()] + f"\x00{len(literals) - 1}\x00"

    def handle(self) -> None:  # noqa: C901 — a protocol switch
        state = self.server.state
        selected: str | None = None
        seen = 0
        self._send("* OK fake IMAP ready\r\n")
        while True:
            got = self._read_command()
            if got is None:
                return
            line, literals = got
            tag, _, rest = line.partition(" ")
            command, _, args = rest.partition(" ")
            command = command.upper()
            state.commands.append(f"{command} {args}".strip())
            if command == "UID":
                command, _, args = args.partition(" ")
                command = "UID " + command.upper()
            if command == "CAPABILITY":
                self._send("* CAPABILITY IMAP4rev1 IDLE\r\n" + f"{tag} OK done\r\n")
            elif command == "LOGIN":
                user, password = (
                    literals[int(t.strip("\x00"))].decode() if t.startswith("\x00") else t
                    for t in _tokens(args)
                )
                if (user, password) == (USER, PASSWORD):
                    self._send(f"{tag} OK logged in\r\n")
                else:
                    self._send(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n")
            elif command in ("SELECT", "EXAMINE"):
                selected = _tokens(args)[0]
                folder = state.folders[selected]
                seen = len(folder.messages)
                self._send(
                    f"* {seen} EXISTS\r\n* OK [UIDVALIDITY {folder.uidvalidity}] ok\r\n"
                    f"* OK [UIDNEXT {folder.uidnext}] ok\r\n* FLAGS (\\Seen)\r\n"
                    f"{tag} OK [READ-WRITE] done\r\n"
                )
            elif command == "UID SEARCH":
                folder = state.folders[selected or "INBOX"]
                words = _tokens(args)
                if words[:1] == ["UID"]:
                    found = _uids(words[1], folder)
                elif words[:1] == ["SINCE"]:
                    day = dt.datetime.strptime(words[1], "%d-%b-%Y").date()
                    found = [u for u, (_r, t) in sorted(folder.messages.items()) if t.date() >= day]
                elif words[:2] == ["HEADER", "Message-ID"]:
                    wanted = words[2]
                    found = [
                        u for u, (raw, _t) in sorted(folder.messages.items()) if _message_id(raw) == wanted
                    ]
                else:
                    found = sorted(folder.messages)
                self._send(f"* SEARCH {' '.join(map(str, found))}".rstrip() + f"\r\n{tag} OK done\r\n")
            elif command == "UID FETCH":
                folder = state.folders[selected or "INBOX"]
                spec, _, items = args.partition(" ")
                items = items.upper()
                for seq, uid in enumerate(_uids(spec, folder), start=1):
                    raw, when = folder.messages[uid]
                    parts: list[bytes] = [f"* {seq} FETCH (UID {uid}".encode()]
                    if "RFC822.SIZE" in items:
                        parts.append(f" RFC822.SIZE {len(raw)}".encode())
                    if "INTERNALDATE" in items:
                        parts.append(f' INTERNALDATE "{when.strftime("%d-%b-%Y %H:%M:%S +0000")}"'.encode())
                    if "BODY.PEEK[HEADER]" in items:
                        header = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0] + b"\r\n\r\n"
                        parts.append(f" BODY[HEADER] {{{len(header)}}}\r\n".encode() + header)
                    elif "BODY.PEEK[]" in items:
                        parts.append(f" BODY[] {{{len(raw)}}}\r\n".encode() + raw)
                    parts.append(b")\r\n")
                    self._send(b"".join(parts))
                self._send(f"{tag} OK done\r\n")
            elif command == "IDLE":
                self._send("+ idling\r\n")
                folder = state.folders[selected or "INBOX"]
                if len(folder.messages) > seen:
                    seen = len(folder.messages)
                    self._send(f"* {seen} EXISTS\r\n")
                done = self.rfile.readline()
                if not done:
                    return
                self._send(f"{tag} OK IDLE terminated\r\n")
            elif command == "APPEND":
                name = _tokens(args)[0]
                state.folders.setdefault(name, ImapFolder()).add(literals[-1])
                self._send(f"{tag} OK APPEND done\r\n")
            elif command == "NOOP":
                self._send(f"{tag} OK done\r\n")
            elif command == "LOGOUT":
                self._send(f"* BYE\r\n{tag} OK bye\r\n")
                return
            else:
                self._send(f"{tag} BAD unknown command\r\n")


@dataclass
class ImapState:
    folders: dict[str, ImapFolder] = field(
        default_factory=lambda: {"INBOX": ImapFolder(), "Sent": ImapFolder()}
    )
    commands: list[str] = field(default_factory=list)


class ImapServer(_TlsServer):
    def __init__(self, cert: Path, key: Path) -> None:
        super().__init__(ImapHandler, cert, key)
        self.state = ImapState()


# --- SMTP -------------------------------------------------------------------------------------------------


@dataclass
class SmtpState:
    rcpt_code: int = 250
    data_code: int | None = 250  # None = drop the line after the data (outcome unknown)
    auth_code: int | None = None  # e.g. 454: the auth service is briefly down (RFC 4954 §6)
    received: list[tuple[str, list[str], bytes]] = field(default_factory=list)


class SmtpHandler(socketserver.StreamRequestHandler):
    server: SmtpServer

    def _send(self, text: str) -> None:
        self.wfile.write(text.encode())
        self.wfile.flush()

    def handle(self) -> None:
        state = self.server.state
        sender, recipients = "", []
        authed = False
        self._send("220 fake SMTP\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            verb = text.split(" ", 1)[0].upper()
            if verb in ("EHLO", "HELO"):
                self._send("250-fake\r\n250-AUTH PLAIN\r\n250 8BITMIME\r\n")
            elif verb == "AUTH":
                payload = base64.b64decode(text.split()[2]).split(b"\x00")
                authed = payload[1:] == [USER.encode(), PASSWORD.encode()] and state.auth_code is None
                if state.auth_code is not None:
                    self._send(f"{state.auth_code} 4.7.0 try later\r\n")
                else:
                    self._send("235 ok\r\n" if authed else "535 5.7.8 bad credentials\r\n")
            elif verb == "MAIL":
                if not authed:
                    self._send("530 auth first\r\n")
                    continue
                sender = re.search(r"<(.*?)>", text).group(1)  # type: ignore[union-attr]
                self._send("250 ok\r\n")
            elif verb == "RCPT":
                recipients.append(re.search(r"<(.*?)>", text).group(1))  # type: ignore[union-attr]
                self._send(f"{state.rcpt_code} rcpt\r\n")
            elif verb == "DATA":
                self._send("354 go\r\n")
                body = b""
                bare_lf = False
                while True:
                    chunk = self.rfile.readline()
                    if chunk in (b".\r\n", b""):
                        break
                    bare_lf |= not chunk.endswith(b"\r\n")  # strict servers refuse bare LF (RFC 5321 §2.3.8)
                    body += chunk
                if bare_lf:
                    self._send("554 5.6.11 bare LF\r\n")
                    continue
                if state.data_code is None:
                    return  # the line drops: did the server take it? nobody knows
                if state.data_code == 250:
                    state.received.append((sender, recipients, body))
                self._send(f"{state.data_code} data\r\n")
            elif verb == "QUIT":
                self._send("221 bye\r\n")
                return
            elif verb in ("RSET", "NOOP"):
                self._send("250 ok\r\n")
            else:
                self._send("502 unknown\r\n")


class SmtpServer(_TlsServer):
    def __init__(self, cert: Path, key: Path) -> None:
        super().__init__(SmtpHandler, cert, key)
        self.state = SmtpState()
