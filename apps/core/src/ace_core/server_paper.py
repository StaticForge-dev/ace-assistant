"""Paper trades watched by the core while the PC is off (Noah 2026-11-25, answer to „alles, was er bei PC an
kann, auch bei PC aus“: „Server bewacht“). ENTSCHEIDUNGEN → Trading 2026-11-25.

* **The mirror.** The PC sends its open and waiting paper trades — scanner desk and arena desk — whenever
  they change and once after every start (``paper.mirror``: ``series`` + ``rev`` order the lists like the
  reminder mirror; the PC's database being reset starts a new series). The core keeps its own copy in
  ``core.db`` (encrypted) in the same ``paper_trades`` table the PC uses, so the very same ``PaperDesk`` code
  walks the candles here. Only numbers and fixed words travel — never the arena's free-text note. A trade the
  core already has goes to whichever copy is further on (closed/expired > open > pending; same state: the
  later ``checked_until``) and keeps the higher ``announced``. A trade the core still holds open but the
  newest list no longer names is dropped (the PC closed or cancelled it); what the core closed itself is
  never reopened.
* **The watch.** Only while no PC is connected, once a minute: ``PaperDesk.watch`` — fills, stops, targets,
  expiries and time stops against public Binance candles, exactly as on the PC (no model, no key, G2).
* **Who tells** — the same rule as the briefings (``duties.py``, kind ``paper``, key ``<id>:1`` opened /
  ``<id>:2`` closed): the PC asks the core before it tells a paper notice (``services.PaperClock``). The core
  takes a notice only if nobody has it and NO PC has been connected since it happened (closing time; for a
  fill its candle, ``PaperDesk.on_fill``), after ``GRACE`` — then by Telegram, the PC's own sentence plus
  ``SERVER_NOTE``. Amounts stay in the HUD as on the PC. A notice that is the PC's (it was there) is only
  marked as told here.

What is left, said exactly: a PC that is on but cannot reach the core tells on its own after a short wait —
if the core, seeing no PC, sent it too, Noah reads it twice. A trade opened in the last seconds before the
PC went off may not have been mirrored yet — then nobody watches it until the PC is back (the PC then walks
the missed candles, as before: late, never wrong). A send that surely failed is tried again next round; one
whose outcome is unclear is never repeated (written down as sent, like the T-60 warnings). New trades are
never opened here — the arena needs Claude, the server has no subscription (G2).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ace_kernel.clock import from_wire, to_wire
from ace_kernel.db import Database
from loguru import logger

from .duties import Duties
from .trading import SYMBOLS, Market, PaperDesk, PaperTrade, TradingConfig, load_trading_config

TOOL = "paper.mirror"
KIND = "paper"
#: the PC gets this long after a notice's moment before the core even looks (a PC starting up connects first)
GRACE = timedelta(minutes=1)
TICK_S = 60.0
#: a list holds at most this many trades (the gate's brake is 100 a day; waiting limits count too)
MAX_TRADES = 200
MAX_REV = 2**53
SERVER_NOTE = "(Vom Server — der PC ist aus.)"
SOURCES = ("noah", "scanner", "arena:claude", "ace:arena")
_ID = re.compile(r"[0-9a-f]{12}")
_SERIES = re.compile(r"[0-9a-f]{32}")
_DEC = re.compile(r"-?[0-9]{1,20}(?:\.[0-9]{1,20})?")
_RANK = {"pending": 0, "open": 1, "closed": 2, "expired": 2}
#: what the PC sends of each trade — numbers, times and fixed words only (never ``note``/``quotes``)
FIELDS = (
    "id", "symbol", "side", "qty", "entry", "stop", "target", "risk", "fee", "opened_at", "checked_until",
    "state", "source", "announced", "expires_at", "hold_until",
)  # fmt: skip
_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_mirror_seen (
    device TEXT PRIMARY KEY, series TEXT NOT NULL, rev INTEGER NOT NULL, as_of TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS paper_mirror_retired (device TEXT NOT NULL, series TEXT NOT NULL,
    PRIMARY KEY (device, series));
CREATE TABLE IF NOT EXISTS paper_mirror_owner (id TEXT PRIMARY KEY, device TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS paper_notice_due (key TEXT PRIMARY KEY, due TEXT NOT NULL);
"""


