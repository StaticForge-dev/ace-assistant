"""What Ace SAYS from the Makro-Radar (PLAN §14, M6h): the T−60 warning with the frozen scenario and Noah's
news rule, and the T+0 announcement with the official value.

* **T−60**: the Forex Factory warning (``macro.spoken_alert``) plus one sentence from the scenario frozen for
  that release, NAMING the indicator and saying it is Ace's own study (BTC, 30 minutes): a direction only
  where the frozen study passed validation — otherwise "unklar" with the number of cases — plus the news rule
  window, computed from ALL relevant releases around (overlapping windows merge).
* **T+0**: once per publication (all parts of one release time together), within ``ANNOUNCE_WINDOW`` after
  the release. The content is frozen when the group is claimed; a part that arrives after that is not added
  (it is in the calendar tool and window). Delivery goes through the same per-channel machinery as the Forex
  Factory warning (``services.MacroClock``). What that machinery guarantees, said exactly (channels have no
  receipts): no NEW send after the deadline; a send recorded as uncertain is never repeated; a channel that
  raises is retried (channels raise only when nothing went out, as far as they know); a crash between a send
  and its record can repeat that channel — with no upper bound if it keeps crashing there. A send started
  before the deadline can still end after it.
* The words compare actual and consensus plainly ("höher/niedriger als erwartet", "wie erwartet"), the value
  attributed to its source ("laut BLS"). The direction comes only from the calibration rows written at T+0
  from the frozen scenarios, with the indicator named; directions that disagree are "unklar".
* ``T0Service.due_claims`` only claims — it never goes online. The radar round (official values, prices) runs
  on its own clock (``services.RadarClock``): announcements wait only, briefly, for its database lock.
"""

from __future__ import annotations

import json
import math
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from loguru import logger

from .event_study import parse_figure
from .macro import MacroConfig, MacroEvent, german_number, quiet_windows, spoken_alert
from .macro_radar import MacroRadar, Release, Scenario, figure_text
from .official import RELEASE_TYPES, release_type

