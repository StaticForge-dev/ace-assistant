"""What Ace could not do: measured from heard.jsonl + said.jsonl, shown in the System window."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ace_desktop import gaps

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _write(path: Path, rows: list[tuple[datetime, str]]) -> None:
    path.write_text(
        "".join(
            json.dumps({"ts": ts.isoformat(), "text": text}, ensure_ascii=False) + "\n" for ts, text in rows
        ),
        "utf-8",
    )


def test_a_failed_open_is_a_gap_with_noahs_sentence(tmp_path: Path) -> None:
    t = NOW - timedelta(hours=1)
    _write(
        tmp_path / "heard.jsonl", [(t, "Öffne ClipCutter"), (t + timedelta(minutes=5), "Wie spät ist es?")]
    )
    _write(tmp_path / "said.jsonl", [
        (t + timedelta(seconds=3), "Ich kenne „ClipCutter“ nicht. Meintest du: rechner?"),
        (t + timedelta(minutes=5, seconds=2), "Es ist 12:05 Uhr."),
    ])  # fmt: skip
    found = gaps.find(tmp_path, now=NOW)
    assert [(g.heard, g.said[:20]) for g in found] == [("Öffne ClipCutter", "Ich kenne „ClipCutte")]
    item = gaps.system_item(tmp_path, now=NOW)
    assert item["chip"] == {"label": "1", "tone": "warn"} and "Öffne ClipCutter" in item["detail"]


def test_normal_answers_rules_and_placeholders_are_no_gaps() -> None:
    for text in (
        "Erledigt.",
        "Dafür brauche ich deine Freigabe — die Karte liegt auf dem Bildschirm.",
        "(Antwort mit Geschäftsdaten — Inhalt nur in Ace-OS.)",
        "Ordner „clipping“ wird im Explorer geöffnet.",
        "Hey Noah, was steht als Nächstes an?",
        "Sorry, Noah, hat leider gedauert.",
    ):
        assert not gaps.is_gap(text), text
    for text in (
        "Das kann ich gerade nicht.",
        "„OBS“ finde ich weder im Startmenü …",
        "Ich hab „Farn“ nicht verstanden.",
        'Ich rufe es auf.  AKTION {"name": "trading_status", "arguments": {}}',
        "Ich bin mir nicht ganz sicher, was Noah meint.",
        "Hat Noah gerade einen Trade gemacht?",
    ):
        assert gaps.is_gap(text), text


def test_old_gaps_and_broken_lines_do_not_count(tmp_path: Path) -> None:
    (tmp_path / "said.jsonl").write_text(
        "kaputt\n"
        + json.dumps({"ts": (NOW - timedelta(days=9)).isoformat(), "text": "Das kann ich nicht."})
        + "\n",
        "utf-8",
    )
    assert gaps.find(tmp_path, now=NOW) == []
    assert gaps.system_item(tmp_path, now=NOW)["chip"]["tone"] == "ok"


def test_without_any_files_nothing_breaks(tmp_path: Path) -> None:
    assert gaps.system_item(tmp_path, now=NOW)["detail"] == "nichts in 7 Tagen"
