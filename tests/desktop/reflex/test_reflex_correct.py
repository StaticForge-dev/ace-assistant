"""Transcript repair (port of Ace 1 ``audio/correct.py``)."""

from __future__ import annotations

import pytest
from ace_desktop.reflex import normalize, repair


def test_normalize_spells_out_umlauts_and_drops_punctuation() -> None:
    assert normalize("  Öffne YouTube, bitte!  ") == "oeffne youtube bitte"
    assert normalize("Lautstärke auf 30 %") == "lautstaerke auf 30"
    assert normalize("Größe") == "groesse"


@pytest.mark.parametrize(
    ("heard", "meant"),
    [
        ("Fnee YouTube", "oeffne youtube"),
        ("oefne you tube", "oeffne youtube"),
        ("öffne trading view", "oeffne tradingview"),
        ("öffne mal Obsidean", "oeffne obsidian"),
        ("oeffnetradingview", "oeffne tradingview"),  # glued verb
        ("oefnne reddit", "oeffne reddit"),  # fuzzy verb
        ("schtarte Spotifai", "starte spotify"),
    ],
)
def test_repair_fixes_known_mishearings(heard: str, meant: str) -> None:
    assert repair(heard) == meant


def test_glued_verb_needs_three_remaining_characters() -> None:
    assert repair("starten youtube") == "starte youtube"  # alias, not "starte" + "n"
    assert repair("zeigmir youtube") == "zeig mir youtube"


@pytest.mark.parametrize("stop", ["stopp", "Stop!", "Ace, stopp", "halt", "abbrechen", "sei still"])
def test_stop_words_are_never_corrected(stop: str) -> None:
    assert repair(stop) == normalize(stop)


def test_optional_known_targets() -> None:
    assert repair("öffne obsidiam", known={"obsidian", "youtube"}) == "oeffne obsidian"
    assert repair("öffne obsidiam") == "oeffne obsidiam"
