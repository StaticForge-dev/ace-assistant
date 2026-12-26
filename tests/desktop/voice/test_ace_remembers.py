"""Live test 2026-10-14: Ace announced „in 60 Minuten laut Forex Factory …“, then did not know he had said it;
„Ist ein Trade offen?“ got „kein Zugriff“. Now his own announcements are remembered (across restarts), reflex
turns join the conversation, and a trading question is answered — spoken, never handed to a free model."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import assistant
from ace_desktop.reflex import match
from ace_desktop.tools import Spoken
from ace_desktop.trading_view import status_text
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice import brain_tools
from ace_desktop.voice.context import brain_context
from ace_desktop.voice.said import SaidLog, recording
from ace_kernel.db import Database
from pipecat.frames.frames import LLMTextFrame, TTSSpeakFrame


class Now:
    def __init__(self) -> None:
        self.at = datetime(2026, 10, 14, 11, 30, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.at


# --- the said log ------------------------------------------------------------------------------------------


def test_an_announcement_is_stored_once_across_its_channels(tmp_path: Path) -> None:
    now = Now()
    said = SaidLog(Database(tmp_path / "d.db"), clock=now)
    assert said.add("In 60 Minuten US-CPI.", topic="makro")
    assert not said.add("In 60 Minuten US-CPI.", topic="makro")  # HUD + Telegram: same words
    now.at += timedelta(minutes=5)
    assert said.add("In 60 Minuten US-CPI.", topic="makro")  # a real repeat later counts
    assert len(said.recent()) == 2


def test_it_survives_a_restart(tmp_path: Path) -> None:
    SaidLog(Database(tmp_path / "d.db"), clock=Now()).add("Erinnerung: Gym um 18 Uhr.")
    again = SaidLog(Database(tmp_path / "d.db"), clock=Now())
    assert again.lines(tz=UTC) == ["- 11:30 Erinnerung: Gym um 18 Uhr."]


def test_a_sensitive_announcement_reaches_the_brain_only_by_topic(tmp_path: Path) -> None:
    said = SaidLog(Database(tmp_path / "d.db"), clock=Now())
    said.add("Paper-Long BTC eröffnet bei 62.100", topic="trading", data_class="sensitive")
    (line,) = said.lines(tz=UTC)
    assert "Trading-Meldung" in line and "62" not in line and "BTC" not in line


def test_the_channel_records_then_sends_and_keeps_its_name(tmp_path: Path) -> None:
    said = SaidLog(Database(tmp_path / "d.db"), clock=Now())
    sent: list[str] = []

    async def telegram(text: str) -> bool:
        sent.append(text)
        return True

    telegram.__name__ = "Telegram"
    channel = recording(telegram, said, topic="erinnerung", data_class="personal")
    assert channel.__name__ == "Telegram"
    assert asyncio.run(channel("Gym!")) is True and sent == ["Gym!"]
    assert said.recent()[0]["text"] == "Gym!"


def test_the_brain_sees_what_ace_said(tmp_path: Path) -> None:
    class Memory:
        def items(self, limit: int) -> list[dict[str, Any]]:
            return []

    said = SaidLog(Database(tmp_path / "d.db"))
    said.add("In 60 Minuten, um 14:30, laut Forex Factory: US-CPI.", topic="makro")
    block = brain_context(Memory(), said=said)
    assert "laut Forex Factory: US-CPI" in block and "das warst DU" in block
    assert "nie, du hättest keinen Zugriff" in block


# --- the conversation ------------------------------------------------------------------------------------


def _brain(tmp_path: Path, llm: Any = None) -> tuple[Any, Any, list[str]]:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path, evidence_key=lambda: bytes(32))  # test key

    @kernel.registry.tool(domain="trading", operation="read", mutating=False, data_class_out="sensitive")
    def status() -> str:
        """Sagt, ob ein Trade offen ist."""
        return Spoken("Ein Paper-Trade ist offen: Long BTC seit 13:05 Uhr.")

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel,
        llm_stream=llm,
        on_sleep=on_sleep,
        tools=lambda text: brain_tools.select(text, kernel.registry),
    )
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame | LLMTextFrame):  # LLMTextFrame: the model's own words
            said.append(frame.text)

    brain.push_frame = capture
    return kernel, brain, said


def _run(brain: Any, *sentences: str) -> None:
    async def scenario() -> None:
        for sentence in sentences:
            await brain._on_transcript(sentence)
            if brain._task is not None:
                await brain._task
            await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())


def test_a_reflex_turn_joins_the_conversation(tmp_path: Path) -> None:
    _, brain, said = _brain(tmp_path)
    _run(brain, "Wie spät ist es?")
    assert brain._history[-2] == {"role": "user", "content": "Wie spät ist es?"}
    assert brain._history[-1]["content"] == said[-1]


def test_a_password_sentence_never_joins_the_conversation(tmp_path: Path) -> None:
    _, brain, _ = _brain(tmp_path)
    _run(brain, "Merk dir mein Passwort ist Hund123")
    assert all("Hund123" not in m["content"] for m in brain._history)


def test_a_trading_reflex_is_spoken_but_kept_out_of_the_history(tmp_path: Path) -> None:
    _, brain, said = _brain(tmp_path)
    _run(brain, "Ist ein Trade offen?")
    assert said[-1].startswith("Ein Paper-Trade ist offen")
    _names_the_tool_but_never_the_result(brain._history[-1]["content"])


def _names_the_tool_but_never_the_result(kept: str) -> None:
    """Live 24.11.: after the bare placeholder the brain told Noah „das war nur ein Platzhalter, ich hab den
    Stand nicht abgerufen“ — the history now says WHICH tool really ran, never a word of its result."""
    assert kept.startswith("(Ich habe eben echt trading.") and "nie sagen, es sei nichts abgerufen" in kept
    assert "Paper-Trade" not in kept and "BTC" not in kept and "Long" not in kept


def test_a_failed_or_unknown_business_tool_is_never_called_fetched() -> None:
    class Registry:
        def get(self, name: str) -> Any:
            return object() if name == "trading.status" else None

    assert brain_mod._business_placeholder([], Registry()) == brain_mod.SENSITIVE_ANSWER
    assert brain_mod._business_placeholder(["made.up"], Registry()) == brain_mod.SENSITIVE_ANSWER
    assert "trading.status" in brain_mod._business_placeholder(["trading.status"] * 2, Registry())


def test_the_brains_trading_call_goes_back_only_as_sensitive_and_is_spoken_if_silent(tmp_path: Path) -> None:
    """Noah 25.11. („egal wie ich frage, immer die gleichen Sätze“): the status goes back to the model so it
    answers the question — only marked ``sensitive`` (the router: subscription Claude only, never a free
    model). A model that stays silent (here: wants another tool) still leaves Noah the status."""
    seen: list[tuple[list[dict[str, Any]], Any]] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **kw: Any) -> AsyncIterator[Any]:
        seen.append((list(messages), kw.get("data_class")))
        call = brain_tools.ToolCall("c0", "trading_status", json.dumps({}))
        yield brain_tools.ToolCalls((call,))

    _, brain, said = _brain(tmp_path, llm)
    _run(brain, "Mach mal einen Blick aufs Trading")
    assert len(seen) == 2 and seen[0][1] is None and seen[1][1] == "sensitive"
    assert "Long BTC" in str(seen[1][0][-1]["content"])
    assert said[-1].startswith("Ein Paper-Trade ist offen")
    _names_the_tool_but_never_the_result(brain._history[-1]["content"])


def test_sensitive_context_never_reaches_the_api_brain_without_privat_modus(tmp_path: Path) -> None:
    """6.14: Privat-Modus OFF — a trading result (``sensitive``) travels only marked sensitive (the router:
    subscription Claude only, PLAN §7), and the next sentence's history holds none of it."""
    seen: list[tuple[list[dict[str, Any]], bool, Any]] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **kw: Any) -> AsyncIterator[Any]:
        seen.append((list(messages), private, kw.get("data_class")))
        if len(seen) == 1:
            yield brain_tools.ToolCalls((brain_tools.ToolCall("c0", "trading_status", "{}"),))
        elif len(seen) == 2:
            yield "Ein Long auf BTC läuft."
        else:
            yield "Gern."

    _, brain, said = _brain(tmp_path, llm)
    _run(brain, "Mach mal einen Blick aufs Trading", "Und was hältst du davon?")
    assert len(seen) == 3 and not any(private for _, private, _ in seen)
    assert "Ein Long auf BTC läuft." in "".join(said)
    for messages, _, data_class in seen:  # the numbers only ever travel marked sensitive
        assert data_class == "sensitive" or all("BTC" not in str(m.get("content")) for m in messages)
    assert seen[2][2] is None  # the next sentence: no trading result in its history


