"""Analytics + revenue (M6e, PLAN §14): real numbers or an honest "keine Daten / nicht verbunden".

* **Revenue** per day: Shopify orders (paid, never test orders) + income Noah books himself (``revenue.add``:
  content earnings, website deals — PLAN "CSV/manuell"). Trading is not revenue while Ace trades on paper
  only (stage 1, live is blocked) — the window says so instead of showing a paper number as money.
* **Videos**: YouTube Analytics (views, watch time, subscribers) once YouTube is connected, Instagram
  (followers, likes + comments of the posts in the period) and TikTok (followers, views of the videos in the
  period) through their APIs (``social_stats``); an API that is not connected falls back to the PUBLIC profile
  page of Noah's
  account read in Ace's own Chrome profile (``config/analytics.yaml``, counters by fixed patterns, marked
  „Browser“) — else an honest "nicht verbunden". Published posts are counted from Ace's own post journal.
* Amounts are business data (``sensitive``): only the HUD window shows them — voice/Telegram say that the
  window is open, never a number.
"""

from __future__ import annotations

import json
import urllib.parse
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.db import Database

BERLIN = ZoneInfo("Europe/Berlin")
PAID = ("PAID", "PARTIALLY_REFUNDED")  # Shopify displayFinancialStatus counted as income
#: a partly refunded order keeps its full total in the order data: never counted, said (Codex 27.01)
REFUNDED = "teilweise erstattet"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS revenue_entries (
    id TEXT PRIMARY KEY, day TEXT NOT NULL, source TEXT NOT NULL, amount TEXT NOT NULL, note TEXT NOT NULL,
    created_at TEXT NOT NULL);
