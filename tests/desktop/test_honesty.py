"""M9a — Ace never claims what did not happen.

Replays of the evening of 6.11.: the voice brain said a horror video was „erstellt“, sent invented
download links and offered to mail it; no video ever existed."""

from __future__ import annotations

from pathlib import Path

from ace_desktop.action_log import ActionLog
from ace_kernel.honesty import HONEST, check, ungrounded_links


def _log(tmp_path: Path) -> ActionLog:
    return ActionLog(tmp_path / "actions.jsonl")


def test_a_claimed_video_without_a_real_result_is_replaced(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for lie in (
        "Ich habe dir das Horror-Video erstellt.",
        "Dein Clip ist fertig!",
        "Das Video wurde gespeichert und liegt auf deinem Desktop.",
        "Ich hab dir den Link per Telegram geschickt.",
        "Ich habe das Video bereits gerendert und hochgeladen.",
    ):
        assert check(lie, log, said_by_noah="") == HONEST, lie


def test_an_invented_link_or_path_never_passes(tmp_path: Path) -> None:
    log = _log(tmp_path)
    assert (
        check("Hier ist der Link: https://example.com/download/your_video.mp4", log, said_by_noah="")
        == HONEST
    )
    assert check("Es liegt unter C:\\Users\\noah\\Videos\\horror.mp4", log, said_by_noah="") == HONEST
    text = "https://files.my-ace-cloud.com/download/7f9c-horror-clip-30s.mp4"
    assert text in ungrounded_links(f"Hier ist das Video: {text}", log, said_by_noah="")


def test_a_real_result_backs_the_same_claim(tmp_path: Path) -> None:
    log = _log(tmp_path)
    path = "C:\\Ace2.0-public\\data\\videos\\2026-11-06_2300_ab12cd\\clip_01_Horror.mp4"
    log.note("studio.short_video", ok=True, text=f"Fertig: {path}")
    assert check("Dein Video ist fertig.", log, said_by_noah="") is None
    assert check(f"Es liegt unter {path}", log, said_by_noah="") is None
    assert ungrounded_links(f"Datei: {path}", log, said_by_noah="") == []


def test_a_failed_or_other_result_backs_nothing(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=False, text="Kein Video: Claude-Limit")
    log.note("notes.add", ok=True, text="Notiz gespeichert.")
    assert check("Das Video ist fertig.", log, said_by_noah="") == HONEST  # the video failed
    assert check("Ich habe die Mail geschickt.", log, said_by_noah="") == HONEST  # nothing mailed


def test_noahs_own_link_may_be_repeated(tmp_path: Path) -> None:
    noah = "Öffne mal https://www.youtube.com/watch?v=abc"
    assert check("Klar, https://www.youtube.com/watch?v=abc", _log(tmp_path), said_by_noah=noah) is None


def test_ordinary_sentences_pass(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for fine in (
        "Klar, ich mache dir ein kurzes Horror-Video.",
        "Soll das Video eher gruselig oder lustig werden?",
        "Das habe ich verstanden.",
        "Ich weiß es nicht, dazu habe ich kein Ergebnis.",
        "Wie lang soll jeder Teil sein?",
        "Es ist gerade 23 Uhr.",
    ):
        assert check(fine, log, said_by_noah="") is None, fine


def test_the_log_survives_a_restart_stays_bounded_and_keeps_no_secret_text(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for i in range(300):
        log.note("apps.open", ok=True, text=f"Programm {i} wird geöffnet.")
    log.note("mail.inbox", ok=True, text="Von: kunde@example.org — Angebot 1.490 €", sensitive=True)
    again = ActionLog(tmp_path / "actions.jsonl")
    entries = again.recent(500)
    assert len(entries) <= ActionLog.KEEP
    assert entries[-1]["tool"] == "mail.inbox" and "1.490" not in str(entries[-1])
    facts = again.facts()
    assert "mail.inbox" in facts and "kunde@" not in facts
    assert "nie behaupten" in facts  # what is not listed must never be claimed


def test_the_executor_wrapper_logs_every_call_once(tmp_path: Path) -> None:
    class Outcome:
        def __init__(self, ok: bool, result: str) -> None:
            self.ok, self.result, self.status = ok, result, "done" if ok else "error"
            self.error = None if ok else {"message": "geht nicht"}

    class Executor:
        def execute(self, name: str, args: dict, ctx: object) -> Outcome:
            return Outcome(name != "pc.do", "Programm „Steam“ wird geöffnet." if name == "apps.open" else "")

    log, executor = _log(tmp_path), Executor()
    log.wrap(executor, sensitive=lambda name: False)
    executor.execute("apps.open", {"target": "Steam"}, None)
    executor.execute("pc.do", {"goal": "x"}, None)
    tools = [(e["tool"], e["ok"]) for e in log.recent(10)]
    assert tools == [("apps.open", True), ("pc.do", False)]


def test_an_error_text_never_vouches_for_the_link_inside_it(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("apps.open", ok=False, text="Konnte https://invented.example/clip.mp4 nicht öffnen", kind="call")
    assert check("Hier: https://invented.example/clip.mp4", log, said_by_noah="") == HONEST


def test_a_link_must_match_whole_not_as_a_prefix(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("connector.drive_save", ok=True, text="Abgelegt: https://host.example/download/123")
    assert ungrounded_links("https://host.example/download/12", log, said_by_noah="") != []
    assert ungrounded_links("https://host.example/download/123.", log, said_by_noah="") == []


def test_the_folder_of_a_real_result_is_real_too(tmp_path: Path) -> None:
    """Live 11.11.: after „Ich öffne 3 Videos: C:\\Ace2.0-public\\data\\videos\\…\\teil_01….mp4“ the sentence „Die
    liegen in C:\\Ace2.0-public\\data\\videos“ was replaced three times — and set off a self-repair loop."""
    log = _log(tmp_path)
    path = "C:\\Ace2.0-public\\data\\videos\\2026-11-11_205857_9219d7\\teil_01_von_03_X.mp4"
    log.note("studio.open_videos", ok=True, text=f"Ich öffne 1 Video: {path}")
    for folder in ("C:\\Ace2.0-public\\data\\videos", "C:\\Ace2.0-public\\data\\videos\\", "c:/ace2.0-public/data/videos",
                   "C:\\Ace2.0-public\\data\\videos\\2026-11-11_205857_9219d7", "C:\\Ace2.0-public"):  # fmt: skip
        assert ungrounded_links(f"Die liegen in {folder}", log, said_by_noah="") == [], folder
    # still no free pass: a sibling, a deeper invented file, a bare drive root
    assert ungrounded_links("Die liegen in C:\\Ace2.0-public\\data\\musik", log, said_by_noah="") != []
    assert ungrounded_links("C:\\Ace2.0-public\\data\\videos\\fake.mp4", log, said_by_noah="") != []
    assert ungrounded_links("Die liegen auf C:\\", log, said_by_noah="") != []


def test_only_the_newest_result_vouches_for_its_folder(tmp_path: Path) -> None:
    """Codex r1: an older, unrelated file must not make „Das Video liegt in C:\\Archive“ pass."""
    log = _log(tmp_path)
    log.note("connector.drive_save", ok=True, text="Abgelegt: C:\\Archive\\notes.pdf")
    log.note("studio.short_video", ok=True, text="Fertig: C:\\Renders\\run\\clip.mp4")
    assert check("Das Video liegt in C:\\Archive", log, said_by_noah="") == HONEST
    assert check("Das Video liegt in C:\\Renders\\run", log, said_by_noah="") is None
    assert ungrounded_links("C:\\Archive\\notes.pdf", log, said_by_noah="") == []  # the whole path stays real
    log.note("apps.open", ok=True, text="https://example.com/clip.mp4")  # newest: no Windows path (Codex r2)
    assert ungrounded_links("Das Video liegt in C:\\Renders\\run", log, said_by_noah="") != []


def test_the_action_must_match_not_just_the_tool_family(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("mail.inbox", ok=True, text="3 neue Mails", sensitive=True, kind="call")
    assert check("Ich habe die Mail geschickt.", log, said_by_noah="") == HONEST  # reading is not sending


def test_questions_and_negations_are_no_claims(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for fine in (
        "Hast du die Mail geschickt?",
        "Ich habe die Datei nicht gelöscht.",
        "Das Video ist noch nicht fertig.",
    ):
        assert check(fine, log, said_by_noah="") is None, fine


def test_short_and_participle_claims_are_caught(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for lie in ("Erledigt!", "Video erstellt.", "Das Video existiert schon."):
        assert check(lie, log, said_by_noah="") == HONEST, lie


def test_more_path_forms_are_checked(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for path in (
        "C:/Ace2.0-public/fake.mp4",
        r"\\server\share\clip.mp4",
        r"C:\Users\noah\Videos\mein horror clip.mp4",
    ):
        assert check(f"Es liegt unter {path}", log, said_by_noah="") == HONEST, path


def test_a_caught_lie_is_logged_without_its_words(tmp_path: Path) -> None:
    from ace_kernel.honesty import GATE_TEXT

    log = _log(tmp_path)
    log.note("honesty", ok=False, text=GATE_TEXT, kind="gate")
    assert log.recent(1)[0]["text"] == GATE_TEXT


def test_a_torn_or_broken_log_never_stops_an_answer(tmp_path: Path) -> None:
    path = tmp_path / "actions.jsonl"
    path.write_bytes(b'{"tool": "apps.open", "ok": true, "kind": "call", "text": "x"}\n{"tool": "stu\xff')
    log = ActionLog(path)
    # the torn line stays a marker (round 32 r1: it may be a newer failure), never an invented entry
    assert [e.get("tool", "broken") for e in log.recent(5)] == ["apps.open", "broken"]
    log.note("notes.add", ok=True, text="ok")
    readable = [e["tool"] for e in log.recent(5) if not e.get("broken")]
    assert readable == ["apps.open", "notes.add"]  # the torn tail never swallows it


def test_an_executor_exception_is_logged_as_a_failure(tmp_path: Path) -> None:
    class Executor:
        def execute(self, name: str, args: dict, ctx: object) -> object:
            raise RuntimeError("kaputt")

    log, executor = _log(tmp_path), Executor()
    log.wrap(executor, sensitive=lambda name: False)
    try:
        executor.execute("apps.open", {}, None)
    except RuntimeError:
        pass
    assert log.recent(1)[0]["tool"] == "apps.open" and log.recent(1)[0]["ok"] is False


# --- „Was hast du heute gemacht?“ must match the log (PLAN M9a) -------------------------------------------


def test_a_question_about_today_gets_every_entry_of_today_and_nothing_older(tmp_path: Path) -> None:
    from datetime import datetime

    from ace_desktop.action_log import asks_about_today

    now = [datetime(2026, 11, 6, 22, 0)]
    log = ActionLog(tmp_path / "actions.jsonl", clock=lambda: now[0])
    log.note("studio.short_video", ok=False, text="gestern kaputt", kind="result")
    now[0] = datetime(2026, 11, 7, 9, 0)
    for i in range(30):
        log.note("apps.open", ok=True, text=f"Programm {i:02d} geöffnet", kind="call")
    day = log.facts(question="Ace, was hast du heute so gemacht?")
    assert "ALLE Einträge von heute" in day and "gestern kaputt" not in day
    assert all(f"Programm {i:02d}" in day for i in range(30))  # every one of today, not just the newest 15
    usual = log.facts(question="Wie wird das Wetter?")
    assert "Programm 14" not in usual and "Programm 29" in usual  # an ordinary sentence: the newest 15
    for sentence in (
        "Was hast du heute erledigt?",
        "was hattest du heute alles getan",
        "Was hast du heute gebaut",
        "Kannst du mir die wichtigsten Kann man sagen, was du heute erledigt hast?",
        "Die Zusammenfassung der Aufgabe von heute",
        "Gib mir einen Überblick über heute",
        "Sag mir, was genau du heute erledigt hast",
        "Wie viel Arbeit du heute erledigt hast?",
    ):
        assert asks_about_today(sentence), sentence
    for sentence in (
        "Was hast du gestern gemacht?",
        "Was mache ich heute?",
        "Was hast du gesagt?",
        "Weißt du, was ich heute gemacht habe?",
        "Gib mir eine Zusammenfassung von gestern",
        "Gib mir eine Zusammenfassung dessen, was ich heute gemacht habe",
    ):
        assert not asks_about_today(sentence), sentence


def test_a_day_longer_than_the_log_says_where_it_starts(tmp_path: Path) -> None:
    from datetime import datetime, timedelta

    start = datetime(2026, 11, 7, 6, 0)
    tick = [0]

    def clock() -> datetime:
        return start + timedelta(minutes=tick[0])

    log = ActionLog(tmp_path / "actions.jsonl", clock=clock)
    for i in range(2 * ActionLog.KEEP + 1):  # the file is cut back to the newest KEEP
        tick[0] = i
        log.note("apps.open", ok=True, text=f"#{i}", kind="call")
    day = log.facts(question="Was hast du heute gemacht?")
    assert "falls es ältere gab, sind sie nicht mehr gespeichert" in day  # never presented as the whole day


def test_a_cut_entry_says_it_was_cut(tmp_path: Path) -> None:
    """Codex: „Upload fertig … nur simuliert“ must never look like a plain success after a silent cut."""
    from datetime import datetime

    from ace_desktop.action_log import asks_about_today

    log = ActionLog(tmp_path / "actions.jsonl", clock=lambda: datetime(2026, 11, 7, 12, 0))
    log.note("social.post", ok=True, text="Upload fertig " + "x" * 300 + " nur simuliert", kind="call")
    day = log.facts(question="Was hast du heute erreicht?")
    assert "ALLE Einträge von heute" in day and "(gekürzt — der Rest fehlt" in day
    assert asks_about_today("Was hast du heute geleistet?")
    log.note("social.post", ok=True, text="Upload fertig " + "y" * 700 + " nur simuliert", kind="call")
    assert log.recent(1)[0]["text"].endswith("(gekürzt — der Rest fehlt, nichts daraus schließen)")  # stored


def test_a_kernel_error_is_logged_with_its_reason_not_just_error(tmp_path: Path) -> None:
    """20.11.: the kernel names the reason in ``message_de`` — the log said only „error“, so the self-repair
    offered to fix a logged-out Claude and Ace's own record lost why a call failed."""

    class Outcome:
        ok, result, status = False, None, "error"
        error = {
            "code": "TOOL_FAILED",
            "message_de": "Ich sehe gerade nichts: Not logged in",
            "retryable": False,
        }

    class Executor:
        def execute(self, name: str, args: dict, ctx: object) -> Outcome:
            return Outcome()

    log, executor = _log(tmp_path), Executor()
    log.wrap(executor, sensitive=lambda name: False)
    executor.execute("pc.do", {"goal": "x"}, None)
    assert log.recent(1)[0]["text"] == "Ich sehe gerade nichts: Not logged in"


def test_the_intro_of_a_day_summary_is_no_claim_but_an_action_still_is(tmp_path: Path) -> None:
    """22.11. live check: „Heute habe ich zwei Sachen gemacht:“ replaced a true summary of the day."""
    log = _log(tmp_path)
    for intro in ("Heute habe ich zwei Sachen gemacht:", "Ich habe heute einiges erledigt.",
                  "Bisher habe ich nicht viel geschafft."):  # fmt: skip
        assert check(intro, log, said_by_noah="") is None, intro
    for lie in (
        "Ich habe ein paar Sachen gelöscht.",
        "Ich habe zwei Videos gemacht.",
        "Ich habe ein paar Videos gemacht.",
        "Ich habe einiges an Videos gemacht.",
        "Ich habe zwei Videos über diese Dinge gemacht.",
        "Ich habe Folgendes gemacht: zwei Videos.",
    ):
        assert check(lie, log, said_by_noah="") == HONEST, lie
    # the live sentence: the intro is free, the statement after it is checked by itself
    assert check("Heute habe ich zwei Sachen gemacht: Ich habe das Wetter nachgeschaut.", log,
                 said_by_noah="") is None  # fmt: skip
    assert (
        check(
            "Heute habe ich bisher nur eine Sache gemacht: die Wetter-Suche für morgen.", log, said_by_noah=""
        )
        is None
    )
    # „nichts“ is deliberately no negation (Codex r1–r6): too careful here, never a lie through
    for lie in ("Heute habe ich zwei Sachen gemacht: Ich habe dir ein Video erstellt.",
                "Ich habe nichts anderes als das Video erstellt.",
                "Ich habe nichts gesagt und alles gelöscht.",  # Codex r1: the part after „und“ claims
                "Ich habe die Mail gelesen und an Max geschickt.",
                "Ich habe aus dem Nichts ein Video erstellt.",  # Codex r2: a noun, no negation
                "Ich habe das Video für nichts erstellt.",  # Codex r3: after a preposition, no negation
                "Ich habe das Video für absolut nichts erstellt.",  # Codex r4
                "Ich habe nichts Weiteres als Videos erstellt.",
                "Ich habe nichts (außer Videos) erstellt.",  # Codex r5
                "Ich habe das Video für kein Geld erstellt.",  # Codex r7 (older hole)
                "Heute habe ich zwei Sachen gemacht: die Wetter-Suche, zwei Videos."):  # fmt: skip
        assert check(lie, log, said_by_noah="") == HONEST, lie