# --- trading status --------------------------------------------------------------------------------------


class Trade:
    def __init__(self, symbol: str, side: str) -> None:
        self.symbol, self.side, self.opened_at = symbol, side, "2026-10-14T11:05:00Z"
        self.entry, self.stop = Decimal("62100.5"), Decimal("61500")


class Desk:
    def __init__(self, trades: list[Trade]) -> None:
        self.trades = trades

    def open_trades(self) -> list[Trade]:
        return self.trades


class Scanner:
    def spoken(self) -> str:
        return "Mein Scanner beobachtet nur: kein Setup hat den Backtest bestanden."


def test_no_trade_open_is_said_plainly() -> None:
    text = status_text(Desk([]), Scanner(), tz=UTC)
    assert (
        text.startswith("Gerade ist kein Trade offen.") and "nur Paper" in text and "beobachtet nur" in text
    )
    assert "Trading-Fenster" in text


def test_how_is_trading_says_the_paper_balance() -> None:
    """Noah 21.11.: „wie läuft's mit dem Trading?“ → „von 70.000 auf 60.000 runter“ (simulated money)."""
    from decimal import Decimal as D
    from types import SimpleNamespace

    def desk(equity: str, trades: int) -> Any:
        return SimpleNamespace(
            open_trades=lambda: [], equity=lambda: D(equity), score=lambda: {"trades": trades},
            _config=lambda: SimpleNamespace(paper_start=D("70000")),
        )  # fmt: skip

    down = status_text(desk("60000", 12), None, tz=UTC)
    assert (
        "Das Paper-Konto steht bei 60.000 Dollar, Start 70.000 Dollar: 10.000 Dollar im Minus, 14,3 Prozent"
        in down
    )
    assert "12 Trades abgeschlossen." in down
    up = status_text(desk("130000", 40), None, tz=UTC)
    assert "130.000 Dollar" in up and "60.000 Dollar im Plus, 85,7 Prozent" in up
    start = status_text(desk("70000", 0), None, tz=UTC)
    assert "genau beim Start, noch kein Trade abgeschlossen." in start
    assert "1 Trade abgeschlossen." in status_text(desk("69000", 1), None, tz=UTC)


