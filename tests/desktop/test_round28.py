"""Codex round 28 (voice pipeline, M3): no key in Ace's memory, no words in the log, a clear no stays a no."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_desktop.voice import consent
from ace_desktop.voice.heard import HeardLog


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("Nein, das möchte ich auf keinen Fall jetzt gerade machen", "denied"),  # 28.12
        (
            "mach das Fenster bitte nicht zu, sondern öffne mir lieber den Browser",
            None,
        ),  # a command, not a no
        ("nein", "denied"),
        ("ja klar", "approved"),
    ],
)
def test_a_long_clear_no_is_a_no_and_a_long_command_stays_one(text: str, answer: str | None) -> None:
    assert consent.parse(text) == answer


def test_a_torn_last_line_counts_toward_the_limit(tmp_path: Path) -> None:  # 28.13
    path = tmp_path / "heard.jsonl"
    path.write_text("".join(f'{{"text": "{i}"}}\n' for i in range(3)) + '{"text": "zerrissen"', "utf-8")
    log = HeardLog(path, keep=4)
    log.add("neu")
    assert len(path.read_text("utf-8").splitlines()) <= 4


def test_a_refused_groq_key_is_tried_again_later() -> None:  # 28.06
    from ace_desktop.voice import stt

    now = [datetime(2026, 12, 1, 20, tzinfo=UTC)]
    service = stt.AceSTTService.__new__(stt.AceSTTService)  # only the decision, no Whisper model
    service._key = lambda name: "gsk-test"
    service._cloud_allowed = lambda: True
    service._now = lambda: now[0]
    service._refused_until = now[0] + stt.REFUSED_RETRY
    service._paused_until = None
    assert service._cloud_usable() is None
    now[0] += stt.REFUSED_RETRY + timedelta(seconds=1)
    assert service._cloud_usable() == "gsk-test"
