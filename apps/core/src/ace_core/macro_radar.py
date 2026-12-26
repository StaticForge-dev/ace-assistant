"""Makro-Radar, second part (PLAN §14, M6h): T+0 actual values from official sources, reactions, event-study
statistics and the T+60 calibration log.

The order is what keeps it honest:

1. **Register** every release of a known type (``official.RELEASE_TYPES``) the calendar shows. In the last
   ``alert_before`` before it, the consensus is snapshotted and the **scenario is frozen** per asset and
   horizon: the event study from releases strictly before, with the cases it used, its surprise scale, the
   direction per bucket and the methodology parameters. The clock is read under the database lock and again
   right before storing — a freeze that would end at or after the release is dropped. That frozen scenario
   is what the T−60 warning says and the only thing a later prediction may use.
2. **T+0**: from the release time on, the family's official adapter is asked — one publication at a time,
   reserved with a lease token right before the request (backoff, a daily budget per source); a completion
   whose lease was taken over is ignored. A value only counts for the reference period of this release.
   No adapter, or nothing within ``OFFICIAL_DEADLINE`` → "nicht verfügbar" — never a web search.
3. In the SAME transaction as the first value: the observation with its whole raw answer, the calibration
   row per asset and horizon (the frozen scenario's word for the bucket the actual falls in, bucketed with
   the FROZEN threshold; late or crowded for that horizon → logged, never scored) and the price job.
4. **T+60**: the 1-minute prices are fetched once per release time and asset; reactions, the closes and the
   raw answer are stored, a gap is a gap. Every calibration row of that time is closed — scored, unclear,
   late, excluded or "no prices"; a row created after its prices were already in is closed at once.
5. **Revisions**: the next answer of the same source also carries the earlier periods; a changed value is
   stored as a revision next to the first one. The study always uses the first value.

**Crowding per horizon**: another publication within ±``exclude_window`` excludes every horizon; a part of
the SAME publication at a later moment (the FOMC press conference 30 minutes after the decision) excludes only
the horizons that reach past it — the 5- and 30-minute reactions stay clean, the 60-minute one does not.
"""

from __future__ import annotations

import json
import math
import secrets
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database

from .event_study import (
    BUCKETS,
    Case,
    Figure,
    Methodology,
    Study,
    bucket_of,
    parse_figure,
    reaction,
    run_study,
)
from .macro import MacroConfig, MacroStore
from .official import RELEASE_TYPES, Result, family_of, fetch_official, release_type
from .prices import BINANCE_SYMBOLS, PriceWindow, binance_closes

