"""Brain-Snapshot on the core (PLAN §13, M5): read-only copies of Noah's allowlisted brain pages + class.

The PC sends a snapshot (``ace_desktop.brain_snapshot``); the core never reads OneDrive. Nothing from the PC
is trusted as it comes (Codex review 2026-10-16): every page is classified AGAIN with the core's own copy of
``config/brain_snapshot.yaml`` (``ace_kernel.brain_rules``) — a page no rule names is refused, a page sent
with a weaker class than its rule is refused (never silently upgraded either: a disagreeing PC is a bug to
see). Names are unique case-insensitively, sizes are bounded, the digest must match, and a snapshot replaces
the previous one only as a whole, in one transaction.

Enforcement (PLAN §13 "durchgesetzt beim Abruf und beim Zusammenbauen des Prompts"): a page is handed out only
for a provider that ``providers.yaml`` allows the page's class — the classes are filtered in SQL, so a
provider that may see nothing gets nothing read at all. ``sensitive`` pages (Trading-Plan, risk rules,
business playbooks) therefore never reach a free model, whatever the caller asks for.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ace_kernel.brain_rules import SnapshotRules, canonical, valid_rel
from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.config import DATA_CLASSES
from ace_kernel.db import Database

MAX_TOTAL_BYTES = 5_000_000  # the whole snapshot (today ~95 KB)
#: a PC clock this far ahead would lock out every later snapshot (36.08): refused instead
MAX_AHEAD = timedelta(minutes=10)
#: ``allowed(provider, data_class)`` — in production ``Router.allowed`` (providers.yaml, fail-closed)
Allowed = Callable[[str, str], bool]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS brain_pages (
    name TEXT PRIMARY KEY, data_class TEXT NOT NULL, sha256 TEXT NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS brain_snapshot_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1), digest TEXT NOT NULL, created_at TEXT NOT NULL,
    received_at TEXT NOT NULL, pages INTEGER NOT NULL);
"""


class SnapshotRefused(ValueError):
    """The snapshot (or a page request) breaks a rule — nothing was stored or handed out."""


class Stopped(SnapshotRefused):
    """The Not-Aus came while a snapshot was being stored — nothing was stored."""


@dataclass(frozen=True)
class Page:
    name: str
    data_class: str
    sha256: str
    text: str


