"""Who is on the other end of a connection — Tailscale ``whois`` (PLAN §12 "Desktop↔Core-Kanal", M5).

The core never believes a device's claim about itself: every link connection and every artifact request is
mapped from its TCP peer address to the Tailscale node behind it, and only that node's **StableID** (e.g.
``nAbCdEf1CNTRL``) counts as its identity. Names can be renamed in the admin console; the StableID cannot.

* Only addresses inside the tailnet ranges (100.64.0.0/10, fd7a:115c:a1e0::/48) are looked up at all —
  anything else (LAN, loopback, the public internet) has no identity and is refused by the callers.
* The CLI runs with a hard timeout and a fixed argument list (no shell); its output is parsed strictly.
* Nothing is cached: every connection and every request asks ``tailscale whois`` afresh (Codex review
  2026-10-16: a cached identity would outlive a removed node or a reassigned address).
* ``resolve_node`` turns what Noah types at enrollment (a host name from ``tailscale status``, a MagicDNS
  name or a StableID) into exactly one StableID — ambiguous or unknown names are refused.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from loguru import logger

TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
TIMEOUT_S = 5.0
MAX_OUTPUT = 1_000_000

#: (argv) → stdout bytes, raising on a non-zero exit or a timeout. Replaced in tests.
Runner = Callable[[list[str]], Awaitable[bytes]]


class TailscaleError(RuntimeError):
    """The Tailscale CLI is missing, failed or answered something unexpected."""


def in_tailnet(address: str | None) -> bool:
    if not address:
        return False
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip in TAILNET_V4 if ip.version == 4 else ip in TAILNET_V6


def _stable_id(value: Any) -> str | None:
    """A StableID is a short ASCII token; anything else is not trusted as an identity."""
    if not isinstance(value, str) or not 4 <= len(value) <= 64:
        return None
    return value if value.isascii() and value.isalnum() else None


async def run_cli(argv: list[str]) -> bytes:
    exe = shutil.which("tailscale")
    if exe is None and sys.platform == "win32":  # the Windows installer does not always put it on PATH
        default = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
        exe = str(default) if default.is_file() else None
    if exe is None:
        raise TailscaleError("tailscale nicht installiert")
    proc = await asyncio.create_subprocess_exec(
        exe, *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise TailscaleError("tailscale antwortet nicht") from None
    if proc.returncode != 0:
        raise TailscaleError(f"tailscale {argv[0]} fehlgeschlagen ({proc.returncode})")
    if len(out) > MAX_OUTPUT:
        raise TailscaleError("tailscale-Antwort zu groß")
    return out


class Whois:
    """``await whois(peer_address)`` → the peer node's StableID, or None (not in the tailnet, unknown, CLI
    failed). Never raises: a caller that gets None refuses the request."""

    def __init__(self, runner: Runner = run_cli) -> None:
        self._run = runner

    async def __call__(self, address: str | None) -> str | None:
        if not in_tailnet(address):
            return None
        assert address is not None
        try:
            raw = await self._run(["whois", "--json", address])
            node = json.loads(raw.decode("utf-8")).get("Node") or {}
        except (TailscaleError, ValueError, AttributeError, UnicodeDecodeError) as exc:
            logger.warning(f"Tailscale-whois für {address} fehlgeschlagen: {type(exc).__name__}")
            return None
        return _stable_id(node.get("StableID")) if isinstance(node, dict) else None


async def resolve_node(name: str, runner: Runner = run_cli) -> str:
    """Noah's enrollment argument → exactly one peer StableID (``tailscale status --json``)."""
    wanted = name.strip().rstrip(".").lower()
    if not wanted:
        raise TailscaleError("Gerätename fehlt")
    try:
        status = json.loads((await runner(["status", "--json"])).decode("utf-8"))
        peers = list((status.get("Peer") or {}).values())
    except (ValueError, AttributeError, UnicodeDecodeError) as exc:
        raise TailscaleError("tailscale status unlesbar") from exc
    matches: set[str] = set()
    for peer in peers:
        if not isinstance(peer, dict):
            continue
        stable = _stable_id(peer.get("ID"))
        if stable is None:
            continue
        dns = str(peer.get("DNSName") or "").rstrip(".").lower()
        names = {stable.lower(), str(peer.get("HostName") or "").lower(), dns, dns.split(".", 1)[0]}
        if wanted in names - {""}:
            matches.add(stable)
    if not matches:
        raise TailscaleError(f"kein Tailscale-Gerät „{name}“ gefunden (tailscale status)")
    if len(matches) > 1:
        raise TailscaleError(f"„{name}“ passt auf mehrere Geräte — bitte die StableID angeben")
    return matches.pop()
