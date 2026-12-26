"""Official T+0 sources for the Makro-Radar (PLAN §14): the actual value of a release comes ONLY from a
hard-wired official endpoint — one adapter per release type, fixed URL, fixed series. No adapter, or the
source unreachable → "nicht verfügbar"; never a web search, never a guessed value.

* **BLS** (CPI, Core CPI, CPI y/y, Non-Farm Payrolls, unemployment rate): the public API. Version 1 needs no
  key (measured 2026-09-29) but allows only a few queries a day; with ``BLS_API_KEY`` Ace uses version 2.
  A value only counts when its reference period is the one this release is about (the month before the
  release month) — until the API has the new month, the answer is "not yet", not last month's number. The
  same answer also carries the month before, revised: that is how revisions reach the archive.
* **Federal Reserve** (FOMC rate decision): the monetary-policy press feed → the statement of that day on
  ``www.federalreserve.gov`` → the target range sentence. Ace reports the upper bound, as Forex Factory does.
* Known release types without a free official adapter (BEA GDP/PCE without key, jobless claims, ISM, ECB)
  are listed on purpose: Ace says "nicht verfügbar" for them instead of treating them as unknown.

Requests (Codex review 2026-09-29): ``http.client`` directly — redirects are never followed (a 3xx is an
error), one absolute deadline covers connecting, headers and body (the request runs in a worker; at the
deadline its socket is shut and the caller gets an error), at most ``MAX_BYTES``. HTML is reduced to text in
one linear pass. Percent changes use ``Decimal`` on the published three-decimal indexes, rounded half up to
one decimal, the way BLS publishes them. The whole raw answer is kept next to every value.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import socket
import ssl
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html import unescape
from typing import Any
from zoneinfo import ZoneInfo

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring as safe_fromstring

from .event_study import Figure

USER_AGENT = "Ace/2.0 (persoenlicher Assistent; offizielle Wirtschaftsdaten)"
BLS_V1 = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
BLS_V2 = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
FED_FEED = "https://www.federalreserve.gov/feeds/press_monetary.xml"
_FED_STATEMENT = re.compile(
    r"^https://www\.federalreserve\.gov/newsevents/pressreleases/monetary(\d{8})a\.htm$"
)
MAX_BYTES = 1_000_000
#: downloads in flight at once — including workers left behind by a timeout (e.g. stuck in a name lookup,
#: which Python cannot interrupt): when all are taken, a new request is refused instead of piling up threads
MAX_DOWNLOADS = 4
_SLOTS = threading.BoundedSemaphore(MAX_DOWNLOADS)
US_TZ = ZoneInfo("America/New_York")


# --- release types --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReleaseType:
    key: str
    #: one publication: its parts (CPI m/m, Core CPI, CPI y/y) come together and never crowd each other
    family: str
    country: str
    titles: tuple[str, ...]  # Forex Factory titles, exact
    unit: str
    label: str  # German, spoken
    source: str | None  # None = no official adapter yet → "nicht verfügbar"


RELEASE_TYPES = (
    ReleaseType("us_cpi_mm", "bls_cpi", "USD", ("CPI m/m",), "%", "Verbraucherpreise zum Vormonat", "BLS"),
    ReleaseType(
        "us_core_cpi_mm", "bls_cpi", "USD", ("Core CPI m/m",), "%", "Kerninflation zum Vormonat", "BLS"
    ),
    ReleaseType("us_cpi_yy", "bls_cpi", "USD", ("CPI y/y",), "%", "Verbraucherpreise zum Vorjahr", "BLS"),
    ReleaseType("us_nfp", "bls_jobs", "USD", ("Non-Farm Employment Change",), "K", "neue Stellen", "BLS"),
    ReleaseType(
        "us_unemployment", "bls_jobs", "USD", ("Unemployment Rate",), "%", "Arbeitslosenquote", "BLS"
    ),
    ReleaseType("us_fed_rate", "fomc", "USD", ("Federal Funds Rate",), "%", "Leitzins", "Fed"),
    ReleaseType("us_core_pce_mm", "bea_pce", "USD", ("Core PCE Price Index m/m",), "%", "Kern-PCE", "BEA"),
    ReleaseType("us_gdp_qq", "bea_gdp", "USD", ("Advance GDP q/q",), "%", "BIP (Vorabschätzung)", "BEA"),
    # The later GDP estimates revise a quarter that already has a value: the API carries no vintage, so Ace
    # could not tell the new estimate from the old one — said openly: not available.
    ReleaseType(
        "us_gdp_qq_rev",
        "bea_gdp_rev",
        "USD",
        ("Prelim GDP q/q", "Final GDP q/q"),
        "%",
        "BIP (Revision)",
        None,
    ),
    ReleaseType("us_claims", "dol_claims", "USD", ("Unemployment Claims",), "K", "Erstanträge", None),
    ReleaseType("us_ism_mfg", "ism", "USD", ("ISM Manufacturing PMI",), "", "ISM Industrie", None),
    ReleaseType("eur_ecb_rate", "ecb", "EUR", ("Main Refinancing Rate",), "%", "EZB-Leitzins", None),
)
_BY_TITLE = {(t.country, title): t for t in RELEASE_TYPES for title in t.titles}
FAMILY_ALIASES = {
    ("USD", "Average Hourly Earnings m/m"): "bls_jobs",
    ("USD", "Average Hourly Earnings y/y"): "bls_jobs",
    ("USD", "Core CPI y/y"): "bls_cpi",
    ("USD", "FOMC Statement"): "fomc",
    ("USD", "FOMC Economic Projections"): "fomc",
    ("USD", "FOMC Press Conference"): "fomc",
    ("USD", "Core PCE Price Index y/y"): "bea_pce",
    ("USD", "PCE Price Index m/m"): "bea_pce",
    ("USD", "PCE Price Index y/y"): "bea_pce",
    ("USD", "Personal Income m/m"): "bea_pce",
    ("USD", "Personal Spending m/m"): "bea_pce",
    ("USD", "Advance GDP Price Index q/q"): "bea_gdp",
    ("USD", "Prelim GDP Price Index q/q"): "bea_gdp_rev",
    ("USD", "Final GDP Price Index q/q"): "bea_gdp_rev",
    ("EUR", "Monetary Policy Statement"): "ecb",
    ("EUR", "ECB Press Conference"): "ecb",
    ("EUR", "Main Refinancing Rate"): "ecb",
}


def release_type(country: str, title: str) -> ReleaseType | None:
    return _BY_TITLE.get((country, title))


def family_of(country: str, title: str) -> str:
    """The publication an event belongs to — its release family (or alias) when known, else the event."""
    known = release_type(country, title)
    if known is not None:
        return known.family
    return FAMILY_ALIASES.get((country, title), f"{country}|{title}")


# --- results --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Result:
    """``ok`` (values present — possibly not for every type of the family yet), ``not_yet`` (the source
    does not have this release yet), ``error`` (unreachable, refused, unreadable). ``revisions`` are the
    values of the EARLIER reference periods (period → type → value) as the same answer shows them now."""

    status: str
    values: dict[str, Figure] = field(default_factory=dict)
    period: str = ""
    source: str = ""
    url: str = ""
    raw: str = ""
    detail: str = ""
    revisions: dict[str, dict[str, Figure]] = field(default_factory=dict)


class SourceError(Exception):
    pass


Download = Callable[..., bytes]
Connect = Callable[[str, int, float], http.client.HTTPConnection]


def _https(host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())


def _shut(sockets: list[socket.socket], conn: http.client.HTTPConnection) -> None:
    """Shut every socket the request opened — also the one http.client handed over to the response (then
    ``conn.sock`` is already None) — so a blocked read in the worker fails at once."""
    for sock in [*sockets, conn.sock]:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(Exception):
        conn.close()


def download(
    url: str, *, data: bytes | None = None, timeout_s: float = 10.0, connect: Connect = _https
) -> bytes:
    """One bounded HTTPS request: no redirects, one absolute deadline (``timeout_s × 3``) for everything,
    at most ``MAX_BYTES``. Any failure → ``SourceError``. (``connect`` exists for tests only.)

    The request runs in a worker. At the deadline the caller gets an error, the cancel flag is set and every
    socket of the request is shut: a worker still resolving the name never sends (checked right after the
    connection is made), one still reading stops at its next read."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise SourceError("nur https")
    path = parts.path or "/"
    if parts.query:
        path += f"?{parts.query}"
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    conn = connect(parts.hostname, parts.port or 443, timeout_s)
    cancel = threading.Event()
    sockets: list[socket.socket] = []
    guard = threading.Lock()  # registering a socket and cancelling never interleave

    def register(sock: socket.socket) -> None:
        with guard:
            if cancel.is_set():
                sock.close()
                raise SourceError("abgebrochen")
            sockets.append(sock)

    def tracked_connect() -> None:
        """Resolve first, check the cancel flag, then connect to exactly those addresses (TLS still checks the
        host name): a lookup that outlives the deadline never opens a connection afterwards."""
        if cancel.is_set():
            raise SourceError("abgebrochen")
        infos = socket.getaddrinfo(conn.host, conn.port, type=socket.SOCK_STREAM)
        last: OSError | None = None
        sock: socket.socket | None = None
        for family, kind, proto, _name, address in infos:
            if cancel.is_set():
                raise SourceError("abgebrochen")
            candidate = socket.socket(family, kind, proto)
            register(candidate)
            try:
                candidate.settimeout(conn.timeout)
                candidate.connect(address)
            except OSError as exc:
                last = exc
                candidate.close()
                continue
            sock = candidate
            break
        if sock is None:
            raise last or OSError("keine Adresse")
        if cancel.is_set():
            sock.close()
            raise SourceError("abgebrochen")
        context = getattr(conn, "_context", None)
        if isinstance(conn, http.client.HTTPSConnection) and context is not None:
            # registered BEFORE the handshake, so a cancel can shut it while it runs
            tls = context.wrap_socket(sock, server_hostname=conn.host, do_handshake_on_connect=False)
            register(tls)
            try:
                tls.settimeout(conn.timeout)
                tls.do_handshake()
            except BaseException:
                tls.close()  # a failed handshake never leaves its socket open
                raise
            sock = tls
        if cancel.is_set():
            sock.close()
            raise SourceError("abgebrochen")
        conn.sock = sock

    conn.connect = tracked_connect  # type: ignore[method-assign] — http.client calls self.connect()
    outcome: dict[str, Any] = {}

    def work() -> None:
        try:
            conn.request("POST" if data is not None else "GET", path, body=data, headers=headers)
            response = conn.getresponse()
            if response.status != 200:  # a redirect is an error too — never followed
                raise SourceError(f"HTTP {response.status}")
            chunks: list[bytes] = []
            size = 0
            while chunk := response.read1(64 * 1024):  # returns after one read: no trickle-wait for 64 KB
                if cancel.is_set():
                    raise SourceError("abgebrochen")
                size += len(chunk)
                if size > MAX_BYTES:
                    raise SourceError(f"Antwort größer als {MAX_BYTES // 1_000_000} MB")
                chunks.append(chunk)
            outcome["body"] = b"".join(chunks)
        except SourceError as exc:
            outcome["error"] = exc
        except (TimeoutError, OSError) as exc:
            outcome["error"] = SourceError(f"nicht erreichbar ({str(exc)[:120]})")
        except Exception as exc:  # noqa: BLE001 — http.client and friends: never an unhandled crash
            outcome["error"] = SourceError(f"kaputte Antwort ({type(exc).__name__})")
        finally:
            with contextlib.suppress(Exception):
                conn.close()
            with guard:
                opened = list(sockets)
            for sock in opened:  # also those http.client never saw (a failed connect or handshake)
                with contextlib.suppress(OSError):
                    sock.close()
            _SLOTS.release()

    if not _SLOTS.acquire(blocking=False):
        raise SourceError("zu viele hängende Abrufe — später erneut")
    worker = threading.Thread(target=work, name="ace-download", daemon=True)
    try:
        worker.start()
    except BaseException:
        _SLOTS.release()
        raise
    worker.join(timeout_s * 3)
    if worker.is_alive():
        with guard:
            cancel.set()
            opened = list(sockets)
        _shut(opened, conn)
        raise SourceError("zu langsam — abgebrochen")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("body", b"")