def test_the_arena_account_says_plus_or_minus() -> None:
    """Live 24.11.: Noah asked „Plus oder Minus?“ — the arena line gave only its balance."""
    from decimal import Decimal as D
    from types import SimpleNamespace

    from ace_desktop.trading_view import account_sentence

    def desk(equity: str, trades: int, **extra: Any) -> Any:
        return SimpleNamespace(
            open_trades=lambda: [], equity=lambda: D(equity), score=lambda: {"trades": trades},
            _config=lambda: SimpleNamespace(paper_start=D("70000")), **extra,
        )  # fmt: skip

    said = account_sentence(desk("70000", 0, arena=SimpleNamespace(desk=desk("69294", 1))))
    assert (
        "Claudes Arena-Konto: 69.294 Dollar, 706 Dollar im Minus, 1,0 Prozent, 1 Trade abgeschlossen." in said
    )


def test_an_open_trade_is_named_without_any_price() -> None:
    text = status_text(Desk([Trade("BTC/USDT", "long")]), None, tz=UTC)
    assert "Ein Paper-Trade ist offen: Long BTC seit 14.10. 11:05 Uhr." in text
    assert "62" not in text and "615" not in text


@pytest.mark.parametrize(
    "sentence",
    ["Ist ein Trade offen?", "Hast du offene Trades?", "Was macht der Trading-Agent?",
     "Wie läuft das Trading?", "Trading-Status", "Wo finde ich die Trading Agent Logs?",
     "Ace, ist noch ein Paper-Trade offen?"],
)  # fmt: skip
def test_trading_questions_reach_the_status(sentence: str) -> None:
    assert match(sentence, assistant.load_targets()) == (assistant.reflex.ToolCall("trading.status", {}),)