def _when(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _created(snapshot: dict[str, Any]) -> str:
    created = snapshot.get("created_at")
    if not isinstance(created, str) or len(created) > 40:
        raise SnapshotRefused("Snapshot-Zeit unlesbar")
    try:
        created.encode("utf-8")  # fromisoformat accepts a lone surrogate as separator (Codex round 3)
        _when(created)
    except (ValueError, UnicodeEncodeError):
        raise SnapshotRefused("Snapshot-Zeit unlesbar") from None
    return created


def _raise_mark(conn: Any, row: Any, created: str, allowed: Callable[[], bool]) -> None:
    """Same content seen at a newer moment: keep the newer one as the high-water mark (Codex r2.01)."""
    if _when(created) > _when(row["created_at"]):
        conn.execute("UPDATE brain_snapshot_meta SET created_at=? WHERE id=1", (created,))
        if not allowed():
            raise Stopped("Not-Aus aktiv oder Gerät gesperrt — nichts angenommen")  # rolls back


def _check(snapshot: Any, rules: SnapshotRules) -> tuple[str, str, list[Page]]:
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        raise SnapshotRefused("Snapshot-Version unbekannt")
    if snapshot.get("complete", True) is not True:  # a page could not be read: never mistaken for a deletion
        raise SnapshotRefused("Snapshot unvollständig — der bisherige bleibt")  # (Codex 36.10)
    pages_raw, created = snapshot.get("pages"), _created(snapshot)
    if not isinstance(pages_raw, list) or len(pages_raw) > rules.max_pages:
        raise SnapshotRefused("Snapshot fehlt oder hat zu viele Seiten")
    pages: dict[str, Page] = {}
    seen: set[str] = set()
    total = 0
    for item in pages_raw:
        if not isinstance(item, dict):
            raise SnapshotRefused("Seite unlesbar")
        name, data_class, digest, text = (item.get(k) for k in ("name", "data_class", "sha256", "text"))
        if not isinstance(name, str) or not name.startswith("wiki/") or not valid_rel(name[5:]):
            raise SnapshotRefused(f"Seitenname nicht erlaubt: {str(name)[:80]!r}")
        rule_class = rules.classify(name[5:])
        if rule_class is None:
            raise SnapshotRefused(f"{name}: steht nicht in brain_snapshot.yaml")
        if data_class not in DATA_CLASSES or data_class != rule_class:
            raise SnapshotRefused(f"{name}: Datenklasse {data_class!r} statt {rule_class!r} laut Regel")
        if not isinstance(text, str) or len(text) > rules.max_page_bytes:  # chars ≤ bytes: cheap bound first
            raise SnapshotRefused(f"{name}: Text fehlt oder zu groß")
        try:  # lone surrogates from JSON escapes are no text (Codex round 2)
            data = text.encode("utf-8")
            name.encode("utf-8")
        except UnicodeEncodeError:
            raise SnapshotRefused(f"{name!r}: kein gültiger Text") from None
        total += len(data)
        if len(data) > rules.max_page_bytes or total > MAX_TOTAL_BYTES:
            raise SnapshotRefused(f"{name}: zu groß")
        if digest != hashlib.sha256(data).hexdigest():
            raise SnapshotRefused(f"{name}: Prüfsumme passt nicht")
        key = canonical(name)
        if key in seen:
            raise SnapshotRefused(f"{name}: doppelt")
        seen.add(key)
        pages[name] = Page(name, data_class, digest, text)
    ordered = [pages[n] for n in sorted(pages, key=canonical)]
    body = json.dumps([[p.name, p.data_class, p.sha256] for p in ordered], ensure_ascii=False)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if snapshot.get("digest") != digest:
        raise SnapshotRefused("Snapshot-Prüfsumme passt nicht")
    return digest, created, ordered


def _classes(provider: str, allowed: Allowed) -> list[str]:
    return [c for c in sorted(DATA_CLASSES) if allowed(provider, c)]


class BrainSnapshotStore:
    """``rules`` are loaded once when the core service starts. ``brain_snapshot.yaml`` is protected and only
    changes with a deployment, which restarts the service — so the rules of NOW are the rules it holds."""

    def __init__(self, db: Database, rules: SnapshotRules, clock: Clock = system_clock) -> None:
        self._db = db
        self._rules = rules
        self._clock = clock
        db.script(_SCHEMA)

    def replace(self, snapshot: Any, allowed: Callable[[], bool] = lambda: True) -> bool:
        """Store a whole snapshot (or nothing). False = the same digest is already there (no change).
        ``allowed`` (the Not-Aus) is asked once more INSIDE the transaction, right before it commits — a stop
        that came meanwhile rolls everything back (``Stopped``)."""
        digest, created, pages = _check(snapshot, self._rules)
        if _when(created) > self._clock() + MAX_AHEAD:
            raise SnapshotRefused("Snapshot-Zeit liegt in der Zukunft — PC-Uhr prüfen")
        with self._db.transaction() as conn:
            row = conn.execute("SELECT digest, created_at FROM brain_snapshot_meta WHERE id=1").fetchone()
            if row is not None and row["digest"] == digest:
                _raise_mark(conn, row, created, allowed)
                return False
            # a delayed older snapshot never brings back old rules (Codex 36.08); the same moment with
            # another content is a conflict, not a newer one (r1.06)
            if row is not None and _when(created) <= _when(row["created_at"]):
                raise SnapshotRefused("Snapshot ist älter als der gespeicherte — nichts geändert")
            conn.execute("DELETE FROM brain_pages")
            conn.executemany(
                "INSERT INTO brain_pages (name, data_class, sha256, text) VALUES (?,?,?,?)",
                [(p.name, p.data_class, p.sha256, p.text) for p in pages],
            )
            conn.execute(
                "INSERT INTO brain_snapshot_meta (id, digest, created_at, received_at, pages)"
                " VALUES (1,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET digest=excluded.digest, created_at=excluded.created_at,"
                " received_at=excluded.received_at, pages=excluded.pages",
                (digest, created, to_wire(self._clock()), len(pages)),
            )
            if not allowed():
                raise Stopped("Not-Aus aktiv oder Gerät gesperrt — nichts angenommen")  # rolls back
        return True

    def touch(self, snapshot: Any, allowed: Callable[[], bool] = lambda: True) -> bool:
        """The PC still holds the stored content at a newer moment: only that moment moves up (Codex r2.01),
        so a delayed upload of older other content is refused afterwards. False = another digest is
        stored (a late touch changes nothing)."""
        if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
            raise SnapshotRefused("Snapshot-Version unbekannt")
        created = _created(snapshot)
        if _when(created) > self._clock() + MAX_AHEAD:
            raise SnapshotRefused("Snapshot-Zeit liegt in der Zukunft — PC-Uhr prüfen")
        with self._db.transaction() as conn:
            row = conn.execute("SELECT digest, created_at FROM brain_snapshot_meta WHERE id=1").fetchone()
            if row is None or row["digest"] != snapshot.get("digest"):
                return False
            _raise_mark(conn, row, created, allowed)
        return True

    def status(self) -> dict[str, Any] | None:
        rows = self._db.query("SELECT * FROM brain_snapshot_meta WHERE id=1")
        return dict(rows[0]) if rows else None

    def _select(self, classes: list[str], extra: str = "", params: tuple[Any, ...] = ()) -> list[Page]:
        if not classes:
            return []
        marks = ",".join("?" * len(classes))
        rows = self._db.query(
            f"SELECT * FROM brain_pages WHERE data_class IN ({marks}){extra} ORDER BY name",  # noqa: S608
            (*classes, *params),
        )
        # checked against the rules of NOW, not of the day it arrived: a page whose rule was removed or made
        # stricter since is not handed out until the PC sends a fresh snapshot (Codex round 2)
        return [
            Page(r["name"], r["data_class"], r["sha256"], r["text"])
            for r in rows
            if self._rules.classify(r["name"][5:]) == r["data_class"]
        ]

    def pages_for(self, provider: str, allowed: Allowed) -> list[Page]:
        """Only the pages ``provider`` may see (its allowed classes in providers.yaml)."""
        return self._select(_classes(provider, allowed))

    def page(self, name: str, provider: str, allowed: Allowed) -> Page:
        rows = self._db.query("SELECT data_class FROM brain_pages WHERE name=?", (name,))
        if not rows:
            raise SnapshotRefused(f"{name}: nicht im Snapshot")
        if not allowed(provider, rows[0]["data_class"]):
            raise SnapshotRefused(f"{name} ist {rows[0]['data_class']} — nicht für {provider}")
        found = self._select([rows[0]["data_class"]], " AND name=?", (name,))
        if not found:
            raise SnapshotRefused(f"{name}: Regel hat sich geändert — erst nach neuem Snapshot")
        return found[0]

    def prompt_context(
        self,
        provider: str,
        allowed: Allowed,
        *,
        max_chars: int = 20_000,
        pick: Callable[[list[Page]], list[Page]] = lambda pages: pages,
    ) -> str:
        """The allowed pages as one prompt block (whole pages only, never cut mid-page). ``pick`` chooses and
        orders among the ALLOWED pages only — it can never add one."""
        parts, used = [], 0
        permitted = self.pages_for(provider, allowed)
        for page in (p for p in pick(list(permitted)) if p in permitted):  # a page pick() made up never goes
            block = f"## {page.name.removeprefix('wiki/').removesuffix('.md')}\n{page.text.strip()}\n"
            if used + len(block) > max_chars:
                break
            parts.append(block)
            used += len(block)
        return "\n".join(parts)


# --- the PC's upload (M5d) ------------------------------------------------------------------------------

#: the request body: the pages' JSON — a control character becomes ``\u0001`` (6 bytes for 1), so 6× the
#: content limit plus framing; ``replace`` then checks the real content limit (Codex)
MAX_BODY_BYTES = 6 * MAX_TOTAL_BYTES + 100_000


def brain_routes(store: BrainSnapshotStore, registry: Any, whois: Any, *, killswitch: Any) -> list[Any]:
    """``GET /brain/snapshot`` → the stored digest (the PC uploads only when it changed); ``PUT`` → a whole
    new snapshot, checked page by page (``replace``). Only an enrolled PC on its Tailscale node with its
    device token (``device_allowed``, as for artifacts). Nothing is stored while the Not-Aus holds (423: the
    PC tries again later); reading the digest stays possible."""
    import asyncio

    from aiohttp import web

    from .artifact_api import device_allowed, device_guard

    async def status(request: web.Request) -> web.Response:
        if not await device_allowed(request, registry, whois):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        meta = await asyncio.to_thread(store.status)
        return web.json_response(
            {"digest": meta["digest"] if meta else None, "pages": meta["pages"] if meta else 0}
        )

    async def put(request: web.Request) -> web.Response:
        if not await device_allowed(request, registry, whois):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        if killswitch.is_set():
            return web.json_response({"error": "Not-Aus aktiv — nichts angenommen"}, status=423)
        if (request.content_length or 0) > MAX_BODY_BYTES:
            return web.json_response({"error": "Snapshot zu groß"}, status=413)
        body = bytearray()
        async for block in request.content.iter_chunked(64 * 1024):
            body += block
            if len(body) > MAX_BODY_BYTES:  # also a chunked body without a Content-Length
                return web.json_response({"error": "Snapshot zu groß"}, status=413)
        try:
            snapshot = json.loads(bytes(body).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return web.json_response({"error": "Snapshot unlesbar"}, status=400)
        if killswitch.is_set():  # a stop that came while the body was read
            return web.json_response({"error": "Not-Aus aktiv — nichts angenommen"}, status=423)
        if not await device_allowed(request, registry, whois):  # revoked while the body came (Codex 36.09)
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        allowed = await device_guard(
            request, registry, whois, killswitch
        )  # asked right before commit (r1.07)
        try:
            if isinstance(snapshot, dict) and snapshot.get("touch") is True:  # same content, newer moment
                touched = await asyncio.to_thread(store.touch, snapshot, allowed)
                return web.json_response({"stored": False, "touched": touched})
            changed = await asyncio.to_thread(store.replace, snapshot, allowed)
        except Stopped:
            return web.json_response({"error": "Not-Aus aktiv — nichts angenommen"}, status=423)
        except SnapshotRefused as exc:
            return web.json_response({"error": str(exc)[:300]}, status=422)
        meta = await asyncio.to_thread(store.status)
        return web.json_response({"stored": changed, "digest": meta["digest"] if meta else None})

    return [web.get("/brain/snapshot", status), web.put("/brain/snapshot", put)]