# --- BLS ------------------------------------------------------------------------------------------

#: series per family (seasonally adjusted where the headline is; CPI y/y is the unadjusted index)
BLS_SERIES = {
    "bls_cpi": ("CUSR0000SA0", "CUSR0000SA0L1E", "CUUR0000SA0"),
    "bls_jobs": ("CES0000000001", "LNS14000000"),
}
_PERIOD = re.compile(r"^M(0[1-9]|1[0-2])$")
_NUMBER = re.compile(r"^-?\d{1,9}(?:\.\d{1,6})?$")
#: BEA's DataValue: commas only as thousands groups ("1,234.5"), never "0,3" or "1,,2" (Codex 24.08)
_BEA_NUMBER = re.compile(r"^-?(?:\d{1,3}(?:,\d{3}){1,2}|\d{1,9})(?:\.\d{1,6})?$")


def reference_month(released_at: datetime) -> tuple[int, int]:
    """CPI and the jobs report are about the month before the release month (US time)."""
    local = released_at.astimezone(US_TZ)
    return (local.year, local.month - 1) if local.month > 1 else (local.year - 1, 12)


def _shift(year: int, month: int, months: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + months
    return index // 12, index % 12 + 1


def _one_decimal(value: Decimal) -> Figure:
    return Figure(float(value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)), "%")


