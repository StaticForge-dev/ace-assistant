"""Spelled names."""

from __future__ import annotations

import pytest
from ace_desktop.voice import assets
from ace_desktop.voice.spelling import join_spelled


@pytest.mark.parametrize(
    ("heard", "meant"),
    [
        ("Set, A, R, B, E, X.", "Zarbex."),
        ("Zett A R B E X bitte", "Zarbex bitte"),
        ("Öffne den Stream von Zett, A, R, Be, E, Ix", "Öffne den Stream von Zarbex"),
        ("Schreib K, A, I, mit Ka am Anfang", "Schreib Kai, mit Ka am Anfang"),
        # Codex r1: an everyday word at the edge is the sentence going on, never a letter
        ("Der Name ist A, B, C, er streamt auf Twitch.", "Der Name ist Abc, er streamt auf Twitch."),
        ("Es Z, A, R, B, E, X", "Es Zarbex"),
    ],
)
def test_a_spelled_name_becomes_one_word(heard: str, meant: str) -> None:
    assert join_spelled(heard) == meant


@pytest.mark.parametrize(
    "sentence",
    [
        "Er, es und ich.",  # letter names, but no bare letters: ordinary words
        "Ich will A, B und C.",  # interrupted by „und“: only two in a row
        "Nimm Plan A oder B.",
        "Das ist ein T-Shirt.",
        "Es ist so, er hat es.",
        "Mein Code ist E, 1, 5",  # digits are not letters
    ],
)
def test_ordinary_sentences_stay_as_they_are(sentence: str) -> None:
    assert join_spelled(sentence) == sentence


def test_the_streamer_is_a_hint_word_for_both_recognisers() -> None:
    assert "Zarbex" in assets.STT_HOTWORDS
    assert "Backtest" in assets.STT_HOTWORDS


def test_the_sechs_sieben_account_is_fixed_only_after_an_account_word() -> None:
    """Live 18.12.: „auf 6.0, 7.0“ was read as 06:00 / 07:00 o'clock — it is the account 6demoboy7."""
    from ace_desktop.voice.spelling import join_spelled

    assert join_spelled("Schick sie als Entwurf auf 6.0, 7.0.") == "Schick sie als Entwurf auf 6demoboy7."
    assert join_spelled("Bitte auf TikTok 6:7") == "Bitte auf TikTok 6demoboy7"
    assert join_spelled("auf das Konto sechs sieben") == "auf das Konto 6demoboy7"
    assert join_spelled("Es steht 6:7 für die Heimmannschaft") == "Es steht 6:7 für die Heimmannschaft"
    assert join_spelled("Verschiebe den Termin auf 6.7.2027.") == "Verschiebe den Termin auf 6.7.2027."