@pytest.mark.parametrize(
    "sentence",
    ["Was hast du mir eben zu Forex Factory gesagt?", "Was meintest du mit CPI?", "Wiederhol das bitte"],
)
def test_questions_about_aces_own_words_go_to_the_brain(sentence: str) -> None:
    """Live check 2026-10-14: „Was hast du eben zu Forex Factory gesagt?“ opened the calendar instead."""
    assert match(sentence, assistant.load_targets()) is None


@pytest.mark.parametrize(
    "sentence",
    ["Kannst du mir sagen, wie es bei den Trades aussieht?", "Wie sieht es mit meinen Positionen aus?",
     "Kannst du mal nachschauen, was der Trader gerade macht?"],
)  # fmt: skip
def test_any_trading_question_gets_the_status_without_the_brain(sentence: str) -> None:
    """Live check 2026-10-14: the free brain told Noah what to ask instead of looking."""
    assert match(sentence, assistant.load_targets()) == (assistant.reflex.ToolCall("trading.status", {}),)


def test_tradingview_is_not_trading() -> None:
    assert match("Wie läuft TradingView?", assistant.load_targets()) != (
        assistant.reflex.ToolCall("trading.status", {}),
    )


def test_the_models_english_planning_is_never_spoken() -> None:
    """Live check 2026-10-14: gpt-oss wrote „User wants to know … Provide that.“ into the answer."""
    meta = brain_mod.MetaFilter()
    out: list[str] = []
    for piece in ["Ich habe gesagt, dass es 21 Uhr ", "45 ist.User wants to know what I just said. ",
                  "Provide that.Ich sagte: „Es ist 21.45 Uhr.“"]:  # fmt: skip
        out += meta.feed(piece)
    out += meta.flush()
    assert out == ["Ich habe gesagt, dass es 21 Uhr 45 ist.", "Ich sagte: „Es ist 21.45 Uhr.“"]