def _pct(now: Decimal, before: Decimal) -> Figure:
    return _one_decimal((now / before - 1) * 100)


def parse_bls(body: bytes) -> dict[str, dict[tuple[int, int], Decimal]]:
    """BLS JSON → {series: {(year, month): value}}. Anything not of the documented shape raises
    ``ValueError`` (never another exception type)."""
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("keine BLS-Antwort")
    if data.get("status") != "REQUEST_SUCCEEDED":
        messages = data.get("message")
        text = (
            "; ".join(m for m in messages if isinstance(m, str))[:200] if isinstance(messages, list) else ""
        )
        raise ValueError(f"BLS lehnt ab ({text or str(data.get('status'))[:40]})")
    results = data.get("Results")
    series = results.get("series") if isinstance(results, dict) else None
    if not isinstance(series, list):
        raise ValueError("BLS: keine Reihen")
    out: dict[str, dict[tuple[int, int], Decimal]] = {}
    for item in series:
        if not isinstance(item, dict) or not isinstance(item.get("seriesID"), str):
            continue
        rows = item.get("data")
        points: dict[tuple[int, int], Decimal] = {}
        for point in rows if isinstance(rows, list) else []:
            if not isinstance(point, dict):
                continue
            year, period, value = point.get("year"), point.get("period"), point.get("value")
            if not (isinstance(year, str) and len(year) == 4 and year.isascii() and year.isdigit()):
                continue
            if not (isinstance(period, str) and _PERIOD.match(period)):
                continue  # M13 = annual average, S01 = half year: not a month
            if not (isinstance(value, str) and _NUMBER.match(value)):
                continue  # "-" = not available
            try:
                points[(int(year), int(period[1:]))] = Decimal(value)
            except InvalidOperation:
                continue
        out[item["seriesID"]] = points
    return out


