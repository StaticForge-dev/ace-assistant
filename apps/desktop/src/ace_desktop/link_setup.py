"""Joining the core once (``ace link join <core-url> <code>``, PLAN §12 enrollment).

Noah creates a one-time code on the core (``ace-core enroll desktop-noah <tailscale-node>``) and runs this
on the PC within 10 minutes. The device token goes into the Windows Credential Manager
(``ACE_DEVICE_TOKEN``) — never into a file; only the core URL and the device id (not secret) are kept in
``data/link.json``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp

from . import keys
from .paths import data_dir

TOKEN_KEY = "ACE_DEVICE_TOKEN"


def link_file() -> Path:
    return data_dir() / "link.json"


def load_link() -> dict[str, Any] | None:
    try:
        return json.loads(link_file().read_text("utf-8"))
    except (OSError, ValueError):
        return None


async def join(
    core_url: str,
    code: str,
    *,
    http: aiohttp.ClientSession | None = None,
    tailnet_only: bool = True,
    whois: Any = None,
) -> str:
    """Redeem ``code`` at ``core_url``; store the token; return the device id. Raises ``RuntimeError``.
    The URL must be a Tailscale IP (``core_link.endpoint``) — the same rule the running link applies, so a
    join never stores a core the service would refuse (``tailnet_only=False`` only for local tests)."""
    base, node, fingerprint, secret, tls = core_url.rstrip("/"), None, None, code.strip(), None
    if tailnet_only:
        from ace_core.tailscale import Whois

        from .core_link import LinkConfigError, endpoint, pinned, split_code

        try:
            point = endpoint(core_url)
            secret, fingerprint = split_code(code)
            if not point.base.startswith("https://"):
                raise LinkConfigError("bitte https://<tailscale-ip>:8770 — der Core spricht nur TLS")
            tls = pinned(fingerprint)  # already the enrollment talks only to the certificate from the code
        except LinkConfigError as exc:
            raise RuntimeError(str(exc)) from None
        # the core's Tailscale node, pinned now — the running link only connects while the IP still is it
        node = await (whois or Whois())(point.ip)
        if node is None:
            raise RuntimeError(
                f"{point.ip} ist über Tailscale nicht erreichbar (Tailscale an? tailscale status)"
            )
        base = point.base
    own = http is None
    session = http or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
    try:
        async with session.post(
            f"{base}/enroll",
            json={"code": secret},
            allow_redirects=False,
            ssl=tls if tls is not None else True,
        ) as response:
            body = await response.json(content_type=None)
            if response.status != 200:
                raise RuntimeError(body.get("error", f"Core antwortet {response.status}"))
    finally:
        if own:
            await session.close()
    keys.store(TOKEN_KEY, body["token"])
    link = {"core_url": base, "device_id": body["device_id"]}
    if node is not None:
        link["core_node"] = node  # the running link connects only while the IP is this node
    if fingerprint is not None:
        link["core_fp"] = fingerprint  # ... and only to this certificate
    signing = body.get("core_signing_key")
    if isinstance(signing, str) and len(signing) == 64 and all(c in "0123456789abcdef" for c in signing):
        link["core_signing_key"] = signing  # the core's PUBLIC epoch key (PLAN §13); the gate trusts only it
    link_file().write_text(json.dumps(link, indent=1), "utf-8")
    return str(body["device_id"])


def cli_join(core_url: str, code: str) -> int:
    try:
        device = asyncio.run(join(core_url, code))
    except (RuntimeError, aiohttp.ClientError, OSError) as exc:
        print(f"Anmeldung fehlgeschlagen: {exc}")
        return 1
    print(f"Angemeldet als {device}. Der Schlüssel liegt im Windows-Tresor.")
    return 0
