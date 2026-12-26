"""Which secrets each service needs and whether they are present — never their values.

Lookup order: process environment, ``.env`` in the repo root (gitignored), Windows Credential
Manager (keyring service ``ace2``). A missing key never blocks Ace; the service just shows
"nicht verbunden" (PLAN §16).
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ace_kernel.redaction import redact_text
from dotenv import dotenv_values

from .paths import repo_root

KEYRING_SERVICE = "ace2"
SECRET_CACHE_TTL_S = 60.0
_cache: tuple[float, dict[str, str]] | None = None
_cache_lock = threading.Lock()


@dataclass(frozen=True)
class Service:
    id: str
    label_de: str
    keys: tuple[str, ...]
    hosts: tuple[str, ...]  # "desktop" (PC) and/or "core" (VPS)
    optional: bool = False
    off: bool = False


SERVICES: tuple[Service, ...] = (
    Service("voice", "Stimme (Groq STT + Voice-Brain)", ("GROQ_API_KEY",), ("desktop", "core")),
    Service(
        "voice_fallback", "Voice-Brain-Ausweich (Cerebras)", ("CEREBRAS_API_KEY",), ("desktop", "core"), True
    ),
    Service("research", "Gemini (aus seit 4.12.)", ("GEMINI_API_KEY",), ("desktop", "core"), True, off=True),
    Service("tts_premium", "ElevenLabs-Stimme", ("ELEVENLABS_API_KEY",), ("desktop",), True),
    Service("telegram", "Telegram", ("TELEGRAM_BOT_TOKEN",), ("core",)),
    Service(
        "server_claude",
        "Claude-API (aus seit 24.11., nur Abo)",
        ("ACE_SERVER_ANTHROPIC_KEY",),
        ("desktop", "core"),
        True,
        off=True,
    ),
    # mail runs on the PC (triage = subscription CLI, ADR 0002/G2); IMAP/SMTP move to the VPS with M5d
    Service(
        "mail",
        "E-Mail",
        ("MAIL_IMAP_HOST", "MAIL_SMTP_HOST", "MAIL_USER", "MAIL_PASSWORD"),
        ("desktop", "core"),
    ),
    # the shop runs on the PC until M5d (like mail); deterministic polling moves to the VPS then
    # Dev-Dashboard app (2026): client ID + secret → Ace fetches the 24-h token itself (ace_core.shopify)
    Service("shopify", "Shopify", ("SHOPIFY_CLIENT_ID", "SHOPIFY_CLIENT_SECRET"), ("desktop", "core")),
    Service(
        "shopify_legacy", "Shopify (alter fester Token)", ("SHOPIFY_ADMIN_TOKEN",), ("desktop", "core"), True
    ),
    Service(
        "youtube",
        "YouTube",
        ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"),
        ("desktop", "core"),
    ),
    Service("instagram", "Instagram", ("INSTAGRAM_ACCESS_TOKEN",), ("desktop", "core")),
    # `ace tiktok login` stores the refresh token; Ace renews the 24-h access token itself (TikTokTokens)
    Service(
        "tiktok",
        "TikTok (nur Entwürfe)",
        ("TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_REFRESH_TOKEN"),
        ("desktop",),
    ),
    # BEA (GDP/PCE) needs its key; BLS answers without one (v1, CPI + NFP) — a key only buys more queries
    Service("macro", "Makro-Radar (BEA: BIP + PCE)", ("BEA_API_KEY",), ("core",)),
    Service("macro_bls", "Makro-Radar (BLS mit Schlüssel)", ("BLS_API_KEY",), ("core",), True),
)

# Names whose values must never appear in output even though Ace does not use them (ADR 0002).
_FOREIGN_SECRETS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
#: the key of the encrypted evidence (PLAN §12, ``ace_kernel.evidence``) — made by Ace, only ever in the
#: Credential Manager (never ``.env``); masked like every other secret
EVIDENCE_KEY = "ACE_EVIDENCE_KEY"


def _channel_secrets() -> set[str]:
    """Noah 9.12.: a further account per platform keeps its token under its own name
    (``channel_key``) — masked like every other secret, for each channel listed in social.yaml."""
    try:
        import yaml
        from ace_core.social_platforms import channel_key

        data = yaml.safe_load((repo_root() / "config" / "social.yaml").read_text("utf-8")) or {}
        ids = [str(cid) for cid in (data.get("channels") or {})]
    except Exception:  # noqa: BLE001 — unreadable file: no extra names (the token pattern still masks)
        return set()
    return {
        channel_key(base, cid) for cid in ids for base in ("YOUTUBE_REFRESH_TOKEN", "TIKTOK_REFRESH_TOKEN")
    }


def _dotenv() -> dict[str, str]:
    path = repo_root() / ".env"
    if not path.exists():
        return {}
    return {name: value for name, value in dotenv_values(path).items() if value}


def _keyring_get(name: str) -> str | None:
    try:
        import keyring

        return keyring.get_password(KEYRING_SERVICE, name)
    except Exception:  # noqa: BLE001 — no backend / locked store simply means "not set"
        return None


def get(name: str) -> str | None:
    """Secret value for internal use only. Never log or print it."""
    return os.environ.get(name) or _dotenv().get(name) or _keyring_get(name)


def is_set(name: str) -> bool:
    return bool(get(name))


def missing(service: Service) -> list[str]:
    return [name for name in service.keys if not is_set(name)]


def _keyring_snapshot(names: list[str]) -> dict[str, str]:
    global _cache
    now = time.monotonic()
    with _cache_lock:
        if _cache is not None and now - _cache[0] < SECRET_CACHE_TTL_S:
            return _cache[1]
    values = {name: value for name in names if (value := _keyring_get(name))}
    with _cache_lock:
        _cache = (now, values)
    return values


def secret_values() -> list[str]:
    """Every configured secret value — only ever used to mask text, never to show it."""
    names = sorted(
        {name for service in SERVICES for name in service.keys}
        | set(_FOREIGN_SECRETS)
        | {EVIDENCE_KEY}
        | _channel_secrets()
    )
    dotenv = _dotenv()
    ring = _keyring_snapshot(names)
    return [value for name in names if (value := os.environ.get(name) or dotenv.get(name) or ring.get(name))]


def _keyring_set(name: str, value: str) -> None:
    import keyring

    keyring.set_password(KEYRING_SERVICE, name, value)


def store(name: str, value: str) -> None:
    """The one way Ace stores a key: Credential Manager, and redaction knows the value at once."""
    _keyring_set(name, value)
    invalidate_cache()


def _keyring_read(name: str) -> str | None:
    """Like ``_keyring_get``, but a broken or locked store RAISES — None means only „not there“."""
    import keyring

    return keyring.get_password(KEYRING_SERVICE, name)


@contextmanager
def _process_lock(path: Path) -> Iterator[None]:
    """One process at a time (e.g. Ace and an ``ace evidence`` call creating the key at once, Codex 1.60)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt

            for _ in range(100):  # LK_LOCK itself gives up after 10 tries of 1 s; keep it bounded too
                handle.seek(0)  # the lock covers byte 0, wherever the file pointer was
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise OSError("Beleg-Schlüssel ist gerade gesperrt")
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def evidence_key(lock: Path) -> bytes:
    """32 random bytes from the Credential Manager — made once on first use (under a lock shared by all of
    Ace's processes, re-checked inside it) and read back before it counts. Raises when the store cannot be
    read or cannot hold it, or when the entry is broken — an existing entry is never replaced (the kernel
    then refuses sensitive changes, PLAN §12)."""
    with _process_lock(lock):
        value = _keyring_read(EVIDENCE_KEY)
        if value is None:
            _keyring_set(EVIDENCE_KEY, os.urandom(32).hex())
            invalidate_cache()
            value = _keyring_read(EVIDENCE_KEY)
    try:
        key = bytes.fromhex(value or "")
    except ValueError:
        key = b""
    if len(key) != 32:
        raise ValueError("Beleg-Schlüssel im Tresor fehlt oder ist unlesbar")
    return key


def invalidate_cache() -> None:
    """Forget cached Credential Manager answers."""
    global _cache
    with _cache_lock:
        _cache = None


def redact(text: str) -> str:
    """Mask known secret values and token-shaped strings before anything is stored or shown.

    Every error text that originates outside Ace (CLI, connector, model) passes through here.
    """
    return redact_text(text, secret_values())