def notice(symbol: str, side: str, state: str, reason: str, source: str) -> str:
    """The PC's sentence (``trading_view.notice``; the arena's with its prefix) — no amounts."""
    market = symbol.split("/")[0]
    if state == "closed":
        text = f"Paper-Trade {market} geschlossen ({reason}) — Details im Trading-Fenster."
    else:
        text = (
            f"Paper-{'Long' if side == 'long' else 'Short'} {market} eröffnet — Details im Trading-Fenster."
        )
    return f"Arena (Claude): {text}" if source == "arena:claude" else text


def key_for(trade_id: str, level: int) -> str:
    """The duty key of a notice: 1 = opened, 2 = closed (``PaperDesk.mark_announced``'s levels)."""
    return f"{trade_id}:{level}"


def _moment(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return to_wire(moment) if moment.tzinfo is not None else None


def _dec(value: Any, *, positive: bool = True) -> str | None:
    if not isinstance(value, str) or not _DEC.fullmatch(value):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if not number.is_finite() or (positive and number <= 0):
        return None
    return value


def trade_row(item: Any) -> dict[str, Any] | None:
    """One mirrored trade, checked field by field — None when anything is off (the whole trade is dropped)."""
    if not isinstance(item, dict):
        return None
    trade_id, symbol, side = item.get("id"), item.get("symbol"), item.get("side")
    state, source, announced = item.get("state"), item.get("source"), item.get("announced")
    if not (isinstance(trade_id, str) and _ID.fullmatch(trade_id)) or symbol not in SYMBOLS:
        return None
    if side not in ("long", "short") or state not in ("open", "pending") or source not in SOURCES:
        return None
    if type(announced) is not int or not 0 <= announced <= 1:
        return None  # an open or waiting trade was told at most as opened
    row = {"id": trade_id, "symbol": symbol, "side": side, "state": state, "source": source,
           "announced": announced}  # fmt: skip
    for name in ("qty", "entry", "stop", "risk"):
        row[name] = _dec(item.get(name))
    row["fee"] = _dec(item.get("fee"), positive=False)
    row["target"] = None if item.get("target") is None else _dec(item.get("target"))
    for name in ("opened_at", "checked_until"):
        row[name] = _moment(item.get(name))
    for name in ("expires_at", "hold_until"):
        row[name] = None if item.get(name) is None else _moment(item.get(name))
    required = ("qty", "entry", "stop", "risk", "fee", "opened_at", "checked_until")
    if any(row[n] is None for n in required) or (row["fee"] is not None and Decimal(row["fee"]) < 0):
        return None
    if (item.get("target") is not None and row["target"] is None) or (
        item.get("expires_at") is not None and row["expires_at"] is None
    ):
        return None
    if item.get("hold_until") is not None and row["hold_until"] is None:
        return None
    if state == "pending" and row["expires_at"] is None:
        return None  # a waiting limit order always has its end
    return row


def mirror_args(rows: list[dict[str, Any]], as_of: datetime, *, series: str, rev: int) -> dict[str, Any]:
    """What the PC sends — the shape ``PaperMirrorStore`` reads back."""
    trades = []
    for r in rows[:MAX_TRADES]:
        item = {name: r[name] for name in FIELDS}
        item["announced"] = int(item["announced"] or 0)
        trades.append(item)
    return {"series": series, "rev": rev, "as_of": to_wire(as_of), "trades": trades}


class PaperMirrorStore:
    """The PCs' newest lists, merged into the core's own ``paper_trades``."""

    def __init__(self, db: Database, devices: Callable[[], list[str]], *, killswitch: Any = None) -> None:
        self._db = db
        self._devices = devices  # enrolled, not revoked
        self._kill = killswitch
        db.script(_SCHEMA)

    def handle(self) -> int:
        """The PCs' ``paper.mirror`` messages in the order they came; broken ones are used up with a log line
        (never their content). While the Not-Aus holds they wait in the inbox."""
        if self._kill is not None and self._kill.is_set():
            return 0
        rows = self._db.query(
            "SELECT device, envelope_id, payload FROM core_inbox WHERE handled_at IS NULL"
            " AND kind = 'command' AND json_extract(payload, '$.tool') = ? ORDER BY rowid",
            (TOOL,),
        )
        done = 0
        for row in rows:
            try:
                payload = json.loads(row["payload"]) or {}
            except ValueError:
                payload = {}
            args = payload.get("args") if isinstance(payload, dict) else None
            with self._db.transaction() as conn:
                if self._kill is not None and self._kill.is_set():
                    break  # this message and the rest wait
                conn.execute("SAVEPOINT paper")
                try:
                    self._write(conn, row["device"], args if isinstance(args, dict) else {})
                except (OverflowError, TypeError, ValueError, InvalidOperation) as exc:
                    conn.execute("ROLLBACK TO paper")
                    logger.warning(f"Paper-Spiegel vom PC unlesbar — verworfen ({type(exc).__name__})")
                conn.execute("RELEASE paper")
                conn.execute(
                    "UPDATE core_inbox SET handled_at = ? WHERE device = ? AND envelope_id = ?",
                    (to_wire(datetime.now(UTC)), row["device"], row["envelope_id"]),
                )
            done += 1
        return done

    def _write(self, conn: Any, device: str, args: dict[str, Any]) -> None:
        series, rev, as_of, items = args.get("series"), args.get("rev"), args.get("as_of"), args.get("trades")
        if (
            device not in self._devices()
            or not (isinstance(series, str) and _SERIES.fullmatch(series))
            or type(rev) is not int
            or not 1 <= rev <= MAX_REV
            or _moment(as_of) is None
            or not isinstance(items, list)
            or len(items) > MAX_TRADES
        ):
            logger.warning("Paper-Spiegel vom PC unlesbar — verworfen")
            return
        seen = conn.execute(
            "SELECT series, rev FROM paper_mirror_seen WHERE device = ?", (device,)
        ).fetchone()
        if seen is not None and seen["series"] == series and seen["rev"] >= rev:
            return  # an older list that came late: the newer one stays
        if conn.execute(
            "SELECT 1 FROM paper_mirror_retired WHERE device = ? AND series = ?", (device, series)
        ).fetchone():
            return  # from before the PC's database was reset
        if seen is not None and seen["series"] != series:
            conn.execute(
                "INSERT OR IGNORE INTO paper_mirror_retired (device, series) VALUES (?, ?)",
                (device, seen["series"]),
            )
        trades = [t for t in (trade_row(i) for i in items) if t is not None]
        if len(trades) != len(items):
            logger.warning(f"Paper-Spiegel: {len(items) - len(trades)} Trades unlesbar")
        # an unreadable row still names its trade: it stays as it was here, never deleted (Codex 37.18); a row
        # without even a readable id could be any trade, so this list deletes nothing
        named = {i["id"] for i in items if isinstance(i, dict) and isinstance(i.get("id"), str)
                 and _ID.fullmatch(i["id"])}  # fmt: skip
        sweep = len(named) == len(items)
        for t in trades:
            mine = conn.execute(
                "SELECT state, checked_until, announced FROM paper_trades WHERE id = ?", (t["id"],)
            ).fetchone()
            owner = conn.execute("SELECT device FROM paper_mirror_owner WHERE id = ?", (t["id"],)).fetchone()
            if owner is not None and owner["device"] != device:
                continue  # one trade, one PC: another device's list never overwrites it
            if mine is not None:
                ahead = _RANK[mine["state"]] > _RANK[t["state"]] or (
                    _RANK[mine["state"]] == _RANK[t["state"]]
                    and from_wire(mine["checked_until"]) >= from_wire(t["checked_until"])
                )
                if ahead:
                    if mine["announced"] < t["announced"]:  # the PC told it meanwhile
                        conn.execute(
                            "UPDATE paper_trades SET announced = ? WHERE id = ?", (t["announced"], t["id"])
                        )
                    continue
                t = {**t, "announced": max(t["announced"], mine["announced"])}
            conn.execute(
                "INSERT OR REPLACE INTO paper_trades (id, symbol, side, qty, entry, stop, target, risk, fee,"
                " opened_at, checked_until, state, source, note, quotes, announced, expires_at, hold_until)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'','[]',?,?,?)",
                tuple(t[n] for n in FIELDS[:11]) + (t["state"], t["source"], t["announced"],
                                                    t["expires_at"], t["hold_until"]),
            )  # fmt: skip
            conn.execute(
                "INSERT OR IGNORE INTO paper_mirror_owner (id, device) VALUES (?, ?)", (t["id"], device)
            )
            if t["state"] == "open" and t["announced"] == 0:
                # filled on the PC, not told yet: it happened while that PC was there (Codex r2) — its notice
                conn.execute(
                    "INSERT OR IGNORE INTO paper_notice_due (key, due) VALUES (?, ?)",
                    (key_for(t["id"], 1), _moment(as_of)),
                )
        # still open here but no longer on this PC's list: the PC closed or cancelled it — gone
        gone = conn.execute(
            "SELECT p.id FROM paper_trades p JOIN paper_mirror_owner o ON o.id = p.id"
            " WHERE o.device = ? AND p.state IN ('open', 'pending')",
            (device,),
        ).fetchall()
        for r in gone if sweep else ():
            if r["id"] not in named:
                conn.execute(
                    "DELETE FROM paper_trades WHERE id = ? AND state IN ('open','pending')", (r["id"],)
                )
        conn.execute(
            "INSERT INTO paper_mirror_seen (device, series, rev, as_of) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(device) DO UPDATE SET series = excluded.series, rev = excluded.rev,"
            " as_of = excluded.as_of",
            (device, series, rev, _moment(as_of)),
        )

    # notices ------------------------------------------------------------------------------------------
    def remember_due(self, key: str, due: datetime) -> datetime:
        """The moment a notice happened, written once (the first look decides) — returned as stored."""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO paper_notice_due (key, due) VALUES (?, ?)", (key, to_wire(due))
            )
            return from_wire(
                conn.execute("SELECT due FROM paper_notice_due WHERE key = ?", (key,)).fetchone()[0]
            )

    def source(self, trade_id: str) -> str:
        rows = self._db.query("SELECT source FROM paper_trades WHERE id = ?", (trade_id,))
        return rows[0]["source"] if rows else ""

    def closed_at(self, trade_id: str) -> datetime:
        return from_wire(self._db.query("SELECT closed_at FROM paper_trades WHERE id = ?", (trade_id,))[0][0])

    def from_enrolled(self, trade_id: str) -> bool:
        devices = self._devices()
        rows = self._db.query("SELECT device FROM paper_mirror_owner WHERE id = ?", (trade_id,))
        return bool(rows) and rows[0]["device"] in devices