#: a T+0 announcement is only made this long after the release — after that it would be old news
ANNOUNCE_WINDOW = timedelta(minutes=30)
#: once the first part of a publication is in, wait this long for its other parts before announcing
WAIT_FOR_PARTS = timedelta(minutes=2)
CLAIM_LEASE = timedelta(minutes=2)
#: the headline of every sentence about history
HEADLINE_ASSET, HEADLINE_HORIZON = "BTC", 30
#: how far around a warning other releases are looked at for the news rule window
RULE_CONTEXT = timedelta(hours=6)
_EPOCH = "1970-01-01T00:00:00.000Z"
_LABEL = {t.key: t.label for t in RELEASE_TYPES}
_BUCKET_DE = {"above": "über Erwartung", "below": "unter Erwartung", "inline": "wie erwartet"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS macro_t0_groups (
    key        TEXT PRIMARY KEY,
    family     TEXT NOT NULL,
    at         TEXT NOT NULL,
    deadline   TEXT NOT NULL,
    members    TEXT NOT NULL,
    status     TEXT NOT NULL,
    token      TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    ended_at   TEXT
);
CREATE TABLE IF NOT EXISTS macro_t0_deliveries (
    key          TEXT NOT NULL,
    channel      TEXT NOT NULL,
    delivered_at TEXT NOT NULL,
    certain      INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (key, channel)
);
"""


# --- words ----------------------------------------------------------------------------------------


def _pct(value: float) -> str:
    return german_number(f"{value * 100:+.1f}%")


def _count(scenario: Scenario, bucket: str) -> tuple[int, int, float | None]:
    """Hits, n and median of the TRAINING cases the direction came from — a full-sample median could have the
    other sign than the direction said with it (Codex 24.03)."""
    n, median, rate = (scenario.train or scenario.buckets).get(bucket, (0, None, None))
    return round((rate or 0) * n), n, median


def scenario_sentence(scenario: Scenario | None, label: str) -> str:
    """One sentence about the frozen history of ONE indicator: directions only where validated, else "unklar".
    Always says whose statement it is (Ace's own study) and for which indicator."""
    if scenario is None:
        return ""
    where = f"{HEADLINE_ASSET} nach {HEADLINE_HORIZON} Minuten"
    parts = []
    for bucket in ("above", "below", "inline"):
        direction = scenario.directions.get(bucket)
        if direction is None:
            continue
        hits, n, median = _count(scenario, bucket)
        word = "hoch" if direction == "up" else "runter"
        median_text = f", Median {_pct(median)}" if median is not None else ""
        parts.append(f"{_BUCKET_DE[bucket]} meist {word} ({hits} von {n}{median_text})")
    if parts:
        tested = f"; geprüft an {scenario.n_test} neueren Fällen, {scenario.test_hits} Treffer"
        return f"Laut Aces Studie zu {label} ({where}): {'; '.join(parts)}{tested}."
    return f"Richtung laut Aces Studie zu {label} unklar ({where}: erst {scenario.n} brauchbare Fälle)."


#: the other frozen horizons named in the T−60 warning (PLAN §14: median reaction after 5/30/60 minutes)
OTHER_HORIZONS = (5, 60)


def horizons_sentence(scenarios: dict[int, Scenario | None]) -> str:
    """The medians of the other horizons with sample size and hit count — numbers only, never a direction
    word (those stay reserved for validated history). One odd horizon or bucket never costs the others."""
    parts = []
    for horizon, scenario in sorted(scenarios.items()):
        if scenario is None:
            continue
        cells = []
        for bucket in ("above", "inline", "below"):
            try:
                n, median, rate = scenario.buckets.get(bucket, (0, None, None))
                if not n or median is None:
                    continue
                hits = (
                    f"n={n}, {round(rate * n)} von {n} in Richtung des Medians"
                    if rate is not None
                    else f"n={n}, Trefferquote unbekannt"
                )
                cells.append(f"{_BUCKET_DE[bucket]} Median {_pct(median)} ({hits})")
            except (TypeError, ValueError, AttributeError, OverflowError):
                continue
        if cells:
            parts.append(f"nach {horizon} Minuten {', '.join(cells)}")
    return f"Weitere Reaktionen von {HEADLINE_ASSET}: {'; '.join(parts)}." if parts else ""


def news_rule_sentence(
    events: list[MacroEvent] | tuple[MacroEvent, ...],
    config: MacroConfig,
    context: list[MacroEvent] | None = None,
) -> str:
    """The news rule window around ``events`` — merged with every relevant release in ``context`` whose
    window touches it (14:30 and 14:40 with 15 minutes → 14:15 to 14:55)."""
    if config.quiet <= timedelta() or not events:
        return ""
    around = {e.id: e for e in [*(context or []), *events]}
    moment = min(e.at for e in events)
    for start, end, _ in quiet_windows(list(around.values()), config.quiet):
        if start <= moment <= end:
            return (
                f"Deine News-Regel: keine neuen Positionen von {start.astimezone(config.tz):%H:%M} bis "
                f"{end.astimezone(config.tz):%H:%M} Uhr."
            )
    return ""


#: plain ASCII decimal as Bybit sends it — no "_", exponents, spaces, no other scripts' digits
_DECIMAL = re.compile(r"-?[0-9]{1,20}(?:\.[0-9]{1,20})?")


#: alternative.me's bands, in German
_MOOD = ((24, "extreme Angst"), (44, "Angst"), (55, "neutral"), (75, "Gier"), (100, "extreme Gier"))


def positioning_sentence(context: dict[str, str]) -> str:
    """PLAN §14 T−60: the current positioning — BTC perpetual funding and open interest (Bybit, public). Only
    what was really read; nothing → no sentence (never a guessed number)."""
    parts = []

    def number(key: str) -> float | None:
        value = context.get(key)  # Market.context gives decimal strings; anything else is garbage, not a 0
        if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    try:
        funding, open_interest = number("funding"), number("oi_usd")
        if funding is not None:
            rate = funding * 100
            if abs(rate) < 10:  # a funding rate beyond ±10 % per period is not a real reading
                parts.append(f"Funding {f'{rate:+.3f}'.replace('.', ',')} %")
        if open_interest is not None:
            billions = open_interest / 1e9
            if billions > 0:
                parts.append(f"offene Positionen {f'{billions:.1f}'.replace('.', ',')} Mrd. Dollar")
    except (TypeError, ValueError):
        return ""
    said = f"Positionierung BTC laut Bybit: {', '.join(parts)}." if parts else ""
    mood = _fear_greed(context.get("fng"))
    return " ".join(p for p in (said, _liquidated(context), mood) if p)


def _millions(value: object) -> str | None:
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    if number >= 1e6:
        return f"{math.floor(number / 1e5) / 10:.1f}".replace(".", ",") + " Mio."
    # rounded DOWN: „mindestens 1 Tausend“ for 1 600 $ stays true (Codex); „48 Tausend“, never „0,0 Mio.“
    return f"{math.floor(number / 1e3)} Tausend"


def _liquidated(context: dict[str, str]) -> str:
    """„Liquidiert in der letzten Stunde (OKX): Longs 2,1 Mio., Shorts 0,3 Mio. Dollar.“ — both or nothing."""
    longs, shorts = _millions(context.get("liq_long_usd")), _millions(context.get("liq_short_usd"))
    if longs is None or shorts is None:
        return ""
    least = "mindestens " if context.get("liq_partial") == "1" else ""
    return f"Liquidiert in der letzten Stunde (OKX): {least}Longs {longs}, Shorts {shorts} Dollar."


def _fear_greed(value: object) -> str:
    """„Stimmung laut Fear-&-Greed-Index: 72 von 100, Gier.“ — only a real 0–100 reading."""
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return ""
    number = int(value)
    if not 0 <= number <= 100:
        return ""
    word = next(w for limit, w in _MOOD if number <= limit)
    return f"Stimmung laut Fear-&-Greed-Index: {number} von 100, {word}."


def alert_text(
    radar: MacroRadar, service: Any = None, positioning: Callable[[], dict[str, str]] | None = None
) -> Callable[..., str]:
    """The T−60 words: Forex Factory warning + frozen scenario + positioning + news rule. Freezes first
    (idempotent), so the scenario Noah hears is exactly the one later predictions are scored against. Runs in
    a worker thread (``MacroClock`` renders off the event loop); the history and positioning parts can never
    break the warning itself."""

    def _as_frozen(event: MacroEvent) -> MacroEvent:
        """The T−60 snapshot's figures once one is frozen — a feed update during a delay (Not-Aus) must not
        change what Noah hears from what the radar uses (Codex 24.05)."""
        frozen = radar.frozen_figures(event.id, missing=None)
        if frozen is None:  # nothing frozen yet (not a known release type): the feed's figures
            return event
        return replace(event, forecast=frozen[0], previous=frozen[1])

    def words(events: tuple[MacroEvent, ...], config: MacroConfig, *, now: datetime) -> str:
        try:
            radar.register()
            events = tuple(_as_frozen(e) for e in events)
        except Exception as exc:  # noqa: BLE001 — the warning itself goes out with the feed's figures
            logger.warning(f"Makro-Schnappschuss nicht lesbar: {exc}")
        text = spoken_alert(events, config, now=now)
        extra = []
        try:
            known = []
            for event in events:
                kind = release_type(event.country, event.title)
                if kind is not None:
                    known.append((kind.label, radar.scenario(event.id, HEADLINE_ASSET, HEADLINE_HORIZON)))
            chosen = next(((label, s) for label, s in known if s is not None and s.validated), None) or next(
                ((label, s) for label, s in known if s is not None), None
            )
            if chosen is not None:
                extra.append(scenario_sentence(chosen[1], chosen[0]))
                others: dict[int, Scenario | None] = {}
                for horizon in OTHER_HORIZONS:  # one horizon's trouble never costs the other
                    try:
                        others[horizon] = radar.scenario(chosen[1].event_id, HEADLINE_ASSET, horizon)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"Makro-Szenario {horizon} min nicht lesbar: {type(exc).__name__}")
                extra.append(horizons_sentence(others))
        except Exception as exc:  # noqa: BLE001 — the warning itself must never fail because of history
            logger.warning(f"Makro-Szenario nicht lesbar: {exc}")
        if positioning is not None:
            try:
                extra.append(positioning_sentence(positioning()))
            except Exception as exc:  # noqa: BLE001 — no market data: the warning goes out without it
                logger.warning(f"Positionierung nicht lesbar: {exc}")
        try:
            context = None
            if service is not None and events:
                first, last = min(e.at for e in events), max(e.at for e in events)
                stored = service.store.events(first - RULE_CONTEXT, last + RULE_CONTEXT)
                context = [e for e in stored if service.relevant(e)]
            extra.append(news_rule_sentence(events, config, context))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"News-Regel nicht berechenbar: {exc}")
            extra.append(news_rule_sentence(events, config))
        return " ".join([text, *(e for e in extra if e)])

    return words