def bls_values(
    family: str, points: dict[str, dict[tuple[int, int], Decimal]], ref: tuple[int, int]
) -> dict[str, Figure]:
    """The values of this release, computed only from points of its reference month (and the months it is
    compared with). A type whose points are not there yet is simply missing."""
    prev, year_ago = _shift(*ref, -1), _shift(*ref, -12)
    out: dict[str, Figure] = {}

    def pair(series: str, before: tuple[int, int]) -> tuple[Decimal, Decimal] | None:
        values = points.get(series, {})
        a, b = values.get(ref), values.get(before)
        return (a, b) if a is not None and b is not None and b != 0 else None

    if family == "bls_cpi":
        if p := pair("CUSR0000SA0", prev):
            out["us_cpi_mm"] = _pct(*p)
        if p := pair("CUSR0000SA0L1E", prev):
            out["us_core_cpi_mm"] = _pct(*p)
        if p := pair("CUUR0000SA0", year_ago):
            out["us_cpi_yy"] = _pct(*p)
    elif family == "bls_jobs":
        if p := pair("CES0000000001", prev):  # levels in thousands → the change, as BLS headlines it
            out["us_nfp"] = Figure(float((p[0] - p[1]).quantize(Decimal("1"), rounding=ROUND_HALF_UP)), "K")
        rate = points.get("LNS14000000", {}).get(ref)
        if rate is not None:
            out["us_unemployment"] = _one_decimal(rate)
    return out