def watch_config(path: Path) -> TradingConfig:
    """``trading.yaml`` as the arena reads it: every market the PC may hold (backtest + arena only)."""
    cfg = load_trading_config(path)
    return replace(cfg, allowlist=cfg.allowlist + cfg.arena_extra, arena_extra=())


class ServerPaper:
    def __init__(
        self,
        store: PaperMirrorStore,
        desk: PaperDesk,
        duties: Duties,
        send: Callable[[str], Awaitable[bool]],
        *,
        pc_here: Callable[[], bool],
        clock: Callable[[], datetime],
        killswitch: Any,
    ) -> None:
        self._store = store
        self._desk = desk
        self._duties = duties
        self._send = send
        self._pc_here = pc_here
        self._clock = clock
        self._kill = killswitch
        self._stop = asyncio.Event()
        desk.on_fill = lambda conn, trade_id, at: conn.execute(
            "INSERT OR IGNORE INTO paper_notice_due (key, due) VALUES (?, ?)",
            (key_for(trade_id, 1), to_wire(at)),
        )

    async def tick(self) -> int:
        if self._kill.is_set():
            return (
                0  # nothing taken in, nothing watched, nothing said: after the stop is lifted it comes late
            )
        await asyncio.to_thread(self._store.handle)
        await asyncio.to_thread(self._duties.handle_pc)
        if self._pc_here():
            return 0  # the PC watches and tells itself
        await asyncio.to_thread(self._desk.watch, lambda: not self._kill.is_set() and not self._pc_here())
        told = 0
        for trade in await asyncio.to_thread(self._desk.unannounced):
            if self._kill.is_set() or self._pc_here():
                break
            if await self._one(trade):
                told += 1
        return told

    async def _one(self, trade: PaperTrade) -> bool:
        level = 2 if trade.state == "closed" else 1
        key = key_for(trade.id, level)
        if level == 2:
            happened = await asyncio.to_thread(self._store.closed_at, trade.id)
        else:  # written down before: the fill's candle (``PaperDesk.on_fill``) or the PC's list (``_write``)
            happened = self._clock()
        due = await asyncio.to_thread(self._store.remember_due, key, happened)
        if self._clock() - due < GRACE:
            return False
        state = await asyncio.to_thread(self._duties.state, KIND, key)
        if state is not None and state not in ("taken", "sending"):
            await asyncio.to_thread(self._desk.mark_announced, trade)  # the PC's, or over: told
            return False
        if state == "sending":
            await asyncio.to_thread(self._desk.mark_announced, trade)  # may have gone out: never twice
            await asyncio.to_thread(self._duties.finish, KIND, key, "sent")
            return False
        if not await asyncio.to_thread(self._store.from_enrolled, trade.id):
            await asyncio.to_thread(self._desk.mark_announced, trade)  # its PC was revoked: never said
            return False
        if state is None and not await asyncio.to_thread(self._duties.take, KIND, key, due):
            await asyncio.to_thread(self._desk.mark_announced, trade)  # a PC was there since: its notice
            return False
        if self._kill.is_set():
            return False
        source = await asyncio.to_thread(self._store.source, trade.id)
        text = f"{notice(trade.symbol, trade.side, trade.state, trade.exit_reason, source)}\n\n{SERVER_NOTE}"
        await asyncio.to_thread(self._duties.finish, KIND, key, "sending")
        if self._kill.is_set():
            await asyncio.to_thread(self._duties.finish, KIND, key, "taken")
            return False
        try:
            sent = await self._send(text)
        except Exception as exc:  # noqa: BLE001 — may have gone out: written down as sent, never repeated
            logger.warning(f"Paper-Hinweis vom Server: Ausgang unklar ({type(exc).__name__})")
            sent = None
        if sent is False:  # surely nothing went out: next round again
            await asyncio.to_thread(self._duties.finish, KIND, key, "taken")
            return False
        await asyncio.to_thread(self._desk.mark_announced, trade)
        await asyncio.to_thread(self._duties.finish, KIND, key, "sent")
        if sent:
            logger.info("Paper-Hinweis vom Server per Telegram (kein PC verbunden)")  # never the market
        return bool(sent)

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — a broken round never ends the clock
                logger.warning(f"Server-Paper-Wächter gestört ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), TICK_S)

    def stop(self) -> None:
        self._stop.set()


def build(
    db: Database,
    duties: Duties,
    send: Callable[[str], Awaitable[bool]],
    killswitch: Any,
    config: Path,
    pc_here: Callable[[], bool],
    *,
    market: Market | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[PaperMirrorStore, ServerPaper] | None:
    """Store + watcher, or None when ``trading.yaml`` is missing or broken (the PC alone watches)."""
    try:
        cfg = watch_config(config / "trading.yaml")
    except (OSError, ValueError) as exc:
        logger.warning(f"Paper-Wächter auf dem Server aus ({type(exc).__name__})")
        return None
    store = PaperMirrorStore(db, duties.devices, killswitch=killswitch)
    desk = PaperDesk(
        db=db, config=lambda: cfg, market=market or Market(), killswitch=killswitch,
        news_block=lambda *_: None, clock=clock,
    )  # fmt: skip
    return store, ServerPaper(store, desk, duties, send, pc_here=pc_here, clock=clock, killswitch=killswitch)
