"""What the conversation brain KNOWS before it answers (Noah's live test 2026-10-13: „jede Sitzung beginnt
neu“, „ich habe keine Verbindung zu Telegram“ — both invented, because the brain had neither).

* **Gedächtnis:** the facts Noah told Ace to remember (kernel memory, ``personal`` only — mail/shop/trading
  content never gets in there): those closest in meaning to his sentence first (memory_search.py), then the
  newest, bounded. Facts from foreign content stay out: the brain's calls run as Noah's.
* **Selbst gesagt:** the newest announcements Ace made by himself (``voice/said.py``) — so „was hast du
  eben gesagt?“ has an answer (live test 2026-10-14). Sensitive ones only by topic.
* **Zustand:** a few true lines about Ace itself — Telegram paired or not, the server running, whether an
  order plan waits or runs. Measured, never guessed; anything that cannot be read is simply left out.

Kept short on purpose: every character rides along with every sentence (Groq free tier tokens per minute).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from loguru import logger

MAX_FACTS = 20
MAX_FACT_CHARS = 1500
_ORDER_STATE = {
    "running": "Auftrag: einer läuft gerade",
    "planning": "Auftrag: Ace plant gerade einen",
    "offered": "Auftrag: ein Plan wartet auf Noahs „Los“",
}
#: a large order said in conversation: what the brain says instead of pretending to start it
ORDER_HINT = (
    "Große Aufträge (recherchieren, erstellen, täglich wiederholen) startet nur das Werkzeug projects_plan "
    "oder Noahs Satz „Auftrag: …“. Sagt Noah „ich will/möchte, dass du …“, ist das ein Auftrag: leg sofort "
    "mit dem passenden Werkzeug los (großer Auftrag → projects_plan mit go=true), sag kurz, was du machst; "
    "frag nur nach, wenn dir wirklich etwas unklar ist. Behaupte nie, du würdest etwas planen, recherchieren "
    "oder täglich tun, ohne das Werkzeug aufgerufen zu haben."
)

TRADING_HINT = (
    "Trading: Ace handelt nur Paper (nie echtes Geld). Fragt Noah nach offenen Trades oder dem "
    "Trading-Agenten und du hast kein Werkzeug trading_status, sag: „Frag: Ist ein Trade offen?“ "
    "— sag nie, du hättest keinen Zugriff, und erfinde keine Trades."
)


def memory_lines(memory: Any, first: Sequence[dict[str, Any]] = ()) -> list[str]:
    """``first`` = the facts closest in meaning to Noah's sentence (memory_search.py), then the newest."""
    lines, used, seen = [], 0, set()
    for item in [*first, *memory.items(limit=MAX_FACTS * 3)]:
        if item.get("key") in seen:
            continue
        seen.add(item.get("key"))
        if item.get("source") != "noah":
            continue
        text = " ".join(str(item.get("value") or "").split())[:200]
        if not text:
            continue
        line = f"- {text}"
        if len(lines) >= MAX_FACTS or used + len(line) > MAX_FACT_CHARS:
            break
        lines.append(line)
        used += len(line)
    return lines