def fetch_bls(
    family: str, released_at: datetime, *, key: str | None = None, fetch: Download = download,
    timeout_s: float = 10.0,
) -> Result:  # fmt: skip
    series = BLS_SERIES.get(family)
    if series is None:
        return Result("error", detail=f"keine BLS-Reihen für {family}")
    ref = reference_month(released_at)
    payload: dict[str, object] = {
        "seriesid": list(series),
        "startyear": str(ref[0] - 1),
        "endyear": str(ref[0]),
    }
    url = BLS_V2 if key else BLS_V1
    if key:
        payload["registrationkey"] = key
    try:
        body = fetch(url, data=json.dumps(payload).encode(), timeout_s=timeout_s)
        points = parse_bls(body)
    except SourceError as exc:
        return Result("error", source="BLS", url=url, detail=str(exc))
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        return Result("error", source="BLS", url=url, detail=str(exc)[:200] or type(exc).__name__)
    values = bls_values(family, points, ref)
    period = f"{ref[0]:04d}-{ref[1]:02d}"
    raw = body.decode("utf-8", "replace")
    if not values:
        return Result("not_yet", source="BLS", url=url, period=period, raw=raw)
    # BLS revises the two months before with every release (payrolls: technical note) — both are archived
    revisions = {}
    for back in (1, 2):
        month = _shift(*ref, -back)
        revisions[f"{month[0]:04d}-{month[1]:02d}"] = bls_values(family, points, month)
    return Result("ok", values, period, "BLS", url, raw, revisions={k: v for k, v in revisions.items() if v})


# --- BEA ------------------------------------------------------------------------------------------

BEA_API = "https://apps.bea.gov/api/data/"
#: family → (NIPA table, frequency, line number, line description, release type). The description is checked
#: too: a renumbered table must not silently deliver another series.
BEA_SERIES = {
    "bea_pce": ("T20807", "M", "25", "PCE excluding food and energy", "us_core_pce_mm"),
    "bea_gdp": ("T10101", "Q", "1", "Gross domestic product", "us_gdp_qq"),
}
_BEA_PERIOD = re.compile(r"^(\d{4})(M(0[1-9]|1[0-2])|Q[1-4])$")


def bea_reference(family: str, released_at: datetime) -> str:
    """Core PCE is about the month before the release month; the advance GDP estimate about the quarter that
    ended before the release month (January → Q4 of the year before). BEA's own period notation."""
    local = released_at.astimezone(US_TZ)
    if family == "bea_pce":
        back = 2 if local.day <= 7 else 1
        year, month = _shift(local.year, local.month, -back)
        return f"{year:04d}M{month:02d}"
    year, month = _shift(local.year, local.month, -3)
    return f"{year:04d}Q{(month - 1) // 3 + 1}"


def _bea_back(period: str, back: int) -> str:
    year = int(period[:4])
    if period[4] == "M":
        y, m = _shift(year, int(period[5:]), -back)
        return f"{y:04d}M{m:02d}"
    index = year * 4 + int(period[5]) - 1 - back
    return f"{index // 4:04d}Q{index % 4 + 1}"


def bea_period(period: str) -> str:
    """BEA "2026M08" / "2026Q2" → the radar's period text "2026-08" / "2026-Q2"."""
    return f"{period[:4]}-{period[5:]}" if period[4] == "M" else f"{period[:4]}-{period[4:]}"


