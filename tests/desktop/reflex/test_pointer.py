"""M2b: clicking, typing and screenshots by sentence — and never a guessed key."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_desktop import assistant
from ace_desktop.reflex import fastpath
from ace_desktop.reflex.pointer import parse

CONFIG = Path(__file__).resolve().parents[3] / "config"


@pytest.mark.parametrize(
    ("sentence", "what"),
    [
        ("Klick auf Speichern", "speichern"),
        ("Ace, klicke bitte auf den Anmelden-Knopf", "anmelden-knopf"),
        ("Klick auf Datei und Speichern unter", "datei und speichern unter"),
    ],
)
def test_clicks_keep_the_whole_target(sentence: str, what: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "input.click_on"
    assert call.args["what"].lower() == what


@pytest.mark.parametrize(
    ("sentence", "text"),
    [
        ("Tipp Hallo Welt", "Hallo Welt"),
        ("Tippe bitte mein Passwort ist nicht hier", "mein Passwort ist nicht hier"),
        ("Gib 42 ein", "42"),
    ],
)
def test_typing_keeps_the_text_verbatim(sentence: str, text: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "input.type" and call.args == {"text": text}


@pytest.mark.parametrize(
    ("sentence", "keys"),
    [("Drück strg+s", "strg+s"), ("Drücke enter", "enter"), ("Drück die F5 Taste", "f5")],
)
def test_known_keys_are_pressed(sentence: str, keys: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "input.key" and call.args == {"keys": keys}


def test_an_unknown_key_is_never_guessed() -> None:
    # "drück auf den grünen Knopf" is a click on something, never a keystroke
    call = parse("Drück auf den grünen Knopf")
    assert call is not None and call.tool == "input.click_on"
    assert parse("Drück glibber") is None


@pytest.mark.parametrize(
    ("sentence", "direction"),
    [
        ("Scroll runter", "runter"),
        ("Scrolle nach oben", "hoch"),
        ("Blättere nach unten", "runter"),
        ("Scroll rechts", "rechts"),
    ],
)
def test_scrolling(sentence: str, direction: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "input.scroll"
    assert call.args == {"direction": direction}


@pytest.mark.parametrize(
    "sentence", ["Mach ein Bild vom Bildschirm", "Screenshot", "Mach mal ein Bildschirmfoto"]
)
def test_screenshots(sentence: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "screen.shot"


@pytest.mark.parametrize(
    "sentence",
    ["", "Öffne YouTube", "Was gibt's Neues?", "Wie spät ist es?", "Klick", "Scroll bitte woanders hin"],
)
def test_everything_else_is_left_alone(sentence: str) -> None:
    assert parse(sentence) is None


def test_the_reflex_routes_screen_sentences_to_the_pointer_but_not_ordinary_ones() -> None:
    targets = assistant.load_targets(CONFIG)
    hit = fastpath.match("Klick auf Speichern", targets)
    assert hit is not fastpath.STOP and [c.tool for c in hit] == ["input.click_on"]
    hit = fastpath.match("Öffne YouTube", targets)
    assert [c.tool for c in hit] == ["apps.open"]
    assert fastpath.match("Ace stopp", targets) is fastpath.HUSH  # the stop still wins
    assert fastpath.match("Not-Aus", targets) is fastpath.STOP


def test_the_ideas_backlog_is_not_taken_for_the_content_window() -> None:
    targets = assistant.load_targets(CONFIG)
    for text in ("Zeig mir die Clip-Ideen", "Zeig mir den Ideen-Backlog", "Welche Video-Ideen gibt es?"):
        hit = fastpath.match(text, targets)
        assert isinstance(hit, tuple) and hit[0].tool == "content.ideas", text
    for text in ("Zeig mir den Content", "Zeig mir die Clips mit den Ideen"):  # not an ideas sentence
        hit = fastpath.match(text, targets)
        assert isinstance(hit, tuple) and hit[0].tool == "content.overview", text
    hit = fastpath.match("Zeig mir den Content", targets)
    assert isinstance(hit, tuple) and hit[0].tool == "content.overview"
