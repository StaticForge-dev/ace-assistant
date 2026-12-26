"""Pine scripts for TradingView (PLAN §3 port of Ace 1 ``tools/tradingview.py:137-257``, §14).

TradingView's chart is a canvas without controls: a click lands on pixels, Pine draws at real prices, on every
zoom and timeframe.

* ``pine.mark_yesterday`` — the script that draws yesterday's high and low.
* ``pine.mark_trade`` — the script that draws entry, stop and target of a trade idea with its CRV.

Both put the script on the clipboard (a proposal, never an order). Prices are ``sensitive``: the spoken answer
never contains them. Registered as ``clipboard.write``, because that is all they do.
shortcut: Noah pastes into the Pine editor himself, upgrade to a ``pc.do`` routine once one exists for it.
"""

from __future__ import annotations

from collections.abc import Callable

from ace_core.trading import TradingError
from ace_kernel.tools import ToolRegistry

from .. import keys
from . import Spoken, ToolEnv
from .clipboard import _CONTROL, write_text
from .trading import _price

MAX_REASON = 150
MIN_CRV = 1.5
PASTE = "Im Pine-Editor: Strg+A, Strg+V, Strg+S."

VORTAG = """//@version=5
// Von Ace erzeugt am {stamp}
// Zeichnet Hoch und Tief des VORTAGES als waagerechte Linien.
indicator("Ace — Vortag", overlay = true)

// [1] ist die abgeschlossene Vortageskerze. lookahead_on ist hier korrekt und
// nicht geschummelt: der Wert von gestern steht heute wirklich schon fest.
[vh, vt] = request.security(syminfo.tickerid, "D", [high[1], low[1]],
                            lookahead = barmerge.lookahead_on)

plot(vh, "Vortageshoch", color = color.new(#ef5350, 0), linewidth = 2,
     style = plot.style_linebr)
plot(vt, "Vortagestief",  color = color.new(#26a69a, 0), linewidth = 2,
     style = plot.style_linebr)

// Beschriftung nur an der letzten Kerze, sonst klebt an jeder ein Label.
// Das alte Label geht vorher weg: live ist jede neue Kerze wieder die letzte.
var label oben = na
var label unten = na
if barstate.islast
    label.delete(oben)
    label.delete(unten)
    oben := label.new(bar_index + 6, vh, "Vortageshoch  " + str.tostring(vh, format.mintick),
                      color = color.new(#ef5350, 85), textcolor = #ef5350,
                      style = label.style_label_left, size = size.small)
    unten := label.new(bar_index + 6, vt, "Vortagestief  " + str.tostring(vt, format.mintick),
                       color = color.new(#26a69a, 85), textcolor = #26a69a,
                       style = label.style_label_left, size = size.small)
"""

TRADE = """//@version=5
// Von Ace erzeugt am {stamp}
// {reason}
//
// VORSCHLAG, kein Auftrag. Pruefen, dann selbst entscheiden.
indicator("Ace — Trade-Idee", overlay = true)

einstieg = input.float({entry}, "Einstieg")
stop     = input.float({stop}, "Stop")
ziel     = input.float({target}, "Ziel")

risiko  = math.abs(einstieg - stop)
chance  = math.abs(ziel - einstieg)
crv     = risiko > 0 ? chance / risiko : 0

e = hline(einstieg, "Einstieg", color = #2962ff, linewidth = 2)
s = hline(stop,     "Stop",     color = #ef5350, linewidth = 2,
          linestyle = hline.style_dashed)
z = hline(ziel,     "Ziel",     color = #26a69a, linewidth = 2,
          linestyle = hline.style_dashed)

// Flaechen machen auf einen Blick klar, wo Risiko und wo Chance liegt.
fill(e, s, color = color.new(#ef5350, 90), title = "Risiko")
fill(e, z, color = color.new(#26a69a, 90), title = "Chance")

var label info = na
if barstate.islast
    label.delete(info)
    info := label.new(bar_index + 8, einstieg,
                      "{side}   CRV " + str.tostring(crv, "#.##") +
                      "\\nRisiko " + str.tostring(risiko, format.mintick),
                      color = color.new(#2962ff, 80), textcolor = #d1d4dc,
                      style = label.style_label_left, size = size.normal)
"""


def register(registry: ToolRegistry, env: ToolEnv, *, writer: Callable[[str], None] = write_text) -> None:
    def stamp() -> str:
        return env.clock().strftime("%d.%m.%Y %H:%M")

    @registry.tool(domain="clipboard", operation="write", mutating=True, name="pine.mark_yesterday")
    def mark_yesterday() -> str:
        """Legt ein Pine-Skript für TradingView in die Zwischenablage: gestriges Hoch und Tief als Linien."""
        env.killswitch.ensure_allowed()
        writer(VORTAG.format(stamp=stamp()))
        return Spoken(f"Das Skript für Vortageshoch und -tief liegt in der Zwischenablage. {PASTE}")

    @registry.tool(domain="clipboard", operation="write", mutating=True, name="pine.mark_trade",
                   data_class_out="sensitive")  # fmt: skip
    def mark_trade(entry: str, stop: str, target: str, reason: str = "", side: str = "") -> str:
        """Legt ein Pine-Skript für TradingView in die Zwischenablage: Einstieg, Stop, Ziel und CRV einer
        Trade-Idee (nur ein Vorschlag, kein Auftrag; CRV mindestens 1,5; side long/short, wenn genannt)."""
        price_in, price_stop, price_out = (
            _price(entry, "Einstieg"),
            _price(stop, "Stop"),
            _price(target, "Ziel"),
        )
        if price_in in (price_stop, price_out):
            raise TradingError("Stop und Ziel müssen vom Einstieg abweichen.")
        long = price_out > price_in
        # a stop on the wrong side is nearly always a slip of the tongue, not a plan
        if (price_stop > price_in) == long:
            raise TradingError("Der Stop liegt auf der falschen Seite des Einstiegs.")
        name = "long" if long else "short"
        if side.strip().lower() not in ("", name):
            raise TradingError(f"Die Preise ergeben {name.capitalize()}, nicht {side.strip()}.")
        if abs(price_out - price_in) / abs(price_in - price_stop) < MIN_CRV:
            raise TradingError("Das CRV liegt unter 1,5 — das zeichne ich nicht ein.")
        env.killswitch.ensure_allowed()
        # one line: it lands in a Pine comment, split() also ends at \x85 and
        reason_line = " ".join(keys.redact(_CONTROL.sub("", str(reason or ""))).split())[:MAX_REASON]
        writer(TRADE.format(
            stamp=stamp(), reason=reason_line or "ohne Begruendung", entry=format(price_in, "f"),
            stop=format(price_stop, "f"), target=format(price_out, "f"), side=name.upper(),
        ))  # fmt: skip
        return Spoken(f"{name.capitalize()}-Idee liegt in der Zwischenablage. {PASTE}")