def spoken_t0(releases: tuple[Release, ...], config: MacroConfig, *, now: datetime, radar: MacroRadar) -> str:
    """ "Laut BLS: Verbraucherpreise zum Vormonat 0,4 % statt erwartet 0,3 % — höher als erwartet; …" """
    parts = []
    for release in releases:
        if release.actual is None:
            continue
        label = _LABEL.get(release.type_key, release.type_key)
        value = figure_text(release.actual.value, release.actual.unit)
        expected = parse_figure(release.consensus)
        if expected is None or expected.unit != release.actual.unit:
            parts.append(f"{label} {value} (ohne Prognose zum Vergleich)")
            continue
        gap = release.actual.value - expected.value
        if math.isclose(gap, 0.0, abs_tol=1e-9):
            parts.append(f"{label} {value}, wie erwartet")
        else:
            word = "höher" if gap > 0 else "niedriger"
            expected_text = figure_text(expected.value, expected.unit)
            parts.append(f"{label} {value} statt erwartet {expected_text} — {word} als erwartet")
    source = next((r.source for r in releases if r.source), "offizieller Quelle")
    text = f"Laut {source}: {'; '.join(parts)}."
    try:
        history = t0_history(radar, releases)
    except Exception as exc:  # noqa: BLE001 — the official value is said even when the history part fails
        logger.warning(f"Makro-Richtung nicht lesbar: {exc}")
        history = ""
    return f"{text} {history}".strip()


