"""Codex round 32 (honesty, M9a): the fixes in one place (``docs/plan-audit-gaps-32.md``)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.telegram_answers import UNPROVEN, TelegramAnswers, _calc
from ace_desktop.action_log import ActionLog
from ace_desktop.voice.brain import _rest_done
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.honesty import HONEST, check, ungrounded_links
from ace_kernel.killswitch import KillSwitch


def _log(tmp_path: Path, clock: Any = None) -> ActionLog:
    return ActionLog(tmp_path / "actions.jsonl", clock=clock or datetime.now)


@pytest.mark.parametrize(
    "text",
    [
        "I've sent you the video.",  # 32.01 English
        "Ich erstellte drei Clips.",  # 32.01 simple past
        "Das Video liegt bereit.",  # 32.01
        "Hier sind 3 Clips.",  # 32.01
        "Hast du das Video gesehen, das ich erstellt habe?",  # 32.02
        "Ich habe das Video nicht bloß erstellt.",  # 32.03
        "Heute habe ich drei Aufgaben erledigt.",  # 32.05
        "Download: erfunden.de",  # 32.11
        "Hier: file:///tmp/fake.pdf",  # 32.12
        r"Liegt unter %USERPROFILE%\Documents\fake.pdf",
        r"Schau in .\videos\fake.mp4",
        "Datei: /fake.pdf",
        "Die Notiz fake.txt",
    ],
)
def test_32_unproven_claims_and_links_are_caught(tmp_path: Path, text: str) -> None:
    assert check(text, _log(tmp_path), said_by_noah="") == HONEST


@pytest.mark.parametrize(
    "text",
    ["Hast du heute Zeit?", "Soll ich das Video erstellen?", "Ich bin bereit.",
     "Ich habe heute einiges erledigt.", "Das habe ich nicht gelöscht.", "Version 2.0 ist da."],
)  # fmt: skip
def test_32_harmless_sentences_still_pass(tmp_path: Path, text: str) -> None:
    assert check(text, _log(tmp_path), said_by_noah="") is None


def test_32_06_each_sentence_of_a_message_needs_its_own_proof(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text=r"Video fertig: C:\Ace2.0-public\data\videos\a.mp4")
    assert check("Ich habe das Video erstellt.", log, said_by_noah="") is None
    message = "Ich habe das Video erstellt. Ich habe dir eine Mail geschickt."
    assert check(message, log, said_by_noah="") == HONEST


def test_32_07_a_second_verb_keeps_its_object(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Video fertig")
    log.note("notes.delete", ok=True, text="Notiz gelöscht")
    assert check("Ich habe das Video erstellt und gelöscht.", log, said_by_noah="") == HONEST


def test_32_08_another_file_of_the_same_kind_proves_nothing(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text=r"Video fertig: C:\Ace2.0-public\data\videos\A.mp4")
    assert check("Ich habe B.mp4 erstellt.", log, said_by_noah="Mach mir B.mp4") == HONEST
    assert check("Ich habe A.mp4 erstellt.", log, said_by_noah="") is None


def test_32_09_yesterdays_result_does_not_back_today(tmp_path: Path) -> None:
    yesterday = datetime.now() - timedelta(days=1)
    log = _log(tmp_path, clock=lambda: yesterday)
    log.note("studio.short_video", ok=True, text="Video fertig")
    assert check("Heute habe ich das Video erstellt.", log, said_by_noah="") == HONEST


def test_32_10_a_deleted_note_does_not_exist(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("notes.add", ok=True, text="Notiz gespeichert")
    log.note("notes.delete", ok=True, text="Notiz gelöscht")
    assert check("Die Notiz existiert.", log, said_by_noah="") == HONEST


def test_32_19_a_log_with_a_gap_proves_nothing(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Video fertig")
    log.gap = True  # a later entry could not be written
    assert check("Ich habe das Video erstellt.", log, said_by_noah="") == HONEST
    assert "nicht schreiben" in log.facts()


def test_32_20_broken_lines_are_said(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("notes.add", ok=True, text="Notiz gespeichert")
    with (tmp_path / "actions.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"ts": "kaputt\n')
    assert "unlesbar" in log.facts(question="Was hast du heute gemacht?")


def test_32_21_a_call_waiting_for_noah_is_no_failure(tmp_path: Path) -> None:
    log = _log(tmp_path)

    class Executor:
        def execute(self, name: str, args: dict[str, Any], ctx: Any) -> Any:
            return type("O", (), {"ok": False, "status": "needs_approval", "error": None, "result": None})()

    executor = Executor()
    log.wrap(executor, sensitive=lambda _n: True)
    executor.execute("mail.send", {}, None)
    entry = json.loads((tmp_path / "actions.jsonl").read_text("utf-8").splitlines()[-1])
    assert entry["status"] == "pending" and "WARTET AUF DEINE FREIGABE" in log.facts()


def test_32_17_a_started_job_is_not_called_done() -> None:
    assert _rest_done(["studio.short_video"]) == "Den Rest habe ich angestoßen."
    assert _rest_done(["notes.add"]) == "Den Rest habe ich erledigt."


class _Brain:
    def __init__(self, answer: str) -> None:
        self._answer = answer

    async def answer(self, text: str, allowed: Any = None, **_: Any) -> str:
        return self._answer


def test_32_15_the_server_never_sends_an_unproven_claim(tmp_path: Path) -> None:
    calendar = Calendar(Database(tmp_path / "c.db"))
    lying = "Ich habe dir das Video per Mail geschickt: https://invented.example/video"
    answers = TelegramAnswers(calendar, killswitch=KillSwitch(tmp_path / "k.json"), brain=_Brain(lying))
    said = asyncio.run(answers.simple("Erzähl mir einen Witz"))
    assert said is not None and said.startswith(UNPROVEN)
    honest = TelegramAnswers(
        calendar, killswitch=KillSwitch(tmp_path / "k2.json"), brain=_Brain("Treffen sich zwei Kerzen …")
    )
    assert asyncio.run(honest.simple("Erzähl mir einen Witz")).startswith("Treffen sich")


def test_32_24_a_rounded_result_says_so() -> None:
    assert _calc("1 durch 30000") == "1 durch 30000 ist ungefähr 3,33333e-05."
    assert _calc("10 durch 4") == "10 durch 4 ist 2,5."


# --- Codex r1 on the fixes ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["Here are 3 clips.", "The video is ready.", "Ich habe z. B. drei Aufgaben erledigt.",
     "Ich erstellte das Video und schickte es dir."],
)  # fmt: skip
def test_r1_more_claims_are_caught(tmp_path: Path, text: str) -> None:
    assert check(text, _log(tmp_path), said_by_noah="") == HONEST


@pytest.mark.parametrize(
    "text", ["Ich helfe dir beim Schnitt.", "I haven't sent the video.", "Ich programmiere mit ASP.NET."]
)
def test_r1_no_false_alarms(tmp_path: Path, text: str) -> None:
    assert check(text, _log(tmp_path), said_by_noah="") is None


def test_r1_15_a_trusted_domain_is_no_prefix_of_another_host(tmp_path: Path) -> None:
    said = "schau auf trusted.de"
    assert check("Hier: trusted.de", _log(tmp_path), said_by_noah=said) is None
    assert check("Hier: trusted.de.evil.site", _log(tmp_path), said_by_noah=said) == HONEST


def test_r1_19_an_odd_url_never_breaks_the_log(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("web.search", ok=True, text="siehe https://[::1")
    assert not log.gap


def test_r1_25_a_newer_broken_line_cancels_an_older_proof(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Video fertig")
    with (tmp_path / "actions.jsonl").open("a", encoding="utf-8") as f:
        f.write("null\n")
    assert check("Ich habe das Video erstellt.", log, said_by_noah="") == HONEST


def test_r1_21_facts_about_others_are_no_claims_of_aces(tmp_path: Path) -> None:
    fact = "Apple hat ein neues iPhone veröffentlicht."
    assert check(fact, _log(tmp_path), said_by_noah="", actor_only=True) is None
    claim = "Ich habe dir das Video geschickt."
    assert check(claim, _log(tmp_path), said_by_noah="", actor_only=True) == HONEST


class _Researcher(_Brain):
    async def research(self, text: str, allowed: Any = None) -> str:
        return self._answer


def test_r1_20_the_servers_research_is_gated_too(tmp_path: Path) -> None:
    calendar = Calendar(Database(tmp_path / "c.db"))
    lying = _Researcher("Ich habe dir die Ergebnisse schon per Mail geschickt.")
    answers = TelegramAnswers(calendar, killswitch=KillSwitch(tmp_path / "k.json"), brain=lying)
    said = asyncio.run(answers.simple("Recherchiere die Bitcoin-News"))
    assert said is None or said.startswith(UNPROVEN)
    facts = "Die Römer haben Straßen gebaut."
    honest = TelegramAnswers(calendar, killswitch=KillSwitch(tmp_path / "k2.json"), brain=_Brain(facts))
    assert asyncio.run(honest.simple("Erzähl mir einen Witz")).startswith("Die Römer")


# --- Codex r2 on the fixes ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["We are ready.", "Ich hätte es dir geschickt.", "I haven\u2019t sent the video.",
     "Nutze console.info(x) dafür."],
)  # fmt: skip
def test_r2_no_false_alarms(tmp_path: Path, text: str) -> None:
    assert check(text, _log(tmp_path), said_by_noah="") is None


def test_r2_abbreviations_and_mixed_case_hosts(tmp_path: Path) -> None:
    assert check("Ich habe es bspw. erstellt.", _log(tmp_path), said_by_noah="") == HONEST
    said = "schau auf trusted.de"
    assert check("Hier: trusted.de.EVIL.site", _log(tmp_path), said_by_noah=said) == HONEST


def test_r2_05_a_named_file_in_a_path_needs_its_own_result(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Video fertig: https://cdn.example.com/A.mp4")
    claim = "Ich habe das Video /B.mp4 auf cdn.example.com erstellt."
    assert check(claim, log, said_by_noah="mach /B.mp4") == HONEST


def test_r2_06_a_newer_failure_without_a_file_cancels_the_proof(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text=r"Video fertig: C:\v\A.mp4")
    log.note("studio.short_video", ok=False, text="Rendern abgebrochen")
    assert check("Ich habe A.mp4 erstellt.", log, said_by_noah="") == HONEST


def test_r2_11_and_12_the_actor_is_ace_only_when_ace_speaks(tmp_path: Path) -> None:
    fact = "Der Anbieter hat dir eine Mail geschickt."
    assert check(fact, _log(tmp_path), said_by_noah="", actor_only=True) is None
    mine = "Ich habe die Notiz gelesen und gelöscht."
    assert check(mine, _log(tmp_path), said_by_noah="", actor_only=True) == HONEST


def test_r2_13_an_empty_object_line_is_broken(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Video fertig")
    with (tmp_path / "actions.jsonl").open("a", encoding="utf-8") as f:
        f.write("{}\n")
    assert check("Ich habe das Video erstellt.", log, said_by_noah="") == HONEST


# --- Codex r3 on the fixes ----------------------------------------------------------------------------


def _a_video(tmp_path: Path) -> ActionLog:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Video fertig: https://cdn.example.com/A.mp4")
    return log


def test_r3_04_a_links_colon_keeps_its_file_in_the_claim(tmp_path: Path) -> None:
    said = "lade https://cdn.example.com/B.mp4"
    claim = "Ich habe das Video erstellt unter https://cdn.example.com/B.mp4."
    assert check(claim, _a_video(tmp_path), said_by_noah=said) == HONEST


def test_r3_05_a_query_keeps_the_file_named(tmp_path: Path) -> None:
    said = "cdn.example.com/B.mp4?download=1"
    claim = "Ich habe das Video cdn.example.com/B.mp4?download=1 erstellt."
    assert check(claim, _a_video(tmp_path), said_by_noah=said) == HONEST


def test_r3_06_the_real_file_with_a_full_stop_is_backed(tmp_path: Path) -> None:
    claim = "Ich habe das Video erstellt unter https://cdn.example.com/A.mp4."
    assert check(claim, _a_video(tmp_path), said_by_noah="") is None


def test_r3_11_another_subject_ends_aces_role(tmp_path: Path) -> None:
    text = "Ich lese die Notiz und er schickte dir eine Mail."
    assert check(text, _log(tmp_path), said_by_noah="", actor_only=True) is None


def test_r3_13_a_string_ok_proves_nothing(tmp_path: Path) -> None:
    log = _log(tmp_path)
    with (tmp_path / "actions.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"tool": "studio.short_video", "ok": "false", "ts": "2026-12-02T10:00:00"}\n')
    assert check("Ich habe das Video erstellt.", log, said_by_noah="") == HONEST


# --- Codex r4 on the fixes ----------------------------------------------------------------------------


def test_r4_01_an_object_pronoun_keeps_ace_the_actor(tmp_path: Path) -> None:
    text = "Ich habe die Notiz gelesen und sie gelöscht."
    assert check(text, _log(tmp_path), said_by_noah="", actor_only=True) == HONEST


def test_r4_02_a_link_after_a_colon_names_what_was_made(tmp_path: Path) -> None:
    said = "https://cdn.example.com/B.mp4"
    claim = "Ich habe das Video erstellt: https://cdn.example.com/B.mp4."
    assert check(claim, _a_video(tmp_path), said_by_noah=said) == HONEST


def test_r4_03_a_paths_own_und_never_splits_it(tmp_path: Path) -> None:
    said = r"C:\Videos\Max und Moritz\B.mp4"
    claim = r"Ich habe das Video erstellt unter C:\Videos\Max und Moritz\B.mp4."
    assert check(claim, _a_video(tmp_path), said_by_noah=said) == HONEST


def test_r4_04_a_real_result_with_a_query_backs_its_file(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Video fertig: https://cdn.example.com/A.mp4?download=1")
    claim = "Ich habe das Video erstellt unter https://cdn.example.com/A.mp4?download=1."
    assert check(claim, log, said_by_noah="") is None


# --- Codex r5 on the fixes ----------------------------------------------------------------------------


def test_r5_01_words_inside_a_link_prove_no_deed(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Video fertig: https://cdn.example.com/generated/A.mp4")
    claim = "Ich habe das Video gelöscht: https://cdn.example.com/generated/A.mp4."
    assert check(claim, log, said_by_noah="") == HONEST


def test_r5_02_an_older_result_with_a_query_grounds_its_link(tmp_path: Path) -> None:
    path = tmp_path / "actions.jsonl"
    old = {"ts": "2026-12-02T10:00:00", "tool": "studio.short_video", "ok": True, "kind": "result",
           "text": "x",
           "links": ["https://cdn.example.com/A.mp4?download=1", "a.mp4?download=1"]}  # fmt: skip
    path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    text = "Hier ist der Link: https://cdn.example.com/A.mp4?download=1"
    assert ungrounded_links(text, ActionLog(path), said_by_noah="") == []


# --- Codex r6 on the fixes ----------------------------------------------------------------------------


def test_r6_01_separate_stored_links_never_join_into_a_path(tmp_path: Path) -> None:
    path = tmp_path / "actions.jsonl"
    old = {"ts": "2026-12-02T10:00:00", "tool": "studio.short_video", "ok": True, "kind": "result",
           "text": "x", "links": [r"c:\exports", "z.mp4"]}  # fmt: skip
    path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    assert ungrounded_links(r"Download: C:\Exports z.mp4", ActionLog(path), said_by_noah="") != []