def test_one_of_noahs_secret_values_never_joins_the_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 2026-10-14: the heuristic alone misses a plain-looking secret from the credential store."""
    monkeypatch.setattr(brain_mod.keys, "secret_values", lambda: ["blauerhund42"])
    _, brain, _ = _brain(tmp_path)
    _run(brain, "Telegram-Nachricht: blauerhund42")
    assert all("blauerhund42" not in str(m["content"]) for m in brain._history)


def test_an_english_answer_noah_asked_for_is_still_spoken() -> None:
    """Codex round 3: a translation („I will call tomorrow.“) must not be filtered away."""
    meta = brain_mod.MetaFilter()
    assert meta.feed("I will call tomorrow.") + meta.flush() == ["I will call tomorrow."]


def test_an_english_aside_in_a_german_answer_is_dropped() -> None:
    """Live check 2026-10-14: „… auf YouTube führen? That way you profit from both.“"""
    meta = brain_mod.MetaFilter()
    out = meta.feed("Vielleicht ein Mix aus beidem? That way you profit from both. Und Sie?")
    out += meta.flush()
    assert out == ["Vielleicht ein Mix aus beidem?", " Und Sie?"]


@pytest.mark.parametrize(
    "sentence",
    ["Bist du dir sicher, dass kein Trade abgeschlossen wurde?", "Warum hast du noch nicht getradet?",
     "Wann fängst du an zu traden?", "Wie läuft es bei der Claude Arena mit den Trades?",
     "Was ist bei der Cloud Arena mit dem Traden?", "Wie viele Trades hast du verloren?"],
)  # fmt: skip
def test_noah_25_11_a_specific_trading_question_goes_to_the_brain_with_the_status(sentence: str) -> None:
    """Noah 25.11.: „egal wie ich meine Trading-Frage formuliere, er sagt immer die gleichen Sätze“ — no
    reflex: the brain gets the status as data and answers the question itself."""
    from types import SimpleNamespace

    assert match(sentence, assistant.load_targets()) is None

    class Registry:
        def get(self, name: str) -> Any:
            return SimpleNamespace(name=name, taint_source=None)

    offered = [s.name for s in brain_tools.select(sentence, Registry())]
    assert "trading.status" in offered and "trading.status" in brain_tools.READS


def test_noah_25_11_the_arena_comes_first_with_its_waiting_order_and_results() -> None:
    """17:35 Noah heard „kein Trade offen“ while the arena's BTC short waited, and nothing of its two lost
    trades. The arena first: positions (a waiting limit too), account, last results, last look."""
    from decimal import Decimal as D
    from types import SimpleNamespace

    def trade(symbol: str, side: str, state: str, opened: str, **more: Any) -> Any:
        return SimpleNamespace(symbol=symbol, side=side, state=state, opened_at=opened, **more)

    waiting = trade("BTC/USDT", "short", "pending", "2026-11-25T17:24:22Z")
    lost = [
        trade("BTC/USDT", "short", "closed", "2026-11-25T14:53:13Z", pnl=D("-950.4"),
              exit_reason="Stop", closed_at="2026-11-25T16:20:51Z"),
        trade("ETH/USDT", "short", "closed", "2026-11-25T14:53:15Z", pnl=D("-705"),
              exit_reason="Stop", closed_at="2026-11-25T15:01:00Z"),
    ]  # fmt: skip
    arena_desk = SimpleNamespace(
        open_trades=lambda: [waiting], recent=lambda n: [waiting, *lost], equity=lambda: D("68345"),
        _config=lambda: SimpleNamespace(paper_start=D("70000")),
    )  # fmt: skip
    look = (datetime(2026, 11, 25, 17, 19, tzinfo=UTC), "Anlass trump: BTC Limit gesetzt")
    lesson = {"symbol": "BTC/USDT", "next": "Short nicht direkt nach einer großen Abwärtskerze einsteigen."}
    arena = SimpleNamespace(desk=arena_desk, last_look=lambda: look, lessons=lambda n: [lesson][:n])
    desk = SimpleNamespace(
        open_trades=lambda: [], equity=lambda: D("70000"), score=lambda: {"trades": 0},
        _config=lambda: SimpleNamespace(paper_start=D("70000")), arena=arena,
    )  # fmt: skip
    text = status_text(desk, Scanner(), tz=UTC)
    assert text.startswith("Claudes Arena: Short BTC, Limit wartet seit")
    assert (
        "Arena-Konto: 68.345 Dollar, 1.655 Dollar im Minus, 2,4 Prozent, 2 Trades abgeschlossen"
        " — 0 gewonnen, 2 verloren." in text
    )
    assert "per Stop, 950 Dollar Minus" in text and "705 Dollar Minus" in text
    assert "Letzter Arena-Blick" in text and "Anlass trump: BTC Limit gesetzt" in text
    assert (
        "Lehre aus dem letzten Verlust BTC: Short nicht direkt nach einer großen Abwärtskerze einsteigen."
        in text
    )
    assert text.index("Claudes Arena") < text.index("Mein eigener Scanner hat gerade keinen Trade offen.")
    assert "Mein Scanner-Konto steht bei 70.000 Dollar" in text and "nur Paper" in text


def test_noah_25_11_freigabe_erteilt_without_a_question_is_never_met_with_silence(tmp_path: Path) -> None:
    """17:44 Noah said „Freigabe erteilt“ after the operator had stopped at strg+n — nothing waited for an
    approval, and Ace said nothing at all."""
    from ace_desktop.voice import consent

    _, brain, said = _brain(tmp_path)
    _run(brain, "Freigabe erteilt.")
    assert said[-1] == consent.NOTHING_TO_APPROVE
    assert consent.is_grant("Freigabe ist erteilt") and not consent.is_grant("Freigabe erteilt?")
    assert not consent.is_grant("Ja")


def test_a_long_lesson_is_cut_at_a_sentence_or_word_never_mid_word() -> None:
    from ace_desktop.trading_view import _short

    assert _short("Kurz und klar") == "Kurz und klar."
    two = "Erster Satz ist hier. " + "Zweiter " * 40
    assert _short(two, 60) == "Erster Satz ist hier."
    cut = _short("wort " * 80, 50)
    assert cut.endswith(" …") and "wor …" not in cut and len(cut) <= 52


def test_an_abbreviation_is_no_sentence_end() -> None:
    from ace_desktop.trading_view import _short

    text = (
        "Warten, bis eine Kerze unter der Zone (ca. 1680) schließt oder ein Signal (z. B. ein Docht) kommt "
        * 3
    )
    assert "(z." not in _short(text, 120)[-6:] and _short(text, 120).endswith(" …")


def test_one_endless_word_is_never_cut() -> None:
    from ace_desktop.trading_view import _short

    assert _short("A" * 300) == "…"


def test_codex_15_08_a_business_answer_marks_its_speech_sensitive_and_it_stays_so_a_while(
    tmp_path: Path,
) -> None:
    """The voice may speak business data only through a provider cleared for ``sensitive`` (ElevenLabs since
    Noah 27.11.), never Edge. The mark is set BEFORE the tool runs (its error text may hold the data too) and
    is sticky (Codex r1: audio of the answer may still wait in the voice's queue when the next one starts)."""
    _, brain, said = _brain(tmp_path)
    assert not brain.state.speaking_sensitive()
    _run(brain, "Wie spät ist es?")
    assert not brain.state.speaking_sensitive()  # a plain answer never marks anything
    _run(brain, "Ist ein Trade offen?")
    assert said[-1].startswith("Ein Paper-Trade ist offen") and brain.state.speaking_sensitive()
    _run(brain, "Wie spät ist es?")
    assert brain.state.speaking_sensitive()  # still: the trading audio may not be out yet
    import time

    brain.state.sensitive_until = time.monotonic() + 1  # nearly run out …
    _run(brain, "Wie spät ist es?")  # … but a sentence spoken meanwhile carries it on (Codex r2)
    assert brain.state.sensitive_until > time.monotonic() + 200
    brain.state.sensitive_until = 0.0  # five minutes of silence later
    assert not brain.state.speaking_sensitive()
    _run(brain, "Wie spät ist es?")
    assert not brain.state.speaking_sensitive()  # a plain sentence never starts a mark by itself


def test_codex_15_08_r3_a_business_result_after_a_slow_tool_is_still_marked(tmp_path: Path) -> None:
    """The tool took longer than the mark holds: when its result is handed to the voice it is marked again."""
    kernel, brain, said = _brain(tmp_path)
    import ace_desktop.assistant as assistant_mod

    original = assistant_mod.handle_text

    def slow(*args: Any, **kwargs: Any) -> Any:
        brain.state.sensitive_until = 0.0  # the mark ran out while the tool worked
        return original(*args, **kwargs)

    assistant_mod.handle_text = slow
    try:
        _run(brain, "Ist ein Trade offen?")
    finally:
        assistant_mod.handle_text = original
    assert said[-1].startswith("Ein Paper-Trade ist offen") and brain.state.speaking_sensitive()


def test_codex_15_08_r1_a_failing_business_tool_marks_its_error_text_sensitive(tmp_path: Path) -> None:
    kernel, brain, said = _brain(tmp_path)

    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("Kontostand 68.345 Dollar nicht lesbar")

    import ace_desktop.assistant as assistant_mod

    original = assistant_mod.handle_text
    assistant_mod.handle_text = broken
    try:
        _run(brain, "Ist ein Trade offen?")
    finally:
        assistant_mod.handle_text = original
    assert "schiefgegangen" in said[-1] and brain.state.speaking_sensitive()