def t0_history(radar: MacroRadar, releases: tuple[Release, ...]) -> str:
    """The directions written at T+0 from the frozen scenarios, per indicator. None logged → nothing; all
    unclear → "unklar"; directions that disagree → "unklar" (never one picked)."""
    rows = []
    for release in releases:
        row = radar.prediction(release.event_id, HEADLINE_ASSET, HEADLINE_HORIZON)
        if row is not None:
            rows.append((release, row))
    if not rows:
        return ""
    directional = [(r, row) for r, row in rows if not row["excluded"] and row["predicted"] in ("up", "down")]
    if not directional:
        if all(row["excluded"] for _, row in rows):
            return "Zur Richtung sage ich nichts: ein anderer wichtiger Termin liegt zu nah."
        return "Richtung laut Aces Studie unklar."
    if len({row["predicted"] for _, row in directional}) > 1:
        return "Aces Studien zu diesen Zahlen widersprechen sich — Richtung unklar."
    release, row = directional[0]
    label = _LABEL.get(release.type_key, release.type_key)
    scenario = radar.scenario(release.event_id, HEADLINE_ASSET, HEADLINE_HORIZON)
    hits, n = (_count(scenario, row["bucket"])[:2]) if scenario is not None else (0, 0)
    word = "stieg" if row["predicted"] == "up" else "fiel"
    detail = f" in {hits} von {n} Fällen" if n else ""
    others = [_LABEL.get(r.type_key, r.type_key) for r, _ in directional[1:]]
    also = f" (ebenso bei {', '.join(others)})" if others else ""
    return (
        f"Laut Aces Studie {word} {HEADLINE_ASSET} nach so einer Überraschung bei {label}{detail} "
        f"innerhalb von {HEADLINE_HORIZON} Minuten{also}."
    )


# --- the T+0 announcement: claims, per channel -----------------------------------------------------


@dataclass(frozen=True)
class T0Claim:
    key: str
    token: str
    #: the deadline — ``MacroClock`` sends nothing new once its ``at`` has come
    at: datetime
    members: tuple[str, ...]


