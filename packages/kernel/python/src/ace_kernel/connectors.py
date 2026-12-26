"""Connector hub rules (M6i, PLAN §13b/§15): which connector tool may run, what it may cost, and when not.

* ``config/connectors.yaml`` (protected) classifies every allowed tool of a connector into exactly one
  operation class (``read | create_private | create_draft | publish | share_public | send | delete |
  mutate_external | purchase``). The policy rule is ``connector.<class>``. **A tool that is not listed is
  blocked** — new tools of a connector stay blocked until they are classified (fail-closed).
* Only tools the capability manifest marked ok (a real call, ``data/connector_manifest.json``) are offered to
  an agent, by full name (``--allowedTools``, no wildcards).
* ``config/connector_prices.yaml`` (protected, versioned) holds the maximum credit price per paid tool. No
  price, or a price list older than 30 days → the paid tool is refused.
* ``config/budget.yaml`` (protected): the monthly total of everything that runs for Ace. Above ``cap_eur``
  (default 30) or a missing/broken file → **Spar-Modus**: every operation with cost > 0 is refused, free
  functions keep running.
* The Core is the only authority for budget status and the credit ledger. It signs both; the desktop runs a
  paid operation only with a fresh (≤ 10 min) signed ``ok`` status **and** a signed reservation for exactly
  this call. No Core → no paid call (also for Noah's own command — he can do it by hand).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

OP_CLASSES = (
    "read",
    "create_private",
    "create_draft",
    "publish",
    "share_public",
    "send",
    "delete",
    "mutate_external",
    "purchase",
)
LOCATIONS = ("desktop", "core", "both")
PRICE_MAX_AGE = timedelta(days=30)
STATUS_MAX_AGE = timedelta(minutes=10)
DEFAULT_CAP_EUR = 30.0


class ConnectorRefused(RuntimeError):
    """German reason, goes to Noah as is."""


# --- connectors.yaml ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ConnectorTool:
    name: str  # full tool name, e.g. mcp__claude_ai_Higgsfield__generate_video
    connector: str
    op: str
    paid: bool
    location: str
    data_class: str

    @property
    def rule(self) -> str:
        return f"connector.{self.op}"


@dataclass(frozen=True)
class Connector:
    name: str
    prefix: str
    location: str
    data_class: str
    daily_budget: int  # credits (or messages/decks) per day for paid tools; 0 = no paid use
    unit: str
    tools: dict[str, ConnectorTool]


@dataclass(frozen=True)
class ConnectorConfig:
    connectors: dict[str, Connector] = field(default_factory=dict)

    def tool(self, full_name: str) -> ConnectorTool | None:
        """The classification of a tool, or None (= unknown = blocked)."""
        for connector in self.connectors.values():
            if full_name in connector.tools:
                return connector.tools[full_name]
        return None

    def allowed_tools(
        self, connector: str, manifest: Manifest, *, ops: tuple[str, ...] = OP_CLASSES
    ) -> list[str]:
        """Exact names for ``--allowedTools``: classified, of the wanted classes, never ``purchase``, and only
        when the connector's real probe call was ok."""
        entry = self.connectors.get(connector)
        if entry is None or not manifest.connector_ok(connector):
            return []
        return sorted(t.name for t in entry.tools.values() if t.op in ops and t.op != "purchase")