"""
SOURCES = ("content", "website", "shop", "sonstiges")


class AnalyticsError(RuntimeError):
    """Message is German and goes to Noah as is."""


def _figure(
    label: str, value: Any, unit: str = "", reason: str = "", state: str = "neutral"
) -> dict[str, Any]:
    figure: dict[str, Any] = {"label": label, "value": value, "state": state}
    if unit:
        figure["unit"] = unit
    if value is None:
        figure["reason"] = reason or "keine Daten"
    return figure


class AnalyticsDesk:
    def __init__(
        self,
        *,
        kernel: Any,
        db: Database,
        shop_store: Any = None,
        posts: Any = None,
        youtube: Any = None,
        crm: Any = None,
        time_log: Any = None,
        tracking: Any = None,
        instagram: Any = None,
        tiktok: Any = None,
        profiles: dict[str, str] | None = None,
        clock: Clock = system_clock,
    ) -> None:
        self.kernel = kernel
        self._db = db
        db.script(_SCHEMA)
        self._shop = shop_store
        self._posts = posts
        self._youtube = youtube
        self._crm = crm  # ace_core.crm.CrmStore: won leads with a value are website deals
        self.time_log = time_log  # time_log.TimeLog: Zeitaufwand (PLAN §8 Analyst)
        self.tracking = tracking  # time_log.TrackingConfig: what the automatic count watches
        self._instagram = instagram  # social_stats.InstagramStats
        self._tiktok = tiktok  # social_stats.TikTokStats
        self._profiles = profiles or {}
        #: url → visible page text in Ace's own Chrome profile (the browser tool sets it); None = no fallback
        self.browser_read: Callable[[str], str] | None = None
        #: ace_core.trading.PaperDesk (set when trading.yaml exists): its result is said, never summed in
        self.paper: Any = None
        self._clock = clock

    def _today(self) -> date:
        return self._clock().astimezone(BERLIN).date()

    # --- manual income -----------------------------------------------------------------------------------
    def add_income(self, amount: str, source: str, note: str = "", day: str = "") -> str:
        try:
            value = Decimal(str(amount).replace(",", ".").replace("€", "").strip())
        except InvalidOperation:
            raise AnalyticsError("Betrag nicht verstanden.") from None
        if not value.is_finite() or value <= 0 or value > 1_000_000:
            raise AnalyticsError("Betrag nicht verstanden.")
        if source not in SOURCES:
            raise AnalyticsError(f"Quelle bitte eine von: {', '.join(SOURCES)}.")
        try:
            when = date.fromisoformat(day) if day else self._today()
        except ValueError:
            raise AnalyticsError("Datum bitte als JJJJ-MM-TT.") from None
        if when > self._today():
            raise AnalyticsError("Einnahmen in der Zukunft trage ich nicht ein.")
        self.kernel.killswitch.ensure_allowed()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO revenue_entries (id, day, source, amount, note, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex[:12],
                    when.isoformat(),
                    source,
                    str(value.quantize(Decimal("0.01"))),
                    note.strip()[:200],
                    to_wire(self._clock()),
                ),
            )
        return "Einnahme eingetragen — Details im Umsatz-Fenster."

    # --- revenue -----------------------------------------------------------------------------------------
    def revenue(self, days: int) -> dict[str, dict[str, Decimal]]:
        """{day: {source: amount}} for the last ``days`` days (Noah's time zone), only real entries."""
        return self._revenue(days)[0]

    def _revenue(self, days: int) -> tuple[dict[str, dict[str, Decimal]], dict[str, int]]:
        """Plus the paid orders left out for not being in euro: {currency: count} — said, never hidden."""
        start = self._today() - timedelta(days=days - 1)
        foreign: dict[str, int] = {}
        out: dict[str, dict[str, Decimal]] = {}
        for row in self._db.query(
            "SELECT day, source, amount FROM revenue_entries WHERE day >= ?", (start.isoformat(),)
        ):
            out.setdefault(row["day"], {}).setdefault(row["source"], Decimal(0))
            out[row["day"]][row["source"]] += Decimal(row["amount"])
        if self._crm is not None:  # won leads (CRM) — their own series, so a double entry stays visible
            for day, value in self._crm.won_since(start):
                bucket = out.setdefault(day, {})
                bucket["deals"] = bucket.get("deals", Decimal(0)) + value
        if self._shop is not None:
            start_utc = datetime.combine(start, datetime.min.time(), BERLIN).astimezone(UTC)
            for order in self._shop.orders_created_since(to_wire(start_utc)):
                if order.test or order.financial not in PAID:
                    continue
                day = (
                    datetime.fromisoformat(order.created_at.replace("Z", "+00:00")).astimezone(BERLIN).date()
                )
                if day < start:
                    continue
                if order.financial == "PARTIALLY_REFUNDED":
                    foreign[REFUNDED] = foreign.get(REFUNDED, 0) + 1
                    continue
                if order.currency != "EUR":  # no conversion and no guessing an empty currency as euro
                    label = order.currency or "ohne Währung"
                    foreign[label] = foreign.get(label, 0) + 1
                    continue
                bucket = out.setdefault(day.isoformat(), {})
                bucket["shop"] = bucket.get("shop", Decimal(0)) + Decimal(order.total)
        return out, foreign

    def _paper_line(self, days: int) -> str:
        """Stage 1 trades on paper only: its result stands next to the revenue, never in it (Codex 6.30)."""
        base = "Trading nur Paper (kein echtes Geld)"
        if self.paper is None:
            return base
        start = datetime.combine(self._today() - timedelta(days=days - 1), datetime.min.time(), BERLIN)
        try:
            pnl, count = self.paper.closed_since(start)
        except Exception:  # noqa: BLE001 — a broken trading file never takes the revenue window down
            return base
        if not count:
            return f"{base}: kein geschlossener Paper-Trade im Zeitraum"
        return f"{base}: Paper-Ergebnis {pnl:+.2f} USDT aus {count} Trade(s), Simulation, nicht gezählt"

    def revenue_window(self, days: int = 7, *, period: str = "") -> dict[str, Any]:
        today = self._today()
        calendar = {"today": 1, "week": today.weekday() + 1, "month": today.day}
        if period and period not in calendar:
            raise AnalyticsError("Zeitraum bitte heute, Woche oder Monat.")
        days = calendar[period] if period else max(1, min(int(days), 366))
        data, foreign = self._revenue(days)
        refunded = foreign.pop(REFUNDED, 0)
        parts = []
        if foreign:
            parts.append(
                f"{sum(foreign.values())} Shop-Bestellung(en) nicht in Euro ({', '.join(sorted(foreign))})"
            )
        if refunded:
            parts.append(f"{refunded} teilweise erstattet (Betrag danach unbekannt)")
        left_out = "; ".join(parts)
        span = [(self._today() - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        title = {
            "today": "Umsatz — heute",
            "week": "Umsatz — diese Woche",
            "month": "Umsatz — dieser Monat",
        }.get(period, f"Umsatz — letzte {days} Tage")
        # sources that are not there are said, never hidden behind a chart of the ones that are
        missing = (
            ([] if self._shop is not None else ["Shop nicht verbunden"])
            + ([left_out] if left_out else [])
            + [paper := self._paper_line(days)]
        )
        if not data:
            figures = [
                _figure(
                    "Shop",
                    None,
                    reason=(
                        left_out + " — nicht gezählt"
                        if left_out
                        else "Keine bezahlten Bestellungen im Zeitraum"
                    )
                    if self._shop
                    else "Shop nicht verbunden",
                    state="warn" if left_out else "neutral",
                ),
                _figure("Content / Websites", None, reason="Nichts eingetragen („Einnahme 50 Euro Content“)"),
                _figure(
                    "Trading",
                    None,
                    reason=f"Kein echtes Geld, live gesperrt — {paper.split(': ', 1)[1]}"
                    if ": " in paper
                    else "Kein echtes Geld: nur Paper-Handel, live gesperrt (Trading-Fenster)",
                ),
            ]
            if self._crm is not None:
                figures.insert(
                    2, _figure("Website-Deals (CRM)", None, reason="Kein gewonnener Lead mit Wert")
                )
            return {
                "id": "app-revenue",
                "type": "stats",
                "title": title,
                "workspace": "business",
                "monitor": "os",
                "data": {"figures": figures},
                "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
            }
        sources = sorted({s for bucket in data.values() for s in bucket})
        series = [
            {
                "name": {
                    "shop": "Shop",
                    "content": "Content",
                    "website": "Websites",
                    "deals": "Website-Deals (CRM)",
                }.get(s, s.capitalize()),
                "values": [float(data.get(d, {}).get(s, 0)) for d in span],
            }
            for s in sources
        ]
        return {
            "id": "app-revenue",
            "type": "chart",
            "title": f"{title} (ohne: {', '.join(missing)})"[:200],
            "workspace": "business",
            "monitor": "os",
            "data": {
                "kind": "bar",
                "categories": [d[5:] for d in span],
                "unit": "€",
                "y_label": "Euro",
                "series": series,
            },
            "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
        }

    # --- videos ------------------------------------------------------------------------------------------
    def video_window(self, days: int = 28) -> dict[str, Any]:
        days = max(1, min(int(days), 365))
        until = ""
        if self._posts is None:
            figures = [_figure("Von Ace gepostet", None, reason="Post-Journal nicht verfügbar")]
        else:
            now = self._clock()
            count = self._posts.published_between(to_wire(now - timedelta(days=days)), to_wire(now))
            figures = [_figure("Von Ace gepostet", count, "Videos")]
        if self._youtube is None or not self._youtube.connected():
            figures += self._from_browser("youtube", "YouTube", {"followers": "Abonnenten"})
        else:
            try:
                # inclusive bounds: 28 days are today and the 27 before it
                numbers = youtube_totals(
                    self._youtube, self._today() - timedelta(days=days - 1), self._today()
                )
                until = numbers.get(
                    "until", ""
                )  # YouTube lags a few days — the window says how far it reaches
                figures += [
                    _figure("Aufrufe", numbers.get("views"), unit=""),
                    _figure("Wiedergabezeit", numbers.get("estimatedMinutesWatched"), unit="min"),
                    _figure("Neue Abonnenten", numbers.get("subscribersGained")),
                ]
            except Exception as exc:  # noqa: BLE001 — show the problem, never a made-up number
                figures.append(
                    _figure("YouTube", None, reason=f"Abruf fehlgeschlagen: {str(exc)[:100]}", state="warn")
                )
            figures += self._quota_figures()
        figures += self._instagram_figures(days)
        figures += self._tiktok_figures(days)
        title = f"Videos — letzte {days} Tage" + (f" (YouTube-Daten bis {until})" if until else "")
        return {
            "id": "app-videos",
            "type": "stats",
            "title": title,
            "workspace": "content",
            "monitor": "os",
            "data": {"figures": figures},
            "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
        }

    def _quota_figures(self) -> list[dict[str, Any]]:
        """PLAN §3: how much of its YouTube Data API share Ace used today (Pacific day, like Google)."""
        quota = getattr(self._youtube, "quota", None)
        if quota is None:
            return []
        try:
            used = quota.used_today()
        except Exception:  # noqa: BLE001 — the count is a side note, never breaks the window
            return [_figure("YouTube-Kontingent heute", None, reason="Zähler nicht lesbar")]
        full = any(used[bucket] >= quota.limit(bucket) for bucket in ("units", "insert", "search"))
        return [
            _figure(
                "YouTube-Kontingent heute",
                used["units"],
                unit=f"von {quota.limit('units')} Einheiten · Uploads {used['insert']}/"
                f"{quota.limit('insert')} · Suchen {used['search']}/{quota.limit('search')}",
                state="warn" if full else "neutral",
            )
        ]

    def _since(self, days: int) -> datetime:
        start = self._today() - timedelta(days=days - 1)
        return datetime(start.year, start.month, start.day, tzinfo=BERLIN)

    def _instagram_figures(self, days: int) -> list[dict[str, Any]]:
        if self._instagram is None or not self._instagram.connected():
            return self._from_browser(
                "instagram", "Instagram", {"followers": "Follower", "posts": "Beiträge"}
            )
        since = self._since(days)
        try:
            account = self._instagram.account()
            media, more = self._instagram.media(100, since=since, pages=10)
        except Exception as exc:  # noqa: BLE001 — show the problem, never a made-up number
            return [
                _figure("Instagram", None, reason=f"Abruf fehlgeschlagen: {str(exc)[:100]}", state="warn")
            ]
        # older media left and the oldest fetched still inside the period: some may be missing
        complete = not more or bool(media and media[-1].when is not None and media[-1].when < since)
        reason = "" if complete else "mehr als 1000 Beiträge im Zeitraum"
        likes, count = _period_sum(media, since, self._clock(), "likes") if complete else (None, None)
        comments, _n = _period_sum(media, since, self._clock(), "comments") if complete else (None, None)
        return [
            _figure("Instagram Follower", account.get("followers")),
            _figure("IG Likes" + ("" if count is None else f" ({count} Beiträge)"), likes, reason=reason),
            _figure("IG Kommentare", comments, reason=reason),
        ]

    def _tiktok_figures(self, days: int) -> list[dict[str, Any]]:
        if self._tiktok is None or not self._tiktok.connected():
            return self._from_browser("tiktok", "TikTok", {"followers": "Follower", "likes": "Likes"})
        try:
            account = self._tiktok.account()
            videos, more = self._tiktok.videos()
        except Exception as exc:  # noqa: BLE001
            return [_figure("TikTok", None, reason=f"Abruf fehlgeschlagen: {str(exc)[:100]}", state="warn")]
        since = self._since(days)
        complete = not more or bool(videos and videos[-1].when is not None and videos[-1].when < since)
        views, count = _period_sum(videos, since, self._clock(), "views") if complete else (None, None)
        return [
            _figure("TikTok Follower", account.get("followers")),
            _figure("TikTok Aufrufe" + ("" if count is None else f" ({count} Videos)"), views,
                    reason="" if complete else "mehr als 100 Videos im Zeitraum"),
        ]  # fmt: skip

    def _from_browser(self, platform: str, name: str, labels: dict[str, str]) -> list[dict[str, Any]]:
        """PLAN §14 fallback: Noah's public profile page in Ace's own Chrome profile, fixed patterns."""
        from .social_stats import PROFILE_URLS, profile_counts

        handle = self._profiles.get(platform)
        if handle is None or self.browser_read is None:
            return [_figure(name, None, reason=f"{name} nicht verbunden (Schlüssel in .env)")]
        try:
            self.kernel.killswitch.ensure_allowed()
            page = self.browser_read(PROFILE_URLS[platform].format(handle=handle))
            counts = profile_counts(platform, page, handle)
        except Exception as exc:  # noqa: BLE001 — the browser may be missing, blocked or slow
            return [
                _figure(name, None, reason=f"Browser-Lesen fehlgeschlagen: {str(exc)[:80]}", state="warn")
            ]
        if not counts:
            return [_figure(name, None, reason="Profilseite zeigt keine lesbaren Zahlen (Anmeldung nötig?)")]
        return [
            _figure(f"{name} {label} (Browser{'' if counts[key][1] else ', gerundet'})", counts[key][0])
            if key in counts
            else _figure(f"{name} {label}", None, reason="auf der Profilseite nicht lesbar", state="warn")
            for key, label in labels.items()
        ]


def _period_sum(
    items: list[Any], since: datetime, now: datetime, field: str
) -> tuple[int | None, int | None]:
    """(sum of ``field``, how many items) since ``since``; a missing or future date = (None, None), a
    missing value = None — never 0."""
    if any(i.when is None or i.when > now for i in items):
        return None, None
    values = [getattr(i, field) for i in items if i.when >= since]
    return (None if None in values else sum(values)), len(values)


def youtube_totals(youtube: Any, start: date, end: date) -> dict[str, int]:
    """YouTube Analytics API v2 totals for the logged-in channel (needs scope yt-analytics.readonly).

    Asked per day, so the answer also says the last day YouTube already has data for (``until``, DD.MM.).
    """
    query = urllib.parse.urlencode(
        {
            "ids": "channel==MINE",
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "metrics": "views,estimatedMinutesWatched,subscribersGained",
            "dimensions": "day",
            "sort": "day",
        }
    )
    status, _h, raw = youtube._request(
        "GET", f"https://youtubeanalytics.googleapis.com/v2/reports?{query}", None, youtube._auth(), 20.0
    )
    if status != 200:
        raise AnalyticsError(f"YouTube Analytics antwortet {status}")
    data = json.loads(raw.decode("utf-8") or "{}")
    names = [h.get("name") for h in data.get("columnHeaders") or []]
    rows = data.get("rows") or []
    if not rows or "day" not in names:  # no measurement in the answer → "keine Daten", never an invented zero
        return {}
    totals: dict[str, Any] = {}
    broken: set[str] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != len(names):
            broken.update(str(n) for n in names)
            continue
        for name, value in zip(names, row, strict=True):
            if name == "day":
                continue
            if isinstance(value, bool) or not isinstance(value, int | float):
                broken.add(str(name))  # a gap in the days: the sum would be too small (Codex 27.02)
            else:
                totals[str(name)] = totals.get(str(name), 0) + int(value)
    for name in broken:
        totals.pop(name, None)
    whole = [r for r in rows if isinstance(r, list) and len(r) == len(names)]
    if not whole:  # not one complete row: nothing can be said (Codex 27.02 r2)
        return {}
    last = str(whole[-1][names.index("day")])
    totals["until"] = f"{last[8:10]}.{last[5:7]}."
    return totals


Builder = Callable[[], dict[str, Any]]
