"""M9a, Codex round 2 (6.11.): proof per claimed action and per instance, whole links, more path forms."""

from __future__ import annotations

from pathlib import Path

from ace_desktop.action_log import ActionLog
from ace_kernel.honesty import HONEST, check, ungrounded_links


def _log(tmp_path: Path) -> ActionLog:
    return ActionLog(tmp_path / "actions.jsonl")


def test_an_old_video_never_backs_a_new_one_still_being_made(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text=r"Fertig: `C:\Ace2.0-public\data\videos\a\clip_01_Alt.mp4`")
    log.note(
        "studio.short_video", ok=True, text="Ich mache das Video — dauert ein paar Minuten.", kind="call"
    )
    assert check("Dein Video ist fertig.", log, said_by_noah="") == HONEST
    log.note("studio.short_video", ok=True, text=r"Fertig: `C:\Ace2.0-public\data\videos\b\clip_01_Neu.mp4`")
    assert check("Dein Video ist fertig.", log, said_by_noah="") is None


def test_a_failure_after_a_success_cancels_the_proof(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Fertig: `x.mp4`")
    log.note("studio.short_video", ok=False, text="Kein Video: Limit")
    assert check("Das Video ist fertig.", log, said_by_noah="") == HONEST


def test_a_negated_part_never_covers_an_affirmative_one(tmp_path: Path) -> None:
    log = _log(tmp_path)
    assert check("Ich habe nichts gelöscht, aber das Video ist fertig.", log, said_by_noah="") == HONEST


def test_every_claimed_action_needs_its_own_proof(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("studio.short_video", ok=True, text="Fertig: `x.mp4`")
    assert check("Das Video ist fertig.", log, said_by_noah="") is None
    assert (
        check("Das Video ist fertig und ich habe es dir per Telegram geschickt.", log, said_by_noah="")
        == HONEST
    )


def test_a_link_cut_off_in_the_shortened_text_is_never_trusted(tmp_path: Path) -> None:
    log = _log(tmp_path)
    long_link = "https://host.example/" + "a" * 700 + "/video.mp4"
    log.note("connector.drive_save", ok=True, text=f"Abgelegt: {long_link}")
    cut = log.recent(1)[0]["text"].split(" ")[1]  # the cut link itself (the cut is marked after it)
    assert cut != long_link and ungrounded_links(cut, log, said_by_noah="") == [cut]
    assert ungrounded_links(long_link, log, said_by_noah="") == []


def test_relative_and_posix_media_paths_are_checked(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for path in ("./horror.mp4", "videos/2026/clip_01.mp4", "/tmp/horror.mp4"):
        assert check(f"Es liegt unter {path}", log, said_by_noah="") == HONEST, path
    assert check("Das ist eine und/oder Frage.", log, said_by_noah="") is None  # no file, no path