#: Asking the official source ends this long after the release — then "nicht verfügbar".
OFFICIAL_DEADLINE = timedelta(hours=3)
#: minutes until the next attempt, by attempt number (BLS updates within seconds to a few minutes)
OFFICIAL_BACKOFF = (1, 1, 2, 4, 8, 15, 30)
#: queries per UTC day and source — BLS v1 (no key) allows 25, v2 (key) 500; kept below both
DAILY_BUDGET = {"BLS": 20, "BLS+key": 400, "Fed": 200, "BEA": 200}
#: a reserved request belongs to its caller this long (a download ends after 30 s, the Fed's two after 60 s)
LEASE = timedelta(minutes=3)
#: prices are fetched this long after the last horizon (the last candle must be closed and published)
PRICE_DELAY = timedelta(minutes=2)
PRICE_ATTEMPTS = 5
#: a newly known release is registered when it is at most this far ahead
REGISTER_AHEAD = timedelta(days=8)
#: requests per round and kind — a backlog is worked off over several rounds, each reserved on its own
MAX_PER_TICK = 20
SCHEMA_VERSION = 4
RADAR_TABLES = (
    "macro_releases",
    "macro_observations",
    "macro_scenarios",
    "macro_budget",
    "macro_price_jobs",
    "macro_prices",
    "macro_reactions",
    "macro_calibration",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS macro_releases (
    event_id        TEXT PRIMARY KEY,
    type_key        TEXT NOT NULL,
    family          TEXT NOT NULL,
    at              TEXT NOT NULL,
    state           TEXT NOT NULL,
    consensus       TEXT NOT NULL DEFAULT '',
    previous        TEXT NOT NULL DEFAULT '',
    crowded         INTEGER NOT NULL DEFAULT 0,
    companion_after REAL,
    value           REAL,
    unit            TEXT,
    period          TEXT,
    source          TEXT,
    url             TEXT,
    got_at          TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_at         TEXT NOT NULL,
    lease_token     TEXT,
    lease_until     TEXT,
    detail          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS macro_releases_type_v4 ON macro_releases (type_key, at);
CREATE TABLE IF NOT EXISTS macro_observations (
    event_id TEXT NOT NULL,
    kind     TEXT NOT NULL,
    seen_at  TEXT NOT NULL,
    value    REAL NOT NULL,
    unit     TEXT NOT NULL,
    period   TEXT NOT NULL,
    source   TEXT NOT NULL,
    url      TEXT NOT NULL,
    raw      TEXT NOT NULL,
    PRIMARY KEY (event_id, kind, seen_at)
);
CREATE TABLE IF NOT EXISTS macro_scenarios (
    event_id  TEXT NOT NULL,
    asset     TEXT NOT NULL,
    horizon   INTEGER NOT NULL,
    frozen_at TEXT NOT NULL,
    confirmed_at TEXT,
    consensus TEXT NOT NULL DEFAULT '',
    previous  TEXT NOT NULL DEFAULT '',
    version   TEXT NOT NULL,
    validated INTEGER NOT NULL,
    n         INTEGER NOT NULL,
    scale     REAL,
    study     TEXT NOT NULL,
    cases     TEXT NOT NULL,
    PRIMARY KEY (event_id, asset, horizon)
);
CREATE TABLE IF NOT EXISTS macro_budget (
    source TEXT NOT NULL,
    day    TEXT NOT NULL,
    used   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source, day)
);
CREATE TABLE IF NOT EXISTS macro_price_jobs (
    at          TEXT NOT NULL,
    asset       TEXT NOT NULL,
    state       TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_at     TEXT NOT NULL,
    lease_token TEXT,
    lease_until TEXT,
    PRIMARY KEY (at, asset)
);
CREATE TABLE IF NOT EXISTS macro_prices (
    at         TEXT NOT NULL,
    asset      TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    url        TEXT NOT NULL,
    closes     TEXT NOT NULL,
    raw        TEXT NOT NULL,
    PRIMARY KEY (at, asset)
);
CREATE TABLE IF NOT EXISTS macro_reactions (
    at      TEXT NOT NULL,
    asset   TEXT NOT NULL,
    horizon INTEGER NOT NULL,
    ref     REAL,
    price   REAL,
    ret     REAL,
    PRIMARY KEY (at, asset, horizon)
);
CREATE TABLE IF NOT EXISTS macro_calibration (
    event_id  TEXT NOT NULL,
    asset     TEXT NOT NULL,
    horizon   INTEGER NOT NULL,
    bucket    TEXT,
    predicted TEXT NOT NULL,
    late      INTEGER NOT NULL,
    excluded  TEXT,
    logged_at TEXT NOT NULL,
    ret       REAL,
    hit       INTEGER,
    outcome   TEXT,
    closed_at TEXT,
    PRIMARY KEY (event_id, asset, horizon)
);
"""

_SOURCE = {t.family: t.source for t in RELEASE_TYPES}
_UNIT = {t.key: t.unit for t in RELEASE_TYPES}
#: what a prediction can say: a direction, "unclear" (study not validated / bucket thin), "no_forecast"
#: (no scenario was frozen before the release, e.g. Ace was off)
DIRECTIONS = ("up", "down")
CROWDED_REASON = "anderer wichtiger Termin in der Nähe"


@dataclass(frozen=True)
class Release:
    event_id: str
    type_key: str
    at: datetime
    state: str  # pending | ok | unavailable | withdrawn
    consensus: str
    previous: str
    actual: Figure | None
    source: str
    period: str
    detail: str
    crowded: bool = False
    #: minutes until a later part of the same publication (e.g. the FOMC press conference), None = none
    companion_after: float | None = None

    def crowded_for(self, horizon: int) -> bool:
        return self.crowded or (self.companion_after is not None and self.companion_after < horizon)


@dataclass(frozen=True)
class Scenario:
    """A frozen scenario: what the history said before the release, for one asset and horizon."""

    event_id: str
    asset: str
    horizon: int
    frozen_at: datetime
    validated: bool
    n: int
    scale: float | None
    #: bucket → "up" / "down" / None (= unclear)
    directions: dict[str, str | None]
    #: bucket → (n, median, in-sample hit rate)
    buckets: dict[str, tuple[int, float | None, float | None]]
    n_test: int
    test_hits: int
    excluded: dict[str, int]
    #: the bucket threshold it was computed with — predictions bucket with THIS, not today's methodology
    bucket_z: float
    methodology: dict[str, Any]
    #: bucket → (n, median, hit rate) of the TRAINING part — what the direction was learned from, so numbers
    #: said with a direction always agree with it (Codex 24.03)
    train: dict[str, tuple[int, float | None, float | None]] = field(default_factory=dict)


def _release(row: Any) -> Release:
    value = row["value"]
    return Release(
        event_id=row["event_id"],
        type_key=row["type_key"],
        at=from_wire(row["at"]),
        state=row["state"],
        consensus=row["consensus"],
        previous=row["previous"],
        actual=Figure(value, row["unit"] or "") if value is not None else None,
        source=row["source"] or "",
        period=row["period"] or "",
        detail=row["detail"],
        crowded=bool(row["crowded"]),
        companion_after=row["companion_after"],
    )


def methodology_record(m: Methodology) -> dict[str, Any]:
    data = asdict(m)
    data["exclude_window"] = m.exclude_window / timedelta(minutes=1)
    data["horizons"] = list(m.horizons)
    return data


def _scenario(row: Any) -> Scenario:
    study = json.loads(row["study"])
    methodology = study["methodology"]
    return Scenario(
        event_id=row["event_id"],
        asset=row["asset"],
        horizon=row["horizon"],
        frozen_at=from_wire(row["frozen_at"]),
        validated=bool(row["validated"]),
        n=row["n"],
        scale=row["scale"],
        directions=study["directions"],
        buckets={b: (s["n"], s["median"], s["hit_rate"]) for b, s in study["buckets"].items()},
        n_test=study["n_test"],
        test_hits=study["test_hits"],
        excluded=study["excluded"],
        bucket_z=float(methodology["bucket_z"]),
        methodology=methodology,
        train={b: (s["n"], s["median"], s["hit_rate"]) for b, s in study.get("train", {}).items()},
    )


def figure_text(value: float, unit: str) -> str:
    """How Noah hears an official value: "0,4 %", "162 Tausend", "4 %"."""
    if unit == "K":
        return f"{value:.0f} Tausend"
    number = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{number.replace('.', ',')} {unit}".strip()


def surprise_of(release: Release) -> float | None:
    expected = parse_figure(release.consensus)
    actual = release.actual
    if expected is None or actual is None or expected.unit != actual.unit:
        return None
    return actual.value - expected.value


class MacroRadar:
    def __init__(
        self,
        db: Database,
        config: MacroConfig,
        methodology: Methodology,
        *,
        clock: Clock = system_clock,
        official: Callable[..., Result] = fetch_official,
        prices: Callable[..., PriceWindow | None] = binance_closes,
        bls_key: Callable[[], str | None] = lambda: None,
        bea_key: Callable[[], str | None] = lambda: None,
    ) -> None:
        self._db = db
        self._config = config
        self._m = methodology
        self._clock = clock
        self._official = official  # tests inject fakes instead of going online
        self._prices = prices
        self._bls_key = bls_key
        self._bea_key = bea_key
        MacroStore(db)  # the calendar tables it reads (idempotent)
        self._migrate()

    def _migrate(self) -> None:
        """Versioned schema: an older radar schema is renamed away (kept, never read), then the current one
        is created — all in one transaction."""
        with self._db.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS macro_radar_schema (version INTEGER NOT NULL)")
            row = conn.execute("SELECT version FROM macro_radar_schema").fetchone()
            version = row["version"] if row else None
            existing = {
                r["name"]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if version != SCHEMA_VERSION:
                for table in RADAR_TABLES:
                    if table in existing:
                        legacy = f"{table}_legacy_v{version or 1}"
                        conn.execute(f"DROP TABLE IF EXISTS {legacy}")  # noqa: S608 — fixed names
                        conn.execute(f"ALTER TABLE {table} RENAME TO {legacy}")  # noqa: S608
                conn.execute("DELETE FROM macro_radar_schema")
                conn.execute("INSERT INTO macro_radar_schema (version) VALUES (?)", (SCHEMA_VERSION,))
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)

    @property
    def methodology(self) -> Methodology:
        return self._m

    @property
    def config(self) -> MacroConfig:
        return self._config

    # -- 1. register, consensus snapshot, frozen scenario ----------------------------------------------

    def register(self) -> int:
        """Known release types from the calendar → ``macro_releases``; in the last ``alert_before`` before a
        release: consensus snapshot + frozen scenarios. Withdrawn events are marked (and revived)."""
        added = 0
        due: list[tuple[str, str, datetime, str, str]] = []
        with self._db.transaction() as conn:
            now = self._clock()  # read under the lock: a wait for the lock cannot make "before" stale
            rows = conn.execute(
                "SELECT * FROM macro_events2 WHERE at >= ? AND at < ?",
                (to_wire(now - OFFICIAL_DEADLINE), to_wire(now + REGISTER_AHEAD)),
            ).fetchall()
            for row in rows:
                known = release_type(row["country"], row["title"])
                if known is None:
                    continue
                if row["withdrawn_at"] is not None:
                    conn.execute(
                        "UPDATE macro_releases SET state='withdrawn' WHERE event_id=? AND state='pending'",
                        (row["id"],),
                    )
                    continue
                # back in the feed after a withdrawal: it is expected again
                conn.execute(
                    "UPDATE macro_releases SET state='pending' WHERE event_id=? AND state='withdrawn'",
                    (row["id"],),
                )
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO macro_releases (event_id, type_key, family, at, state, next_at)"
                    " VALUES (?,?,?,?,'pending',?)",
                    (row["id"], known.key, known.family, row["at"], row["at"]),
                )
                added += cursor.rowcount
                at = from_wire(row["at"])
                if at - self._config.alert_before <= now < at:
                    due.append((row["id"], known.key, at, row["forecast"], row["previous"]))
        for event_id, type_key, at, forecast, previous in due:
            self._freeze(event_id, type_key, at, forecast, previous)
        return added

    def _freeze(self, event_id: str, type_key: str, at: datetime, forecast: str, previous: str) -> None:
        """Consensus snapshot + scenarios for one release, in two steps (Codex review, round 3):

        1. the history is read in a short transaction, the studies are computed outside it, then one
           transaction stores everything UNCONFIRMED (the clock is read there, under the lock, and must still
           be before the release);
        2. after that commit, a second transaction confirms it — only if the clock is STILL before the
           release. Only confirmed scenarios are ever read; a confirmation that comes at or after the release
           never happens (unusable). A crash between the two steps is confirmed by the next call before it."""
        # read the history in one short transaction, compute outside it (the lock is shared with the clocks)
        with self._db.transaction() as conn:
            if conn.execute("SELECT 1 FROM macro_scenarios WHERE event_id=? LIMIT 1", (event_id,)).fetchone():
                # frozen once — never recomputed; a crash before step 2 left it unconfirmed: confirm it now,
                # while it is still before the release (Codex 24.11)
                histories = None
            else:
                histories = {
                    (asset, horizon): self._cases(conn, type_key, asset, horizon, before=at)
                    for asset in BINANCE_SYMBOLS
                    for horizon in self._m.horizons
                }
        if histories is not None:
            self._store_frozen(event_id, at, forecast, previous, histories)
        with self._db.transaction() as conn:
            confirmed = self._clock()
            if confirmed < at:  # the frozen data was committed, and it is still before the release
                conn.execute(
                    "UPDATE macro_scenarios SET confirmed_at=? WHERE event_id=? AND confirmed_at IS NULL",
                    (to_wire(confirmed), event_id),
                )

    def _store_frozen(
        self, event_id: str, at: datetime, forecast: str, previous: str, histories: dict[Any, list[Case]]
    ) -> None:
        method = methodology_record(self._m)
        rows = []
        for (asset, horizon), cases in histories.items():
            study = run_study(cases, self._m)
            data = asdict(study)
            data["directions"] = {b: study.direction(b, self._m) for b in BUCKETS}
            data["methodology"] = method
            used = [[c.event_id, to_wire(c.released_at), c.surprise, c.ret, c.crowded] for c in cases]
            rows.append((asset, horizon, study, json.dumps(data, sort_keys=True), json.dumps(used)))
        with self._db.transaction() as conn:
            stamp = self._clock()
            if stamp >= at:
                return  # the release came while computing: no scenario from BEFORE — none
            if conn.execute("SELECT 1 FROM macro_scenarios WHERE event_id=? LIMIT 1", (event_id,)).fetchone():
                return  # another caller froze it meanwhile — its version stands
            for asset, horizon, study, data, used in rows:
                conn.execute(
                    "INSERT OR IGNORE INTO macro_scenarios (event_id, asset, horizon, frozen_at,"
                    " consensus, previous, version, validated, n, scale, study, cases)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        event_id,
                        asset,
                        horizon,
                        to_wire(stamp),
                        forecast,
                        previous,
                        study.version,
                        1 if study.validated else 0,
                        study.n,
                        study.scale,
                        data,
                        used,
                    ),
                )

    def scenario(self, event_id: str, asset: str, horizon: int) -> Scenario | None:
        rows = self._db.query(
            "SELECT * FROM macro_scenarios WHERE event_id=? AND asset=? AND horizon=?"
            " AND confirmed_at IS NOT NULL",
            (event_id, asset, horizon),
        )
        return _scenario(rows[0]) if rows else None

    # -- the study -------------------------------------------------------------------------------------

    def _cases(
        self, conn: Any, type_key: str, asset: str, horizon: int, *, before: datetime | None
    ) -> list[Case]:
        """Finished releases of one type (ok, or unavailable = counted as missing figures), with the reaction
        of this asset and horizon, crowded for THIS horizon. Pending and withdrawn ones are not cases."""
        sql = (
            "SELECT r.*, x.ret AS ret FROM macro_releases r LEFT JOIN macro_reactions x"
            " ON x.at = r.at AND x.asset = ? AND x.horizon = ?"
            " WHERE r.type_key = ? AND r.state IN ('ok', 'unavailable')"
        )
        params: tuple[object, ...] = (asset, horizon, type_key)
        if before is not None:
            sql += " AND r.at < ?"
            params += (to_wire(before),)
        cases = []
        for row in conn.execute(sql + " ORDER BY r.at, r.event_id", params).fetchall():
            release = _release(row)
            cases.append(
                Case(
                    event_id=release.event_id,
                    released_at=release.at,
                    surprise=surprise_of(release) if release.state == "ok" else None,
                    ret=row["ret"],
                    crowded=release.crowded_for(horizon),
                )
            )
        return cases

    def study(self, type_key: str, asset: str, horizon: int, *, before: datetime | None = None) -> Study:
        """The event study from the stored history (strictly before ``before`` when given). Deterministic."""
        with self._db.transaction() as conn:
            cases = self._cases(conn, type_key, asset, horizon, before=before)
        return run_study(cases, self._m)

    # -- 2. T+0: official values -----------------------------------------------------------------------

    def _budget_key(self, source: str) -> str:
        return f"{source}+key" if source == "BLS" and self._bls_key() else source

    def reserve_official(self) -> tuple[str, datetime, str] | None:
        """ONE publication (family, release time) to ask now, reserved with a lease token before the network:
        attempt counted, next attempt scheduled, daily budget used. Too late or without adapter → "nicht
        verfügbar". None = nothing to do now."""
        with self._db.transaction() as conn:
            now = self._clock()
            groups = conn.execute(
                "SELECT family, at, MAX(attempts) AS attempts, MIN(next_at) AS next_at,"
                " MAX(lease_until) AS lease_until FROM macro_releases"
                " WHERE state='pending' AND at <= ? GROUP BY family, at ORDER BY at",
                (to_wire(now),),
            ).fetchall()
            for group in groups:
                family, wire = group["family"], group["at"]
                at = from_wire(wire)
                source = _SOURCE.get(family)
                reason = ""
                if source is None:
                    reason = "keine offizielle Quelle angebunden"
                elif source == "BEA" and not self._bea_key():
                    reason = "kein BEA-Key in .env"
                elif now >= at + OFFICIAL_DEADLINE:
                    reason = "offizielle Quelle hat nicht rechtzeitig geliefert"
                if reason:
                    conn.execute(
                        "UPDATE macro_releases SET state='unavailable', detail=?, lease_token=NULL"
                        " WHERE family=? AND at=? AND state='pending'",
                        (reason, family, wire),
                    )
                    continue
                if from_wire(group["next_at"]) > now:
                    continue
                if group["lease_until"] and from_wire(group["lease_until"]) > now:
                    continue  # someone is asking right now
                budget = self._budget_key(str(source))
                day = now.date().isoformat()
                used = conn.execute(
                    "SELECT used FROM macro_budget WHERE source=? AND day=?", (budget, day)
                ).fetchone()
                if used is not None and used["used"] >= DAILY_BUDGET.get(budget, 0):
                    conn.execute(
                        "UPDATE macro_releases SET next_at=?, detail='Tageslimit der Quelle erreicht'"
                        " WHERE family=? AND at=? AND state='pending'",
                        (to_wire(now + timedelta(minutes=30)), family, wire),
                    )
                    continue
                attempt = int(group["attempts"])
                wait = OFFICIAL_BACKOFF[min(attempt, len(OFFICIAL_BACKOFF) - 1)]
                token = secrets.token_hex(8)
                conn.execute(
                    "UPDATE macro_releases SET attempts=attempts+1, next_at=?, lease_token=?, lease_until=?"
                    " WHERE family=? AND at=? AND state='pending'",
                    (to_wire(now + timedelta(minutes=wait)), token, to_wire(now + LEASE), family, wire),
                )
                conn.execute(
                    "INSERT INTO macro_budget (source, day, used) VALUES (?,?,1)"
                    " ON CONFLICT(source, day) DO UPDATE SET used=used+1",
                    (budget, day),
                )
                return family, at, token
        return None

    def _crowding(self, conn: Any, event_id: str, family: str, at: datetime) -> tuple[bool, float | None]:
        """(another publication within ±window, minutes until a LATER part of the same publication). A part
        of the same publication at the same moment is the publication itself; one before it counts as crowding
        for every horizon."""
        window = self._m.exclude_window
        reach = max(window, timedelta(minutes=max(self._m.horizons)))
        rows = conn.execute(
            "SELECT country, title, at FROM macro_events2 WHERE withdrawn_at IS NULL AND impact='High'"
            " AND at >= ? AND at <= ? AND id != ?",
            (to_wire(at - window), to_wire(at + reach), event_id),
        ).fetchall()
        crowded, after = False, None
        for row in rows:
            moment = from_wire(row["at"])
            if family_of(row["country"], row["title"]) != family:
                crowded = crowded or abs(moment - at) <= window  # another publication: the window decides
            elif moment < at:
                crowded = True
            elif moment > at:  # a later part of the same publication: up to the longest horizon
                minutes = (moment - at) / timedelta(minutes=1)
                after = minutes if after is None else min(after, minutes)
        return crowded, after

    def store_official(self, family: str, at: datetime, token: str, result: Result) -> list[Release]:
        """Values of one publication → the pending releases of that family and time that are still under
        THIS lease (a taken-over lease makes this a no-op). For each first value, in the same transaction:
        the observation, the calibration rows and the price jobs. Revisions of earlier periods are archived.
        Returns the releases that just got their value."""
        got: list[Release] = []
        with self._db.transaction() as conn:
            now = self._clock()
            rows = conn.execute(
                "SELECT * FROM macro_releases WHERE family=? AND at=? AND state='pending' AND lease_token=?",
                (family, to_wire(at), token),
            ).fetchall()
            for row in rows:
                if result.status != "ok":
                    conn.execute(
                        "UPDATE macro_releases SET detail=?, lease_token=NULL, lease_until=NULL"
                        " WHERE event_id=?",
                        ((result.detail or "noch nicht veröffentlicht")[:200], row["event_id"]),
                    )
                    continue
                value = result.values.get(row["type_key"])
                unit = _UNIT.get(row["type_key"])
                if value is None or value.unit != unit or not math.isfinite(value.value):
                    conn.execute(
                        "UPDATE macro_releases SET lease_token=NULL, lease_until=NULL WHERE event_id=?",
                        (row["event_id"],),
                    )
                    continue  # this part is not out yet: the next attempt asks again
                # the consensus is the one frozen and CONFIRMED before the release (Codex review, round 4)
                snap = conn.execute(
                    "SELECT consensus AS forecast, previous FROM macro_scenarios WHERE event_id=?"
                    " AND confirmed_at IS NOT NULL LIMIT 1",
                    (row["event_id"],),
                ).fetchone()
                crowded, after = self._crowding(conn, row["event_id"], family, at)
                conn.execute(
                    "UPDATE macro_releases SET state='ok', value=?, unit=?, period=?, source=?, url=?,"
                    " consensus=?, previous=?, crowded=?, companion_after=?, got_at=?, detail='',"
                    " lease_token=NULL, lease_until=NULL WHERE event_id=?",
                    (
                        value.value,
                        value.unit,
                        result.period,
                        result.source,
                        result.url,
                        snap["forecast"] if snap else "",
                        snap["previous"] if snap else "",
                        1 if crowded else 0,
                        after,
                        to_wire(now),
                        row["event_id"],
                    ),
                )
                self._observe(conn, row["event_id"], "first", value, result.period, result, now)
                updated = conn.execute(
                    "SELECT * FROM macro_releases WHERE event_id=?", (row["event_id"],)
                ).fetchone()
                release = _release(updated)
                self._log_predictions(conn, release, now)
                got.append(release)
            if rows and result.status == "ok":
                self._revisions(conn, family, result, now)
        return got

    def _observe(
        self, conn: Any, event_id: str, kind: str, value: Figure, period: str, result: Result, now: datetime
    ) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO macro_observations (event_id, kind, seen_at, value, unit, period, source,"
            " url, raw) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                event_id,
                kind,
                to_wire(now),
                value.value,
                value.unit,
                period,
                result.source,
                result.url,
                result.raw,
            ),
        )

    def _revisions(self, conn: Any, family: str, result: Result, now: datetime) -> None:
        """Every earlier period this answer shows: a value that differs from the latest one on record is
        archived as a revision (the first value stays what the study uses)."""
        for period, values in result.revisions.items():
            rows = conn.execute(
                "SELECT event_id, type_key FROM macro_releases WHERE family=? AND period=? AND state='ok'",
                (family, period),
            ).fetchall()
            for row in rows:
                value = values.get(row["type_key"])
                if (
                    value is None
                    or value.unit != _UNIT.get(row["type_key"])
                    or not math.isfinite(value.value)
                ):
                    continue
                latest = conn.execute(
                    "SELECT value FROM macro_observations WHERE event_id=? ORDER BY seen_at DESC LIMIT 1",
                    (row["event_id"],),
                ).fetchone()
                if latest is None or not math.isclose(latest["value"], value.value, abs_tol=1e-9):
                    self._observe(conn, row["event_id"], "revision", value, period, result, now)

    # -- 3. predictions from the frozen scenario ---------------------------------------------------------

    def _log_predictions(self, conn: Any, release: Release, now: datetime) -> None:
        for asset in BINANCE_SYMBOLS:
            for horizon in self._m.horizons:
                row = conn.execute(
                    "SELECT * FROM macro_scenarios WHERE event_id=? AND asset=? AND horizon=?"
                    " AND confirmed_at IS NOT NULL",
                    (release.event_id, asset, horizon),
                ).fetchone()
                bucket, predicted = None, "no_forecast"
                if row is not None:
                    scenario = _scenario(row)
                    gap = surprise_of(release)
                    if gap is not None and scenario.scale:
                        # the FROZEN threshold — a methodology changed since cannot move the bucket
                        bucket = bucket_of(gap / scenario.scale, replace(self._m, bucket_z=scenario.bucket_z))
                    predicted = (scenario.directions.get(bucket) if bucket else None) or "unclear"
                late = now >= release.at + timedelta(minutes=horizon)
                excluded = CROWDED_REASON if release.crowded_for(horizon) else None
                conn.execute(
                    "INSERT OR IGNORE INTO macro_calibration (event_id, asset, horizon, bucket, predicted,"
                    " late, excluded, logged_at) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        release.event_id,
                        asset,
                        horizon,
                        bucket,
                        predicted,
                        1 if late else 0,
                        excluded,
                        to_wire(now),
                    ),
                )
            wire = to_wire(release.at)
            conn.execute(
                "INSERT OR IGNORE INTO macro_price_jobs (at, asset, state, next_at) VALUES (?,?,'pending',?)",
                (wire, asset, to_wire(self._price_time(release.at))),
            )
            job = conn.execute(
                "SELECT state FROM macro_price_jobs WHERE at=? AND asset=?", (wire, asset)
            ).fetchone()
            if job["state"] in ("done", "missing"):  # the prices were in before this part: close now
                self._close(conn, release.at, asset, now)

    # -- 4. T+60: prices, reactions, calibration ---------------------------------------------------------

    def _price_time(self, at: datetime) -> datetime:
        return at + timedelta(minutes=max(self._m.horizons)) + PRICE_DELAY

    def reserve_prices(self) -> tuple[datetime, str, str] | None:
        """ONE price window to fetch now, under a lease token. Exhausted jobs become "missing" and close
        their calibration rows."""
        with self._db.transaction() as conn:
            now = self._clock()
            rows = conn.execute(
                "SELECT * FROM macro_price_jobs WHERE state='pending' AND next_at <= ? ORDER BY at, asset",
                (to_wire(now),),
            ).fetchall()
            for row in rows:
                if row["lease_until"] and from_wire(row["lease_until"]) > now:
                    continue
                at = from_wire(row["at"])
                if row["attempts"] >= PRICE_ATTEMPTS:
                    conn.execute(
                        "UPDATE macro_price_jobs SET state='missing', lease_token=NULL"
                        " WHERE at=? AND asset=?",
                        (row["at"], row["asset"]),
                    )
                    self._close(conn, at, row["asset"], now)
                    continue
                token = secrets.token_hex(8)
                wait = timedelta(minutes=5 * 2 ** int(row["attempts"]))
                conn.execute(
                    "UPDATE macro_price_jobs SET attempts=attempts+1, next_at=?, lease_token=?, lease_until=?"
                    " WHERE at=? AND asset=?",
                    (to_wire(now + wait), token, to_wire(now + LEASE), row["at"], row["asset"]),
                )
                return at, row["asset"], token
        return None

    def store_prices(self, at: datetime, asset: str, token: str, window: PriceWindow | None) -> bool:
        """Reactions for every horizon from one price window (only under this lease), the closes and the raw
        answer kept, then every calibration row of that time is closed. ``None`` (source down) frees the
        lease; the job waits for its next attempt."""
        wire = to_wire(at)
        with self._db.transaction() as conn:
            now = self._clock()
            job = conn.execute(
                "SELECT 1 FROM macro_price_jobs WHERE at=? AND asset=? AND state='pending' AND lease_token=?",
                (wire, asset, token),
            ).fetchone()
            if job is None:
                return False  # taken over meanwhile: the other caller's answer counts
            if window is None:
                conn.execute(
                    "UPDATE macro_price_jobs SET lease_token=NULL, lease_until=NULL WHERE at=? AND asset=?",
                    (wire, asset),
                )
                return False
            kept = json.dumps({to_wire(moment): price for moment, price in sorted(window.closes.items())})
            conn.execute(
                "INSERT OR IGNORE INTO macro_prices (at, asset, fetched_at, symbol, url, closes, raw)"
                " VALUES (?,?,?,?,?,?,?)",
                (wire, asset, to_wire(now), window.symbol, window.url, kept, window.raw),
            )
            for horizon in self._m.horizons:
                found = reaction(window.closes, at, horizon)
                ref, price, ret = found if found else (None, None, None)
                conn.execute(
                    "INSERT OR IGNORE INTO macro_reactions (at, asset, horizon, ref, price, ret)"
                    " VALUES (?,?,?,?,?,?)",
                    (wire, asset, horizon, ref, price, ret),
                )
            conn.execute(
                "UPDATE macro_price_jobs SET state='done', lease_token=NULL, lease_until=NULL"
                " WHERE at=? AND asset=?",
                (wire, asset),
            )
            self._close(conn, at, asset, now)
        return True

    def _close(self, conn: Any, at: datetime, asset: str, now: datetime) -> None:
        """Close every open calibration row of this time and asset: scored only when a direction was frozen,
        the value was not late, the horizon was not crowded and the reaction exists; otherwise closed without
        a score, with the reason."""
        rows = conn.execute(
            "SELECT c.event_id, c.horizon, c.predicted, c.late, c.excluded, x.ret AS ret"
            " FROM macro_calibration c JOIN macro_releases r ON r.event_id = c.event_id"
            " LEFT JOIN macro_reactions x ON x.at = r.at AND x.asset = c.asset AND x.horizon = c.horizon"
            " WHERE r.at=? AND c.asset=? AND c.closed_at IS NULL",
            (to_wire(at), asset),
        ).fetchall()
        for row in rows:
            ret = row["ret"]
            hit = None
            if row["excluded"]:
                outcome = "excluded"
            else:
                outcome = "ok" if ret is not None else "missing"
                if ret is not None and not row["late"] and row["predicted"] in DIRECTIONS:
                    hit = 1 if (ret > 0 if row["predicted"] == "up" else ret < 0) else 0
            conn.execute(
                "UPDATE macro_calibration SET ret=?, hit=?, outcome=?, closed_at=?"
                " WHERE event_id=? AND asset=? AND horizon=?",
                (ret, hit, outcome, to_wire(now), row["event_id"], asset, row["horizon"]),
            )

    # -- the round -------------------------------------------------------------------------------------

    def tick(self, allowed: Callable[[], bool] = lambda: True) -> None:
        """One round (the clock calls it every minute). Only reads from the outside world and records into
        Ace's own database — so it also runs during a Not-Aus; what is said or shown from it
        waits behind the kill switch elsewhere. ``allowed`` (the desktop passes "not shutting down") is asked
        before every reservation — a shutdown never uses up an attempt or the budget. Never raises for a
        source's sake."""
        self.register()
        for _ in range(MAX_PER_TICK):
            if not allowed():
                return
            job = self.reserve_official()
            if job is None:
                break
            family, at, token = job
            try:
                result = self._official(family, at, bls_key=self._bls_key(), bea_key=self._bea_key())
            except Exception as exc:  # noqa: BLE001 — a broken adapter is a detail, not a crash
                result = Result("error", detail=f"Fehler ({type(exc).__name__})")
            self.store_official(family, at, token, result)
        last = timedelta(minutes=max(self._m.horizons) + 1)
        for _ in range(MAX_PER_TICK):
            if not allowed():
                return
            reserved = self.reserve_prices()
            if reserved is None:
                break
            at, asset, token = reserved
            try:
                window = self._prices(asset, at - timedelta(minutes=2), at + last)
            except Exception:  # noqa: BLE001
                window = None
            self.store_prices(at, asset, token, window)

    # -- reading --------------------------------------------------------------------------------------

    def releases_at(self, at: datetime) -> list[Release]:
        rows = self._db.query("SELECT * FROM macro_releases WHERE at=? ORDER BY type_key", (to_wire(at),))
        return [_release(r) for r in rows]

    def latest_official(self, now: datetime, family: str | None = None) -> Release | None:
        """The newest release whose official value is in and whose time has come (for the T+0 chart);
        with ``family`` (``bls_cpi`` …) only that publication — never a different one in its place."""
        sql = "SELECT * FROM macro_releases WHERE state='ok' AND at <= ?"
        params: tuple[str, ...] = (to_wire(now),)
        if family is not None:
            sql, params = sql + " AND family=?", (*params, family)
        rows = self._db.query(sql + " ORDER BY at DESC LIMIT 1", params)
        return _release(rows[0]) if rows else None

    def releases_between(self, start: datetime, end: datetime) -> list[Release]:
        """Releases with ``start <= at < end``, oldest first (the Markt-Puls „Event-Check“)."""
        rows = self._db.query(
            "SELECT * FROM macro_releases WHERE at >= ? AND at < ? ORDER BY at, type_key",
            (to_wire(start), to_wire(end)),
        )
        return [_release(r) for r in rows]

    def frozen_figures(
        self, event_id: str, missing: tuple[str, str] | None = ("", "")
    ) -> tuple[str, str] | None:
        """(consensus, previous) as frozen at T-60 for this release — ``missing`` when none was frozen (a
        snapshot with empty figures is still a snapshot)."""
        rows = self._db.query(
            "SELECT consensus, previous FROM macro_scenarios WHERE event_id=? ORDER BY frozen_at LIMIT 1",
            (event_id,),
        )
        return (rows[0]["consensus"], rows[0]["previous"]) if rows else missing

    def reaction(self, at: datetime, asset: str, horizon: int) -> float | None:
        """The stored return ``horizon`` minutes after ``at`` (0.008 = +0.8 %), None = not measured."""
        rows = self._db.query(
            "SELECT ret FROM macro_reactions WHERE at=? AND asset=? AND horizon=?",
            (to_wire(at), asset, horizon),
        )
        return rows[0]["ret"] if rows and rows[0]["ret"] is not None else None

    def release(self, event_id: str) -> Release | None:
        rows = self._db.query("SELECT * FROM macro_releases WHERE event_id=?", (event_id,))
        return _release(rows[0]) if rows else None

    def prediction(self, event_id: str, asset: str, horizon: int) -> dict[str, Any] | None:
        """The calibration row written at T+0 (bucket, predicted word, late, excluded), None = none yet."""
        rows = self._db.query(
            "SELECT bucket, predicted, late, excluded FROM macro_calibration WHERE event_id=? AND asset=?"
            " AND horizon=?",
            (event_id, asset, horizon),
        )
        return dict(rows[0]) if rows else None

    def official_values(self, event_ids: list[str]) -> dict[str, str]:
        """event id → "0,4 % laut BLS" for releases whose official first value is in (the calendar shows it
        next to Forex Factory's forecast; nothing for pending or unavailable ones)."""
        out: dict[str, str] = {}
        for event_id in event_ids:
            release = self.release(event_id)
            if release is not None and release.state == "ok" and release.actual is not None:
                out[event_id] = (
                    f"{figure_text(release.actual.value, release.actual.unit)} laut {release.source}"
                )
        return out

    def calibration(self, type_key: str | None = None) -> dict[str, int]:
        """Ace's own record: logged predictions, closed ones, scored ones, hits, unclear (incl. no forecast),
        late ones and crowded ones (neither is ever scored)."""
        where, params = ("", ()) if type_key is None else (" WHERE r.type_key=?", (type_key,))
        rows = self._db.query(
            "SELECT c.predicted, c.hit, c.late, c.excluded, c.closed_at FROM macro_calibration c"
            " JOIN macro_releases r ON r.event_id = c.event_id" + where,  # noqa: S608 — fixed clause
            params,
        )
        return {
            "logged": len(rows),
            "closed": sum(1 for r in rows if r["closed_at"]),
            "directional": sum(1 for r in rows if r["hit"] is not None),
            "hits": sum(1 for r in rows if r["hit"] == 1),
            "unclear": sum(1 for r in rows if r["predicted"] in ("unclear", "no_forecast")),
            "late": sum(1 for r in rows if r["late"]),
            "excluded": sum(1 for r in rows if r["excluded"]),
        }
