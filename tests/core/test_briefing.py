"""M6a briefings: exactly once per day and slot, late instead of wrong, nothing invented."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ace_core.briefing import (
    BriefingLog,
    ScheduleConfig,
    Slot,
    compose,
    due_slots,
    german_date,
    load_schedule,
    news_gap,
    spoken_digest,
)
from ace_core.news import Digest, FeedHealth, Item, Story
from ace_kernel.calendar import Entry
from ace_kernel.db import Database

BERLIN = ZoneInfo("Europe/Berlin")
MORNING = Slot("morgen", time(10, 0))
EVENING = Slot("abend", time(18, 30))
SCHEDULE = ScheduleConfig(slots=(MORNING, EVENING), catch_up=timedelta(minutes=120), tz=BERLIN)


def at(hour: int, minute: int = 0, day: int = 22) -> datetime:
    return datetime(2026, 9, day, hour, minute, tzinfo=BERLIN)


def log(tmp_path: Path) -> BriefingLog:
    return BriefingLog(Database(tmp_path / "briefing.db"))


def entry(hour: int, title: str, day: int = 22, kind: str = "event") -> Entry:
    return Entry(f"cal-{title}", kind, title, at(hour, day=day), None)


def story(title: str, feed: str = "tagesschau") -> Story:
    item = Item("id-" + title[:8], feed, title, f"https://www.{feed}.de/a", "", at(9))
    return Story(item=item, sources=(feed,), score=1.0)


# --- schedule ---------------------------------------------------------------------------------------


def test_schedule_is_read_and_a_broken_file_means_no_briefings(tmp_path: Path) -> None:
    path = tmp_path / "schedule.yaml"
    path.write_text(
        "timezone: Europe/Berlin\ncatch_up_minutes: 90\nbriefings:\n"
        '  - name: abend\n    at: "18:30"\n'
        '  - name: morgen\n    at: "10:00"\n'
        "  - name: kaputt\n    at: neunzehn\n",
        encoding="utf-8",
    )
    config = load_schedule(path)
    assert [(s.name, s.at.hour) for s in config.slots] == [("morgen", 10), ("abend", 18)]
    assert config.catch_up == timedelta(minutes=90)
    assert load_schedule(tmp_path / "fehlt.yaml").slots == ()


def test_a_slot_fires_once_per_day_even_with_two_schedulers(tmp_path: Path) -> None:
    book = log(tmp_path)
    first = due_slots(SCHEDULE, book, at(10, 1))
    assert [d.slot.name for d in first] == ["morgen"] and first[0].late is False
    assert due_slots(SCHEDULE, book, at(10, 2)) == []  # the second scheduler gets nothing
    book.confirm("morgen", first[0].day, now=at(10, 2))  # delivered
    assert [d.slot.name for d in due_slots(SCHEDULE, book, at(18, 31))] == ["abend"]
    assert due_slots(SCHEDULE, book, at(10, 0, day=23))[0].slot.name == "morgen"  # next day again


def test_a_briefing_the_pc_missed_comes_late_and_says_so(tmp_path: Path) -> None:
    (late,) = due_slots(SCHEDULE, log(tmp_path), at(11, 30))
    assert late.slot.name == "morgen" and late.late is True


def test_much_too_late_is_skipped_but_still_claimed(tmp_path: Path) -> None:
    book = log(tmp_path)
    (skipped,) = due_slots(SCHEDULE, book, at(15, 0))  # more than catch_up after 10:00
    assert skipped.skipped is True and skipped.slot.name == "morgen"  # returned so the caller logs it
    assert book.status("morgen", "2026-09-22") == "skipped"
    # claimed: switching the PC on again at 15:30 does not suddenly deliver the morning briefing
    assert due_slots(SCHEDULE, book, at(15, 30)) == []


def test_nothing_is_due_before_the_time(tmp_path: Path) -> None:
    assert due_slots(SCHEDULE, log(tmp_path), at(9, 59)) == []


def test_the_log_remembers_the_last_delivery(tmp_path: Path) -> None:
    book = log(tmp_path)
    (due,) = due_slots(SCHEDULE, book, at(10, 0))
    assert book.last("morgen") is None  # claimed is not delivered
    book.confirm("morgen", due.day, now=at(10, 1))
    assert book.last("morgen") is not None
    assert book.last("abend") is None


# --- composing ---------------------------------------------------------------------------------------


def test_the_morning_briefing_carries_day_agenda_and_news() -> None:
    digest = Digest(
        stories=(story("Bundestag beschließt Haushalt"), story("Neue CPU", "heise")),
        health=(FeedHealth("tagesschau", True), FeedHealth("Spiegel", False, "HTTP 500")),
    )
    briefing = compose(
        slot=MORNING,
        now=at(10, 0),
        today=[entry(14, "Call mit Kunde")],
        tomorrow=[entry(9, "Trading Review", day=23)],
        digest=digest,
        tz=BERLIN,
    )
    assert briefing.title == "Morgen-Briefing · Dienstag, 22. September"
    assert briefing.spoken.startswith("Guten Morgen, Noah.")
    assert "14:00 Call mit Kunde" in briefing.spoken
    assert "Bundestag beschließt Haushalt" in briefing.spoken
    assert "## Morgen" in briefing.markdown and "09:00 Trading Review" in briefing.markdown
    assert "Keine Verbindung zu: Spiegel" in briefing.markdown
    assert "**" not in briefing.telegram and briefing.title in briefing.telegram


def test_appointments_that_are_over_are_not_repeated() -> None:
    briefing = compose(
        slot=EVENING,
        now=at(18, 30),
        today=[entry(9, "Frühsport"), entry(20, "Abendessen")],
        tomorrow=[],
        digest=None,
        tz=BERLIN,
    )
    assert "Frühsport" not in briefing.spoken and "20:00 Abendessen" in briefing.spoken
    assert briefing.spoken.startswith("Guten Abend, Noah.")


def test_an_empty_day_is_said_out_loud_not_filled_in() -> None:
    briefing = compose(slot=MORNING, now=at(10, 0), today=[], tomorrow=[], digest=None, tz=BERLIN)
    assert "Heute steht nichts mehr an." in briefing.spoken
    assert "nichts mehr im Kalender" in briefing.markdown
    assert "## Nachrichten" not in briefing.markdown  # no news service: no empty news chapter


def test_a_late_briefing_says_that_it_is_late() -> None:
    briefing = compose(slot=MORNING, now=at(11, 40), today=[], tomorrow=[], digest=None, late=True, tz=BERLIN)
    assert "kommt verspätet" in briefing.spoken


def test_missing_news_are_explained_never_invented() -> None:
    down = Digest(stories=(), health=(FeedHealth("tagesschau", False, "weg"),))
    briefing = compose(slot=MORNING, now=at(10, 0), today=[], tomorrow=[], digest=down, tz=BERLIN)
    assert "An die Quellen komme ich gerade nicht heran (tagesschau)." in briefing.spoken
    assert news_gap(Digest(stories=(), health=(), topic="Bitcoin")) == "Zu „Bitcoin“ finde ich gerade nichts."
    assert news_gap(Digest(stories=(), health=())) == "Neue Meldungen habe ich gerade keine."


def test_spoken_digest_counts_out_the_top_stories() -> None:
    digest = Digest(
        stories=(story("Erste Meldung"), story("Zweite Meldung"), story("Dritte Meldung")),
        health=(FeedHealth("Spiegel", False, "weg"),),
    )
    spoken = spoken_digest(digest, count=2)
    assert spoken.startswith("Die wichtigsten Meldungen: Erstens: Erste Meldung")
    assert "Zweitens: Zweite Meldung" in spoken and "Dritte Meldung" not in spoken
    assert "An Spiegel komme ich gerade nicht heran." in spoken
    assert spoken_digest(Digest((), ())) == "Neue Meldungen habe ich gerade keine."


def test_german_date_is_written_out() -> None:
    assert german_date(at(10, 0)) == "Dienstag, 22. September"


def test_utc_input_is_shown_in_noahs_time_zone() -> None:
    briefing = compose(
        slot=MORNING,
        now=datetime(2026, 9, 22, 8, 0, tzinfo=UTC),  # 10:00 in Berlin
        today=[Entry("cal-1", "event", "Call", datetime(2026, 9, 22, 12, 0, tzinfo=UTC), None)],
        tomorrow=[],
        digest=None,
        tz=BERLIN,
    )
    assert "Es ist 10:00 Uhr" in briefing.spoken and "14:00 Call" in briefing.spoken


def test_a_briefing_nobody_confirmed_is_tried_again_after_the_lease(tmp_path: Path) -> None:
    book = log(tmp_path)
    assert [d.slot.name for d in due_slots(SCHEDULE, book, at(10, 0))] == ["morgen"]  # crash right after
    assert due_slots(SCHEDULE, book, at(10, 1)) == []  # still within the lease
    (again,) = due_slots(SCHEDULE, book, at(10, 3))
    assert again.slot.name == "morgen" and again.skipped is False
    book.confirm("morgen", again.day, now=at(10, 3))
    assert due_slots(SCHEDULE, book, at(10, 30)) == []
    assert book.status("morgen", again.day) == "delivered"


def test_the_first_version_of_the_log_is_migrated(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE briefing_runs (slot TEXT NOT NULL, day TEXT NOT NULL, delivered_at TEXT NOT NULL,"
        " PRIMARY KEY (slot, day))"
    )
    old.execute("INSERT INTO briefing_runs VALUES ('morgen', '2026-09-22', '2026-09-22T08:00:00Z')")
    old.commit()
    old.close()
    book = BriefingLog(Database(path))
    assert book.status("morgen", "2026-09-22") == "delivered"
    assert due_slots(SCHEDULE, book, at(10, 5)) == []  # already delivered: not again


def test_the_economy_section_sits_between_agenda_and_news() -> None:
    briefing = compose(
        slot=Slot(name="morgen", at=time(10, 0)),
        now=datetime(2026, 9, 30, 8, 0, tzinfo=UTC),
        today=[],
        tomorrow=[],
        digest=None,
        economy=("Wichtige Wirtschaftsdaten heute: 14:30 US: CPI.", ["- 14:30 US: CPI"]),
    )
    assert "Wichtige Wirtschaftsdaten heute" in briefing.spoken
    assert "## Wirtschaftsdaten\n- 14:30 US: CPI" in briefing.markdown
    assert "Wirtschaftsdaten" in briefing.telegram


def test_telegram_gets_news_as_title_plus_bare_address_built_from_the_data() -> None:
    """Telegram is sent without parse mode: ``[Titel](URL)`` would show raw. Built from the stories
    themselves, so brackets in a title or parentheses in an address change nothing."""
    tricky = Item(
        "id-x",
        "Spiegel",
        "Streit um [Gesetz](neu) beigelegt",
        "https://de.wikipedia.org/wiki/A_(B)?x=1#c",
        "",
        at(9),
    )
    digest = Digest(
        stories=(
            Story(item=tricky, sources=("Spiegel", "tagesschau"), score=1.0),
            story("Neue CPU", "heise"),
        ),
        health=(FeedHealth("tagesschau", True), FeedHealth("ZEIT", False, "HTTP 500")),
    )
    briefing = compose(slot=MORNING, now=at(10, 0), today=[], tomorrow=[], digest=digest, tz=BERLIN)
    lines = briefing.telegram.split("\n")
    i = lines.index("Nachrichten")
    assert lines[i + 1 : i + 6] == [
        "- Streit um [Gesetz](neu) beigelegt — Spiegel, tagesschau",
        "  https://de.wikipedia.org/wiki/A_(B)?x=1#c",
        "- Neue CPU — heise",
        "  https://www.heise.de/a",
        "- Keine Verbindung zu: ZEIT.",
    ]
    assert "**" not in briefing.telegram and "## " not in briefing.telegram
    assert "- [Neue CPU](https://www.heise.de/a) — heise" in briefing.markdown  # the HUD keeps its links
    assert "- _Keine Verbindung zu: ZEIT._" in briefing.markdown


def test_telegram_without_news_names_the_gap_once_and_keeps_no_markdown() -> None:
    down = Digest(stories=(), health=(FeedHealth("tagesschau", False, "weg"),))
    briefing = compose(
        slot=MORNING, now=at(10, 0), today=[entry(14, "Gym")], tomorrow=[], digest=down, tz=BERLIN
    )
    text = briefing.telegram
    assert "**" not in text and "## " not in text and "Heute" in text and "14:00 Gym" in text
    assert text.count("Nachrichten") == 1
    assert text.rstrip().endswith(f"- {news_gap(down)}")
