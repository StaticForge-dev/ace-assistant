"""Trading on the desktop (M6g): the HUD window „Trading“, Noah's news rule for the gate, the notices.

Trading content is ``sensitive``: entries, prices and results only in the HUD window. Voice and Telegram get
a short notice (opened / closed, market, reason) — never an amount.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ace_core.trading import BERLIN, MAX_RISK_PCT, PaperTrade, live_progress
from loguru import logger

SIDE_DE = {"long": "Long", "short": "Short"}
_ID_BAD = re.compile(r"[^A-Za-z0-9_.:-]")


def _js_cut(text: Any, limit: int) -> str:
    """At most ``limit`` UTF-16 units (JavaScript's ``length``), cut at a whole character."""
    text = str(text or "")
    while len(text.encode("utf-16-le")) // 2 > limit:
        text = text[:-1]
    return text


def _fit(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every item as Ace-OS accepts it — whoever built it (scanner, lab, arena, signals)."""
    fitted: list[dict[str, Any]] = []
    seen: set[str] = set()
    for original in items:
        item = dict(original)
        if "id" in item:
            raw = _ID_BAD.sub("-", str(item["id"])).lstrip("_.:-") or "eintrag"
            ident, n = raw[:120], 2
            while ident in seen:  # two different raw ids may clean up to the same one
                ident, n = f"{raw[:115]}-{n}", n + 1
            seen.add(ident)
            item["id"] = ident
        item["title"] = _js_cut(item.get("title"), 200) or "—"
        if "detail" in item:
            item["detail"] = _js_cut(item["detail"], 500)
        chip = item.get("chip")
        if isinstance(chip, dict):
            item["chip"] = {**chip, "label": _js_cut(chip.get("label"), 40) or "—"}
        fitted.append(item)
    return fitted


def news_rule(macro: Any) -> Callable[..., str | None]:
    """Noah's news rule (``no_new_positions_minutes`` in macro.yaml): no new position in the N minutes before
    a relevant high-impact release, up to the release itself (Noah 24.11.: once the number is out, Ace may
    trade on it — until then it is a coin toss). A calendar that does not cover the window, or none at all,
    cannot prove it is quiet → refused too (fail-closed). Only Noah's own ``no_new_positions_minutes: 0``
    turns the rule off.

    ``until`` (Codex 14.05): the last moment the position may still open. A waiting limit order fills without
    a new check, so a 4h order placed in a quiet hour could fill a minute before the number. The rule then
    holds for its whole life: a release in [now, until + N min] refuses it. Refused rather than cut short —
    the order's end is also the end of its strategy candle (the target counts only after it, as in the
    backtest)."""
    if macro is None:  # no calendar = the rule cannot be checked → no new positions (fail-closed, Codex)
        return lambda now, until=None: (
            "Kein Wirtschaftskalender (macro.yaml) — News-Regel nicht prüfbar, keine neue Position."
        )

    def block(now: datetime, until: datetime | None = None) -> str | None:
        quiet: timedelta = macro.config.quiet
        if quiet <= timedelta():
            return None
        last = now if until is None else max(now, until)
        try:
            # [now, last + quiet]: the release minute itself still counts (``events`` ends exclusive)
            ahead = last + quiet + timedelta(seconds=1)
            if macro.coverage(now, ahead) != "full":
                return "Wirtschaftskalender unvollständig — News-Regel nicht prüfbar, keine neue Position."
            near = [e for e in macro.events(now, ahead) if e.at <= last + quiet]
        except Exception:  # noqa: BLE001 — unclear = refused
            return "Wirtschaftskalender nicht erreichbar — News-Regel nicht prüfbar, keine neue Position."
        if not near:
            return None
        names = ", ".join(sorted({e.title for e in near}))[:120]
        minutes = int(quiet.total_seconds() // 60)
        if any(e.at <= now + quiet for e in near):
            return f"News-Regel: {names} in höchstens {minutes} min — keine neue Position bis zur Zahl."
        first = min(e.at for e in near).astimezone(BERLIN)
        return (
            f"News-Regel: {names} um {first:%H:%M} Uhr — die Limit-Order (gültig bis "
            f"{last.astimezone(BERLIN):%H:%M} Uhr) könnte kurz davor füllen, keine neue Position."
        )

    return block


def usdt(amount: Any) -> str:
    """German money: 10.000,00 (was 10.000.00 — a thousands dot AND a decimal dot)."""
    return f"{amount:,.2f}".translate(str.maketrans(",.", ".,"))


def notice(trade: PaperTrade) -> str:
    market = trade.symbol.split("/")[0]
    if trade.state == "closed":
        return f"Paper-Trade {market} geschlossen ({trade.exit_reason}) — Details im Trading-Fenster."
    return f"Paper-{SIDE_DE.get(trade.side, trade.side)} {market} eröffnet — Details im Trading-Fenster."


def _risk(desk: Any, config: Any) -> Any:
    """The risk tier in force now; a desk without tiers shows its config."""
    risk_now = getattr(desk, "risk_now", None)
    return risk_now() if callable(risk_now) else config.risk_pct


def _dollar(amount: Any) -> str:
    """Whole dollars, German thousands dot; a negative balance keeps its „minus“ (Codex r1)."""
    return ("minus " if amount < 0 else "") + f"{abs(amount):,.0f}".replace(",", ".") + " Dollar"


def _start(desk: Any) -> Any:
    """The start balance PLUS paper refills (18.12.) — a refill must not read as a profit in the trend."""
    start = desk._config().paper_start
    topped = getattr(desk, "topped", None)
    return start + topped() if callable(topped) else start


def _trend(equity: Any, start: Any) -> str:
    """„genau beim Start“ / „10.000 Dollar im Minus, 14,3 Prozent“."""
    change = equity - start
    side = "im Plus" if change > 0 else "im Minus"
    pct = f", {abs(change) / start * 100:.1f} Prozent".replace(".", ",") if start > 0 else ""  # Codex r1
    return "genau beim Start" if change == 0 else f"{_dollar(abs(change))} {side}{pct}"


def _closed(count: int) -> str:
    """Live 24.11.: „0 Trades zu“ / „1 Trades zu“ sounded broken — Noah asked twice what was traded."""
    if count == 0:
        return "noch kein Trade abgeschlossen"
    return "1 Trade abgeschlossen" if count == 1 else f"{count} Trades abgeschlossen"


def account_sentence(desk: Any, *, with_arena: bool = True) -> str:
    """The paper account in one sentence: balance, change since the start, closed trades (+ the arena)."""
    if not hasattr(desk, "equity") or not hasattr(desk, "_config"):
        return ""
    equity, start = desk.equity(), _start(desk)
    closed = desk.score()["trades"] if hasattr(desk, "score") else 0
    said = (
        f"Das Paper-Konto steht bei {_dollar(equity)}, Start {_dollar(start)}: "
        f"{_trend(equity, start)}, {_closed(closed)}."
    )
    if callable(getattr(desk, "risk_now", None)):
        said += f" Risiko je Trade gerade {f'{desk.risk_now():g}'.replace('.', ',')} Prozent."
    arena = getattr(desk, "arena", None) if with_arena else None
    if arena is not None:
        mine = arena.desk
        own = _start(mine) if hasattr(mine, "_config") else None
        trend = f", {_trend(mine.equity(), own)}" if own is not None else ""
        said += f" Claudes Arena-Konto: {_dollar(mine.equity())}{trend}, {_closed(mine.score()['trades'])}."
    return said


def _when(at: Any, tz: Any, now: datetime | None = None) -> str:
    """„seit 18:24 Uhr“-style time: today just the clock, yesterday „gestern“, older the date."""
    from ace_kernel.clock import from_wire

    try:
        moment = from_wire(at) if isinstance(at, str) else at
        moment = moment.astimezone(tz) if tz is not None else moment
    except (TypeError, ValueError, AttributeError):
        return ""
    today = (now or datetime.now(moment.tzinfo)).astimezone(moment.tzinfo).date()
    if moment.date() == today:
        return f"{moment:%H:%M} Uhr"
    if moment.date() == today - timedelta(days=1):
        return f"gestern {moment:%H:%M} Uhr"
    return f"{moment:%d.%m.} {moment:%H:%M} Uhr"


def _positions(trades: list[Any], tz: Any) -> str:
    """„Short BTC, Limit wartet seit 18:24 Uhr; Long ETH seit 17:05 Uhr“ — never a price."""
    shown = []
    for trade in trades[:5]:
        when = _when(getattr(trade, "opened_at", None), tz)
        waiting = ", Limit wartet" if getattr(trade, "state", "open") == "pending" else ""
        shown.append(
            f"{SIDE_DE.get(trade.side, trade.side)} {trade.symbol.split('/')[0]}{waiting}"
            + (f" seit {when}" if when else "")
        )
    more = f" und {len(trades) - 5} weitere" if len(trades) > 5 else ""
    return "; ".join(shown) + more


def _short(text: Any, limit: int = 220) -> str:
    """A whole sentence (or whole words + „…“) — never cut mid-word in a spoken answer."""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat if flat.endswith((".", "!", "?")) else flat + "."
    head = flat[:limit]
    # a real sentence end: a word of 3+ letters, the mark, a capital — never „ca.“, „z. B.“ or „1.“
    ends = [m.end(1) for m in re.finditer(r"[^\W\d_]{3,}([.!?]) (?=[A-ZÄÖÜ])", head)]
    if ends and ends[-1] >= limit // 3:
        return head[: ends[-1]]
    space = head.rfind(" ")
    if space <= 0:  # one endless „word“ (Codex): nothing whole to say
        return "…"
    return head[:space].rstrip(" ,;:(") + " …"


def _arena_lines(arena: Any, tz: Any) -> list[str]:
    """Noah 25.11.: „sag mir zuerst das mit der Claude-Arena — da wird ja getradet“: its positions (waiting
    limits too — 17:35 he heard „kein Trade offen“ while its BTC short waited), account, the last results
    with their reason, and what its last look decided. Simulated money only."""
    mine = arena.desk
    lines: list[str] = []
    trades = mine.open_trades()
    lines.append(
        f"Claudes Arena: {_positions(trades, tz)}."
        if trades
        else "Claudes Arena hat gerade keine Position offen."
    )
    closed = [t for t in mine.recent(1_000_000) if getattr(t, "state", "") == "closed"]
    closed.sort(key=lambda t: getattr(t, "closed_at", None) or "", reverse=True)  # newest result first
    won = sum(1 for t in closed if (t.pnl or 0) > 0)
    lost = sum(1 for t in closed if (t.pnl or 0) < 0)
    even = len(closed) - won - lost
    own = _start(mine)
    account = f"Arena-Konto: {_dollar(mine.equity())}, {_trend(mine.equity(), own)}, {_closed(len(closed))}"
    if closed:
        account += f" — {won} gewonnen, {lost} verloren" + (f", {even} plus minus null" if even else "")
    lines.append(account + ".")
    last = []
    for trade in closed[:3]:
        pnl = trade.pnl or 0
        result = f"{_dollar(abs(pnl))} {'Plus' if pnl > 0 else 'Minus'}" if pnl else "plus minus null"
        when = _when(getattr(trade, "closed_at", None), tz)
        last.append(
            f"{SIDE_DE.get(trade.side, trade.side)} {trade.symbol.split('/')[0]}"
            + (f" {when}" if when else "")
            + f" per {trade.exit_reason or 'Ausstieg'}, {result}"
        )
    if last:
        lines.append("Zuletzt: " + "; ".join(last) + ".")
    lessons = arena.lessons(1) if callable(getattr(arena, "lessons", None)) else []
    if lessons and str(lessons[0].get("next") or "").strip():
        market = str(lessons[0].get("symbol") or "").split("/")[0]
        lines.append(
            f"Lehre aus dem letzten Verlust{(' ' + market) if market else ''}: {_short(lessons[0]['next'])}"
        )
    look = arena.last_look() if callable(getattr(arena, "last_look", None)) else None
    if look is not None:
        at, note = look
        when = _when(at, tz)
        lines.append(f"Letzter Arena-Blick{(' ' + when) if when else ''}: {note[:200]}.")
    if callable(getattr(arena, "follow_text", None)):
        lines.append(arena.follow_text())
    return lines


def status_text(desk: Any, scanner: Any = None, *, tz: Any = None) -> str:
    """„Ist ein Trade offen?“ (live test 2026-10-14: Ace had no access at all). Spoken like the notices:
    market, side, since when, what the scanner does — never a price; since 21.11. the paper balance (Noah:
    „wie läuft's mit dem Trading?“ → „von 70.000 auf 60.000“), simulated money only. Noah 25.11.: Claude's
    arena first (that is where trades happen), then Ace's own scanner account."""
    parts: list[str] = []
    arena = getattr(desk, "arena", None)
    if arena is not None:
        try:
            parts += _arena_lines(arena, tz)
        except Exception as exc:  # noqa: BLE001 — the scanner account still answers
            logger.warning(f"Arena-Stand nicht lesbar: {type(exc).__name__}")
    trades = desk.open_trades()
    if arena is not None:
        parts.append(
            f"Mein eigener Scanner: {_positions(trades, tz)}."
            if trades
            else "Mein eigener Scanner hat gerade keinen Trade offen."
        )
    elif trades:
        count = "Ein Paper-Trade ist offen" if len(trades) == 1 else f"{len(trades)} Paper-Trades sind offen"
        parts.append(f"{count}: {_positions(trades, tz)}.")
    else:
        parts.append("Gerade ist kein Trade offen.")
    try:
        said = account_sentence(desk, with_arena=False)
        parts.append(said.replace("Das Paper-Konto", "Mein Scanner-Konto", 1) if arena is not None else said)
    except Exception as exc:  # noqa: BLE001 — the trades are the answer; the balance is extra
        logger.warning(f"Paper-Konto nicht lesbar: {type(exc).__name__}")
    if scanner is not None:
        try:
            parts.append(scanner.spoken())
        except Exception as exc:  # noqa: BLE001 — the trades are the answer; the scanner is extra
            logger.warning(f"Scanner-Status nicht lesbar: {type(exc).__name__}")
    parts.append("Alles nur Paper, kein echtes Geld — Details im Trading-Fenster.")
    return " ".join(p for p in parts if p)


def window(desk: Any, config: Any) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    equity = desk.equity()
    start = _start(desk)
    items.append(
        {
            "id": "konto",
            "title": f"Paper-Konto: {usdt(equity)} USDT",
            "detail": f"Start {start:,.0f} USDT · Risiko je Trade {_risk(desk, config)} % "
            f"(Stufe nach Erfolg, höchstens {MAX_RISK_PCT} %) · {config.stage}",
            "chip": {"label": "Paper", "tone": "live"},
        }
    )
    if config.proposals:
        items.append(
            {
                "id": "vorschlag",
                "title": "Regeln noch nicht von Noah bestätigt",
                "detail": ", ".join(config.proposals) + " — Vorschläge in config/trading.yaml",
                "chip": {"label": "Vorschlag", "tone": "warn"},
            }
        )
    for trade in desk.recent(12):
        detail = f"Einstieg {trade.entry} · Stop {trade.stop}" + (
            f" · Ziel {trade.target}" if trade.target else ""
        )
        detail += f" · Menge {trade.qty}"
        if trade.state == "closed":
            detail += f"\nAusstieg {trade.exit} ({trade.exit_reason}) · {trade.pnl} USDT = {trade.result_r} R"
        tone = "live" if trade.state in ("open", "pending") else ("ok" if (trade.pnl or 0) > 0 else "error")
        items.append(
            {
                "id": f"trade-{trade.id}",
                "title": f"{SIDE_DE.get(trade.side, trade.side)} {trade.symbol}",
                "detail": detail[:500],
                "chip": {
                    "label": {"open": "offen", "pending": "Limit wartet", "expired": "nicht gefüllt"}.get(
                        trade.state, "zu"
                    ),
                    "tone": tone,
                },
            }
        )
    for label, ok, value in live_progress(desk.journal_stats()):
        items.append(
            {
                "id": f"stufe3-{len(items)}",
                "title": f"Stufe 3: {label}",
                "detail": f"aktuell {value}",
                "chip": {"label": "erfüllt" if ok else "offen", "tone": "ok" if ok else "neutral"},
            }
        )
    actions = [{"id": "refresh", "label_de": "Aktualisieren"}] + [
        {"id": f"paper_close:{t.id}", "label_de": f"Schließen: {SIDE_DE.get(t.side, t.side)} {t.symbol}"[:80]}
        for t in desk.open_trades()[:5]
    ]
    return {
        "id": "app-trading",
        "type": "list",
        "title": "Trading (Paper)",
        "workspace": "trading",
        "monitor": "os",
        "data": {"items": _fit(items[:60]), "empty_text": "Noch keine Paper-Trades."},
        "actions": actions,
    }


class Scanner:
    """Ace's playbook on the desktop: a weekly backtest decides which setups may trade; once
    per finished hour the scanner looks for their signals. A signal of a setup that passed becomes a paper
    trade through the normal risk gate (``source="scanner"``); one of a setup that did not pass is only
    observed (resolved later on real candles). Every signal is claimed once — never booked twice."""

    RETRY = timedelta(hours=6)

    def __init__(
        self,
        paper: Any,
        trading_config: Callable[[], Any],
        playbook_config: Callable[[], Any],
        book: Any,
        report_path: Path,
        *,
        fetch: Any = None,
        clock: Callable[[], datetime] | None = None,
        lab: Any = None,
    ) -> None:
        from ace_core.official import download
        from ace_kernel.clock import system_clock

        self.lab = lab  # Setup-Forscher (ace_core/setup_lab.py): its passed rules trade paper here
        self._paper = paper
        self._trading = trading_config
        self._playbook = playbook_config
        self.book = book
        self._path = report_path
        self._fetch = fetch or download
        self._clock = clock or system_clock
        self._tried: datetime | None = None
        self._scanned: datetime | None = None
        self._fine_scanned: datetime | None = None
        self._running = threading.Lock()  # one backtest at a time (clock and voice may both ask)

    def report(self) -> dict[str, Any] | None:
        from ace_core.playbook import load_report

        return load_report(self._path)

    def config(self) -> Any:
        return self._playbook()

    def needs_backtest(self) -> bool:
        from ace_core.playbook import fingerprint, report_age

        now = self._clock()
        if self._tried is not None and now - self._tried < self.RETRY:
            return False
        report = self.report()
        age = report_age(report, now)
        cfg = self._playbook()
        limit = timedelta(days=max(cfg.report_max_age_days - 1, 1))
        if age is None or not timedelta(0) <= age <= limit:
            return True
        return report is not None and report.get("fingerprint") != fingerprint(cfg, self._trading())

    def run_backtest(self, allowed: Callable[[], bool]) -> str:
        from ace_core.playbook import backtest, save_report

        if not self._running.acquire(blocking=False):
            return ""  # one is already running; its result will be shown
        try:
            self._tried = self._clock()
            report = backtest(
                self._playbook(), self._trading(), fetch=self._fetch, clock=self._clock, allowed=allowed
            )
            if not save_report(report, self._path, allowed):
                return ""
        finally:
            self._running.release()
        passed = [v["name"] for v in report["setups"].values() if v["active"]]
        total = len(report["setups"])
        if passed:
            names = ", ".join(passed)
            return f"Backtest fertig: {len(passed)} von {total} Setups bestanden — {names} handelt Paper."
        return f"Backtest fertig: keins der {total} Setups hat einen Vorteil — ich beobachte nur."

    def due(self) -> bool:
        """Once per finished hour, from one minute after the close (the candle must be final) — and, while a
        passed 15/30-minute lab rule exists, once per finished quarter hour too."""
        now = self._clock()
        hour = now.replace(minute=0, second=0, microsecond=0)
        if now - hour >= timedelta(minutes=1) and self._scanned != hour:
            return True
        quarter = hour + timedelta(minutes=15 * (now.minute // 15))
        return now - quarter >= timedelta(minutes=1) and self._fine_scanned != quarter and self._has_fine()

    def _has_fine(self) -> bool:
        from ace_core.playbook import fingerprint

        cfg = self._playbook()
        if cfg is None:
            return False
        return any(rule.fine for rule in self._lab_rules(fingerprint(cfg, self._trading())))

    def _lab_rules(self, made_under: str) -> list[Any]:
        return self.lab.passed(made_under) if self.lab is not None else []

    def scan_once(self, allowed: Callable[[], bool]) -> int:
        """Look at the newest finished hour of every market (and the newest quarter hour for passed 15/30-min
        lab rules); returns how many paper trades were opened."""
        from ace_core.playbook import STEP, Signal, active_setups, fingerprint, scan, scan_fine, session_open
        from ace_core.setup_lab import Detector
        from ace_core.trading import TradingError

        now = self._clock()
        hour = now.replace(minute=0, second=0, microsecond=0)
        quarter = hour + timedelta(minutes=15 * (now.minute // 15))
        cfg, trading = self._playbook(), self._trading()
        if cfg is None or not cfg.enabled or not session_open(trading, now):
            self._scanned, self._fine_scanned = hour, quarter
            return 0
        active = active_setups(self.report(), cfg, trading, now)
        made_under = fingerprint(cfg, trading)
        rules = self._lab_rules(made_under)
        active |= {rule.setup for rule in rules}
        candle = {rule.setup: STEP[rule.tf] for rule in rules}  # a limit order lives one candle of its rule
        hourly = [rule for rule in rules if not rule.fine]
        fine = [rule for rule in rules if rule.fine]
        do_hour = self._scanned != hour or not fine  # without short rules: every call, as always
        do_fine = bool(fine) and self._fine_scanned != quarter and now - quarter >= timedelta(minutes=1)
        self._scanned = hour
        if do_fine:
            self._fine_scanned = quarter
        opened = 0
        if do_hour:
            detectors = [Detector(rule) for rule in hourly]

            def lab_signals(prep: Any, i: int, symbol: str) -> list[Signal]:
                return [signal for detector in detectors for signal in detector(prep, i, symbol)]

            for symbol in trading.allowlist:
                if not allowed():
                    return opened
                try:
                    signals: list[Signal] = scan(
                        symbol, cfg, set(cfg.enabled), fetch=self._fetch, clock=self._clock,
                        extra=lab_signals if detectors else None,
                        coarse=any(rule.tf == "4h" or rule.uses_higher for rule in hourly),
                        positioning=any(rule.uses_positioning for rule in hourly),
                    )  # fmt: skip
                except TradingError as exc:
                    logger.info(f"Scanner {symbol}: {exc}")
                    continue
                for signal in signals:
                    if not allowed():
                        return opened
                    opened += self._take(signal, symbol, active, made_under, candle, allowed)
        if do_fine:
            higher: dict[str, Any] = {}  # this market's 4h candles for h4_… — shared by the detectors
            detectors_fine = [Detector(rule, higher) for rule in fine]

            def fine_signals(prep: Any, i: int, symbol: str) -> list[Signal]:
                return [signal for detector in detectors_fine for signal in detector(prep, i, symbol)]

            for symbol in trading.allowlist:
                if not allowed():
                    return opened
                higher.clear()
                try:
                    signals = scan_fine(
                        symbol, cfg, fine_signals, fetch=self._fetch, clock=self._clock,
                        thirty=any(rule.tf == "30m" for rule in fine),
                        positioning=any(rule.uses_positioning for rule in fine),
                        higher=higher if any(rule.uses_higher for rule in fine) else None,
                    )  # fmt: skip
                except TradingError as exc:
                    logger.info(f"Scanner 15 min {symbol}: {exc}")
                    continue
                for signal in signals:
                    if not allowed():
                        return opened
                    opened += self._take(signal, symbol, active, made_under, candle, allowed)
        if not allowed() or not do_hour:
            return opened  # "Ace stopp": not even the observation bookkeeping; quarters resolve nothing
        try:
            from ace_core.playbook import costs

            self.book.resolve(
                costs(cfg, trading),
                float(trading.min_rr),
                fetch=self._fetch,
                allowed=allowed,
                steps=candle,
                max_hold=trading.max_hold,
            )
        except Exception as exc:  # noqa: BLE001 — resolving is bookkeeping, it never stops a scan
            logger.warning(f"Beobachtungen nicht ausgewertet: {exc}")
        return opened

    def _take(
        self,
        signal: Any,
        symbol: str,
        active: set[str],
        made_under: str,
        candle: dict[str, timedelta],
        allowed: Callable[[], bool],
    ) -> int:
        """One signal: claimed once, then (a passed setup) booked as a limit order through the gate.
        1 = booked."""
        from ace_core.playbook import STEP, active_setups, fingerprint, price, signal_close
        from ace_core.trading import Order, TradingError, TradingRefused

        mode = "paper" if signal.setup in active else "beobachtung"
        if not self.book.claim(signal, mode, allowed) or mode != "paper":
            return 0
        # re-check right before booking (Codex): the rules the signal was made under must still be today's,
        # the setup still passed, and the candle still the newest finished one of its length
        step = candle.get(signal.setup, STEP["1h"])
        unit = min(step, STEP["1h"])
        late = self._clock()
        epoch = datetime(1970, 1, 1, tzinfo=late.tzinfo)
        cfg_now, trading_now = self._playbook(), self._trading()
        why = ""
        if cfg_now is None or fingerprint(cfg_now, trading_now) != made_under:
            why = "Regeln während der Prüfung geändert"
        elif signal.setup not in active_setups(self.report(), cfg_now, trading_now, late) | {
            rule.setup for rule in self._lab_rules(made_under)
        }:
            why = "Setup inzwischen nicht mehr freigegeben"
        elif signal_close(signal, step) != late - (late - epoch) % unit:
            why = "Signal veraltet (neue Kerze begonnen)"
        if why:
            self.book.settle(signal, "abgelehnt", note=why, allowed=allowed)
            return 0
        order = Order(symbol, "long", price(signal.stop, symbol), price(signal.target, symbol))
        try:
            trade = self._paper.place_limit(
                order, price(signal.entry_ref, symbol), signal_close(signal, step) + step,
                source="scanner", note=f"{signal.setup}: {signal.reason}", hold=trading_now.max_hold,
            )  # fmt: skip
        except (TradingRefused, TradingError) as exc:
            self.book.settle(signal, "abgelehnt", note=str(exc), allowed=allowed)
            return 0
        self.book.settle(signal, "paper", trade_id=trade.id, allowed=allowed)
        return 1

    def spoken(self) -> str:
        """One sentence for the voice: does the scanner trade Paper, or only watch?"""
        from ace_core.playbook import active_setups, fingerprint

        cfg = self._playbook()
        if cfg is None:
            return ""
        trading = self._trading()
        active = active_setups(self.report(), cfg, trading, self._clock())
        rules = self._lab_rules(fingerprint(cfg, trading))
        if not active and not rules:
            return "Mein Scanner beobachtet nur: kein Setup hat den Backtest bestanden."
        found = f" und {len(rules)} eigene Regeln" if rules else ""
        return f"Mein Scanner handelt {len(active)} von {len(cfg.enabled)} Setups{found} auf Paper."

    def items(self) -> list[dict[str, Any]]:
        """The playbook in the trading window: per setup the test result, the forward test, last signals."""
        from ace_core.playbook import SETUP_DE, active_setups, fingerprint, pf_text, report_age

        cfg = self._playbook()
        if cfg is None:
            return []
        trading = self._trading()
        report = self.report()
        now = self._clock()
        active = active_setups(report, cfg, trading, now)
        age = report_age(report, now)
        head = (
            "noch kein Backtest — läuft beim Start"
            if report is None
            else f"Backtest vom {report['generated_at'][:10]} (2 Jahre, 1h, Gebühren + Schlupf, 70/30)"
        )
        if age is not None and age > timedelta(days=cfg.report_max_age_days):
            head += " · veraltet → nichts aktiv"
        elif report is not None and report.get("fingerprint") != fingerprint(cfg, trading):
            head += " · Regeln seitdem geändert → nichts aktiv bis zum neuen Test"
        items: list[dict[str, Any]] = [
            {
                "id": "playbook",
                "title": f"Aces Playbook: {len(active)} von {len(cfg.enabled)} Setups handeln Paper",
                "detail": head,
                "chip": {"label": "Scanner", "tone": "live" if active else "neutral"},
            }
        ]
        forward = self.book.forward()
        for setup in cfg.enabled:
            data = (report or {}).get("setups", {}).get(setup, {})
            oos = data.get("out_of_sample") or {}
            fw = forward.get(setup, {})
            exp = oos.get("expectancy_r")
            detail = (
                f"Test: {oos.get('trades', 0)} Trades · PF {pf_text(oos)} · "
                + ("unklar" if exp is None else f"{exp:+.2f} R/Trade")
                if oos
                else "noch nicht getestet"
            )
            detail += (
                f"\nVorwärts (beobachtet): {fw.get('n', 0)} Signale · {fw.get('total_r', 0.0):+.2f} R"
                f" · PF {pf_text(fw)}"
            )
            if data.get("why_not"):
                detail += "\nNicht aktiv: " + "; ".join(data["why_not"])[:240]
            on = setup in active
            items.append(
                {
                    "id": f"setup-{setup}",
                    "title": f"Setup {SETUP_DE.get(setup, setup)}",
                    "detail": detail[:500],
                    "chip": {"label": "handelt" if on else "beobachtet", "tone": "ok" if on else "neutral"},
                }
            )
        if self.lab is not None:
            items += self.lab.items(fingerprint(cfg, trading))
        for row in self.book.recent(6):
            r = f" · {row['r']:+.2f} R" if row["r"] is not None else ""
            items.append(
                {
                    "id": f"signal-{row['id']}",
                    "title": f"Signal {SETUP_DE.get(row['setup'], row['setup'])} {row['symbol']} "
                    f"({row['bar_open'][:16].replace('T', ' ')} UTC)",
                    "detail": (
                        f"Stop {row['stop']:.2f} · Ziel {row['target']:.2f} · {row['outcome']}{r}"
                        + (f"\n{row['note']}" if row["note"] else "")
                    )[:500],
                    "chip": {"label": row["mode"], "tone": "live" if row["mode"] == "paper" else "neutral"},
                }
            )
        return items


class TradingDesk:
    """The core ``PaperDesk`` plus what the desktop shows. Every other attribute is the paper desk's."""

    def __init__(
        self, paper: Any, config: Callable[[], Any], scanner: Scanner | None = None, arena: Any = None
    ) -> None:
        self.paper = paper
        self._config = config
        self.scanner = scanner
        self.arena = arena  # Paper-Arena (arena.py): Claude's own paper account, shown under the scanner

    def __getattr__(self, name: str) -> Any:
        return getattr(self.paper, name)

    def window(self) -> dict[str, Any]:
        view = window(self.paper, self._config())
        extra: list[dict[str, Any]] = []
        for part, name in ((self.scanner, "playbook"), (self.arena, "arena")):
            if part is None:
                continue
            try:
                extra += part.items()
            except Exception as exc:  # noqa: BLE001 — the window still shows the account
                extra.append({"id": name, "title": f"{name.title()} nicht lesbar", "detail": str(exc)[:200]})
        if self.arena is not None:
            try:  # Codex r1: a broken arena never takes the whole window down
                view["actions"] += [
                    {"id": f"arena_close:{t.id}", "label_de": f"Arena schließen: {t.symbol}"[:80]}
                    for t in self.arena.desk.open_trades()[:5]
                ]
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Arena-Knöpfe nicht lesbar: {type(exc).__name__}")
        if extra:
            items = view["data"]["items"]
            view["data"]["items"] = _fit((items[:1] + extra + items[1:])[:60])
        return view

    def notices(self) -> list[tuple[Any, str]]:
        return [(trade, notice(trade)) for trade in self.paper.unannounced()]
