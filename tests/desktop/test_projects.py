"""Auftrags-Agent: plan → „Los“ → steps → files."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import projects as projects_mod
from ace_desktop.projects import (
    MAX_CALLS_PER_DAY,
    ProjectDesk,
    ProjectError,
    ProjectStore,
    Worker,
    defuse_csv,
    parse_plan,
    parse_step,
    project_detail_window,
    projects_window,
    safe_name,
    wants_daily,
)
from ace_desktop.reflex.fastpath import match
from ace_desktop.reflex.projects import parse
from ace_desktop.tools import projects as project_tools
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"

PLAN = {
    "title": "Malbücher für Kinder",
    "summary": "Recherche + eigene Motive + KDP-Checkliste",
    "repeat": "none",
    "steps": [
        {
            "title": "Bestseller recherchieren",
            "kind": "ace",
            "task": "Finde die Top-Malbücher dieses Monats.",
        },
        {"title": "Eigene Motive als Prompts", "kind": "ace", "task": "Schreibe 20 eigene Bild-Prompts."},
        {"title": "Bei KDP hochladen", "kind": "noah", "task": "Lade das PDF bei Amazon KDP hoch."},
    ],
    "noah_needs": ["Konto bei Amazon KDP"],
    "cautions": ["Nur eigene Motive — keine Figuren anderer Verlage."],
}


class Clock:
    now = datetime(2026, 10, 12, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Router:
    def allowed(self, provider: str, data_class: str) -> bool:
        return provider == "claude_cli"


class Cli:
    """Fake claude CLI: a plan when called without tools, a step answer with web tools."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.stdins: list[str] = []
        self.step_answer: dict[str, Any] = {
            "summary": "gefunden",
            "files": [
                {"name": "recherche.md", "content": "# Top\n- Buch A (Quelle: https://example.com)"},
                {"name": "../../böse.md", "content": "x"},
                {"name": "start.bat", "content": "del *"},
                {"name": "preise.csv", "content": 'Titel;Preis\nBuch A;=HYPERLINK("x")\n'},
            ],
            "needs_noah": "",
        }
        self.on_step: Any = None
        self.plan_answer: dict[str, Any] = PLAN

    def __call__(self, argv: list[str], stdin: str, timeout: float) -> str:
        self.calls.append(argv)
        self.stdins.append(stdin)
        web = "--allowedTools" in argv
        if web and self.on_step is not None:
            self.on_step()
        result = json.dumps(self.step_answer if web else self.plan_answer, ensure_ascii=False)
        return json.dumps({"type": "result", "is_error": False, "result": f"```json\n{result}\n```"})


class Kill:
    def __init__(self) -> None:
        self.set_ = False

    def is_set(self) -> bool:
        return self.set_

    def ensure_allowed(self) -> None:
        if self.set_:
            raise RuntimeError("Not-Aus")


def make_desk(
    tmp_path: Path,
    cli: Cli | None = None,
    kill: Kill | None = None,
    *,
    owner: str = "ace-1",
    alive: Any = lambda owner: False,
) -> tuple[ProjectDesk, Cli, Clock]:
    cli, clock = cli or Cli(), Clock()
    store = ProjectStore(Database(tmp_path / "p.db"), clock=clock, owner=owner, alive=alive)
    desk = ProjectDesk(
        store, Worker(router=Router(), runner=cli), tmp_path / "projects", killswitch=kill or Kill()
    )
    return desk, cli, clock


# --- parsing ------------------------------------------------------------------------------------------------
def test_a_plan_is_parsed_strictly() -> None:
    plan = parse_plan(json.dumps(PLAN))
    assert plan.title == "Malbücher für Kinder" and [s.kind for s in plan.steps] == ["ace", "ace", "noah"]
    for broken in (
        {**PLAN, "steps": []},
        {**PLAN, "steps": [{"title": "x", "kind": "shell", "task": "rm -rf"}]},
        {**PLAN, "steps": PLAN["steps"] * 4},  # 12 > 10
    ):
        with pytest.raises(ProjectError):
            parse_plan(json.dumps(broken))
    with pytest.raises(ProjectError):
        parse_plan("Ich kann das leider nicht.")


def test_only_noah_s_own_words_make_an_order_daily() -> None:
    """Codex 2026-10-12: the planner saying "daily" never makes an order repeat."""
    assert parse_plan(json.dumps({**PLAN, "repeat": "daily"})).repeat == "none"
    assert parse_plan(json.dumps(PLAN), daily=True).repeat == "daily"
    assert wants_daily("Guck jeden Tag, welche Roblox-Spiele laufen") and wants_daily("täglich die News")
    assert not wants_daily("Such dir die besten Malbücher")
    # Codex round 2: a negated or quoted „täglich“ never repeats
    assert not wants_daily("Recherchiere das einmal, nicht täglich")
    assert not wants_daily("Keine tägliche Wiederholung, nur die Malbücher")
    assert not wants_daily("Schreib einen Blogpost über „täglich“ als Wort")
    assert wants_daily("Nicht nur heute: guck jeden Tag nach Roblox-Trends")
    assert wants_daily("Erstelle 2 Roblox-Spiele am Tag") and wants_daily("Dann eins pro Tag")
    assert wants_daily("Poste 50 kurze Videos pro Tag")
    assert wants_daily("Erstelle 2 Videos pro Tag und recherchiere dafür aktuelle Trends")
    assert wants_daily("Erstelle nicht nur 2 Videos pro Tag, sondern auch ein Spiel")
    for once in (
        "Was verdiene ich am Tag?",
        "Mach ein Video über zwei Freunde am Tag der Hochzeit",
        "Erstelle nicht mehr als 2 Videos pro Tag",
        "Recherchiere, wie viele Videos MrBeast pro Tag postet",
        "Analysiere Kanäle mit 3 Videos pro Tag",
        "Recherchiere Kanäle, die 3 Videos pro Tag posten",
        "Sind 3 Videos pro Tag sinnvoll?",
    ):
        assert not wants_daily(once), once


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("recherche.md", "recherche.md"),
        ("prompts.csv", "prompts.csv.txt"),  # a table is text to look at (Codex round 3)
        ("spiel.luau", "spiel.luau.txt"),  # code is text to copy, never a file to run
        ("start.bat", "start.bat.txt"),
        ("tool.py", "tool.py.txt"),
        ("seite.html", "seite.html.txt"),
        ("../../böse.md", None),
        ("ordner/datei.md", None),
        ("C:datei.md", None),
        ("datei.md:stream", None),
        ("con.txt", None),
        ("CONIN$", None),
        ("a‮b.md", None),
        ("", None),
    ],
)
def test_result_files_get_flat_harmless_names(name: str, safe: str | None) -> None:
    assert safe_name(name) == safe


