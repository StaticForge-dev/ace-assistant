"""Noah 2026-11-11: sleep sentences by their rough sense, not one fixed phrase."""

from __future__ import annotations

import pytest
from ace_desktop import reflex
from ace_desktop.voice.brain import _END


@pytest.mark.parametrize(
    "said",
    [
        "Schlaf ein.",
        "Schlaf wieder ein",
        "Ace, schlaf jetzt mal wieder ein!",
        "Geh wieder schlafen.",
        "Geh jetzt bitte schlafen",
        "Geh in den Schlafmodus",
        "Leg dich wieder schlafen",
        "Schlaf weiter",
        "Danke, das war's",
        "Gute Nacht, Ace",
        "Schlafe ein.",
        "Schlafe wieder ein",
        "Schlafein.",
        "Einschlafen.",
        "Ace, einschlafen!",
        "Okay, gute Nacht.",
        "Gute Nacht",
        "Schlafen.",
        "Schlafmodus",
        "Du kannst jetzt einschlafen.",
        "Du darfst wieder schlafen gehen",
        "Bitte einschlafen",
        "Einschlafen bitte",
    ],
)
def test_a_sleep_sentence_puts_ace_to_sleep(said: str) -> None:
    assert _END.search(reflex.normalize(said))


@pytest.mark.parametrize(
    "said",
    [
        "Ich schlaf wieder ein, mach leiser",
        "Ich habe 2 Stunden geschlafen",
        "Gib mir Tipps zum Einschlafen",
        "Geh auf die Seite über Schlafen",
        "Wie schläft man schnell ein?",
        "Ich schlaf jetzt ein.",
        "Ich schlafe gleich ein",
        "Sag meiner Mutter gute Nacht",
        "Kann ich nach dem Training schlafen?",
        "Was hilft beim Einschlafen?",
        "Ich bin müde und schlafe gleich ein",
        "Was meinst du mit du kannst jetzt einschlafen?",
        "Sag nicht schlafein",
    ],
)
def test_talk_about_sleep_is_no_order(said: str) -> None:
    assert not _END.search(reflex.normalize(said))


def test_noah_going_to_bed_puts_ace_to_sleep_too() -> None:
    """Deliberate (Codex 11.11.): „ich geh jetzt schlafen“ matched before — Noah leaves, Ace sleeps."""
    assert _END.search(reflex.normalize("Ich geh wieder schlafen"))
