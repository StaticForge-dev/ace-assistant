"""Brain-Snapshot (PLAN §13, M5): the PC mirrors allowlisted AI-Brain pages read-only to the core.

The core never reads OneDrive. When the PC is on, it builds a snapshot from ``config/brain_snapshot.yaml``
(protected, ``ace_kernel.brain_rules``): each picked page with its data class, its SHA-256 and its text. The
core stores it (``ace_core.brain_snapshot``) — classifying every page again with the same rules — so the
agents on the VPS know Noah's rules while the PC is off, and a page reaches a model only if ``providers.yaml``
allows that model the page's class.

* Picking and classifying are separate (Codex review 2026-10-16): ``latest`` only limits which files are
  picked; the class is the strictest of ALL rules naming the file. One spelling per file (case-insensitive).
* Pages come only from ``wiki/``: the path is checked for links/junctions (``Vault``), then the file is opened
  and the OS is asked for the real path of the open handle — a link swapped in between is caught before a
  byte is used. At most ``max_page_bytes + 1`` bytes are read; non-UTF-8 or too big → skipped and named.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ace_kernel.brain_rules import SnapshotConfigError, SnapshotRules, canonical, load_rules
from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.policy import final_path

from .brain_keeper import BrainError, Vault

__all__ = ["Snapshot", "SnapshotConfigError", "build", "build_from_files", "load_rules"]

SNAPSHOT_VERSION = 1
MAX_LISTED = 20_000  # files per folder — a flooded folder cannot stall the PC (29.16: ~4 pages a day)


@dataclass
class Snapshot:
    created_at: str
    pages: list[dict[str, str]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def digest(self) -> str:
        """Over names, classes and hashes — the same set of pages always gives the same digest."""
        body = json.dumps([[p["name"], p["data_class"], p["sha256"]] for p in self.pages], ensure_ascii=False)
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def wire(self) -> dict[str, Any]:
        return {"version": SNAPSHOT_VERSION, "created_at": self.created_at, "digest": self.digest(),
                "pages": self.pages, "complete": not self.skipped}  # fmt: skip


def _pick(wiki: Path, rules: SnapshotRules) -> dict[str, str]:
    """canonical name → on-disk relative name, for every file some rule picks (``latest`` per rule)."""
    picked: dict[str, str] = {}
    for entry in rules.entries:
        base = wiki / entry.folder if entry.folder else wiki
        if not base.is_dir():
            continue
        names: list[str] = []
        with os.scandir(base) as it:
            for i, item in enumerate(it):
                if i >= MAX_LISTED:  # Codex 29.16: never quietly „latest“ from an older part
                    raise SnapshotConfigError(f"{entry.folder or 'wiki'}: über {MAX_LISTED} Dateien")
                rel = f"{entry.folder}/{item.name}" if entry.folder else item.name
                if item.name.lower().endswith(".md") and entry.matches(rel):
                    names.append(rel)
        names.sort(key=canonical)
        if entry.latest is not None:
            names = names[-entry.latest :]
        for rel in names:
            picked.setdefault(canonical(rel), rel)
    return picked


def _read(vault: Vault, wiki_real: str, rel: str, limit: int) -> bytes:
    """At most ``limit + 1`` bytes of ``wiki/<rel>`` — only if the open handle IS that very file: a link to
    another page inside wiki/ would export it under this page's name and class (Codex round 2)."""
    path = vault._path(rel)  # noqa: SLF001 — the keeper's link/junction check, before opening
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        real = final_path(fd)
        inside = real is not None and os.path.normcase(real).startswith(os.path.normcase(wiki_real) + os.sep)
        if not inside or os.path.normcase(os.path.abspath(real)) != os.path.normcase(str(path)):
            raise BrainError("umgeleiteter Pfad")
        # a hard link is the same file under a second name: Windows reports the name it was opened by, so the
        # path check cannot see it — one file, one name, or nothing (Codex round 3)
        if os.fstat(fd).st_nlink != 1:
            raise BrainError("mehrere Namen (harter Link)")
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def build(vault_root: Path, rules: SnapshotRules, clock: Clock = system_clock) -> Snapshot:
    """The snapshot of the vault as it is now. Raises ``BrainError`` only if the vault itself is unusable."""
    vault = Vault(vault_root)  # refuses a missing or redirected vault / wiki folder
    wiki = Path(os.path.abspath(vault_root)) / "wiki"
    wiki_real = os.path.realpath(wiki)
    snapshot = Snapshot(created_at=to_wire(clock()))
    for key in sorted(picked := _pick(wiki, rules)):
        rel = picked[key]
        data_class = rules.classify(rel)
        if data_class is None:  # cannot happen (a rule picked it) — refused rather than guessed
            snapshot.skipped.append(f"{rel} (keine Regel)")
            continue
        if len(snapshot.pages) >= rules.max_pages:
            snapshot.skipped.append(f"{rel} (mehr als {rules.max_pages} Seiten)")
            continue
        try:
            data = _read(vault, wiki_real, rel, rules.max_page_bytes)
        except (BrainError, OSError) as exc:
            snapshot.skipped.append(f"{rel} ({exc})")
            continue
        if len(data) > rules.max_page_bytes:
            snapshot.skipped.append(f"{rel} (größer als {rules.max_page_bytes} Bytes)")
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            snapshot.skipped.append(f"{rel} (kein UTF-8)")
            continue
        snapshot.pages.append({"name": f"wiki/{rel}", "data_class": data_class,
                               "sha256": hashlib.sha256(data).hexdigest(), "text": text})  # fmt: skip
    return snapshot