def test_csv_cells_that_a_spreadsheet_would_run_are_defused() -> None:
    out = defuse_csv('titel;preis\n=HYPERLINK("http://x");12\n+1;@SUM(A1)\n')
    assert "'=HYPERLINK" in out and "'+1" in out and "'@SUM" in out and "titel;preis" in out


def test_csv_defusing_handles_cr_and_bom_and_stays_linear() -> None:
    """Codex round 3: a bare CR ends a record, a BOM hides the first cell; no quadratic regex."""
    assert defuse_csv("header\r=1+1\r") == "header\r'=1+1\r"
    assert defuse_csv("\ufeff=1+1\r\n") == "\ufeff'=1+1\r\n"
    assert defuse_csv("a b =1") == "a b '=1"  # a space-separated import
    start = time.monotonic()
    defuse_csv("\t" * 199_999 + "x")
    assert time.monotonic() - start < 1.0


@pytest.mark.parametrize("sep", [",", ";", "\t", "|"])
def test_csv_is_safe_whatever_separator_the_spreadsheet_uses(sep: str) -> None:
    """Codex round 2: a comma file with „text;=1+1“ is a formula for a semicolon import."""
    out = defuse_csv('id,note\n1,text;=1+1\n2,"a|  -2+3+cmd"\n3\t =1\n\'=schon\n')
    for line in out.splitlines():
        for cell in line.split(sep):
            assert not cell.lstrip(' "\t').startswith(("=", "+", "-", "@")), (sep, cell)
    assert "'=schon" in out and "''=" not in out  # an already defused cell stays as it is


def test_a_step_answer_keeps_only_valid_unique_files() -> None:
    answer = {
        "summary": "ok",
        "files": [
            {"name": "a.md", "content": "1"},
            {"name": "A.md", "content": "doppelt"},
            {"name": "../x.md", "content": "weg"},
            {"name": "b.md", "content": 5},
        ],
        "needs_noah": "Bitte bei Roblox anmelden",
    }
    result = parse_step(json.dumps(answer))
    assert result.files == (("a.md", "1"),) and result.needs_noah == "Bitte bei Roblox anmelden"
    assert len(result.dropped) == 3  # never silent (Codex round 2)


# --- the desk -----------------------------------------------------------------------------------------------
def planned(desk: ProjectDesk, goal: str = "Such dir die erfolgreichsten Kindermalbücher") -> tuple[str, str]:
    pid, _ = desk.plan(goal, lambda: True)
    assert desk.offer(pid, lambda: True)  # Ace showed + announced it
    return pid, desk.store.get(pid)["plan_hash"]


def los(desk: ProjectDesk, pid: str, digest: str) -> str | None:
    """Noah says „Los“ (the voice hook), then the reflex starts the order."""
    desk.heard("Los")
    return desk.start(pid, digest)


def test_plan_then_los_runs_only_ace_steps_and_lists_noah_s(tmp_path: Path) -> None:
    desk, cli, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    assert desk.store.get(pid)["state"] == "draft" and len(cli.calls) == 1
    planner = cli.calls[0]
    assert planner[planner.index("--tools") + 1] == "" and "--allowedTools" not in planner  # no tools
    token = los(desk, pid, digest)
    assert token
    assert desk.run(pid, token, lambda: True) == "waiting"
    steps = cli.calls[1:]
    assert len(steps) == 2  # only the two "ace" steps ran
    for argv in steps:
        assert argv[argv.index("--tools") + 1] == "WebSearch,WebFetch"
        assert argv[argv.index("--allowedTools") + 1] == "WebSearch,WebFetch"
        assert "--max-turns" in argv
    folder = Path(desk.store.get(pid)["folder"])
    names = sorted(p.name for p in folder.iterdir())
    assert "01-recherche.md" in names and "01-start.bat.txt" in names and "00-UEBERSICHT.md" in names
    assert "01-preise.csv.txt" in names and "01-preise.xlsx" in names
    with zipfile.ZipFile(folder / "01-preise.xlsx") as book:
        sheet = book.read("xl/worksheets/sheet1.xml").decode()
    assert "<f>" not in sheet and sheet.count('t="inlineStr"') == 4  # text cells only, never a formula
    assert "HYPERLINK" in sheet and "Preis" in sheet  # „;“ was read as the separator
    assert not any("böse" in n for n in names) and folder.parent.parent == (tmp_path / "projects").resolve()
    overview = (folder / "00-UEBERSICHT.md").read_text("utf-8")
    assert "Bei KDP hochladen" in overview and "Konto bei Amazon KDP" in overview


def test_a_later_step_sees_the_earlier_step_s_files(tmp_path: Path) -> None:
    """Live test 2026-10-12: with summaries only, step 2 could not read step 1's table."""
    desk, cli, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    desk.run(pid, los(desk, pid, digest), lambda: True)
    assert "Buch A (Quelle" in cli.stdins[2]  # the 2nd step got the 1st step's file text


def test_los_needs_the_announced_fresh_plan_and_starts_it_only_once(tmp_path: Path) -> None:
    desk, _, clock = make_desk(tmp_path)
    pid, _ = desk.plan("Plane mir drei Roblox-Spielideen mit Code", lambda: True)
    digest = desk.store.get(pid)["plan_hash"]
    assert los(desk, pid, digest) is None  # not announced yet: „Los“ cannot mean it
    assert desk.offer(pid, lambda: True)
    assert los(desk, pid, "anderer-plan") is None
    clock.now += timedelta(minutes=11)
    assert los(desk, pid, digest) is None  # „Los“ long after the announcement belongs to something else
    pid2, digest2 = planned(desk, "Plane mir drei andere Roblox-Spielideen")
    assert desk.store.get(pid)["state"] == "expired"  # only ONE plan ever waits
    token = los(desk, pid2, digest2)
    assert token is not None
    with pytest.raises(ProjectError, match="läuft schon"):
        los(desk, pid2, digest2)


