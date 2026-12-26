"""Paper trading as kernel tools (M6g, PLAN §14 stage 1).

* ``trading.paper_open`` — a paper trade under Noah's rules (the gate computes the size, refuses with
  reasons).
* ``trading.paper_close`` — close the open paper trade of a market at the live price.
* ``trading.show`` — the HUD window „Trading“ (account, trades, stage-3 progress).
* ``trading.import_journal`` — Noah's Trade-Desk JSON export into the journal.
* ``trading.backtest`` — recompute Ace's playbook test (2 years, all allowlisted markets) in the
  background.
* ``trading.research_setups`` — one round of the Setup-Forscher (``ace_core/setup_lab.py``) in the
  background.

There is no live-order tool: stage 3 does not exist yet (``PaperDesk.live_order`` refuses). Amounts are
``sensitive`` — spoken answers never contain them. Not offered to the voice brain.
"""

from __future__ import annotations

import threading
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ace_core.trading import MARKET_NAMES, Order, TradingError
from ace_kernel.tools import ToolRegistry
from loguru import logger

from ..agents import should_stop, traced
from . import Spoken, ToolEnv


def _market(market: str) -> str | None:
    """„BTC“, „Solana“, „DOGE/USDT“ → the fixed symbol; anything else → None (never guessed)."""
    return MARKET_NAMES.get(" ".join(market.split()).upper())