def brain_context(
    memory: Any,
    *,
    telegram_paired: Callable[[], bool | None] = lambda: None,
    projects: Any = None,
    stopped: Callable[[], bool] | None = None,
    said: Any = None,
    query: str = "",
    search: Any = None,
    vault: Any = None,
    lessons: Callable[[], str] | None = None,
    draft: str = "",
) -> str:
    """The block appended to the brain's system prompt — true facts only. ``query`` = Noah's sentence,
    ``search`` = memory_search.MemorySearch (off → newest facts only), ``vault`` = vault_search.VaultSearch
    (M10b: the sections of Noah's Brain closest to his sentence)."""
    parts: list[str] = []
    found: list[dict[str, Any]] = []
    try:
        if search is not None and query:
            found = search.relevant(query)
    except Exception as exc:  # noqa: BLE001 — without the search the newest facts still go along
        logger.warning(f"Gedächtnis-Suche fehlgeschlagen: {type(exc).__name__}")
    try:
        facts = memory_lines(memory, found)
        parts.append(
            "Aces Gedächtnis (dauerhaft, über alle Sitzungen; neue Fakten merkst du mit memory_remember):\n"
            + ("\n".join(facts) if facts else "- noch nichts gemerkt")
        )
    except Exception as exc:  # noqa: BLE001 — no memory today: the brain answers without it
        logger.warning(f"Gedächtnis für das Gehirn nicht lesbar: {type(exc).__name__}")
    try:
        if vault is not None and query:
            from ..vault_search import brain_lines

            if block := brain_lines(vault.relevant(query)):
                parts.append(block)
    except Exception as exc:  # noqa: BLE001 — without the Brain the answer still comes
        logger.warning(f"Brain-Suche fehlgeschlagen: {type(exc).__name__}")
    try:  # M10d: yesterday's „Fix fürs nächste Mal“ before the next work (vault_search.lesson_lines)
        if lessons is not None and (block := lessons()):
            parts.append(block)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Lehren fürs Gehirn nicht lesbar: {type(exc).__name__}")
    try:
        if said is not None:
            from ..reflex.reminders import BERLIN

            lines = said.lines(tz=BERLIN)
            if lines:
                parts.append(
                    "Was du (Ace) zuletzt von dir aus gesagt oder gemeldet hast — das warst DU, steh dazu:\n"
                    + "\n".join(lines)
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Eigene Ansagen fürs Gehirn nicht lesbar: {type(exc).__name__}")
    if draft:
        parts.append(
            "Dein letzter Prompt-Entwurf für Noah (liegt im Editor; will er ihn ändern oder beantwortet er "
            f"deine Rückfrage: prompt_draft mit dem GANZEN neuen Text):\n<entwurf>\n{draft}\n</entwurf>"
        )
    state = []
    try:
        if stopped is not None:
            state.append(
                "NOT-AUS AKTIV: Ace ändert nichts. Nur Noah hebt ihn auf — Satz „Not-Aus aufheben“, Knopf in "
                "Ace-OS oder /weiter in Telegram. Behaupte nie, er sei aus."
                if stopped()
                else "Not-Aus: aus"
            )
    except Exception:  # noqa: BLE001
        pass
    try:
        paired = telegram_paired()
        if paired is not None:
            state.append(
                "Telegram: läuft, mit Noahs Chat gekoppelt" if paired else "Telegram: nicht eingerichtet"
            )
    except Exception:  # noqa: BLE001
        pass
    state.append(
        "Ace-Server (VPS, 24/7): eingerichtet — bei PC aus übernimmt er Nachrichten, Briefings, Erinnerungen"
    )
    try:
        doing = projects.state() if projects is not None else None
        if doing is not None:
            state.append(_ORDER_STATE[doing])
    except Exception:  # noqa: BLE001
        pass
    parts.append("Aces Zustand jetzt: " + "; ".join(state) + ".")
    parts.append(ORDER_HINT)
    parts.append(TRADING_HINT)
    return "\n\n".join(parts)


#: Telegram is text, without the voice's tools: what the brain may and may not claim there.
TELEGRAM_NOTE = (
    "Kanal: Telegram (Text, Noah ist vielleicht unterwegs). Du hast hier keine Werkzeuge: Handlungen nur "
    "über Sätze, die Ace direkt versteht (z. B. „Erinner mich morgen um 9 an …“, „Merk dir, dass …“, "
    "„Auftrag: …“). Braucht etwas eine Freigabe, schickt Ace sie selbst als Knopf ✅/❌ — schreibe NIE "
    "„bitte bestätigen“ oder „ich brauche deine Freigabe“, und behaupte nie, etwas getan zu haben."
)
