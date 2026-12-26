"""„Event-Check“ — the Makro-Radar's own results as a section of the daily Markt-Puls (PLAN §14: „Ergebnisse
fließen als Abschnitt ‚Event-Check‘ in den Markt-Puls im Brain“).

Written by Ace from his own data, never by the research model: the official first values of the last
days (Forex Factory's consensus frozen at T-60 against the official number), where the surprise landed,
how BTC moved 30 minutes later, the high-impact dates coming up, and Ace's own hit rate. Missing data says
so („—“); nothing is estimated. Public data only (official releases, Forex Factory, Binance closes), so it
may go to the vault.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .macro_radar import figure_text
from .macro_views import MIN_SCORED, week_window
from .official import RELEASE_TYPES

LOOKBACK = timedelta(days=7)
AHEAD = timedelta(days=7)
MAX_ROWS = 12
REACTION_ASSET, REACTION_MINUTES = "BTC", 30
_LABEL = {t.key: t.label for t in RELEASE_TYPES}
_BUCKET_DE = {"above": "über Konsens", "below": "unter Konsens", "inline": "wie erwartet"}


def _cell(text: str) -> str:
    """A table cell: no pipes or line breaks from any source."""
    return " ".join(str(text or "").replace("|", "/").split())[:60] or "—"


def _when(at: datetime, tz: Any) -> str:
    local = at.astimezone(tz) if tz is not None else at
    return f"{local:%d.%m. %H:%M}"


def _move(ret: float | None) -> str:
    if ret is None:
        return "—"
    return f"{ret * 100:+.2f} %".replace(".", ",")


def event_check(radar: Any, now: datetime, tz: Any = None) -> str:
    """Markdown ``## Event-Check`` section; an empty radar still says honestly that nothing is in yet."""
    lines = [
        "## Event-Check (Aces eigene Makro-Daten)",
        "",
        "Automatisch aus Aces Makro-Radar: Konsens = Forex-Factory-Prognose, eingefroren 60 min vorher; "
        "Ist = erster offizieller Wert; Reaktion = BTC 30 min nach der Veröffentlichung. Kein Wert = noch "
        "nicht da (nichts geschätzt).",
        "",
    ]
    past = [r for r in radar.releases_between(now - LOOKBACK, now) if r.state in ("ok", "unavailable")][
        -MAX_ROWS:
    ]
    if past:
        lines += ["| Termin | Zeit | Konsens | Ist | Einordnung | BTC +30 min |", "|---|---|---|---|---|---|"]
        for release in past:
            actual = (
                f"{figure_text(release.actual.value, release.actual.unit)} ({release.source})"
                if release.actual is not None
                else ("nicht verfügbar" if release.state == "unavailable" else "—")
            )
            row = radar.prediction(release.event_id, REACTION_ASSET, REACTION_MINUTES) or {}
            bucket = _BUCKET_DE.get(row.get("bucket") or "", "—")
            consensus = release.consensus or radar.frozen_figures(release.event_id)[0]  # frozen at T-60
            lines.append(
                f"| {_cell(_LABEL.get(release.type_key, release.type_key))} | {_when(release.at, tz)} | "
                f"{_cell(consensus)} | {_cell(actual)} | {bucket} | "
                f"{_move(radar.reaction(release.at, REACTION_ASSET, REACTION_MINUTES))} |"
            )
    else:
        lines.append("- Letzte 7 Tage: noch keine offiziellen Werte im Radar.")
    coming = [r for r in radar.releases_between(now, now + AHEAD) if r.state == "pending"][:MAX_ROWS]
    lines += ["", "**Kommende wichtige Termine (7 Tage):**", ""]
    if coming:
        lines += ["| Termin | Zeit | Konsens | Vorwert |", "|---|---|---|---|"]
        lines += [
            f"| {_cell(_LABEL.get(r.type_key, r.type_key))} | {_when(r.at, tz)} | {_cell(r.consensus)} | "
            f"{_cell(r.previous)} |"
            for r in coming
        ]
    else:
        lines.append("- keine im Radar")
    total = radar.calibration()
    scored, hits = total["directional"], total["hits"]
    record = (
        f"{hits} von {scored} Prognosen mit Richtung lagen richtig"
        if scored >= MIN_SCORED
        else f"noch zu wenig ausgewertet ({scored} von mindestens {MIN_SCORED} Prognosen mit Richtung)"
    )
    lines += ["", f"**Aces Trefferquote:** {record}."]
    week = week_window(radar, now)  # PLAN §14 „wöchentlich neu berechnet“: Stand Montag 00:00, as the window
    lines += ["", f"**Event-Studie, {week['title'].split(' — ', 1)[1]}:**", ""]
    if week["data"]["rows"]:
        lines += ["| Termin-Art · Kurs | Fälle | Test-Trefferquote | Richtung erlaubt |", "|---|---|---|---|"]
        lines += [f"| {_cell(r[0])} | {r[1]} | {_cell(r[3])} | {_cell(r[5])} |" for r in week["data"]["rows"]]
    else:
        lines.append("- noch keine ausgewerteten Fälle — Ace sagt bis dahin „unklar“.")
    return "\n".join(lines)
