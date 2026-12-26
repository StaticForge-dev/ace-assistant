"""HTTP side of the artifact store (PLAN §13, M5c): the PC uploads finished clips over Tailscale.

Same gate as the link: the caller's Tailscale node (``whois``) plus ``X-Ace-Device`` /
``Authorization: Bearer`` must pass ``DeviceRegistry.authenticate``; anything else gets 403 before a byte
is read.

    POST /artifacts/{id}          {"sha256","mime","size","source"} → reserve (or resume) → status
    PUT  /artifacts/{id}?offset=N raw bytes (≤ 8 MB)               → {"received"} | 409 {"expected"}
    POST /artifacts/{id}/finish                                    → status (verified | failed)
    GET  /artifacts/{id}                                           → status (where to resume)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from ace_kernel.devices import DeviceRegistry
from aiohttp import web
from pydantic import ValidationError

from .artifacts import ArtifactError, ArtifactStore, Stopped, StoreFull, WrongOffset

MAX_CHUNK = 8 * 1024 * 1024
MIN_CHUNK = 256 * 1024

Whois = Callable[[str | None], Awaitable[str | None]]


async def device_allowed(request: web.Request, registry: DeviceRegistry, whois: Whois) -> bool:
    """The caller's Tailscale node AND ``X-Ace-Device`` + ``Bearer`` token match an enrolled device."""
    node = await whois(request.remote)
    device = request.headers.get("X-Ace-Device", "")
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
    return node is not None and bool(device and token) and registry.authenticate(device, token, node)


async def device_guard(
    request: web.Request, registry: DeviceRegistry, whois: Whois, killswitch: Any
) -> Callable[[], bool]:
    """Asked by a store INSIDE its lock, right before it commits (Codex 36.04): the Not-Aus and the device's
    enrolment as they are then — the Tailscale node is looked up once, here."""
    node = await whois(request.remote)
    device = request.headers.get("X-Ace-Device", "")
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
    return lambda: not killswitch.is_set() and node is not None and registry.authenticate(device, token, node)


def artifact_routes(
    store: ArtifactStore,
    registry: DeviceRegistry,
    whois: Whois,
    *,
    killswitch: Any,
    min_chunk: int = MIN_CHUNK,
) -> list[web.RouteDef]:
    """``killswitch`` is required: after "Ace stopp" no upload may reserve, write or finish (Codex review
    2026-09-24, critical) — reading the status stays possible."""

    def stopped() -> web.Response | None:
        if killswitch.is_set():
            return web.json_response({"error": "Not-Aus aktiv — keine Uploads"}, status=423)
        return None

    async def authorized(request: web.Request) -> bool:
        return await device_allowed(request, registry, whois)

    async def guard(request: web.Request) -> Callable[[], bool]:
        return await device_guard(request, registry, whois, killswitch)

    async def still_allowed(request: web.Request) -> web.Response | None:
        if not await authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        return stopped()

    def refused(exc: ArtifactError) -> web.Response:
        if isinstance(exc, Stopped):
            return web.json_response({"error": str(exc)}, status=423)
        if isinstance(exc, WrongOffset):
            return web.json_response({"error": str(exc), "expected": exc.expected}, status=409)
        return web.json_response({"error": str(exc)}, status=507 if isinstance(exc, StoreFull) else 400)

    async def begin(request: web.Request) -> web.Response:
        if not await authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        if (halt := stopped()) is not None:
            return halt
        try:
            body: dict[str, Any] = await request.json()
            if (late := await still_allowed(request)) is not None:  # revoked/stopped while it sent (26.02)
                return late
            allowed = await guard(request)
            status = await asyncio.to_thread(  # it may wait for a finisher hashing 2 GB (r1.02)
                partial(
                    store.begin,
                    request.match_info["artifact_id"],
                    sha256=str(body["sha256"]),
                    mime=str(body["mime"]),
                    size=int(body["size"]),
                    source=str(body["source"]),
                    allowed=allowed,
                )
            )
        except ArtifactError as exc:
            return refused(exc)
        except (KeyError, ValueError, TypeError, ValidationError):
            return web.json_response({"error": "ungültige Ankündigung"}, status=400)
        return web.json_response(status)

    async def chunk(request: web.Request) -> web.Response:
        if not await authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        if (halt := stopped()) is not None:
            return halt
        if (request.content_length or 0) > MAX_CHUNK:
            return web.json_response({"error": "Block zu groß"}, status=413)
        try:
            offset = int(request.query["offset"])
        except (KeyError, ValueError):
            return web.json_response({"error": "offset fehlt"}, status=400)
        # read to the end: content.read(n) only returns what is buffered right now — a 4 MB chunk would be cut
        data = bytearray()
        async for block in request.content.iter_chunked(64 * 1024):
            data += block
            if len(data) > MAX_CHUNK:  # also catches chunked bodies without a Content-Length
                return web.json_response({"error": "Block zu groß"}, status=413)
        artifact_id = request.match_info["artifact_id"]
        if (late := await still_allowed(request)) is not None:  # revoked/stopped while the body came (26.02)
            return late
        try:
            size = int(store.status(artifact_id)["size"])
            if len(data) < min_chunk and offset + len(data) != size:
                return web.json_response({"error": "Block zu klein"}, status=400)
            allowed = await guard(request)
            received = await asyncio.to_thread(store.write, artifact_id, offset, bytes(data), allowed=allowed)
        except ArtifactError as exc:
            return refused(exc)
        return web.json_response({"received": received})

    async def finish(request: web.Request) -> web.Response:
        if not await authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        if (halt := stopped()) is not None:
            return halt
        try:
            allowed = await guard(request)
            final = await asyncio.to_thread(
                store.finish, request.match_info["artifact_id"], allowed=allowed
            )  # 2 GB of SHA-256
            return web.json_response(final)
        except ArtifactError as exc:
            return refused(exc)

    async def status(request: web.Request) -> web.Response:
        if not await authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        try:
            return web.json_response(store.status(request.match_info["artifact_id"]))
        except ArtifactError as exc:
            return web.json_response({"error": str(exc)}, status=404)

    return [
        web.post("/artifacts/{artifact_id}", begin),
        web.put("/artifacts/{artifact_id}", chunk),
        web.post("/artifacts/{artifact_id}/finish", finish),
        web.get("/artifacts/{artifact_id}", status),
    ]