def test_a_busy_ace_does_not_use_up_noah_s_los(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    token = los(desk, pid, digest)
    pid2, digest2 = planned(desk, "Recherchiere die besten Etsy-Nischen")
    with pytest.raises(ProjectError, match="bleibt startbar"):
        los(desk, pid2, digest2)
    assert desk.store.get(pid2)["state"] == "draft"
    desk.run(pid, token, lambda: True)
    assert los(desk, pid2, digest2) is not None


def test_the_kill_switch_stops_a_run_and_nothing_of_that_step_is_written(tmp_path: Path) -> None:
    kill = Kill()
    cli = Cli()
    desk, _, _ = make_desk(tmp_path, cli, kill)
    pid, digest = planned(desk, "Lies die schlechten Reviews der App X und plane Fixes")
    token = los(desk, pid, digest)
    cli.on_step = lambda: setattr(kill, "set_", True)  # „Ace stopp“ while the first step works
    assert desk.run(pid, token, lambda: True) == "cancelled"
    assert list(Path(desk.store.get(pid)["folder"]).iterdir()) == []


def test_a_kill_before_the_start_creates_nothing(tmp_path: Path) -> None:
    kill = Kill()
    desk, cli, _ = make_desk(tmp_path, kill=kill)
    pid, digest = planned(desk)
    token = los(desk, pid, digest)
    kill.set_ = True
    assert desk.run(pid, token, lambda: True) == "cancelled"
    assert len(cli.calls) == 1 and not (tmp_path / "projects").exists()


def test_cancel_is_bound_to_the_running_run_only(tmp_path: Path) -> None:
    desk, cli, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    assert not desk.cancel(pid)  # nothing runs: no stale mark for a later run
    token = los(desk, pid, digest)
    cli.on_step = lambda: desk.cancel(pid)
    assert desk.run(pid, token, lambda: True) == "cancelled"


def test_an_unexpected_error_never_leaves_an_order_running(tmp_path: Path, monkeypatch: Any) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    token = los(desk, pid, digest)

    def full(*args: Any) -> int:
        raise OSError("Platte voll")

    monkeypatch.setattr(projects_mod, "_new_file", full)
    assert desk.run(pid, token, lambda: True) == "failed"
    assert desk.store.get(pid)["state"] == "failed" and not desk.busy()


def test_files_are_never_overwritten_and_never_written_through_a_link(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "a.md").write_text("alt", "utf-8")
    with pytest.raises(FileExistsError):
        projects_mod._new_file(folder, "a.md", "neu")
    assert (folder / "a.md").read_text("utf-8") == "alt"
    with pytest.raises(ProjectError):
        projects_mod._new_file(folder, "../b.md", "x")


def test_the_daily_call_budget_is_never_exceeded(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    for _ in range(MAX_CALLS_PER_DAY):
        assert desk.store.take_call()
    assert not desk.store.take_call()
    with pytest.raises(ProjectError, match="aufgebraucht"):
        desk.plan("Recherchiere die besten Etsy-Nischen für Sticker", lambda: True)


def test_a_daily_order_runs_once_per_day_and_noah_can_end_it(tmp_path: Path) -> None:
    desk, _, clock = make_desk(tmp_path)
    pid, digest = planned(desk, "Guck jeden Tag, welche Roblox-Spiele gut laufen")
    assert desk.store.get(pid)["repeat"] == "daily"
    desk.run(pid, los(desk, pid, digest), lambda: True)
    daily = project_tools.DailyOrders(desk)
    assert daily.run_day(lambda: True) == []  # already ran today
    assert desk.store.claim_start(pid, digest, daily=True) is None  # also checked in the claim itself
    clock.now += timedelta(days=1)
    assert len(daily.run_day(lambda: True)) == 1
    assert daily.run_day(lambda: True) == []
    assert desk.store.stop_repeating(pid)
    clock.now += timedelta(days=1)
    assert daily.run_day(lambda: True) == []


def test_a_crash_mid_run_is_not_left_running(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    los(desk, pid, digest)
    again, _, _ = make_desk(tmp_path, owner="ace-2")  # Ace restarts; the old process is gone
    assert again.store.get(pid)["state"] == "failed"


def test_a_run_of_a_still_living_ace_is_left_alone(tmp_path: Path) -> None:
    """Codex round 2: recovery only ends runs whose owning process is gone."""
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    los(desk, pid, digest)
    other, _, _ = make_desk(tmp_path, owner="ace-2", alive=lambda owner: owner == "ace-1")
    assert other.store.get(pid)["state"] == "running"


def test_los_by_voice_answers_only_the_plan_ace_just_announced(tmp_path: Path) -> None:
    """Codex round 2: any other sentence in between withdraws the spoken offer."""
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    desk.heard("Los")  # the answer itself keeps the offer
    desk.heard("Wie wird das Wetter morgen?")
    assert los(desk, pid, digest) is None
    assert desk.store.get(pid)["state"] == "draft"
    assert desk.offer(pid, lambda: True)  # shown again („Zeig mir die Aufträge“)
    assert los(desk, pid, digest) is not None


def test_a_withdrawn_offer_stays_withdrawn_even_if_the_db_failed(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex round 3: the withdrawal happens in memory first."""
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)

    def broken() -> None:
        raise OSError("DB gesperrt")

    monkeypatch.setattr(desk.store, "withdraw_voice_offer", broken)
    desk.heard("Öffne Spotify")
    assert los(desk, pid, digest) is None


def test_a_sentence_while_the_plan_is_being_shown_cancels_the_offer(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, _ = desk.plan("Such dir die erfolgreichsten Kindermalbücher", lambda: True)

    def show() -> bool:
        desk.heard("Wie spät ist es?")
        return True

    assert not desk.offer(pid, show)


def test_an_old_plan_is_not_offered_again(tmp_path: Path) -> None:
    desk, _, clock = make_desk(tmp_path)
    pid, _ = desk.plan("Such dir die erfolgreichsten Kindermalbücher", lambda: True)
    clock.now += timedelta(minutes=31)
    assert not desk.offer(pid, lambda: True)


def test_the_hud_button_works_after_other_sentences(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    desk.heard("Öffne Spotify")
    assert desk.start(pid, digest, button="geraten") is None  # a guessed secret is no button
    assert desk.start(pid, digest, button=desk.button_secret(pid)) is not None  # the shown plan's button


def test_los_approves_the_goal_too(tmp_path: Path) -> None:
    """Codex round 2: the goal goes to every worker, so the approval binds it as well."""
    desk, cli, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    token = los(desk, pid, digest)
    with desk.store._db.transaction() as conn:  # noqa: SLF001 — someone changes the stored goal
        conn.execute("UPDATE projects SET goal='Kauf mir 100 Bitcoin' WHERE id=?", (pid,))
    assert desk.run(pid, token, lambda: True) == "failed"
    assert len(cli.calls) == 1  # no step ever saw the changed goal


def test_a_cancel_during_the_last_write_wins_and_is_told_truthfully(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex round 2: a cancel that answered „ich breche ab“ is never recorded as „fertig“."""
    desk, _, _ = make_desk(tmp_path)
    done: list[str] = []
    desk._on_done = done.append  # noqa: SLF001
    pid, digest = planned(desk)
    token = los(desk, pid, digest)
    real = projects_mod._overview

    def cancelled_meanwhile(*args: Any) -> str:
        assert desk.cancel(pid)
        return real(*args)

    monkeypatch.setattr(projects_mod, "_overview", cancelled_meanwhile)
    assert desk.run(pid, token, lambda: True) == "cancelled"
    assert desk.store.get(pid)["state"] == "cancelled" and done == []


def test_a_settled_run_cannot_be_cancelled_any_more(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    token = los(desk, pid, digest)
    desk._settle(pid, token, "done")  # noqa: SLF001 — its end is decided
    assert not desk.cancel(pid)


def test_the_kill_switch_blocks_a_start_and_a_draft(tmp_path: Path) -> None:
    kill = Kill()
    desk, _, _ = make_desk(tmp_path, kill=kill)
    pid, digest = planned(desk)
    kill.set_ = True
    with pytest.raises(ProjectError, match="Not-Aus"):
        los(desk, pid, digest)
    plan = parse_plan(json.dumps(PLAN))
    with pytest.raises(ProjectError, match="abgebrochen"):
        desk.store.add_draft("Recherchiere die besten Etsy-Nischen", plan, lambda: not kill.set_)


def test_a_claimed_run_that_never_starts_is_ended(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    token = los(desk, pid, digest)
    desk.abandon(pid, token, "Lauf ließ sich nicht starten")
    assert desk.store.get(pid)["state"] == "failed" and not desk.busy()


def test_a_step_whose_files_could_not_be_kept_fails_loudly(tmp_path: Path) -> None:
    cli = Cli()
    big = {"name": "a.md", "content": "€" * 200_000}  # 600 KB as UTF-8 > 400 KB
    cli.step_answer = {"summary": "x", "files": [big], "needs_noah": ""}
    desk, _, _ = make_desk(tmp_path, cli)
    pid, digest = planned(desk)
    assert desk.run(pid, los(desk, pid, digest), lambda: True) == "failed"
    assert "keine Datei" in desk.store.get(pid)["note"]


def test_an_old_table_gets_the_new_columns(tmp_path: Path) -> None:
    db = Database(tmp_path / "old.db")
    db.script(
        "CREATE TABLE projects (id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, plan TEXT NOT "
        "NULL, plan_hash TEXT NOT NULL, state TEXT NOT NULL, repeat TEXT NOT NULL, created_at TEXT NOT NULL, "
        "started_at TEXT, finished_at TEXT, last_run_day TEXT, runs INTEGER NOT NULL DEFAULT 0, "
        "progress TEXT NOT NULL DEFAULT '[]', folder TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '')"
    )
    ProjectStore(db, owner="ace-1")
    names = {row["name"] for row in db.query("PRAGMA table_info(projects)")}
    assert {"offered_at", "run_token", "voice_offer_at", "owner"} <= names


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows")
def test_a_junction_above_the_order_folder_is_refused(tmp_path: Path) -> None:
    """Codex round 2: containment of the whole path, not just the last file name."""
    elsewhere = tmp_path / "woanders"
    elsewhere.mkdir()
    link = tmp_path / "verknuepft"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(elsewhere)], check=True, capture_output=True)
    store = ProjectStore(Database(tmp_path / "p.db"), clock=Clock(), owner="ace-1")
    desk = ProjectDesk(store, Worker(router=Router(), runner=Cli()), link / "projects", killswitch=Kill())
    pid, digest = planned(desk)
    assert desk.run(pid, los(desk, pid, digest), lambda: True) == "failed"
    assert "abgelehnt" in desk.store.get(pid)["note"]
    assert not any(elsewhere.rglob("*.md"))


def test_held_folders_cannot_be_renamed_during_a_run(tmp_path: Path) -> None:
    folder = tmp_path / "lauf"
    folder.mkdir()
    held = projects_mod.HeldFolders()
    held.hold(folder)
    try:
        if sys.platform == "win32":
            with pytest.raises(OSError):
                folder.rename(tmp_path / "weg")
    finally:
        held.close()
    folder.rename(tmp_path / "weg")  # free again after the run


def test_the_windows_validate_against_the_protocol(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, _ = planned(desk)
    window = projects_window(desk.store.all())
    Window.model_validate(window)
    Window.model_validate(project_detail_window(desk.store.get(pid)))
    assert projects_window([])["data"]["empty_text"]
    (item,) = window["data"]["items"]
    assert item["action"].startswith("project_show:")
    assert not any(a["id"].startswith("project_show:") for a in window["actions"])


# --- voice --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        ("Auftrag: Such dir die besten Kindermalbücher und mach eigene, sag mir, was ich hochladen muss.",
         "projects.plan",
         {"goal": "Such dir die besten Kindermalbücher und mach eigene, sag mir, was ich hochladen muss"}),
        ("Ace, neuer Auftrag: guck jeden Tag, welche Roblox-Spiele gut laufen", "projects.plan",
         {"goal": "guck jeden Tag, welche Roblox-Spiele gut laufen"}),
        ("Los", "projects.start", {}),
        ("Leg los!", "projects.start", {}),
        ("Starte den Auftrag", "projects.start", {}),
        ("Brich den Auftrag ab", "projects.cancel", {}),
        ("Zeig mir die Aufträge", "projects.show", {}),
    ],
)  # fmt: skip
def test_reflex(sentence: str, tool: str, args: dict[str, Any]) -> None:
    call = parse(sentence)
    assert call is not None and (call.tool, call.args) == (tool, args)
    hit = match(sentence, {})
    assert hit and hit[0].tool == tool  # reached through the real fastpath, before reminders/news


def test_reflex_leaves_other_sentences() -> None:
    for sentence in ("Auftrag: kurz", "Los geht's mit Musik", "Was ist ein Auftrag?"):
        assert parse(sentence) is None, sentence


def test_the_voice_brain_may_turn_a_big_task_into_a_plan() -> None:
    from ace_desktop.voice.brain_tools import select

    registry = ToolRegistry()

    @registry.tool(domain="projects", operation="plan", mutating=True, name="projects.plan")
    def plan(goal: str) -> str:
        """Plan."""
        return "ok"

    names = [
        s.name for s in select("Such dir die besten Kindermalbücher und verkauf sie bei Amazon", registry)
    ]
    assert "projects.plan" in names
    assert select("Wie geht es dir?", registry) == []


# --- the tools through the kernel ---------------------------------------------------------------------------
@pytest.fixture
def kernel_desk(tmp_path: Path) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="pj",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    cli = Cli()
    store = ProjectStore(Database(tmp_path / "p.db"), owner="ace-1")
    desk = ProjectDesk(
        store, Worker(router=Router(), runner=cli), tmp_path / "projects", killswitch=kernel.killswitch
    )
    said: list[str] = []
    hud = Hud()
    project_tools.register(kernel, hud, desk, said.append)
    return kernel, desk, said, hud


class Hud:
    def __init__(self) -> None:
        self.connected = True
        self.shown: list[dict[str, Any]] = []

    def publish(self, message: dict[str, Any]) -> int:
        self.shown.append(message["payload"])
        return 1  # sent to one Ace-OS


def noah() -> ExecContext:
    ctx = ExecContext(actor="noah", host="desktop", live=True)
    ctx.add_provenance("noah")
    return ctx


def wait_for(cond: Any, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timeout"
        time.sleep(0.02)


def test_noah_plans_and_starts_by_voice_through_the_kernel(kernel_desk: Any) -> None:
    kernel, desk, said, _ = kernel_desk
    out = kernel.executor.execute(
        "projects.plan", {"goal": "Such dir die erfolgreichsten Kindermalbücher"}, noah()
    )
    assert out.ok
    wait_for(lambda: any("Plan steht" in s for s in said))
    desk.heard("Los")
    out = kernel.executor.execute("projects.start", {}, noah())
    assert out.ok
    wait_for(lambda: desk.store.all()[0]["state"] in ("waiting", "done", "failed"))
    assert desk.store.all()[0]["state"] == "waiting"


def test_noah_s_wish_starts_the_order_without_los(kernel_desk: Any) -> None:
    """Noah 2026-11-11: „ich will, dass du …“ is an order — Ace plans, starts at once and says so."""
    kernel, desk, said, hud = kernel_desk
    out = kernel.executor.execute(
        "projects.plan", {"goal": "Such dir die erfolgreichsten Kindermalbücher", "go": True}, noah()
    )
    assert out.ok
    wait_for(lambda: any("Ich lege los" in s for s in said))
    wait_for(lambda: desk.store.all()[0]["state"] in ("waiting", "done", "failed"))
    assert desk.store.all()[0]["state"] == "waiting"
    assert not any("Sag „Los“" in s for s in said)
    time.sleep(0.3)  # the planner thread gives its slot back after the announcement
    hud.connected = False
    assert kernel.executor.execute(
        "projects.plan", {"goal": "Such dir die besten Kindermalbücher", "go": True}, noah()
    ).ok
    wait_for(lambda: any("nicht verbunden" in s for s in said))
    assert desk.store.latest("draft") is not None


def test_only_noah_himself_gives_orders(kernel_desk: Any) -> None:
    kernel, desk, _, _ = kernel_desk
    system = ExecContext(actor="system", host="desktop", live=False)
    assert not kernel.executor.execute("projects.plan", {"goal": "Recherchiere irgendwas Langes"}, system).ok
    tainted = noah()
    tainted.add_provenance("web", "https://example.com")
    assert not kernel.executor.execute("projects.plan", {"goal": "Recherchiere irgendwas Langes"}, tainted).ok
    assert desk.store.all() == []


def test_a_plan_ace_os_never_showed_cannot_be_started(kernel_desk: Any) -> None:
    """Codex round 2: „Los“ only for a plan whose window really arrived; „Zeig mir die Aufträge“ shows it."""
    kernel, desk, said, hud = kernel_desk
    hud.connected = False
    assert kernel.executor.execute(
        "projects.plan", {"goal": "Such dir die besten Kindermalbücher"}, noah()
    ).ok
    wait_for(lambda: any("nicht verbunden" in s for s in said))
    assert not kernel.executor.execute("projects.start", {}, noah()).ok
    hud.connected = True
    assert kernel.executor.execute("projects.show", {}, noah()).ok
    assert any(w["id"].startswith("project-detail-") for w in hud.shown)
    assert not kernel.executor.execute("projects.start", {}, noah()).ok  # shown is not approved
    desk.heard("Los")
    assert kernel.executor.execute("projects.start", {}, noah()).ok


def test_naming_an_order_needs_the_button_s_secret(kernel_desk: Any) -> None:
    """Codex round 3: a tool call that names an order is not proof of a click on its button."""
    kernel, desk, said, _ = kernel_desk
    assert kernel.executor.execute(
        "projects.plan", {"goal": "Such dir die besten Kindermalbücher"}, noah()
    ).ok
    wait_for(lambda: any("Plan steht" in s for s in said))
    pid = desk.store.latest("draft")["id"]
    desk.heard("Wie wird das Wetter?")  # the spoken offer is gone
    assert not kernel.executor.execute("projects.start", {"project": pid}, noah()).ok
    assert not kernel.executor.execute("projects.start", {"project": pid, "button": "x" * 32}, noah()).ok
    secret = desk.button_secret(pid)
    assert kernel.executor.execute("projects.start", {"project": pid, "button": secret}, noah()).ok


def test_an_offer_alone_is_never_an_approval(tmp_path: Path) -> None:
    """Codex round 4: only Noah's own „Los“ (heard by the voice/Telegram hook) starts; and a „Los“ said
    before the offer never approves a plan that is offered afterwards."""
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    assert desk.start(pid, digest) is None  # e.g. a tool call right after „Zeig mir die Aufträge“
    desk.heard("Los")
    assert desk.offer(pid, lambda: True)  # offered again after the „Los“
    assert desk.start(pid, digest) is None
    desk.heard("Los")
    assert desk.start(pid, digest) is not None


def test_one_los_is_one_attempt(tmp_path: Path) -> None:
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    desk.heard("Los")
    assert desk.start(pid, "falsch") is None
    assert desk.start(pid, digest) is None  # used up


def test_no_issued_secret_means_no_button_even_after_a_restart(tmp_path: Path) -> None:
    """Codex round 4: the missing-entry default must never be a valid secret."""
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    again, _, _ = make_desk(tmp_path, owner="ace-2")  # Ace restarted: no secrets in memory
    for guess in ("-", "", "x"):
        assert again.start(pid, digest, button=guess) is None
    assert again.store.get(pid)["state"] == "draft"


def test_a_failed_store_keeps_the_decided_end_state(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex round 4: if storing the end fails, the retry stores the SAME decision."""
    desk, _, _ = make_desk(tmp_path)
    pid, digest = planned(desk)
    token = los(desk, pid, digest)
    real, calls = desk.store.finish, []

    def flaky(*args: Any) -> None:
        calls.append(args[2])
        if len(calls) == 1:
            raise OSError("DB gesperrt")
        real(*args)

    monkeypatch.setattr(desk.store, "finish", flaky)
    with pytest.raises(OSError):
        desk._settle(pid, token, "done")  # noqa: SLF001
    assert not desk.cancel(pid)  # decided: too late to cancel
    assert desk._settle(pid, token, "failed", "x") == "done"  # noqa: SLF001
    assert calls == ["done", "done"] and desk.store.get(pid)["state"] == "done"


def test_a_step_answer_with_a_wrong_files_shape_is_an_error() -> None:
    with pytest.raises(ProjectError):
        parse_step(json.dumps({"summary": "x", "files": {"name": "a.md", "content": "y"}}))


def test_an_empty_step_answer_is_no_result() -> None:
    """Codex round 5: „{}“ never counts as a finished step."""
    with pytest.raises(ProjectError, match="leer"):
        parse_step("{}")
    assert parse_step(json.dumps({"summary": "nichts gefunden"})).summary == "nichts gefunden"


def test_los_while_the_plan_is_still_being_made_says_so(kernel_desk: Any) -> None:
    """Live test 2026-10-13: „Los“ came before the plan stood → „Kein Plan wartet“ confused Noah."""
    kernel, desk, _, _ = kernel_desk
    desk._planning = True  # noqa: SLF001 — the worker is still thinking
    assert desk.state() == "planning"
    desk.heard("Los")
    out = kernel.executor.execute("projects.start", {}, noah())
    assert not out.ok and "plane noch" in out.error["message_de"]
    desk._planning = False  # noqa: SLF001
    assert desk.state() is None


def test_the_newest_order_is_told_with_what_it_needs_from_noah() -> None:
    """Live 11.11.: Ace showed the „Aufträge“ window, then said ten times it could not see or read it."""
    import json as _json

    from ace_desktop.projects import projects_brief

    steps = [{"title": "Skript schreiben", "kind": "ace"}, {"title": "Skript ausführen", "kind": "noah"}]
    plan = {"steps": steps}
    row = {"title": "Video-Pfad prüfen", "state": "running", "plan": _json.dumps(plan),
           "progress": _json.dumps([{"state": "erledigt"}, {"state": "wartet"}])}  # fmt: skip
    said = projects_brief([row, {**row, "title": "alt"}])
    assert "Video-Pfad prüfen" in said and "läuft" in said and "Schritt 2: Skript ausführen" in said
    assert "alt" not in said
    assert "Von dir" not in projects_brief([{**row, "state": "done"}])
    early = projects_brief([{**row, "progress": "[]"}])
    assert "Gerade bei Schritt 1: Skript schreiben" in early and "Von dir" not in early
    assert "beginnt mit Schritt 1" in projects_brief([{**row, "state": "draft", "progress": "[]"}])
    assert projects_brief([]) == ""


def _brain_desk(tmp_path: Path, brain: bool) -> tuple[ProjectDesk, Cli, list[tuple[str, str, str]]]:
    cli, clock = Cli(), Clock()
    cli.plan_answer = {**PLAN, "brain": True} if brain else PLAN
    cli.step_answer = {
        "summary": "Notiz geschrieben",
        "files": [
            {"name": "Brain_Trading_Risiko.md", "content": "# Risiko\n1 % je Trade [[Trading]]"},
            {"name": "notizplan.md", "content": "Hilfsdatei"},
        ],
        "needs_noah": "",
    }
    filed: list[tuple[str, str, str]] = []

    def to_brain(name: str, text: str, order: str, go: Any) -> str:
        assert go() is True  # the run's stop guard reaches the vault writes
        filed.append((name, text, order))
        if name.startswith("02-"):
            raise RuntimeError("Diese Seite gibt es schon — nichts überschrieben.")
        return "Trading-Risiko"

    store = ProjectStore(Database(tmp_path / "p.db"), clock=clock, owner="ace-1", alive=lambda owner: False)
    names = lambda: ["Trading", "Noah", "Markt-Puls-2026-11-17"]  # noqa: E731
    desk = ProjectDesk(
        store, Worker(router=Router(), runner=cli, brain_names=names), tmp_path / "projects",
        killswitch=Kill(), to_brain=to_brain,
    )  # fmt: skip
    return desk, cli, filed


def test_noah_18_11_a_brain_plan_files_its_notes_without_noah(tmp_path: Path) -> None:
    """Live 18.11.: the order asked Noah for `vault-liste.txt` and to copy the notes into the vault. Now the
    planner flags a Brain order, the plan shows it, Noah's „Los“ approves it — then Ace files the notes."""
    desk, cli, filed = _brain_desk(tmp_path, brain=True)
    pid, digest = planned(desk, "Erweitere mein Brain um Trading-Wissen")
    assert "Brain_<Thema>.md" in " ".join(cli.calls[0])  # the planner is told how a Brain order works
    assert "[[Noah]]" not in cli.stdins[0]  # the planner never sees the note names (Codex r2)
    detail = json.dumps(project_detail_window(desk.store.get(pid)), ensure_ascii=False)
    assert "Ins Brain" in detail  # shown before „Los“
    desk.run(pid, los(desk, pid, digest), lambda: True)
    steps = cli.stdins[1:]
    assert all("<brain>" in s and "[[Noah]]" in s for s in steps)  # after „Los“: the real names
    assert all("Markt-Puls-2026-11-17" not in s for s in steps)  # dated pages are no link targets
    assert [f[0] for f in filed] == ["01-Brain_Trading_Risiko.md", "02-Brain_Trading_Risiko.md"]
    assert filed[0][2] == PLAN["title"]  # the helper file never goes in
    overview = (Path(desk.store.get(pid)["folder"]) / "00-UEBERSICHT.md").read_text("utf-8")
    assert "## Ins Brain gelegt" in overview and "[[Trading-Risiko]]" in overview
    assert "02-Brain_Trading_Risiko.md: nicht abgelegt (Diese Seite gibt es schon" in overview


def test_an_order_without_the_brain_flag_never_touches_the_brain(tmp_path: Path) -> None:
    """Codex r1/r2: a Brain word in the goal alone is no order to write into it — only the approved flag."""
    desk, cli, filed = _brain_desk(tmp_path, brain=False)
    pid, digest = planned(desk, "Vergleiche mein Brain mit Notion und erweitere den Bericht um eine Tabelle")
    desk.run(pid, los(desk, pid, digest), lambda: True)
    assert filed == [] and not any("<brain>" in s or "[[Noah]]" in s for s in cli.stdins)
    plan = projects_mod.plan_of(desk.store.get(pid))
    assert plan.brain is False and "brain" not in plan.as_dict()  # old plans keep their hash


def test_the_brain_flag_is_part_of_what_los_approves() -> None:
    plain = parse_plan(json.dumps(PLAN))
    flagged = parse_plan(json.dumps({**PLAN, "brain": True}))
    assert flagged.brain and not plain.brain
    assert not parse_plan(json.dumps({**PLAN, "brain": "true"})).brain  # only a real true counts
    assert projects_mod.order_hash("x", plain) != projects_mod.order_hash("x", flagged)


def test_codex_r4_a_brain_plan_without_a_brain_says_so(tmp_path: Path) -> None:
    cli, clock = Cli(), Clock()
    cli.plan_answer = {**PLAN, "brain": True}
    cli.step_answer = {
        "summary": "x",
        "files": [{"name": "Brain_Risiko.md", "content": "y"}],
        "needs_noah": "",
    }
    store = ProjectStore(Database(tmp_path / "p.db"), clock=clock, owner="ace-1", alive=lambda owner: False)
    desk = ProjectDesk(store, Worker(router=Router(), runner=cli), tmp_path / "projects", killswitch=Kill())
    pid, digest = planned(desk, "Erweitere mein Brain um Trading-Wissen")
    desk.run(pid, los(desk, pid, digest), lambda: True)
    overview = (Path(desk.store.get(pid)["folder"]) / "00-UEBERSICHT.md").read_text("utf-8")
    assert "Brain nicht gefunden" in overview and "01-Brain_Risiko.md" in "\n".join(
        p.name for p in Path(desk.store.get(pid)["folder"]).iterdir()
    )


def test_codex_r8_a_stop_after_filing_keeps_the_record_of_what_went_into_the_brain(tmp_path: Path) -> None:
    desk, cli, filed = _brain_desk(tmp_path, brain=True)
    cli.step_answer = {"summary": "x", "files": [{"name": "Brain_A.md", "content": "y"}], "needs_noah": ""}
    stop = {"now": False}
    real = desk._to_brain

    def to_brain(name: str, text: str, order: str, go: Any) -> str:
        page = real(name, text, order, go)  # type: ignore[misc]
        stop["now"] = True
        return page

    desk._to_brain = to_brain
    pid, digest = planned(desk, "Erweitere mein Brain um Trading-Wissen")
    assert desk.run(pid, los(desk, pid, digest), lambda: not stop["now"]) == "cancelled"
    overview = (Path(desk.store.get(pid)["folder"]) / "00-UEBERSICHT.md").read_text("utf-8")
    assert "[[Trading-Risiko]]" in overview and len(filed) == 1  # recorded, and nothing filed after the stop


@pytest.mark.parametrize(
    "text", ["Nichts.", "Nichts von Noah.", "Nein", "Keine.", "Nichts zwingend!", " nichts nötig "]
)
def test_a_pure_nothing_is_no_task(text: str) -> None:
    assert projects_mod.is_nothing(text)


@pytest.mark.parametrize(
    "text",
    [
        "Nichts zwingend. Optional: Ace täglich starten.",  # the rest goes to „hint“, never hides here
        "Nichts nötig. Außer deiner Freigabe.",
        "Nichts nötig. Hinweis: Du musst dich anmelden, bevor Ace fortfahren kann.",
        "Nichts – außer deiner Freigabe.",
        "Nichts ... außer deiner Freigabe.",
        "Nichts geht ohne deinen Login bei Roblox.",
        "Keine Ahnung, welcher Shop — bitte nennen.",
        "Bitte bei Roblox anmelden",
    ],
)
def test_anything_more_than_nothing_stays_a_task(text: str) -> None:
    assert not projects_mod.is_nothing(text)


def test_an_order_with_only_optional_things_for_noah_is_done(tmp_path: Path) -> None:
    """The real case 22.11.: all of Ace's steps done, the model wrote „Nichts von Noah. …“ and the plan
    „Nichts zwingend. Optional: …“ — the order said „fertig — Schritte warten auf dich“."""
    cli = Cli()
    cli.plan_answer = {
        **PLAN,
        "steps": [s for s in PLAN["steps"] if s["kind"] == "ace"],
        "noah_needs": ["Nichts."],
    }
    cli.step_answer = {
        "summary": "gefunden",
        "files": [{"name": "a.md", "content": "x"}],
        "needs_noah": "Nichts von Noah.",
        "hint": "Die Dateien legt Ace selbst ab.",
    }
    desk, _, _ = make_desk(tmp_path, cli)
    pid, digest = planned(desk)
    assert desk.run(pid, los(desk, pid, digest), lambda: True) == "done"
    row = desk.store.get(pid)
    text = project_detail_window(row)["data"]["text"]
    assert "Was Ace von dir braucht" not in text
    assert "Hinweis: Die Dateien legt Ace selbst ab." in text
    overview = next(Path(row["folder"]).glob("00-UEBERSICHT.md")).read_text(encoding="utf-8")
    assert "## Für dich" not in overview
    cli.step_answer = {**cli.step_answer, "needs_noah": "Bitte bei Roblox anmelden"}
    pid2, digest2 = planned(desk, "Such dir die besten Roblox-Spiele")
    assert desk.run(pid2, los(desk, pid2, digest2), lambda: True) == "waiting"


def test_codex_round_21_the_button_lives_as_long_as_the_draft(tmp_path: Path) -> None:
    """21.14: the 10 minutes bind a spoken „Los“; the button on the shown plan works for the draft's 30."""
    desk, _, clock = make_desk(tmp_path)
    pid, digest = planned(desk)
    clock.now += timedelta(minutes=11)
    assert los(desk, pid, digest) is None  # by voice: too late
    assert desk.start(pid, digest, button=desk.button_secret(pid)) is not None  # the button: still fine


def test_codex_round_21_a_cancel_while_planning_stops_the_plan(tmp_path: Path) -> None:
    """21.09: „Brich den Auftrag ab“ during planning — the plan is never stored, shown or started."""
    desk, _, _ = make_desk(tmp_path)
    shown: list[str] = []

    def go() -> bool:
        assert desk.abort_planning()
        return True

    with pytest.raises(ProjectError, match="abgebrochen"):
        desk.plan("Plane mir drei Roblox-Spielideen mit Code", go, lambda pid, plan: shown.append(pid))
    assert shown == [] and desk.store.latest("draft") is None
    assert not desk.abort_planning()  # nothing is being planned any more


def test_codex_round_21_r2_a_cancel_during_the_announcement_still_wins(tmp_path: Path) -> None:
    """21.09 r2: „Brich ab“ while the plan is being shown — it is dropped, never startable."""
    desk, _, _ = make_desk(tmp_path)

    def announce(pid: str, plan: Any) -> None:
        assert desk.offer(pid, lambda: True)
        assert desk.abort_planning()

    with pytest.raises(ProjectError, match="abgebrochen"):
        desk.plan("Plane mir drei Roblox-Spielideen mit Code", lambda: True, announce)
    assert desk.store.latest("draft") is None and not desk.abort_planning()


def test_a_second_daily_order_says_that_the_first_still_runs(kernel_desk: Any) -> None:
    kernel, _desk, said, _hud = kernel_desk

    def order(goal: str, go: bool) -> None:
        heard = len(said)
        assert kernel.executor.execute("projects.plan", {"goal": goal, "go": go}, noah()).ok
        wait_for(lambda: len(said) > heard)

    order("Erstelle 2 Roblox-Spiele am Tag", go=True)  # running: it repeats (a draft would just expire)
    wait_for(lambda: _desk.store.all()[0]["state"] != "running")
    order("Erstelle jeden Tag ein Roblox-Spiel", go=False)
    assert "läuft noch täglich" not in said[0] and "läuft noch täglich" in said[-1]


def test_roblox_video_is_never_an_order_and_matches_its_own_skill() -> None:
    """Noah 17.12.: „Roblox-Kurzvideo … planen und bauen“ became an order asking Noah for Studio, an editor
    and accounts. The video wish is refused as an order (the brain falls back to ``studio.roblox_video``)
    and the real skills pick the video skill, not the game one."""
    from ace_desktop.skills import SkillLibrary

    wish = "Roblox-Kurzvideo „Security Guard“ planen und bauen"
    with pytest.raises(ProjectError, match="studio_roblox_video"):
        projects_mod.clean_goal(wish)
    assert projects_mod.is_roblox_video("Mach ein Roblox Short über Room 313")
    assert not projects_mod.is_roblox_video("Plane mir drei Roblox-Spielideen mit Code")
    # reversed word order (Codex r1): the video word may come first
    assert projects_mod.is_roblox_video("Plane ein Kurzvideo im Roblox-Stil")
    assert projects_mod.is_roblox_video("Plane ein Video über Roblox")
    library = SkillLibrary(Path(__file__).parents[2] / "skills")
    assert "roblox-video" in [s.name for s in library.match(wish, "auftrag")]
    assert "roblox-spiel" not in [s.name for s in library.match("Roblox-Kurzvideo bauen", "auftrag")]
    assert [s.name for s in library.match("Plane mir ein Roblox-Spiel", "auftrag")] == ["roblox-spiel"]


def test_a_second_plan_call_in_the_same_turn_is_refused_before_the_promise(
    kernel_desk: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live 17.12.: one sentence named two videos → two plan calls → „Mach ich“ twice, then the second thread
    said „Ich plane gerade schon …“. Now the second call fails up front and says nothing else."""
    import threading

    kernel, desk, said, _ = kernel_desk
    release = threading.Event()
    monkeypatch.setattr(desk, "plan", lambda *a, **k: release.wait(10))
    goal = {"goal": "Such dir die erfolgreichsten Kindermalbücher", "go": True}
    first = kernel.executor.execute("projects.plan", goal, noah())
    second = kernel.executor.execute("projects.plan", goal, noah())
    assert first.ok and not second.ok and "schon" in str(second.error or second)
    release.set()
    time.sleep(0.3)  # the thread ends and gives the slot back
    assert kernel.executor.execute("projects.plan", goal, noah()).ok
    release.set()


def test_the_order_agent_is_told_what_ace_already_has(tmp_path: Path) -> None:
    """Live 17.12.: the plan asked Noah for Studio, an editor and accounts. Planner and steps now get Ace's
    abilities + the social.yaml channels (labels only, never an account id)."""
    from ace_desktop.assistant import order_abilities

    (tmp_path / "social.yaml").write_text(
        "enabled: true\nchannels:\n  tt-clips:\n    platform: tiktok\n    label: 'TikTok 6demoboy7'\n"
        "    account_id: SECRET-ID-123\n",
        encoding="utf-8",
    )
    cli = Cli()
    worker = Worker(router=Router(), runner=cli, abilities=order_abilities(tmp_path))
    plan = worker.plan("Mach etwas Großes", "2026-12-17", lambda: True)
    prompt = cli.stdins[0]
    assert "studio.roblox_video" in prompt and "TikTok 6demoboy7 (Entwurf)" in prompt
    assert "SECRET-ID-123" not in prompt
    worker.step("Mach etwas Großes", plan, 0, "", "2026-12-17", lambda: True)
    assert "<aces_faehigkeiten>" in cli.stdins[1]
    # a broken provider never stops an order
    broken = Worker(router=Router(), runner=Cli(), abilities=lambda: 1 / 0)
    broken.plan("Mach etwas Großes", "2026-12-17", lambda: True)
