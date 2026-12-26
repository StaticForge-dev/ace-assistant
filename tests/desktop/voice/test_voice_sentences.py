"""The voice gets whole German sentences: a number with a period is no sentence end."""

from __future__ import annotations

import pytest
from ace_desktop.voice.brain import MetaFilter


def _spoken(pieces: list[str]) -> list[str]:
    meta = MetaFilter()
    out = [s for piece in pieces for s in meta.feed(piece)]
    return [s.strip() for s in out + meta.flush()]


@pytest.mark.parametrize(
    ("pieces", "sentences"),
    [
        (["Am 4.", " November um 15 Uhr ist der Termin."], ["Am 4. November um 15 Uhr ist der Termin."]),
        (["Termin am 3.11. um 15 Uhr. Danach frei."], ["Termin am 3.11. um 15 Uhr.", "Danach frei."]),
        (["Platz 1. war super."], ["Platz 1. war super."]),
        (["Das sind z. B. drei Dinge. Fertig."], ["Das sind z. B. drei Dinge.", "Fertig."]),
        (["Es kostet ca. 30 Euro."], ["Es kostet ca. 30 Euro."]),
        (["Es sind 30. Danach geht es weiter."], ["Es sind 30. Danach geht es weiter."]),  # joined: harmless
        (["Das ist mein 1.", " Versuch."], ["Das ist mein 1. Versuch."]),
        (["Das ist so. Ok."], ["Das ist so.", "Ok."]),
        (["Am 4.", " Nov", "ember ist der Termin."], ["Am 4. November ist der Termin."]),
        (["Ich hole dich ab. Danach fahren wir los."], ["Ich hole dich ab.", "Danach fahren wir los."]),
        (["Das dauert 5 Min. Danach bin ich da."], ["Das dauert 5 Min.", "Danach bin ich da."]),
        (["Ruf Dr. Müller an. Gut."], ["Ruf Dr. Müller an.", "Gut."]),
    ],
)
def test_numbers_and_abbreviations_never_cut_a_sentence(pieces: list[str], sentences: list[str]) -> None:
    assert _spoken(pieces) == sentences


def test_a_number_at_the_end_of_a_piece_waits_for_the_next_word() -> None:
    meta = MetaFilter()
    assert meta.feed("Am 4.") == []  # „4.“ alone would be spoken as English „four“
    assert [s.strip() for s in meta.feed(" Mai geht es los. ")] == ["Am 4. Mai geht es los."]


def test_the_voice_takes_the_sentences_as_they_come() -> None:
    from ace_desktop.voice.tts import AceTTSService
    from pipecat.services.tts_service import TextAggregationMode

    tts = AceTTSService.__new__(AceTTSService)
    AceTTSService.__init__(tts, piper_model=None, piper_voice=object())  # type: ignore[arg-type]
    assert tts._text_aggregation_mode == TextAggregationMode.TOKEN  # pipecat never splits a second time
