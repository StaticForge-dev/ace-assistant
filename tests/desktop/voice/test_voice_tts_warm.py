"""Warming the premium voice at start-up."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from ace_desktop.voice.tts import WARM_UP_TEXT, OnlineVoice, warm_voice


def voice(stream) -> OnlineVoice:  # noqa: ANN001
    return OnlineVoice("elevenlabs", stream, 24_000, 5.0)


def test_one_public_word_and_true_when_audio_comes() -> None:
    asked: list[str] = []

    async def stream(text: str) -> AsyncIterator[bytes]:
        asked.append(text)
        yield b"\x00\x00"

    assert asyncio.run(warm_voice(voice(stream))) is True
    assert asked == [WARM_UP_TEXT]


def test_a_refused_or_missing_voice_never_raises() -> None:
    async def refused(text: str) -> AsyncIterator[bytes]:
        raise RuntimeError("401")
        yield b""  # pragma: no cover

    assert asyncio.run(warm_voice(voice(refused))) is False
    assert asyncio.run(warm_voice(None)) is False


def test_privat_modus_is_asked_right_before_the_request() -> None:
    asked: list[str] = []

    async def stream(text: str) -> AsyncIterator[bytes]:
        asked.append(text)
        yield b"\x00\x00"

    assert asyncio.run(warm_voice(voice(stream), allowed=lambda: False)) is False
    assert asked == []


def test_the_stream_is_closed_before_warm_voice_returns() -> None:
    closed: list[bool] = []

    async def stream(text: str) -> AsyncIterator[bytes]:
        try:
            yield b"\x00\x00"
            yield b"\x00\x00"
        finally:
            closed.append(True)

    assert asyncio.run(warm_voice(voice(stream))) is True
    assert closed == [True]


def test_times_and_percent_are_spoken_as_words() -> None:
    from ace_desktop.voice.tts import german_words, speakable

    assert german_words(34) == "vierunddreißig"
    assert german_words(21) == "einundzwanzig"
    assert german_words(30) == "dreißig"
    assert speakable("Es ist 21:34 Uhr.") == "Es ist einundzwanzig Uhr vierunddreißig."
    assert speakable("Termin um 14:00.") == "Termin um vierzehn Uhr."
    assert speakable("um 1:05 Uhr") == "um ein Uhr fünf"
    assert speakable("0,4 % statt 0,3%") == "null Komma vier Prozent statt null Komma drei Prozent"
    assert speakable("Kein Termin.") == "Kein Termin."
    assert speakable("0,4  %") == "null Komma vier Prozent"
    with pytest.raises(ValueError):
        german_words(100)


def test_years_and_dates_are_spoken_as_words() -> None:
    """Noah 2026-10-01: the year in "3. Oktober 2026" came out mumbled — digits are the problem."""
    from ace_desktop.voice.tts import german_words, speakable, year_words

    assert german_words(61) == "einundsechzig"
    assert german_words(99) == "neunundneunzig"
    assert german_words(70) == "siebzig"
    assert year_words(2026) == "zweitausendsechsundzwanzig"
    assert year_words(2000) == "zweitausend"
    assert year_words(2010) == "zweitausendzehn"
    assert year_words(1998) == "neunzehnhundertachtundneunzig"
    assert year_words(1900) == "neunzehnhundert"
    with pytest.raises(ValueError):
        year_words(2100)

    assert (
        speakable("Heute ist Samstag, 3. Oktober 2026, 00:15 Uhr.")
        == "Heute ist Samstag, 3. Oktober zweitausendsechsundzwanzig, null Uhr fünfzehn."
    )
    assert speakable("Stand 01.10.2026.") == "Stand 1. Oktober zweitausendsechsundzwanzig."
    assert speakable("am 2026-10-03") == "am 3. Oktober zweitausendsechsundzwanzig"
    assert speakable("seit 1998") == "seit neunzehnhundertachtundneunzig"
    assert speakable("2026,5 Punkte") == "zweitausend sechsundzwanzig Komma fünf Punkte"
    assert speakable("Kurs 120260") == "Kurs hundertzwanzigtausend zweihundert sechzig"
    assert speakable("1.2026 Stück") == "1.2026 Stück"
    assert speakable("Version 2026.1") == "Version 2026.1"
    assert speakable("Jahr 2150") == "Jahr zweitausend hundert fünfzig"
    # an impossible date is not guessed at: it stays digits
    assert speakable("45.13.2026") == "45.13.2026"
    assert speakable("31.02.2026") == "31.02.2026"
    assert speakable("2025-02-29") == "2025-02-29"
    assert speakable("29.02.2028") == "29. Februar zweitausendachtundzwanzig"
    assert speakable("Hexzahl 0x2026") == "Hexzahl 0x2026"
    assert speakable("1e2026") == "1e2026"
    assert speakable("die 2020er") == "die 2020er"
    assert speakable("1999-2001") == "neunzehnhundertneunundneunzig-zweitausendeins"