def load_connectors(path: Path) -> ConnectorConfig:
    data = yaml.safe_load(path.read_text("utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("connectors"), dict):
        raise ValueError("connectors.yaml: 'connectors' fehlt")
    out: dict[str, Connector] = {}
    for name, raw in data["connectors"].items():
        if not isinstance(raw, dict):
            raise ValueError(f"connectors.yaml: {name} ist kein Eintrag")
        prefix = str(raw.get("prefix") or "")
        location = str(raw.get("location") or "")
        data_class = str(raw.get("data_class") or "")
        if not prefix.startswith("mcp__") or not prefix.endswith("__"):
            raise ValueError(f"connectors.yaml: {name}: prefix muss mcp__…__ sein")
        if location not in LOCATIONS or data_class not in ("public", "personal", "sensitive"):
            raise ValueError(f"connectors.yaml: {name}: location/data_class ungültig")
        budget = raw.get("daily_budget", 0)
        if not isinstance(budget, int) or budget < 0:
            raise ValueError(f"connectors.yaml: {name}: daily_budget muss eine Zahl ≥ 0 sein")
        tools: dict[str, ConnectorTool] = {}
        for short, spec in (raw.get("tools") or {}).items():
            spec = spec or {}
            op = spec.get("op") if isinstance(spec, dict) else None
            if op not in OP_CLASSES:
                raise ValueError(f"connectors.yaml: {name}.{short}: op muss eine von {OP_CLASSES} sein")
            paid = bool(spec.get("paid", False))
            full = prefix + str(short)
            tools[full] = ConnectorTool(full, str(name), op, paid, location, data_class)
        unit = str(raw.get("unit") or "credits")
        out[str(name)] = Connector(str(name), prefix, location, data_class, budget, unit, tools)
    return ConnectorConfig(out)


# --- capability manifest ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Manifest:
    ok_tools: frozenset[str]
    ok_connectors: frozenset[str]
    #: PLAN §19: connectors whose real probe call showed a credit balance / usage — only their reported
    #: cost may ever be booked; for all others the ledger books the reserved maximum
    reports_usage: frozenset[str] = frozenset()

    def connector_ok(self, connector: str) -> bool:
        return connector in self.ok_connectors

    def booked_report(self, connector: str, reported: int | None) -> int | None:
        """What ``CreditLedger.settle`` may take as the provider's report: only from a connector the manifest
        lists as reporting — any other number (e.g. read from a model's answer) is dropped → maximum."""
        return reported if connector in self.reports_usage and connector in self.ok_connectors else None


def load_manifest(path: Path) -> Manifest:
    """``data/connector_manifest.json``; missing or unreadable → nothing is ok (fail-closed)."""
    try:
        data = json.loads(path.read_text("utf-8"))
        entries = data.get("entries") or []
    except (OSError, ValueError, AttributeError):
        return Manifest(frozenset(), frozenset())  # fail-closed: nothing ok, nobody reports
    ok = [e for e in entries if isinstance(e, dict) and e.get("ok") is True]
    reporting = frozenset(str(e.get("connector")) for e in ok if e.get("usage_reporting") == "kontostand")
    return Manifest(
        frozenset(str(e.get("tool")) for e in ok), frozenset(str(e.get("connector")) for e in ok), reporting
    )


# --- prices -------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PriceBook:
    version: str
    checked_at: date
    max_cost: dict[str, int]

    def price(self, tool: str, today: date) -> int:
        """The maximum cost of one call; refused when unknown or the list is stale."""
        if today - self.checked_at > PRICE_MAX_AGE:
            raise ConnectorRefused("Preisliste älter als 30 Tage — kostenpflichtige Werkzeuge gesperrt.")
        if tool not in self.max_cost:
            raise ConnectorRefused("Preis unbekannt — Werkzeug gesperrt, bis es eingestuft ist.")
        return self.max_cost[tool]

    def matches(self, tool: str, reported: int | None) -> bool:
        """A price the provider reports above our ceiling means our list is wrong → block the tool."""
        return reported is None or reported <= self.max_cost.get(tool, -1)


def load_prices(path: Path) -> PriceBook:
    """Missing/broken file → an empty, ancient price book: every paid tool is refused."""
    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
        checked = data.get("checked_at")
        checked = checked if isinstance(checked, date) else date.fromisoformat(str(checked))
        tools = data.get("tools") or {}
        prices = {}
        for name, spec in tools.items():
            cost = spec.get("max_cost") if isinstance(spec, dict) else None
            if not isinstance(cost, int) or cost <= 0:
                raise ValueError(name)
            prices[str(name)] = cost
        return PriceBook(str(data.get("version", "")), checked, prices)
    except (OSError, ValueError, TypeError, AttributeError):
        return PriceBook("", date(1970, 1, 1), {})


# --- monthly budget (Spar-Modus) ----------------------------------------------------------------------------
@dataclass(frozen=True)
class MonthlyBudget:
    total_eur: float
    cap_eur: float
    valid: bool
    reason: str

    @property
    def spar(self) -> bool:
        return not self.valid or self.total_eur > self.cap_eur


def _amount(value: Any, name: Any) -> float:
    """A money amount: a finite number ≥ 0 (NaN, negative or text would let the sum lie)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name}: Betrag ungültig")
    try:  # an integer too large for a float is no amount either (Codex 22 r2)
        number = float(value)
    except OverflowError:
        raise ValueError(f"{name}: Betrag ungültig") from None
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name}: Betrag ungültig")
    return number


def monthly_budget(path: Path) -> MonthlyBudget:
    """Sum of every recurring position for Ace (fixed subscriptions + caps of metered providers).
    Dollar amounts count with ``usd_to_eur`` from the file (missing → 1.0, which overestimates = safe)."""
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return MonthlyBudget(0.0, DEFAULT_CAP_EUR, False, "budget.yaml fehlt")
    except (OSError, ValueError) as exc:
        return MonthlyBudget(0.0, DEFAULT_CAP_EUR, False, f"budget.yaml ungültig ({str(exc)[:60]})")
    return budget_from_text(text)


def budget_from_text(text: str) -> MonthlyBudget:
    """``monthly_budget`` of text already read — one read for sum and fingerprint (budget review)."""
    try:
        data = yaml.safe_load(text)
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("kein gültiges budget.yaml (version: 1 fehlt)")
        if not isinstance(data.get("subscriptions", {}), dict) or not isinstance(
            data.get("providers", {}), dict
        ):
            raise ValueError("subscriptions/providers müssen Listen von Einträgen sein")
        rate = _amount(data.get("usd_to_eur", 1.0), "usd_to_eur")
        cap = _amount(data.get("cap_eur", DEFAULT_CAP_EUR), "cap_eur")
        if not 0 < rate <= 1.5 or cap > 1000:
            raise ValueError("Kurs/Deckel ungültig")
        total = 0.0
        for name, item in (data.get("subscriptions") or {}).items():
            if not isinstance(item, dict):
                raise ValueError(str(name))
            eur, usd = item.get("eur_per_month"), item.get("usd_per_month")
            if eur is None and usd is None:
                raise ValueError(f"{name}: Betrag fehlt")
            total += (0.0 if eur is None else _amount(eur, name)) + (
                0.0 if usd is None else _amount(usd, name) * rate
            )
        for name, item in (data.get("providers") or {}).items():
            if not isinstance(item, dict):
                raise ValueError(str(name))
            eur, usd = item.get("monthly_cap_eur"), item.get("monthly_cap_usd")
            if eur is None and usd is None:
                raise ValueError(f"{name}: Monatsdeckel fehlt")
            total += (0.0 if eur is None else _amount(eur, name)) + (
                0.0 if usd is None else _amount(usd, name) * rate
            )
    except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError) as exc:
        return MonthlyBudget(0.0, DEFAULT_CAP_EUR, False, f"budget.yaml ungültig ({str(exc)[:60]})")
    reason = f"{total:.2f} € von {cap:.0f} €"
    return MonthlyBudget(total, cap, True, reason)  # never rounded before the cap check (Codex)


# --- signed status + reservations (issued by the Core, checked by the desktop) ---------------------------
def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sign(private_key: bytes, payload: dict[str, Any]) -> str:
    """Ed25519 with the Core's PRIVATE key — only the Core can mint a status or a reservation; the desktop
    holds just the public key (a symmetric key would let the desktop forge its own "ok")."""
    return Ed25519PrivateKey.from_private_bytes(private_key).sign(_canonical(payload)).hex()


def public_key_of(private_key: bytes) -> bytes:
    from cryptography.hazmat.primitives import serialization

    public = Ed25519PrivateKey.from_private_bytes(private_key).public_key()
    return public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def sign_status(key: bytes, state: str, issued_at: datetime) -> dict[str, Any]:
    payload = {"kind": "budget_status", "state": state, "issued_at": issued_at.isoformat()}
    return {**payload, "sig": _sign(key, payload)}


def sign_reservation(
    key: bytes, reservation_id: str, tool: str, max_cost: int, idempotency_key: str
) -> dict[str, Any]:
    payload = {"kind": "reservation", "id": reservation_id, "tool": tool, "max_cost": max_cost,
               "key": idempotency_key}  # fmt: skip
    return {**payload, "sig": _sign(key, payload)}


def _valid(public_key: bytes, signed: Any, kind: str) -> bool:
    if not isinstance(signed, dict) or signed.get("kind") != kind or not isinstance(signed.get("sig"), str):
        return False
    payload = {k: v for k, v in signed.items() if k != "sig"}
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            bytes.fromhex(signed["sig"]), _canonical(payload)
        )
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


class PaidGate:
    """The desktop's last check before a connector call with cost > 0 (PLAN §15 "auch auf dem Desktop
    fail-closed"). ``core`` must offer ``budget_status()`` and ``reserve(tool, max_cost, job_id, key)``;
    None = Core not reachable → refused. ``key`` is the Core's PUBLIC key. ``idempotency_key`` must name one
    execution (job + tool + canonical arguments): the Core hands out a reservation for it exactly once."""

    def __init__(self, *, key: bytes, core: Any, prices: PriceBook, clock: Any) -> None:
        self._key = key
        self._core = core
        self._prices = prices
        self._clock = clock

    def price(self, tool: ConnectorTool) -> int:
        """The most one call may cost (Noah's price question, M9c) — ConnectorRefused when unknown/stale."""
        return self._prices.price(tool.name, self._clock().date())

    def admit(self, tool: ConnectorTool, job_id: str, idempotency_key: str) -> dict[str, Any] | None:
        """None for a free tool; for a paid one the Core's signed reservation — or ConnectorRefused."""
        if not tool.paid:
            return None
        if tool.op == "purchase":
            raise ConnectorRefused("Käufe (Credits, Upgrades) macht Ace nie — das ist Geld.")
        now = self._clock()
        cost = self._prices.price(tool.name, now.date())
        if self._core is None:
            raise ConnectorRefused("Core nicht erreichbar — kostenpflichtige Aufrufe nur mit Core (VPS).")
        try:
            status = self._core.budget_status()
        except Exception:  # noqa: BLE001 — unclear = refused
            raise ConnectorRefused("Budget-Status nicht abrufbar — verweigert.") from None
        if not _valid(self._key, status, "budget_status"):
            raise ConnectorRefused("Budget-Status ungültig — verweigert.")
        issued = datetime.fromisoformat(str(status["issued_at"]))
        if not timedelta(0) <= now - issued <= STATUS_MAX_AGE:
            raise ConnectorRefused("Budget-Status älter als 10 Minuten — verweigert.")
        if status["state"] != "ok":
            raise ConnectorRefused("Spar-Modus: kostenpflichtige Operationen sind gesperrt (budget.yaml).")
        try:
            reservation = self._core.reserve(tool.name, cost, job_id, idempotency_key)
        except ConnectorRefused:
            raise
        except Exception:  # noqa: BLE001
            raise ConnectorRefused("Reservierung nicht bestätigt — verweigert.") from None
        if not _valid(self._key, reservation, "reservation") or (
            reservation.get("tool"),
            reservation.get("max_cost"),
            reservation.get("key"),
        ) != (tool.name, cost, idempotency_key):
            raise ConnectorRefused("Reservierung passt nicht zu diesem Aufruf — verweigert.")
        return reservation