def parse_bea(body: bytes, line: str, description: str) -> dict[str, Decimal]:
    """BEA JSON → {period: value} of exactly that line. An error answer or another shape raises ValueError —
    its text is BEA's description, never the request (which contains the key)."""
    data = json.loads(body.decode("utf-8"))
    api = data.get("BEAAPI") if isinstance(data, dict) else None
    if not isinstance(api, dict):
        raise ValueError("keine BEA-Antwort")
    results = api.get("Results")
    error = api.get("Error") or (results.get("Error") if isinstance(results, dict) else None)
    if error is not None:
        text = error.get("APIErrorDescription") if isinstance(error, dict) else None
        raise ValueError(f"BEA lehnt ab ({str(text or 'Fehler')[:160]})")
    rows = results.get("Data") if isinstance(results, dict) else None
    if not isinstance(rows, list):
        raise ValueError("BEA: keine Daten")
    out: dict[str, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("LineNumber") != line or row.get("LineDescription") != description:
            continue
        period, value = row.get("TimePeriod"), row.get("DataValue")
        if not (isinstance(period, str) and _BEA_PERIOD.match(period)):
            continue
        if not isinstance(value, str) or not _BEA_NUMBER.match(value):
            continue
        try:
            out[period] = Decimal(value.replace(",", ""))
        except InvalidOperation:
            continue
    return out


def redact_key(text: str, key: str | None) -> str:
    """The key and its URL-encoded form out of any text that may be stored or shown."""
    if not key:
        return text
    for form in {key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key)}:
        text = text.replace(form, "***")
    return text


def scrub_bea(body: bytes) -> str:
    """BEA echoes the request — INCLUDING the key — in every answer: dropped before anything is stored."""
    data = json.loads(body.decode("utf-8"))
    if isinstance(data, dict) and isinstance(data.get("BEAAPI"), dict):
        data["BEAAPI"].pop("Request", None)
    return json.dumps(data, ensure_ascii=False)


def fetch_bea(
    family: str,
    released_at: datetime,
    *,
    key: str | None,
    fetch: Download = download,
    timeout_s: float = 10.0,
) -> Result:
    series = BEA_SERIES.get(family)
    if series is None:
        return Result("error", detail=f"keine BEA-Reihe für {family}")
    if not key:
        return Result("error", source="BEA", detail="kein BEA-Key in .env")
    table, frequency, line, description, type_key = series
    ref = bea_reference(family, released_at)
    year = int(ref[:4])
    query = urllib.parse.urlencode(
        {
            "UserID": key,
            "method": "GetData",
            "datasetname": "NIPA",
            "TableName": table,
            "Frequency": frequency,
            "Year": f"{year - 1},{year}",
            "ResultFormat": "JSON",
        }
    )
    shown = f"{BEA_API}?TableName={table}&Frequency={frequency}"  # what is stored: never the key
    try:
        body = fetch(f"{BEA_API}?{query}", timeout_s=timeout_s)
        points = parse_bea(body, line, description)
        raw = scrub_bea(body)
    except SourceError as exc:
        return Result("error", source="BEA", url=shown, detail=redact_key(str(exc), key))
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        detail = redact_key(str(exc), key)[:200] or type(exc).__name__
        return Result("error", source="BEA", url=shown, detail=detail)
    raw = redact_key(raw, key)  # BEA may echo it outside "Request" too
    value = points.get(ref)
    if value is None:
        return Result("not_yet", source="BEA", url=shown, period=bea_period(ref), raw=raw)
    revisions = {}
    for back in (1, 2):
        earlier = _bea_back(ref, back)
        if (old := points.get(earlier)) is not None:
            revisions[bea_period(earlier)] = {type_key: _one_decimal(old)}
    return Result(
        "ok", {type_key: _one_decimal(value)}, bea_period(ref), "BEA", shown, raw, revisions=revisions
    )


# --- Federal Reserve ------------------------------------------------------------------------------

_RANGE = re.compile(
    r"target range for the federal funds rate (?:by [\d/\-]{1,6} (?:percentage point|basis points) )?"
    r"(?:at|to) (?P<low>\d{1,2}(?:-\d/[1-9])?|\d/[1-9]) to (?P<high>\d{1,2}(?:-\d/[1-9])?|\d/[1-9]) percent",
    re.IGNORECASE,
)
_SKIP_BLOCKS = ("script", "style")


