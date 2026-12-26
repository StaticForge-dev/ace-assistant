"""M6a: reminders and timers understood without the LLM; spoken times resolved exactly (Berlin, DST)."""

from __future__ import annotations

from datetime import datetime

import pytest
from ace_desktop.reflex.reminders import BERLIN, parse, resolve

# Tuesday 22 Sep 2026, 20:00 in Berlin
NOW = datetime(2026, 9, 22, 20, 0, tzinfo=BERLIN)


@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        (
            "Erinner mich morgen um 10 an das Trading Review",
            "calendar.remind",
            {"text": "das trading review", "day": "morgen", "time": "10:00"},
        ),
        (
            "Ace, erinnere mich um 18:30 daran, dass ich trainiere",
            "calendar.remind",
            {"text": "ich trainiere", "time": "18:30"},
        ),
        (
            "Erinner mich in 20 Minuten an den Ofen.",
            "calendar.remind",
            {"text": "den ofen", "in_minutes": 20},
        ),
        (
            "erinnere mich in einer Stunde an den Call",
            "calendar.remind",
            {"text": "den call", "in_minutes": 60},
        ),
        (
            "Erinner mich am Freitag um 9 an die Steuer",
            "calendar.remind",
            {"text": "die steuer", "day": "am freitag", "time": "09:00"},
        ),
        (
            "Erinner mich an den Anruf morgen um 14 Uhr",
            "calendar.remind",
            {"text": "den anruf", "day": "morgen", "time": "14:00"},
        ),
        ("Timer 5 Minuten", "calendar.timer", {"minutes": 5}),
        ("Stell einen Timer auf zehn Minuten", "calendar.timer", {"minutes": 10}),
        ("Was steht heute an?", "calendar.day", {"day": "heute"}),
        ("Was habe ich morgen im Kalender", "calendar.day", {"day": "morgen"}),
        # Codex audit 8.11 (PLAN §14 „Wecker“): an alarm is a reminder „Wecker“ at that time
        ("Weck mich morgen um 7", "calendar.remind", {"text": "Wecker", "day": "morgen", "time": "07:00"}),
        ("Stell einen Wecker auf 6:30", "calendar.remind", {"text": "Wecker", "time": "06:30"}),
        (
            "Ace, weck mich am Montag um 6:45 Uhr",
            "calendar.remind",
            {"text": "Wecker", "day": "am montag", "time": "06:45"},
        ),  # fmt: skip
    ],
)
def test_sentences(sentence: str, tool: str, args: dict[str, object]) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool and call.args == args


@pytest.mark.parametrize(
    "sentence",
    [
        "Erinner mich an das Trading Review",
        "Erinnerungen sind toll",
        "Wie spät ist es?",
        "Timer",
        "Weck mich",
        "Der Wecker ist laut",
    ],  # fmt: skip
)
def test_nothing_is_guessed(sentence: str) -> None:
    assert parse(sentence) is None  # no time → the brain asks, the reflex does not invent one


def test_resolve_exact_moments() -> None:
    at = lambda sentence: resolve(parse(sentence).args, NOW)  # type: ignore[union-attr]  # noqa: E731
    assert at("Erinner mich morgen um 10 an X") == datetime(2026, 9, 23, 10, 0, tzinfo=BERLIN)
    assert at("Erinner mich um 8 an X") == datetime(2026, 9, 23, 8, 0, tzinfo=BERLIN)  # 8 is past → tomorrow
    assert at("Erinner mich um 21:15 an X") == datetime(2026, 9, 22, 21, 15, tzinfo=BERLIN)
    assert at("Erinner mich in 20 Minuten an X") == datetime(2026, 9, 22, 20, 20, tzinfo=BERLIN)
    assert at("Erinner mich am Freitag um 9 an X") == datetime(2026, 9, 25, 9, 0, tzinfo=BERLIN)
    assert at("Erinner mich am Dienstag um 9 an X") == datetime(2026, 9, 29, 9, 0, tzinfo=BERLIN)  # next week
    assert at("Erinner mich morgen an X") == datetime(2026, 9, 23, 9, 0, tzinfo=BERLIN)  # default 9:00


def test_resolve_survives_the_switch_to_winter_time() -> None:
    saturday = datetime(2026, 10, 24, 20, 0, tzinfo=BERLIN)
    moment = resolve({"text": "X", "day": "übermorgen", "time": "10:00"}, saturday)
    assert moment.utcoffset().total_seconds() == 3600  # Monday after the change: CET


def test_impossible_or_past_times_are_refused() -> None:
    with pytest.raises(ValueError):
        resolve({"text": "X", "time": "25:00"}, NOW)
    with pytest.raises(ValueError):
        resolve({"text": "X", "day": "heute", "time": "08:00"}, NOW)


def test_a_spoken_reminder_goes_through_policy_into_the_calendar(tmp_path) -> None:  # noqa: ANN001
    from ace_desktop import assistant
    from ace_kernel.calendar import Calendar
    from ace_kernel.db import Database
    from ace_kernel.taint import ExecContext

    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    outcomes = assistant.handle_text(
        kernel, "Erinner mich in 20 Minuten an den Ofen", ExecContext(actor="noah", host="desktop")
    )
    (outcome,) = outcomes
    assert outcome.ok and outcome.result.startswith("Ich erinnere dich ")  # heute or, near midnight, morgen
    entries = Calendar(Database(tmp_path / "desktop.db")).between(
        datetime(2020, 1, 1, tzinfo=BERLIN), datetime(2100, 1, 1, tzinfo=BERLIN)
    )
    assert [e.title for e in entries] == ["den ofen"]


def test_the_voice_reads_the_reminder_and_the_day_plan_aloud(tmp_path) -> None:  # noqa: ANN001
    """Live check 2026-10-16: „Was steht heute an?“ was answered with a bare „Erledigt.“ — the answer IS the
    result, so it is marked ``Spoken`` and the voice reads it out."""
    from ace_desktop import assistant
    from ace_desktop.voice.brain import spoken_summary
    from ace_kernel.taint import ExecContext

    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    ctx = ExecContext(actor="noah", host="desktop")
    remind = assistant.handle_text(kernel, "Erinner mich in 20 Minuten an den Ofen", ctx)
    assert spoken_summary(remind).startswith("Ich erinnere dich ")
    plan = assistant.handle_text(kernel, "Was steht heute an?", ctx)
    said = spoken_summary(plan)
    assert said != "Erledigt." and said.startswith("Heute")