class T0Service:
    """Speaks the ``MacroClock`` service protocol (``due_claims``, ``current``, ``renew``, ``release``,
    ``delivered``, ``record``, ``finish``, ``config``) for the T+0 announcement. Claims only — the radar round
    that fetches the values runs on its own clock."""

    def __init__(self, radar: MacroRadar, db: Database, *, clock: Clock = system_clock) -> None:
        self._radar = radar
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)

    @property
    def config(self) -> MacroConfig:
        return self._radar.config

    @property
    def radar(self) -> MacroRadar:
        return self._radar

    def due_claims(self, allowed: Callable[[], bool] = lambda: True) -> list[T0Claim]:
        if not allowed():
            return []
        claims = []
        with self._db.transaction() as conn:
            now = self._clock()
            groups = conn.execute(
                "SELECT family, at, MIN(got_at) AS first_got, SUM(state='pending') AS waiting,"
                " SUM(state='ok') AS done FROM macro_releases WHERE at <= ? AND at > ?"
                " AND state IN ('ok', 'pending') GROUP BY family, at",
                (to_wire(now), to_wire(now - ANNOUNCE_WINDOW)),
            ).fetchall()
            for group in groups:
                if not group["done"]:
                    continue
                if group["waiting"] and now < from_wire(group["first_got"]) + WAIT_FOR_PARTS:
                    continue  # the other parts of this publication usually follow within seconds
                claim = self._claim(conn, group["family"], from_wire(group["at"]), now)
                if claim is not None:
                    claims.append(claim)
        return claims

    def _claim(self, conn: Any, family: str, at: datetime, now: datetime) -> T0Claim | None:
        key = f"{family}|{to_wire(at)}"
        token = secrets.token_hex(8)
        row = conn.execute("SELECT * FROM macro_t0_groups WHERE key=?", (key,)).fetchone()
        if row is not None:
            if row["status"] != "pending" or from_wire(row["claimed_at"]) > now - CLAIM_LEASE:
                return None  # announced, dropped, or someone is on it right now
            conn.execute(
                "UPDATE macro_t0_groups SET token=?, claimed_at=? WHERE key=?", (token, to_wire(now), key)
            )
            return T0Claim(key, token, from_wire(row["deadline"]), tuple(json.loads(row["members"])))
        currencies, impacts = set(self.config.currencies), set(self.config.impacts)
        members = tuple(
            r["event_id"]
            for r in conn.execute(  # the whole relevance filter, as for the T-60 warning (Codex 24.13)
                "SELECT r.event_id, r.type_key, e.impact FROM macro_releases r"
                " LEFT JOIN macro_events2 e ON e.id = r.event_id"
                " WHERE r.family=? AND r.at=? AND r.state='ok' ORDER BY r.type_key",
                (family, to_wire(at)),
            ).fetchall()
            if _country(r["type_key"]) in currencies and r["impact"] in impacts
        )
        if not members:
            return None
        deadline = at + ANNOUNCE_WINDOW
        conn.execute(
            "INSERT INTO macro_t0_groups (key, family, at, deadline, members, status, token, claimed_at)"
            " VALUES (?,?,?,?,?,'pending',?,?)",
            (key, family, to_wire(at), to_wire(deadline), json.dumps(members), token, to_wire(now)),
        )
        return T0Claim(key, token, deadline, members)

    def current(self, claim: T0Claim) -> tuple[Release, ...]:
        releases = (self._radar.release(event_id) for event_id in claim.members)
        return tuple(r for r in releases if r is not None and r.state == "ok")

    def renew(self, claim: T0Claim) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE macro_t0_groups SET claimed_at=? WHERE key=? AND token=? AND status='pending'",
                (to_wire(self._clock()), claim.key, claim.token),
            )
            return cursor.rowcount > 0

    def release(self, claim: T0Claim) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE macro_t0_groups SET claimed_at=? WHERE key=? AND token=? AND status='pending'",
                (_EPOCH, claim.key, claim.token),
            )

    def delivered(self, claim: T0Claim) -> set[str]:
        rows = self._db.query("SELECT channel FROM macro_t0_deliveries WHERE key=?", (claim.key,))
        return {row["channel"] for row in rows}

    def record(self, claim: T0Claim, channel: str, events: Any = (), *, certain: bool = True) -> bool:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT status, token FROM macro_t0_groups WHERE key=?", (claim.key,)
            ).fetchone()
            if row is None or row["token"] != claim.token or row["status"] != "pending":
                return False
            conn.execute(
                "INSERT OR IGNORE INTO macro_t0_deliveries (key, channel, delivered_at, certain)"
                " VALUES (?,?,?,?)",
                (claim.key, channel, to_wire(self._clock()), 1 if certain else 0),
            )
            return True

    def finish(self, claim: T0Claim, status: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE macro_t0_groups SET status=?, ended_at=? WHERE key=? AND token=?"
                " AND status='pending'",
                (status, to_wire(self._clock()), claim.key, claim.token),
            )
            return cursor.rowcount > 0

    def text(self) -> Callable[..., str]:
        """The words for ``MacroClock(text=…)``."""
        return lambda releases, config, *, now: spoken_t0(releases, config, now=now, radar=self._radar)


def _country(type_key: str) -> str:
    return next((t.country for t in RELEASE_TYPES if t.key == type_key), "")