def build_from_files(vault_root: Path, config_path: Path, *, now: datetime | None = None) -> Snapshot:
    return build(
        vault_root, load_rules(config_path), clock=(lambda: now) if now is not None else system_clock
    )


# --- to the core (M5d) ----------------------------------------------------------------------------------


class UploadError(RuntimeError):
    pass


class Incomplete(UploadError):
    """36.10: a page could not be read — sending the rest would delete the core's copy of it."""


class CoreOutdated(UploadError):
    """20.11.: the core runs older rules than the PC (a new page kind, not rolled out yet) — it refused every
    snapshot for three days and only a console line said so. ``health.snapshot_refused`` tells Noah."""


#: set by the last snapshot round (services.BrainSnapshotClock): the core refused it as outdated
OUTDATED = False
#: … or the PC kept it back because a page could not be read (the core keeps its older copy)
INCOMPLETE = False


async def sync(
    snapshot: Snapshot,
    *,
    link: dict[str, Any] | None = None,
    whois: Any = None,
    http: Any = None,
    allowed: Any = lambda: True,
) -> bool:
    """Mirror ``snapshot`` to the core — only if the core holds a different one (``GET`` the digest first).
    Same rules as every other call to the core (``core_link.pinned_target``: enrolled node, pinned
    certificate, device token, no redirect). True = uploaded, False = the core had it. Raises UploadError or
    ``core_link.LinkConfigError``; the core's refusal (422) names why, nothing of the page text."""
    import aiohttp

    from .core_link import pinned_target

    if snapshot.skipped:  # before anything leaves the PC (Codex 36.10)
        raise Incomplete(f"{len(snapshot.skipped)} Seite(n) nicht lesbar — Server behält den alten Snapshot")
    core = await pinned_target(link, whois)
    headers = {"X-Ace-Device": core.device, "Authorization": f"Bearer {core.token}"}
    wire = snapshot.wire()
    own = http is None
    session = http or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
    try:
        async with session.get(
            f"{core.base}/brain/snapshot", headers=headers, ssl=core.pin, allow_redirects=False
        ) as response:
            if response.status == 404:
                raise CoreOutdated("Core kennt den Brain-Snapshot nicht (älterer Stand oder Regeln fehlen)")
            if response.status != 200:
                raise UploadError(f"Core antwortet {response.status}")
            held = (await response.json()).get("digest")
        if held == wire["digest"]:
            # the same content: only its newer moment goes up (a few bytes, no pages), so a delayed
            # upload of older other content can never land after it (Codex r2.01). The answer counts
            # (r3.01): other content that landed between GET and touch → the full snapshot goes up below.
            touch = {k: wire[k] for k in ("version", "created_at", "digest")} | {"touch": True}
            if not allowed():
                raise UploadError("Not-Aus am PC — nichts gesendet")
            async with session.put(
                f"{core.base}/brain/snapshot",
                data=json.dumps(touch).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                ssl=core.pin,
                allow_redirects=False,
            ) as response:
                if response.status == 423:
                    raise UploadError("Not-Aus auf dem Server — später nochmal")
                if response.status != 200:
                    raise UploadError(f"Core lehnt die Zeitmarke ab ({response.status})")
                if (await response.json()).get("touched") is True:
                    return False
        body = json.dumps(wire, ensure_ascii=False).encode("utf-8")
        if not allowed():  # the PC's Not-Aus, right before the pages leave it (Codex)
            raise UploadError("Not-Aus am PC — nichts gesendet")
        async with session.put(
            f"{core.base}/brain/snapshot",
            data=body,
            headers={**headers, "Content-Type": "application/json"},
            ssl=core.pin,
            allow_redirects=False,
        ) as response:
            if response.status == 423:
                raise UploadError("Not-Aus auf dem Server — später nochmal")
            if response.status != 200:
                try:
                    reason = str((await response.json()).get("error", ""))[:200]
                except Exception:  # noqa: BLE001 — the status alone then
                    reason = ""
                kind = CoreOutdated if response.status == 422 else UploadError  # 422 = a page its rules lack
                raise kind(f"Core lehnt den Snapshot ab ({response.status}) {reason}".strip())
            return True
    except aiohttp.ClientError as exc:  # its text may quote raw bytes: only the kind
        raise UploadError(f"Verbindung zum Core gestört ({type(exc).__name__})") from None
    finally:
        if own:
            await session.close()
