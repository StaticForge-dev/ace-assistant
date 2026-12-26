"""Upload a finished clip to the core's artifact store (PLAN §13, M5c) — resumable.

The file's SHA-256 is computed first; announcing it reserves the space on the core (or tells where an earlier,
interrupted upload stopped). Chunks go at exactly the offset the core expects; a 409 names the right one.
Only a ``verified`` answer counts — then the core may schedule the post even with the PC switched off.
Every request carries ``tls`` (the pinned core certificate, ``core_link.upload_artifact``) and never follows a
redirect: the device token must not reach any other server (M5d).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiohttp

CHUNK = 4 * 1024 * 1024
MAX_ANSWER = 64 * 1024  # the core's answers are tiny JSON: anything bigger is refused unread (Codex)


class UploadError(RuntimeError):
    pass


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


async def upload(
    http: aiohttp.ClientSession,
    core_url: str,
    device_id: str,
    token: str,
    path: Path,
    artifact_id: str,
    *,
    source: str,
    chunk: int = CHUNK,
    on_progress: Callable[[int, int], None] | None = None,
    tls: Any = True,
) -> dict[str, Any]:
    """Upload ``path`` as ``artifact_id``; returns the core's final status (``verified``).

    Raises ``UploadError`` when the core refuses or the file arrives damaged."""
    base = f"{core_url.rstrip('/')}/artifacts/{artifact_id}"
    headers = {"X-Ace-Device": device_id, "Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    # never unpack an answer: a compressed bomb is refused before any inflating (Codex)
    safe: dict[str, Any] = {"ssl": tls, "allow_redirects": False, "auto_decompress": False}
    size = path.stat().st_size
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    # hashing 2 GB blocks for minutes: off the event loop, so lease heartbeats keep running (Codex 36.07)
    digest = await asyncio.to_thread(sha256_of, path)
    announce = {"sha256": digest, "mime": mime, "size": size, "source": source}

    async with http.post(base, json=announce, headers=headers, **safe) as response:
        state = await _json(response, secret=token)
    if _state(state) == "verified":
        return state
    offset = _offset(state, "received", size)
    # every chunk at most twice, plus a few corrections: a core that never moves on cannot hold us (Codex)
    budget = 2 * -(-size // max(chunk, 1)) + 8
    with open(path, "rb") as fh:
        while offset < size:
            budget -= 1
            if budget < 0:
                raise UploadError("Core kommt beim Upload nicht voran — abgebrochen")
            fh.seek(offset)
            data = await asyncio.to_thread(fh.read, chunk)
            put = http.put(base, params={"offset": offset}, data=data, headers=headers, **safe)
            async with put as response:
                if response.status == 409:  # the core has a different offset (e.g. our last answer got lost)
                    offset = _offset(await _json(response, ok=409, secret=token), "expected", size)
                    continue
                offset = _offset(await _json(response, secret=token), "received", size)
            if on_progress is not None:
                on_progress(offset, size)
    async with http.post(f"{base}/finish", headers=headers, **safe) as response:
        final = await _json(response, secret=token)
    if _state(final) != "verified":
        raise UploadError(f"Upload von {path.name} kam beschädigt an")  # nothing from the answer (Codex)
    return final


_STATES = ("pending", "partial", "verified", "failed")  # ace_core/artifacts.py


def _state(body: dict[str, Any]) -> str:
    value = body.get("upload_state")
    if value not in _STATES:
        raise UploadError("Core antwortet mit unbekanntem Upload-Stand")
    return str(value)


def _offset(body: dict[str, Any], key: str, size: int) -> int:
    """A byte position from the core — a whole number inside the file, or the upload stops."""
    value = body.get(key)
    if type(value) is not int or not 0 <= value <= size:
        raise UploadError("Core antwortet mit ungültiger Position")
    return value


async def _json(response: aiohttp.ClientResponse, ok: int = 200, *, secret: str = "") -> dict[str, Any]:
    """The core's JSON answer; its error text is shown to Noah — never with the device token in it (Codex)."""
    if response.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
        raise UploadError("Core-Antwort gepackt — abgebrochen")  # we asked for identity; nothing is inflated
    raw = bytearray()
    while chunk := await response.content.read(MAX_ANSWER + 1 - len(raw)):
        raw += chunk
        if len(raw) > MAX_ANSWER:
            raise UploadError("Core-Antwort zu groß — abgebrochen")
    try:
        body = json.loads(bytes(raw))
    except (ValueError, RecursionError):  # also absurdly deep nesting (Codex)
        body = None  # e.g. a redirect or proxy page: never followed, just refused
    if not isinstance(body, dict):
        raise UploadError(f"Core antwortet {response.status} ohne lesbare Antwort")
    if response.status != ok:
        message = str(body.get("error", f"Core antwortet {response.status}"))
        if secret:
            message = message.replace(secret, "[geschwärzt]")
        message = "".join(c if c.isprintable() else " " for c in message)  # no terminal escapes (Codex)
        raise UploadError(message[:200])
    return body