def html_text(html: str) -> str:
    """Visible text of an HTML page in ONE linear pass (no backtracking regex on hostile markup): tags,
    comments and script/style blocks are dropped; an unterminated tag ends the text."""
    lower = html.lower()
    out: list[str] = []
    i, n = 0, len(html)
    while i < n:
        j = html.find("<", i)
        if j < 0:
            out.append(html[i:])
            break
        out.append(html[i:j])
        if html.startswith("<!--", j):
            end = html.find("-->", j + 4)
            if end < 0:
                break
            i = end + 3
        else:
            k = html.find(">", j + 1)
            if k < 0:
                break
            words = lower[j + 1 : k].split(None, 1)
            name = words[0] if words else ""
            i = k + 1
            if name in _SKIP_BLOCKS:
                close = lower.find(f"</{name}", i)
                if close < 0:
                    break
                i = close
        out.append(" ")
    return " ".join(unescape("".join(out)).split())


def fed_number(text: str) -> Decimal:
    """ "3-3/4" → 3.75, "4" → 4, "1/4" → 0.25. A zero denominator raises ``ValueError``."""
    whole, _, fraction = text.partition("-")
    if "/" in whole:
        whole, fraction = "0", whole
    value = Decimal(whole)
    if fraction:
        num, den = fraction.split("/")
        if Decimal(den) == 0:
            raise ValueError("Nenner 0")
        value += Decimal(num) / Decimal(den)
    return value


def fed_upper_bound(html: str) -> Figure | None:
    match = _RANGE.search(html_text(html))
    if match is None:
        return None
    try:
        low, high = fed_number(match["low"]), fed_number(match["high"])
    except (ValueError, ArithmeticError):
        return None
    if not (0 <= low < high <= 25):
        return None
    return Figure(float(high.quantize(Decimal("0.01"))), "%")


def statement_link(feed: bytes, released_at: datetime) -> str | None:
    """The FOMC statement of the release day (US date) from the press feed — only a link of the fixed shape
    on www.federalreserve.gov whose date matches."""
    try:
        root = safe_fromstring(feed)
    except (DefusedXmlException, SyntaxError, ValueError) as exc:
        raise ValueError(f"Fed-Feed unlesbar ({type(exc).__name__})") from exc
    day = released_at.astimezone(US_TZ).strftime("%Y%m%d")
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        match = _FED_STATEMENT.match(link)
        if "FOMC statement" in title and match and match.group(1) == day:
            return link
    return None


def fetch_fed(released_at: datetime, *, fetch: Download = download, timeout_s: float = 10.0) -> Result:
    try:
        link = statement_link(fetch(FED_FEED, timeout_s=timeout_s), released_at)
        if link is None:
            return Result("not_yet", source="Fed", url=FED_FEED)
        html = fetch(link, timeout_s=timeout_s).decode("utf-8", "replace")
    except SourceError as exc:
        return Result("error", source="Fed", url=FED_FEED, detail=str(exc))
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        return Result("error", source="Fed", url=FED_FEED, detail=str(exc)[:200] or type(exc).__name__)
    value = fed_upper_bound(html)
    local = released_at.astimezone(US_TZ)
    period = f"{local:%Y-%m-%d}"
    if value is None:
        # the statement is there but the sentence is not in the known shape: say so, never guess
        return Result("error", source="Fed", url=link, period=period, detail="Zinsspanne nicht gefunden")
    return Result("ok", {"us_fed_rate": value}, period, "Fed", link, html)


def fetch_official(
    family: str,
    released_at: datetime,
    *,
    bls_key: str | None = None,
    bea_key: str | None = None,
    fetch: Download = download,
) -> Result:
    """The one entry point: the adapter wired to this family, or ``error`` "nicht verfügbar"."""
    if family in BLS_SERIES:
        return fetch_bls(family, released_at, key=bls_key, fetch=fetch)
    if family == "fomc":
        return fetch_fed(released_at, fetch=fetch)
    if family in BEA_SERIES:
        return fetch_bea(family, released_at, key=bea_key, fetch=fetch)
    return Result("error", detail="keine offizielle Quelle angebunden")