def _price(value: Any, name: str) -> Decimal:
    try:
        number = Decimal(str(value).replace(".", "").replace(",", ".") if "," in str(value) else str(value))
    except InvalidOperation:
        raise TradingError(f"{name} nicht verstanden.") from None
    if not number.is_finite() or number <= 0:
        raise TradingError(f"{name} nicht verstanden.")
    return number


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    desk: Any = env.trading
    if desk is None:
        return

    def show(window: dict[str, Any]) -> bool:
        hub = env.hud
        if hub is None or not hub.connected:
            return False
        env.killswitch.ensure_allowed()
        hub.publish({"kind": "window", "payload": window})
        return True

    @registry.tool(domain="trading", operation="paper", mutating=True, data_class_out="sensitive")
    def paper_open(market: str, side: str, stop: str, target: str = "") -> str:
        """Paper-Trade nach Noahs Regeln: market z. B. BTC, ETH, SOL, DOGE (Kürzel oder Name), side long,
        stop + target als Preis."""
        symbol = _market(market)
        if symbol is None:
            raise TradingError("Diesen Markt kenne ich nicht — z. B. BTC, ETH, SOL, XRP, DOGE.")
        order = Order(
            symbol, side.strip().lower(), _price(stop, "Stop"), _price(target, "Ziel") if target else None
        )
        trade = desk.open(order)
        show(desk.window())
        name = symbol.split("/")[0]
        return Spoken(
            f"Paper-{'Long' if trade.side == 'long' else 'Short'} {name} läuft — Details im Trading-Fenster."
        )

    @registry.tool(domain="trading", operation="paper", mutating=True, data_class_out="sensitive")
    def paper_close(market: str) -> str:
        """Schließt den offenen Paper-Trade dieses Markts (Kürzel oder Name) zum aktuellen Kurs."""
        symbol = _market(market)
        trade = next((t for t in desk.open_trades() if t.symbol == symbol), None)
        if trade is None:
            raise TradingError("Auf diesem Markt läuft kein Paper-Trade.")
        desk.close_now(trade.id)
        show(desk.window())
        return Spoken("Paper-Trade geschlossen — Ergebnis im Trading-Fenster.")

    @registry.tool(domain="trading", operation="read", mutating=False, data_class_out="sensitive")
    def status() -> str:
        """Sagt, wie das Trading läuft: zuerst Claudes Arena (Claudes eigenes Paper-Konto, „Claude-Arena“,
        auch als „Cloud Arena“ gehört), dann Aces Paper-Kontostand, Plus/Minus seit Start, offene Trades,
        Scanner."""
        from ..reflex.reminders import BERLIN
        from ..trading_view import status_text

        text = status_text(desk, getattr(desk, "scanner", None), tz=BERLIN)
        try:  # the window with the numbers alongside — never under the Not-Aus, never failing the answer
            if not env.killswitch.is_set():
                show(desk.window())
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"Trading-Fenster nicht gezeigt: {type(exc).__name__}")
        return Spoken(text)

    @registry.tool(domain="trading", operation="read", mutating=False, data_class_out="sensitive")
    def show_window() -> str:
        """Zeigt das Trading-Fenster (Paper-Konto, Trades, Fortschritt zu Stufe 3)."""
        shown = show(desk.window())
        return Spoken("Das Trading-Fenster ist offen." if shown else "Ace-OS ist nicht verbunden.")

    @registry.tool(
        domain="trading", operation="import", mutating=True, data_class_out="sensitive", path_args=("path",)
    )
    def import_journal(path: str) -> str:
        """Importiert Noahs Trade-Desk-JSON-Export (Datei) ins Journal — ohne Doppelte."""
        file = Path(path)
        if file.suffix.lower() != ".json" or not file.is_file() or file.stat().st_size > 50_000_000:
            raise TradingError("Bitte die JSON-Datei aus dem Trade Desk (Export).")
        added, not_counted = desk.import_trade_desk(file.read_text("utf-8"))
        show(desk.window())
        extra = (
            f" {not_counted} zählen nicht für Stufe 3 (offen, doppelt oder unvollständig)."
            if not_counted
            else ""
        )
        return Spoken(f"{added} Trades ins Journal übernommen.{extra}")

    def failed(job: str, exc: Exception) -> None:
        hub = env.hud
        if hub is not None and hub.connected and not env.killswitch.is_set():
            text = f"{job} ist fehlgeschlagen ({type(exc).__name__}) — Details im Log."
            hub.publish({"kind": "toast", "payload": {"tone": "warn", "text": text}})

    @registry.tool(domain="trading", operation="read", mutating=False, data_class_out="sensitive")
    def backtest() -> str:
        """Rechnet den Backtest von Aces Playbook neu (2 Jahre, alle Märkte) und zeigt danach das Ergebnis."""
        scanner = getattr(desk, "scanner", None)
        if scanner is None:
            raise TradingError("Kein Playbook in trading.yaml.")
        env.killswitch.ensure_allowed()

        def run() -> None:
            allowed = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731
            try:
                text = scanner.run_backtest(allowed)
            except Exception as exc:  # noqa: BLE001 — told as a toast, never its text (Codex 37.19)
                logger.warning(f"Backtest: {exc}")
                failed("Backtest", exc)
                return
            if text and allowed():
                show(desk.window())

        threading.Thread(target=traced("trader", "Backtest", run), name="backtest", daemon=True).start()
        return Spoken("Backtest läuft — gut eine Minute. Das Ergebnis erscheint im Trading-Fenster.")

    @registry.tool(domain="trading", operation="paper", mutating=True, data_class_out="sensitive")
    def research_setups() -> str:
        """Lässt Claude neue Regeln vorschlagen; der Code prüft sie, was besteht, läuft nur auf Paper."""
        scanner = getattr(desk, "scanner", None)
        if scanner is None or scanner.lab is None:
            raise TradingError("Kein Playbook in trading.yaml.")
        env.killswitch.ensure_allowed()
        when = scanner.lab.next_asked()
        if when is not None:
            local = when.astimezone()
            days = (local.date() - datetime.now().astimezone().date()).days  # Codex r1: real dates (DST)
            day = {0: "heute", 1: "morgen"}.get(days, f"am {local:%d.%m.}")
            return Spoken(
                f"Die letzte Runde ist noch keinen Tag her. Die nächste geht {day} ab {local:%H:%M} Uhr."
            )

        def run() -> None:
            allowed = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731
            try:
                notes = scanner.lab.run(allowed)
            except Exception as exc:  # noqa: BLE001 — told as a toast, never its text (Codex 37.19)
                logger.warning(f"Setup-Forscher: {exc}")
                failed("Setup-Forscher", exc)
                return
            if allowed():
                hub = env.hud
                if hub is not None and hub.connected:
                    text = (notes or ["Heute lief schon eine Runde."])[0]
                    hub.publish({"kind": "toast", "payload": {"tone": "info", "text": text[:300]}})
                show(desk.window())

        threading.Thread(
            target=traced("trader", "Setup-Forscher", run), name="setup-lab", daemon=True
        ).start()
        return Spoken("Setup-Forscher läuft — ein paar Minuten. Das Ergebnis erscheint im Trading-Fenster.")
