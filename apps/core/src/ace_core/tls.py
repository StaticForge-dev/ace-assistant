"""The core's own TLS certificate — how the PC knows it really talks to ITS core (M5, Codex 2026-10-16).

A Tailscale IP or a ``whois`` answer says where a packet should go, not who answers: with Tailscale stopped
or a CGNAT route, a stranger could sit at that address. So the core serves TLS with a self-signed key that
never leaves the server, and ``ace-core enroll`` prints the certificate's SHA-256 fingerprint inside the
one-time code (``<code>.<fingerprint>``). The PC pins that fingerprint at ``ace link join`` and refuses any
connection — enrollment included — whose certificate differs, before a single secret is sent.

* Created once on first use (``ensure``); key file 0600 in ``<data>/tls``; P-256, valid 10 years.
* Rotation = delete ``<data>/tls`` and enroll the PC again (the old pin then fails closed).
"""

from __future__ import annotations

import hashlib
import os
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

KEY = "core.key"
CERT = "core.crt"


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def ensure(data_dir: Path) -> tuple[Path, Path]:
    """``(key, cert)`` — created on first use, never overwritten."""
    folder = data_dir / "tls"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    key_path, cert_path = folder / KEY, folder / CERT
    if key_path.exists() and cert_path.exists():
        return key_path, cert_path
    if key_path.exists() or cert_path.exists():
        raise RuntimeError(
            f"{folder}: Schlüssel und Zertifikat nur halb vorhanden — Ordner löschen, neu anmelden"
        )
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ace-core")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )
    _write_private(
        key_path,
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
    )
    _write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    return key_path, cert_path


def fingerprint(cert_path: Path) -> str:
    """SHA-256 over the DER certificate, lowercase hex — what ``aiohttp.Fingerprint`` checks on the PC."""
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def server_context(data_dir: Path) -> ssl.SSLContext:
    key_path, cert_path = ensure(data_dir)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert_path, key_path)
    return context
