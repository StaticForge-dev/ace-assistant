"""Every voice reads plain words (22.11. live check: Haiku answered a Brain page with Markdown bullets)."""

from __future__ import annotations

import pytest
from ace_desktop.voice.tts import plain


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("- **Retention-Ziel:** Über 60 %", "Retention-Ziel: Über 60 %"),
        ("## Hooks", "Hooks"),
        ("• Punkt eins", "Punkt eins"),
        ("Das ist *wichtig* hier", "Das ist wichtig hier"),
        ("Nimm `brain_read`.", "Nimm brain_read."),
        ("5 * 3 = 15", "5 * 3 = 15"),  # arithmetic stays
        ("-0,84 Prozent", "-0,84 Prozent"),  # a minus stays (speakable says „minus“)
        ("3. Dezember passt.", "3. Dezember passt."),  # a date at the start is no numbered list
        ("Alle *.md-Dateien", "Alle *.md-Dateien"),  # Codex r1: a lone star is no formatting
        ("2**3 ist acht", "2**3 ist acht"),
        ("- 5 °C morgen früh", "- 5 °C morgen früh"),  # a minus before a number, not a bullet
        ("__Achtung__ Glatteis", "Achtung Glatteis"),
        ("2**3 + 4**2 = 24", "2**3 + 4**2 = 24"),  # Codex r2: two operators are no pair
        ("-  5 °C", "-  5 °C"),
        ("Das ist **sehr** gut", "Das ist sehr gut"),
        ("- (5 + 3) = -8", "- (5 + 3) = -8"),  # Codex r3: only a word after the dash makes a bullet
        ("- ∞", "- ∞"),
        ("- Überblick zuerst", "Überblick zuerst"),
        ("- **(5 + 3)** = -8", "- (5 + 3) = -8"),  # Codex r4: the sign stays, only the stars go
    ],
)
def test_markdown_never_reaches_the_voice(text: str, said: str) -> None:
    assert plain(text) == said
