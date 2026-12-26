"""M6f Brain-Keeper (PLAN §14): Markt-Puls + Video-Trends land in the vault incl. index.md/log.md."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.brain_keeper import (
    MARKT_PULS,
    RETRY_AFTER,
    BrainError,
    BrainKeeper,
    Researcher,
    Vault,
    clean_body,
    parse_research,
)
from ace_kernel.db import Database

INDEX = """---
type: index
title: Index
created: 2026-07-08
updated: 2026-09-15
---

# Index

## Concepts
- [[Viral-Video-Playbook]] — was viral macht

## Sources
- [[Markt-Puls-2026-10-02]] — BTC flach
"""
LOG = """---
type: log
title: Log
created: 2026-07-08
---

# Log

Append-only timeline.

## [2026-10-02] maintain | alter Lauf
Text.
"""
OVERVIEW = """---
type: overview
title: Overview
created: 2026-07-08
updated: 2026-09-15
---

## Recently added

- 2026-09-15 — alter Eintrag
"""
TRADING = """---
type: domain
title: Trading
created: 2026-07-08
updated: 2026-09-15
---

## Markt-Puls Crypto (datiert, aktuellste zuerst)
- [[Markt-Puls-2026-10-02]] — BTC flach

## Forex-Puls
"""
CONTENT = """---
type: domain
title: Content
created: 2026-07-08
updated: 2026-09-15
---

- Aktuelle Ideen & Trends → datierte `sources/Video-Trends-*` (neueste:
  [[Video-Trends-2026-09-15]])
"""


class Kill:
    def __init__(self) -> None:
        self.on = False

    def is_set(self) -> bool:
        return self.on

    def ensure_allowed(self) -> None:
        if self.on:
            raise RuntimeError("Not-Aus")


class Router:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    def allowed(self, provider: str, data_class: str) -> bool:
        return self.ok and provider == "claude_cli" and data_class == "public"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 4, 8, 30, tzinfo=UTC)  # 10:30 Berlin

    def __call__(self) -> datetime:
        return self.now


BODY = "## Zahlen\n- **BTC:** ~$76k (Quellen streuen)\n" + "- Punkt mit Inhalt für die Seite.\n" * 12
SOURCES = [{"title": "CoinDesk — BTC", "url": "https://www.coindesk.com/price/bitcoin"},
           {"title": "The Block", "url": "https://www.theblock.co/news/x"}]  # fmt: skip


def answer(**over: Any) -> dict[str, Any]:
    data = {"new": True, "summary": "BTC ~$76k, Funding sinkt", "log": "Funding-Reset bestätigt.",
            "body": BODY, "sources": SOURCES}  # fmt: skip
    data.update(over)
    return data


class Runner:
    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, argv: list[str], stdin: str, timeout: float) -> str:
        self.calls.append((argv, stdin))
        data = self.answers.pop(0) if self.answers else answer()
        return json.dumps({"type": "result", "is_error": False, "result": json.dumps(data)})


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "AI Brain"
    for rel, text in {
        "wiki/index.md": INDEX,
        "wiki/log.md": LOG,
        "wiki/overview.md": OVERVIEW,
        "wiki/domains/Trading.md": TRADING,
        "wiki/domains/Content.md": CONTENT,
        "wiki/sources/Markt-Puls-2026-10-02.md": "# Markt-Puls 2026-10-02\nBTC flach bei $77k.\n",
        "wiki/sources/Video-Trends-2026-09-15.md": "# Video-Trends\nRecent Flops.\n",
        "raw/notiz.md": "Noahs Rohquelle",
    }.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, "utf-8", newline="\n")
    return root


def keeper(root: Path, runner: Runner, tmp_path: Path, **kw: Any) -> tuple[BrainKeeper, Clock, Kill]:
    clock, kill = Clock(), Kill()
    k = BrainKeeper(
        db=Database(tmp_path / "b.db"),
        vault=Vault(root),
        researcher=Researcher(router=kw.pop("router", Router()), runner=runner),
        killswitch=kill,
        clock=clock,
        **kw,
    )
    return k, clock, kill


def read(root: Path, rel: str) -> str:
    return (root / "wiki" / rel).read_text("utf-8")


def snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): p.read_text("utf-8") for p in sorted(root.rglob("*.md"))}


def test_daily_run_files_both_pages_like_the_schema_says(vault: Path, tmp_path: Path) -> None:
    runner = Runner(answer(), answer(summary="2 neue Formate: Recent Flops 2.0"))
    k, _, _ = keeper(vault, runner, tmp_path)
    notes = k.run_day()
    assert notes == ["Markt-Puls: neue Seite im Vault", "Video-Trends: neue Seite im Vault"]
    page = read(vault, "sources/Markt-Puls-2026-10-04.md")
    assert page.startswith("---\ntype: source\ntitle: Markt-Puls 2026-10-04\ncreated: 2026-10-04\n")
    assert '"[[Markt-Puls-2026-10-02]]"' in page and "[[Trading]]" in page
    assert "## Quellen\n- CoinDesk — BTC: https://www.coindesk.com/price/bitcoin" in page
    assert read(vault, "sources/Video-Trends-2026-10-04.md").count("# Video-Trends & Ideen — 2026-10-04") == 1
    index = read(vault, "index.md")
    assert "updated: 2026-10-04" in index
    assert (
        max(index.index("[[Video-Trends-2026-10-04]]"), index.index("[[Markt-Puls-2026-10-04]]"))
        < index.index("[[Markt-Puls-2026-10-02]]")
        < index.index("## Sources") + 200
    )  # newest first, right under "## Sources"
    trading = read(vault, "domains/Trading.md")
    assert trading.index("[[Markt-Puls-2026-10-04]]") < trading.index("[[Markt-Puls-2026-10-02]]")
    assert "(neueste:\n  [[Video-Trends-2026-10-04]])" in read(vault, "domains/Content.md")
    assert "- 2026-10-04 — **Ace Brain-Keeper:** [[Markt-Puls-2026-10-04]]" in read(vault, "overview.md")
    log = read(vault, "log.md")
    assert log.count("## [2026-10-04] maintain | Ace Brain-Keeper") == 1  # exactly ONE entry
    assert log.index("## [2026-10-04]") < log.index("## [2026-10-02]")
    assert read(vault, "../raw/notiz.md") == "Noahs Rohquelle"
    # the researcher is boxed in: web tools only, no files, no MCP, never asks
    argv, stdin = runner.calls[0]
    assert argv[argv.index("--tools") + 1] == "WebSearch,WebFetch" and "dontAsk" in argv
    assert '{"mcpServers":{}}' in argv and "BTC flach bei $77k" in stdin


def test_second_run_the_same_day_changes_nothing(vault: Path, tmp_path: Path) -> None:
    runner = Runner()
    k, _, _ = keeper(vault, runner, tmp_path)
    k.run_day()
    before, calls = snapshot(vault), len(runner.calls)
    assert k.run_day() == [] and snapshot(vault) == before and len(runner.calls) == calls


def test_page_of_the_old_task_is_left_alone(vault: Path, tmp_path: Path) -> None:
    (vault / "wiki/sources/Markt-Puls-2026-10-04.md").write_text("vom alten Task", "utf-8")
    runner = Runner(answer())  # only Video-Trends researches
    k, _, _ = keeper(vault, runner, tmp_path)
    assert k.run_day()[0] == "Markt-Puls: gab es heute schon"
    assert read(vault, "sources/Markt-Puls-2026-10-04.md") == "vom alten Task" and len(runner.calls) == 1


def test_hostile_web_content_is_cleaned() -> None:
    body = clean_body(
        "---\ntitle: gekapert\n---\n# Neue H1\n<script>alert(1)</script> Text\n![[raw/notiz.md]] "
        "![x](https://t.co/p.png)\n"
        "[klick](file:///C:/Users/olduser/.env) [ok](https://example.org) [[../../raw/notiz]] [[Trading]]\u202e"
    )
    assert "---" not in body and "title: gekapert" in body  # no frontmatter break-out
    assert "\n## Neue H1" in body and "\n# " not in body and "<script>" not in body and "![" not in body
    assert "file://" not in body and "(https://example.org)" in body
    assert "../" not in body and "[[Trading]]" in body and "\u202e" not in body
    found = parse_research(
        json.dumps(answer(sources=[*SOURCES, {"title": "x", "url": "javascript:alert(1)"}])), MARKT_PULS
    )
    assert [u for _, u in found.sources] == [s["url"] for s in SOURCES]
    # Codex M6f: one-liners for index/log and reference-style links are cleaned too
    sneaky = parse_research(
        json.dumps(
            answer(
                summary="BTC [x](file:///C:/a) <img src=x\nonerror=alert(1)> [y][r] obsidian://open?vault=x",
                body=BODY + "\n[y][r]\n[r]: file:///C:/Users/olduser/.env\n![a][r]\n",
            )
        ),
        MARKT_PULS,
    )
    for text in (sneaky.summary, sneaky.body):
        assert "file:" not in text and "<img" not in text and "obsidian:" not in text and "![" not in text


def test_no_sources_no_page_then_retry_later(vault: Path, tmp_path: Path) -> None:
    runner = Runner(answer(sources=[SOURCES[0]]), answer(new=False, log="keine neuen Trends"))
    k, clock, _ = keeper(vault, runner, tmp_path)
    notes = k.run_day()
    assert notes[0].startswith("Markt-Puls: fehlgeschlagen") and "zwei Quellen" in notes[0]
    assert notes[1] == "Video-Trends: nichts wirklich Neues"
    assert not (vault / "wiki/sources/Markt-Puls-2026-10-04.md").exists()
    assert not (vault / "wiki/sources/Video-Trends-2026-10-04.md").exists()
    assert "keine neuen Trends" in read(vault, "log.md")  # an uneventful day still gets its short log line
    assert k.run_day() == []  # failed: no hammering before the retry window
    clock.now += RETRY_AFTER + timedelta(minutes=1)
    assert k.run_day() == ["Markt-Puls: neue Seite im Vault"]
    assert "(Nachtrag)" in read(vault, "log.md")


def test_crash_after_writing_only_files_later(vault: Path, tmp_path: Path) -> None:
    runner = Runner(answer(), answer(new=False))
    k, clock, _ = keeper(vault, runner, tmp_path)
    real_edit = Vault.edit
    calls = {"n": 0}

    def flaky(self: Vault, rel: str, change: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise BrainError("OneDrive sperrt index.md")
        return real_edit(self, rel, change)

    Vault.edit = flaky  # type: ignore[method-assign]
    try:
        k.run_day()
    finally:
        Vault.edit = real_edit  # type: ignore[method-assign]
    assert (vault / "wiki/sources/Markt-Puls-2026-10-04.md").exists()
    assert "[[Markt-Puls-2026-10-04]]" not in read(vault, "index.md")
    clock.now += RETRY_AFTER + timedelta(minutes=1)
    researched = len(runner.calls)
    assert k.run_day() == ["Markt-Puls: neue Seite im Vault"]
    assert len(runner.calls) == researched  # filed, not researched (and not written) a second time
    assert "[[Markt-Puls-2026-10-04]]" in read(vault, "index.md")
    assert "[[Markt-Puls-2026-10-04]]" in read(vault, "domains/Trading.md")


def test_noah_saving_meanwhile_is_not_clobbered(vault: Path) -> None:
    v = Vault(vault)
    path = vault / "wiki/index.md"
    rounds = {"n": 0}

    def change(text: str) -> str:
        rounds["n"] += 1
        if rounds["n"] == 1:  # Obsidian saves while Ace is busy
            path.write_text(text + "- [[Noahs Seite]]\n", "utf-8", newline="\n")
        return text.replace("## Sources\n", "## Sources\n- [[Neu]]\n")

    assert v.edit("index.md", change) and rounds["n"] == 2
    text = path.read_text("utf-8")
    assert "[[Noahs Seite]]" in text and "[[Neu]]" in text


def test_paths_outside_the_wiki_are_refused(vault: Path) -> None:
    v = Vault(vault)
    for rel in ("../raw/notiz.md", "../CLAUDE.md", "sources/../../raw/x.md"):
        with pytest.raises(BrainError):
            v.edit(rel, lambda t: t + "x")
    with pytest.raises(BrainError):
        v.publish("../../raw/x", "x")


def test_router_and_kill_switch_stop_the_run(vault: Path, tmp_path: Path) -> None:
    k, _, _ = keeper(vault, Runner(), tmp_path, router=Router(ok=False))
    assert all("nicht freigegeben" in n for n in k.run_day())
    before = snapshot(vault)
    k2, _, kill = keeper(vault, Runner(), tmp_path / "x")
    kill.on = True
    k2.run_day()
    assert snapshot(vault) == before


@pytest.mark.parametrize(
    ("sentence", "hit"),
    [
        ("Mach den Brain-Lauf", True),
        ("Ace, mach den täglichen Brain-Lauf", True),
        ("Starte den Brainlauf jetzt", True),
        ("Mach den Brain-Lauf-Ordner auf", False),
        ("Schreib Klaus, mach den Brain-Lauf", False),
    ],
)
def test_reflex(sentence: str, hit: bool) -> None:
    from ace_desktop.reflex.brain import parse

    call = parse(sentence)
    assert (call is not None and call.tool == "brain.maintain") is hit


def test_settings_and_policy(tmp_path: Path) -> None:
    from ace_desktop.brain_keeper import load_brain_settings

    config = Path(__file__).resolve().parents[2] / "config"
    settings = load_brain_settings(config / "brain.yaml")
    assert settings is not None and settings.hour == 10 and settings.rubrics == ("markt_puls", "video_trends")
    (tmp_path / "off.yaml").write_text("enabled: false\n", "utf-8")
    assert load_brain_settings(tmp_path / "off.yaml") is None
    (tmp_path / "bad.yaml").write_text("enabled: true\nrubrics: [alles]\n", "utf-8")
    with pytest.raises(ValueError):
        load_brain_settings(tmp_path / "bad.yaml")
    text = (config / "policy.yaml").read_text("utf-8")
    assert "brain.maintain: auto" in text and "brain.yaml' # daily vault run" in text


def test_clock_waits_for_the_hour() -> None:
    import asyncio

    from ace_desktop.services import BrainClock

    class K:
        runs = 0

        def run_day(self, go: Any) -> list[str]:
            K.runs += 1
            return ["Markt-Puls: neue Seite im Vault"]

    heard: list[str] = []

    async def quiet(text: str) -> None:
        heard.append(text)

    now = {"t": datetime(2026, 10, 4, 7, 0, tzinfo=UTC)}  # 09:00 Berlin
    clock = BrainClock(K(), killswitch=Kill(), quiet=quiet, hour=10, clock=lambda: now["t"])
    asyncio.run(clock.round())
    assert K.runs == 0
    now["t"] = datetime(2026, 10, 4, 8, 5, tzinfo=UTC)  # 10:05 Berlin
    asyncio.run(clock.round())
    assert K.runs == 1 and heard == ["Brain-Lauf: Markt-Puls: neue Seite im Vault"]


def test_crash_between_publishing_and_journal_resumes_without_a_second_page(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Runner(answer(), answer(new=False))
    k, clock, _ = keeper(vault, runner, tmp_path)
    real_mark = BrainKeeper._mark
    hits = {"n": 0}

    def crash(self: BrainKeeper, day: str, kind: str, lease: str, state: str, **f: str) -> None:
        if state == "written" and hits["n"] == 0:
            hits["n"] += 1
            raise BrainError("Strom weg")
        real_mark(self, day, kind, lease, state, **f)

    monkeypatch.setattr(BrainKeeper, "_mark", crash)
    k.run_day()
    page = read(vault, "sources/Markt-Puls-2026-10-04.md")
    monkeypatch.setattr(BrainKeeper, "_mark", real_mark)
    clock.now += RETRY_AFTER + timedelta(minutes=1)
    researched = len(runner.calls)
    assert k.run_day() == ["Markt-Puls: neue Seite im Vault"]  # its own page is recognised by the hash
    assert len(runner.calls) == researched and read(vault, "sources/Markt-Puls-2026-10-04.md") == page
    assert not list((vault / "wiki/sources").glob(".*ace-*"))  # no temp files left behind


def test_unfinished_day_is_finished_after_midnight(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Runner(answer(summary="Tag 1"), answer(summary="Tag 2"))
    k, clock, _ = keeper(vault, runner, tmp_path, rubrics=(MARKT_PULS,))
    real_edit = Vault.edit

    def locked(self: Vault, rel: str, change: Any) -> bool:
        raise BrainError("OneDrive sperrt")

    monkeypatch.setattr(Vault, "edit", locked)
    k.run_day()
    monkeypatch.setattr(Vault, "edit", real_edit)
    clock.now += timedelta(days=1)
    assert k.run_day() == ["Markt-Puls: neue Seite im Vault", "Markt-Puls: neue Seite im Vault"]
    assert len(runner.calls) == 2  # the old day is filed, not researched again
    index = read(vault, "index.md")
    assert (
        index.index("[[Markt-Puls-2026-10-05]]")
        < index.index("[[Markt-Puls-2026-10-04]]")
        < index.index("[[Markt-Puls-2026-10-02]]")
    )
    log = read(vault, "log.md")
    assert "## [2026-10-04] maintain" in log and "## [2026-10-05] maintain" in log


def test_missing_anchor_is_reported_not_filed(vault: Path, tmp_path: Path) -> None:
    trading = vault / "wiki/domains/Trading.md"
    trading.write_text(TRADING.replace("## Markt-Puls Crypto", "## Krypto"), "utf-8", newline="\n")
    k, clock, _ = keeper(vault, Runner(), tmp_path, rubrics=(MARKT_PULS,))
    notes = k.run_day()
    assert "Anker" in notes[0] and k.last_runs()[0]["state"] == "failed"
    assert "Markt-Puls-2026-10-04" not in read(vault, "overview.md")
    trading.write_text(TRADING, "utf-8", newline="\n")
    clock.now += RETRY_AFTER + timedelta(minutes=1)
    assert k.run_day() == ["Markt-Puls: neue Seite im Vault"]
    assert "[[Markt-Puls-2026-10-04]]" in read(vault, "domains/Trading.md")


def test_attempts_are_bounded(vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = Runner()
    k, clock, _ = keeper(vault, runner, tmp_path, rubrics=(MARKT_PULS,))

    def locked(self: Vault, rel: str, change: Any) -> bool:
        raise BrainError("OneDrive sperrt")

    real_edit = Vault.edit
    monkeypatch.setattr(Vault, "edit", locked)
    for _ in range(6):
        k.run_day()
        clock.now += RETRY_AFTER + timedelta(minutes=1)
    assert len(runner.calls) == 1 and k.last_runs()[0]["state"] == "failed"  # research only once
    # Codex 29.12: the written page is never given up — once the lock is gone it is filed
    monkeypatch.setattr(Vault, "edit", real_edit)
    k.run_day()
    assert len(runner.calls) == 1 and k.last_runs()[0]["state"] not in ("failed", "running")


def test_a_logout_does_not_use_up_the_days_attempts(vault: Path, tmp_path: Path) -> None:
    out = json.dumps({"type": "result", "is_error": True, "result": "Not logged in · Please run /login"})
    good = Runner()

    def runner(argv: list[str], stdin: str, timeout: float) -> str:
        return good(argv, stdin, timeout) if logged_in else out

    logged_in = False
    k, clock, _ = keeper(vault, runner, tmp_path, rubrics=(MARKT_PULS,))
    for _ in range(5):
        assert "abgemeldet" in k.run_day()[0]
        clock.now += RETRY_AFTER + timedelta(minutes=1)
    logged_in = True
    assert k.run_day() == ["Markt-Puls: neue Seite im Vault"]


def test_kill_switch_ends_the_research_process() -> None:
    import sys
    import time

    researcher = Researcher(router=Router(), timeout_s=60)
    started = time.monotonic()
    stop_after = started + 1.0
    with pytest.raises(BrainError, match="abgebrochen"):
        researcher._run(
            [sys.executable, "-c", "import time; time.sleep(120)"], "", lambda: time.monotonic() < stop_after
        )
    assert time.monotonic() - started < 30  # far below the 120 s sleep; generous under full test load


def test_nested_markup_cannot_reassemble() -> None:
    from ace_desktop.brain_keeper import _clean_inline

    for hostile in (
        '<im<b>g src="https://attacker.invalid/pixel">',
        "![x](\nhttps://attacker.invalid/pixel)",
        "!![[x]][y](https://a.invalid/p.png)",
        "<<script>script>alert(1)<</script>/script>",
        "!![a [b] c](https://attacker.invalid/pixel)",
        "!!!![x](https://a.invalid/p.png) \\![y](https://a.invalid/q.png)",
    ):
        out = _clean_inline(hostile)
        assert "<img" not in out and "<script" not in out and "![" not in out, out


def test_the_event_check_goes_into_the_markt_puls_before_the_sources() -> None:
    """PLAN §14: „Ergebnisse fließen als Abschnitt ‚Event-Check‘ in den Markt-Puls im Brain“."""
    from ace_desktop.brain_keeper import Research, page_text

    found = Research(True, "s", "l", "## Zahlen\n- BTC", [("Quelle", "https://example.org")])
    text = page_text(MARKT_PULS, "2026-10-15", "", found, "## Event-Check (Aces eigene Makro-Daten)\n- x")
    assert text.index("## Zahlen") < text.index("## Event-Check") < text.index("## Quellen")
    assert "## Event-Check" not in page_text(MARKT_PULS, "2026-10-15", "", found)


def test_a_failing_extra_never_costs_the_page(tmp_path: Path) -> None:
    def broken() -> str:
        raise RuntimeError("Radar kaputt")

    keeper = BrainKeeper(
        db=Database(tmp_path / "d.db"), vault=None, researcher=None, killswitch=None,  # type: ignore[arg-type]
        extras={"markt_puls": broken},
    )  # fmt: skip
    assert keeper._extra("markt_puls") == "" and keeper._extra("video_trends") == ""


class _Gate:
    """Stand-in for the PC's EpochGate: ``reason`` set = the core's authorization is missing (PLAN §13)."""

    def __init__(self) -> None:
        self.reason: str | None = "Server nicht erreichbar"

    def blocks(self, *, live: bool, actor: str, mutating: bool) -> str | None:
        assert (live, actor, mutating) == (False, "system", True)
        return self.reason


def test_enrolled_the_daily_run_waits_for_the_core_and_stops_between_steps() -> None:
    import asyncio

    from ace_desktop.services import BrainClock

    gate = _Gate()
    seen: list[bool] = []

    class K:
        def run_day(self, go: Any) -> list[str]:
            seen.append(go())
            gate.reason = "Server weg"  # the authorization runs out mid-run …
            seen.append(go())  # … the next step does not start
            return []

    now = datetime(2026, 10, 4, 9, 0, tzinfo=UTC)  # 11:00 Berlin
    clock = BrainClock(K(), killswitch=Kill(), hour=10, clock=lambda: now, epoch=gate)
    asyncio.run(clock.round())
    assert seen == []  # no authorization: the run does not even start
    gate.reason = None
    asyncio.run(clock.round())
    assert seen == [True, False]
    unenrolled = BrainClock(K(), killswitch=Kill(), hour=10, clock=lambda: now)  # no core: as before
    asyncio.run(unenrolled.round())
    assert seen[-2] is True


def test_a_paused_run_writes_nothing_and_a_later_round_catches_up(vault: Path, tmp_path: Path) -> None:
    runner = Runner()
    k, _, _ = keeper(vault, runner, tmp_path)
    before = snapshot(vault)
    k.run_day(lambda: False)  # the core's authorization is missing (PLAN §13)
    assert snapshot(vault) == before and runner.calls == []
    k.run_day()  # back: today's pages come in the same day
    assert snapshot(vault) != before


def test_the_ideas_backlog_lists_the_clip_ideas_newest_page_first(vault: Path, tmp_path: Path) -> None:
    """PLAN §14 „Trends → Ideen-Backlog → ClipCutter“ (1.16a): read-only from the Video-Trends pages."""
    sources = vault / "wiki" / "sources"
    (sources / "Video-Trends-2026-10-20.md").write_text(
        "# Video-Trends\n## Neue Trends\n- Trend A\n## Clip-Ideen\n- Hook: 3 Fehler beim Daytrading\n"
        "* Vorher/Nachher-Website in 30 s\n- \n## Nächster Schritt\n- drehen\n",
        "utf-8",
    )
    (sources / "Video-Trends-2026-10-27.md").write_text(
        "# Video-Trends\n## Clip-Ideen\n- Gym-Routine um 6 Uhr <script>x</script>\n", "utf-8"
    )
    k, _, _ = keeper(vault, Runner(), tmp_path)
    ideas = k.ideas()
    assert [day for day, _ in ideas] == ["2026-10-27", "2026-10-20", "2026-10-20"]
    assert ideas[1][1] == "Hook: 3 Fehler beim Daytrading" and "<script>" not in ideas[0][1]
    assert k.ideas(limit=1) == ideas[:1]
    from ace_desktop.tools.brain import ideas_window

    window = ideas_window(ideas)  # plain strings in a table: the HUD renders cells as text, never as markup
    assert window["type"] == "table" and window["data"]["rows"] == [[d, i] for d, i in ideas]


def test_the_trend_research_follows_the_kurzvideo_playbook() -> None:
    """plan-audit 1.16b: the Producer's daily trend pass carries the skill's steps and its never-list."""
    from ace_desktop.brain_keeper import VIDEO_TRENDS

    assert "Vorgehen (Ablauf `kurzvideo-ideen`)" in VIDEO_TRENDS.task
    assert "Nie (Ablauf `kurzvideo-ideen`)" in VIDEO_TRENDS.task and "Gewinn" in VIDEO_TRENDS.task
    assert VIDEO_TRENDS.task.index('"## Clip-Ideen"') < VIDEO_TRENDS.task.index(
        "Vorgehen (Ablauf"
    )  # shape first
    assert "die Abschnitte im body bleiben genau die oben " in VIDEO_TRENDS.task


def test_the_brain_learns_several_times_a_day_one_topic_per_slot(vault: Path, tmp_path: Path) -> None:
    """M10c: „das Brain soll mehrmals am Tag wachsen“ — each slot whose hour has come researches
    one of Noah's topics (in turn), a new dated page goes into the vault and index.md, never twice a day."""
    from ace_desktop.brain_keeper import load_brain_plan, save_brain_plan

    plan = tmp_path / "brain_plan.json"
    save_brain_plan(plan, 3, ("Roblox-Spiele programmieren (Luau)", "Virale Kurzvideos: Hooks", "Trading"))
    runner = Runner()
    k, clock, _ = keeper(vault, runner, tmp_path, plan=plan)
    clock.now = datetime(2026, 11, 17, 8, 0, tzinfo=UTC)  # 09:00 Berlin: no slot due yet (10, 15, 21)
    assert k.learn_due() == [] and not runner.calls
    clock.now = datetime(2026, 11, 17, 14, 30, tzinfo=UTC)  # 15:30 Berlin: slots 10 and 15
    notes = k.learn_due()
    assert len(runner.calls) == 2 and len(notes) == 2
    pages = sorted(p.name for p in (vault / "wiki/sources").glob("Wissen-*.md"))
    assert len(pages) == 2 and all(p.endswith("-2026-11-17.md") for p in pages)
    page = read(vault, f"sources/{pages[0]}")
    assert "Lern-Lauf für Noahs Brain" in page and "## Quellen" in page and "title: Wissen " in page
    assert all(f"[[{p[:-3]}]]" in read(vault, "index.md") for p in pages)
    assert "Neu gelernt" in runner.calls[0][1]  # the task asks for what is NEW
    assert k.learn_due() == [] and len(runner.calls) == 2  # once per day and topic
    # an unreadable or out-of-range plan falls back to the start values, never more runs than the table
    plan.write_text('{"runs_per_day": 99, "topics": []}', "utf-8")
    runs, topics = load_brain_plan(plan)
    assert runs == 6 and len(topics) == 11


def test_the_learning_runs_stay_capped_per_day(vault: Path, tmp_path: Path) -> None:
    """Codex r1 M10c: fewer topics than runs → one run per topic (no collapsed journal rows); a plan change
    during the day never buys more research calls than the due slots; the daily log names learning rows."""
    from ace_desktop.brain_keeper import save_brain_plan

    plan = tmp_path / "brain_plan.json"
    save_brain_plan(plan, 3, ("Trading",))
    runner = Runner()
    k, clock, _ = keeper(vault, runner, tmp_path, plan=plan)
    clock.now = datetime(2026, 11, 17, 21, 0, tzinfo=UTC)  # 22:00 Berlin: all 3 slots due
    assert len(k.learn_due()) == 1 and len(runner.calls) == 1  # one topic → one run, said honestly
    save_brain_plan(plan, 3, ("Roblox", "Videos", "KI-Agenten", "Trading"))  # new topics at night
    assert len(k.learn_due()) == 2 and len(runner.calls) == 3  # only the 2 slots still free
    assert k.learn_due() == [] and len(runner.calls) == 3
    clock.now = datetime(2026, 11, 18, 22, 55, tzinfo=UTC)  # 23:55 Berlin: the first call ends after midnight

    def late(argv: list[str], stdin: str, timeout: float) -> str:
        clock.now = datetime(2026, 11, 18, 23, 5, tzinfo=UTC)
        return runner(argv, stdin, timeout)

    k._researcher._runner = late  # noqa: SLF001
    assert len(k.learn_due()) == 1 and len(runner.calls) == 4  # the rest belongs to the new day
    clock.now = datetime(2026, 11, 17, 21, 0, tzinfo=UTC)
    k.run_day()  # the daily log lists the learning pages (no KeyError on „learn:…“ rows)
    assert "**Wissen-roblox:**" in read(vault, "log.md")


def test_a_failed_learning_call_is_not_retried_the_same_day(vault: Path, tmp_path: Path) -> None:
    """Codex r2 M10c: a retry would be one more subscription call than Noah's plan allows."""
    from ace_desktop.brain_keeper import save_brain_plan

    plan = tmp_path / "brain_plan.json"
    save_brain_plan(plan, 1, ("Trading", "Roblox"))
    calls: list[str] = []

    def broken(argv: list[str], stdin: str, timeout: float) -> str:
        calls.append(stdin)
        raise RuntimeError("Abo-Fehler")

    k, clock, _ = keeper(vault, broken, tmp_path, plan=plan)  # type: ignore[arg-type]
    clock.now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)  # 11:00 Berlin: the one slot is due
    assert "fehlgeschlagen" in k.learn_due()[0] and len(calls) == 1
    clock.now = datetime(2026, 11, 17, 20, 0, tzinfo=UTC)  # long after the retry window
    assert k.learn_due() == [] and len(calls) == 1


def test_a_learning_run_refused_while_logged_out_runs_again_after_login(vault: Path, tmp_path: Path) -> None:
    """Noah 20.11.: the CLI was logged out after a crash — two learning runs failed and stayed failed although
    no research was done (a logged-out CLI works on nothing, so the retry costs no extra call)."""
    from ace_desktop.brain_keeper import save_brain_plan

    plan = tmp_path / "brain_plan.json"
    save_brain_plan(plan, 1, ("Trading", "Roblox"))
    runner = Runner()
    out = json.dumps({"type": "result", "is_error": True, "result": "Not logged in · Please run /login"})
    login = [False]

    def cli(argv: list[str], stdin: str, timeout: float) -> str:
        return runner(argv, stdin, timeout) if login[0] else out

    k, clock, _ = keeper(vault, cli, tmp_path, plan=plan)  # type: ignore[arg-type]
    clock.now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)  # 11:00 Berlin: the one slot is due
    assert "abgemeldet" in k.learn_due()[0]
    login[0] = True
    clock.now = datetime(2026, 11, 17, 10, 30, tzinfo=UTC)  # inside the retry window: not yet
    assert k.learn_due() == [] and not runner.calls
    clock.now = datetime(2026, 11, 17, 11, 30, tzinfo=UTC)
    assert len(k.learn_due()) == 1 and len(runner.calls) == 1  # the same topic, researched now
    assert len(list((vault / "wiki/sources").glob("Wissen-*.md"))) == 1
    assert k.learn_due() == [] and len(runner.calls) == 1  # still once per day


def test_a_learning_page_researched_before_midnight_is_published_next_day(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex r3 M10c: the researched page waits in the journal; the next run publishes it, no new call."""
    from ace_desktop.brain_keeper import save_brain_plan

    plan = tmp_path / "brain_plan.json"
    save_brain_plan(plan, 1, ("Roblox-Spiele programmieren (Luau)",))
    runner = Runner()
    k, clock, _ = keeper(vault, runner, tmp_path, plan=plan)
    publish = k._vault.publish  # noqa: SLF001
    monkeypatch.setattr(k._vault, "publish", lambda *a: (_ for _ in ()).throw(OSError("Platte voll")))  # noqa: SLF001
    clock.now = datetime(2026, 11, 17, 22, 50, tzinfo=UTC)  # 23:50 Berlin
    assert "fehlgeschlagen" in k.learn_due()[0] and len(runner.calls) == 1
    monkeypatch.setattr(k._vault, "publish", publish)  # noqa: SLF001
    clock.now = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)  # next day, 10:00 Berlin: the daily run
    assert "Wissen-Roblox-Spiele-programmieren: neue Seite im Vault" in k.run_day()
    assert (vault / "wiki/sources/Wissen-Roblox-Spiele-programmieren-2026-11-17.md").exists()
    assert len(runner.calls) == 3  # 1 learning call + the 2 daily rubrics, no second learning call


def test_the_plan_tool_locks_and_checks_the_kill_switch(vault: Path, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from ace_desktop.brain_keeper import load_brain_plan
    from ace_desktop.tools.brain import register

    plan = tmp_path / "brain_plan.json"
    k, _, kill = keeper(vault, Runner(), tmp_path, plan=plan)
    tools: dict[str, Any] = {}
    registry = SimpleNamespace(tool=lambda **_: lambda f: tools.setdefault(f.__name__, f))
    register(registry, SimpleNamespace(brain=k, killswitch=kill, hud=None))  # type: ignore[arg-type]
    said = tools["plan"](runs_per_day=4, add_topic="Gartenbau")
    assert "4× am Tag" in said and load_brain_plan(plan) == (4, (*load_brain_plan(None)[1], "Gartenbau"))
    said = tools["plan"](runs_per_day=6, remove_topic="e")  # „e“ is in every topic → refused
    assert "Ein Thema muss bleiben" in said and load_brain_plan(plan)[0] == 4
    kill.on = True
    with pytest.raises(RuntimeError):
        tools["plan"](runs_per_day=2)
    assert load_brain_plan(plan)[0] == 4  # nothing saved under the kill switch


def test_noah_changes_the_learning_plan_by_sentence(tmp_path: Path) -> None:
    from ace_desktop.reflex.brain import parse

    for said, args in (
        ("Arbeite dreimal am Tag am Brain", {"runs_per_day": 3}),
        ("Lerne 5x am Tag", {"runs_per_day": 5}),
        ("Lerne mehr über Roblox-Spiele", {"add_topic": "Roblox-Spiele"}),
        ("Lerne nichts mehr über Trading", {"remove_topic": "Trading"}),
        ("Was lernst du gerade?", {}),
    ):
        call = parse(said)
        assert call is not None and call.tool == "brain.plan" and call.args == args, said
    assert parse("Lerne mal") is None


# --- M10d: the Brain learns from mistakes ---------------------------------------------------------------
class AnyClass(Router):
    def allowed(self, provider: str, data_class: str) -> bool:
        return provider == "claude_cli"  # providers.yaml: the subscription CLI may carry every class


class Audit:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events

    def between(self, lo: str, hi: str) -> list[dict[str, Any]]:
        return [e for e in self.events if lo <= e["ts"] < hi]


def _failed(ts: str, tool: str, error: str, data_class: str = "personal") -> dict[str, Any]:
    return {"ts": ts, "kind": "tool.failed", "data_class": data_class,
            "payload_redacted": {"tool": tool, "error": error}}  # fmt: skip


def test_mistakes_of_a_day_are_collected_without_the_noise(tmp_path: Path) -> None:
    """M10d: real failures, Noah's „Nein“ to a video, paper-trade losses — never a stop, a missing key, a
    sensitive tool's error, a winning trade or another day; markup from foreign text cannot break out."""
    from ace_desktop.brain_keeper import collect_mistakes

    day = datetime(2026, 11, 16).date()
    audit = Audit([
        _failed("2026-11-16T09:00:00.000Z", "content.make_clips", "ClipCutter antwortet nicht [[x]] <b>"),
        _failed("2026-11-16T10:00:00.000Z", "content.make_clips", "ClipCutter antwortet nicht [[x]] <b>"),
        _failed("2026-11-16T11:00:00.000Z", "social.publish", "Not-Aus aktiv"),  # a stop is no mistake
        _failed("2026-11-16T12:00:00.000Z", "mail.send", "Postfach voll", "sensitive"),
        _failed("2026-11-16T23:30:00.000Z", "video.render", "morgen in Berlin"),
        {"ts": "2026-11-16T13:00:00.000Z", "kind": "tool.finished", "payload_redacted": {"tool": "x"}},
    ])  # fmt: skip
    kernel_db, desk_db = Database(tmp_path / "k.db"), Database(tmp_path / "d.db")
    kernel_db.script(
        "CREATE TABLE approvals (id TEXT, tool TEXT, request TEXT, decision TEXT, decided_at TEXT);"
        "INSERT INTO approvals VALUES ('a', 'social.publish', '{\"risk_text\": \"Video posten\"}',"
        " 'denied', '2026-11-16T15:00:00.000Z');"
        "INSERT INTO approvals VALUES ('b', 'mail.send', '{\"risk_text\": \"Mail an Kunde\"}', 'denied',"
        " '2026-11-16T15:00:00.000Z');"
        "INSERT INTO approvals VALUES ('c', 'social.publish', '{}', 'approved', '2026-11-16T15:00:00.000Z');"
    )
    desk_db.script(
        "CREATE TABLE paper_trades (id TEXT, symbol TEXT, side TEXT, exit_reason TEXT, result_r TEXT,"
        " note TEXT, pnl TEXT, state TEXT, closed_at TEXT, source TEXT);"
        "INSERT INTO paper_trades VALUES ('t1', 'BTCUSDT', 'long', 'stop', '-1.00', 'gegen den Trend',"
        " '-12.5', 'closed', '2026-11-16T14:00:00.000Z', 'noah');"
        "INSERT INTO paper_trades VALUES ('t2', 'ETHUSDT', 'short', 'target', '2.00', '', '30', 'closed',"
        " '2026-11-16T14:00:00.000Z', 'scanner');"
    )
    general, trading = collect_mistakes(audit, kernel_db, desk_db, day)
    assert general.splitlines() == [
        "- Werkzeug content.make_clips fehlgeschlagen (2×): ClipCutter antwortet nicht x b",
        "- Noah hat abgelehnt (1×): social.publish",  # never the approval text (customer, mail)
    ]
    assert trading == "- Paper-Konto: Paper-Trade BTCUSDT long: -1.00 R, Ausstieg: stop"  # no free note
    assert "12.5" not in trading  # never an amount
    empty = Database(tmp_path / "e.db")
    assert collect_mistakes(Audit([]), empty, empty, day) == ("", "")
    arena = Database(tmp_path / "arena.db")
    arena.script(
        "CREATE TABLE paper_trades (id TEXT, symbol TEXT, side TEXT, exit_reason TEXT, result_r TEXT,"
        " note TEXT, pnl TEXT, state TEXT, closed_at TEXT, source TEXT);"
        "INSERT INTO paper_trades VALUES ('a1', 'INJ/USDT', 'long', 'Stop', '-1.01', '', '-706.4', 'closed',"
        " '2026-11-16T17:30:00.000Z', 'arena:claude');"
        "CREATE TABLE trade_lessons (trade TEXT PRIMARY KEY, at TEXT, symbol TEXT, result_r TEXT, why TEXT,"
        " next TEXT);"
        "INSERT INTO trade_lessons VALUES ('arena:claude:a1', '', 'INJ/USDT', '-1.01',"
        " 'Einstieg nahe am Hoch',"
        " 'auf tieferen Rücksetzer warten, sonst wieder -706 $ weg');"
    )
    _, both = collect_mistakes(audit, kernel_db, desk_db, day, arena_db=arena)
    assert both.splitlines()[1] == (
        "- Arena: Paper-Trade INJ/USDT long: -1.01 R, Ausstieg: Stop — eigene Analyse (Ace, aus den Kerzen): "
        "warum Einstieg nahe am Hoch; nächstes Mal auf tieferen Rücksetzer warten, sonst wieder [Betrag] weg"
    )
    assert "706" not in both  # never an amount


def test_yesterdays_mistakes_become_analysis_pages(vault: Path, tmp_path: Path) -> None:
    """M10d acceptance: Fehler → Analyse-Seite mit Fix. No web, the facts' data class, the facts on the page;
    the trading page stays out of the answer index, the general one is read before Ace answers (M10b)."""
    from ace_desktop.vault_search import searchable

    asked: list[Any] = []

    def mistakes(day: Any) -> tuple[str, str]:
        asked.append(day)
        return "- Werkzeug content.make_clips fehlgeschlagen (2×): ClipCutter antwortet nicht", (
            "- Paper-Trade BTCUSDT long: -1.00 R, Ausstieg: stop"
        )

    fix = "## Fix fürs nächste Mal\n" + "- Erst prüfen, ob ClipCutter läuft.\n" * 12
    lesson = answer(summary="ClipCutter vor dem Schnitt starten", sources=[], body=fix)
    runner = Runner(answer(), answer(), lesson, lesson)
    k, _, _ = keeper(vault, runner, tmp_path, mistakes=mistakes, router=AnyClass())
    notes = k.run_day()
    assert "Fehler-Analyse: neue Seite im Vault" in notes and "Trading-Fehler: neue Seite im Vault" in notes
    assert [str(d) for d in asked] == ["2026-10-03"]
    argv, prompt = runner.calls[2]
    assert argv[argv.index("--tools") + 1] == "" and "ClipCutter antwortet nicht" in prompt
    assert argv[argv.index("--model") + 1] == "opus"
    assert runner.calls[0][0][runner.calls[0][0].index("--model") + 1] == "sonnet"
    page = read(vault, "sources/Fehler-Analyse-2026-10-04.md")
    assert "## Fix fürs nächste Mal" in page and "## Fehler laut Aces Log (Vortag)" in page
    assert "Web-Recherche" not in page and "[[Fehler-Analyse-2026-10-04]]" in read(vault, "index.md")
    assert searchable("AI Brain/wiki/sources/Fehler-Analyse-2026-10-04.md")
    assert not searchable("AI Brain/wiki/sources/Trading-Fehler-2026-10-04.md")
    assert "**Fehler-Analyse:**" in read(vault, "log.md")
    index, log = read(vault, "index.md"), read(vault, "log.md")
    assert index.count("ClipCutter vor dem Schnitt starten") == 1  # the trading summary stays on its page
    assert "Analyse des Vortags (nur über das Abo lesbar)" in index
    assert log.count("Funding-Reset") == 3  # 2 daily + Fehler-Analyse, never Trading-Fehler
    assert "Web-Recherche und Aces eigenes Log (Fehler-Analyse)" in log
    assert k.run_day() == [] and len(runner.calls) == 4  # once a day


def test_a_quiet_day_costs_no_call(vault: Path, tmp_path: Path) -> None:
    runner = Runner()
    k, _, _ = keeper(vault, runner, tmp_path, mistakes=lambda day: ("", " "), router=AnyClass())
    k.run_day()
    assert len(runner.calls) == 2  # only the two daily rubrics
    assert not list((vault / "wiki/sources").glob("*Fehler*"))


def test_a_learning_run_sees_its_last_page(vault: Path, tmp_path: Path) -> None:
    """M10c follow-up: „nichts wiederholen“ needs the topic's last page — and only that topic's."""
    from ace_desktop.brain_keeper import save_brain_plan

    plan = tmp_path / "brain_plan.json"
    save_brain_plan(plan, 1, ("Trading",))
    (vault / "wiki/sources/Wissen-Trading-2026-11-16.md").write_text("Gestern gelernt: Funding", "utf-8")
    (vault / "wiki/sources/Wissen-Trading-KI-2026-11-16.md").write_text("anderes Thema", "utf-8")
    runner = Runner()
    k, clock, _ = keeper(vault, runner, tmp_path, plan=plan)
    clock.now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
    k.learn_due()
    assert "Gestern gelernt: Funding" in runner.calls[0][1] and "anderes Thema" not in runner.calls[0][1]


def test_the_daily_run_ends_with_the_vault_scripts(vault: Path, tmp_path: Path) -> None:
    """M10: the pinned vault scripts run once per daily run, after the pages — never under the kill switch."""
    ran: list[bool] = []
    k, _, kill = keeper(
        vault, Runner(), tmp_path, scripts=lambda go: ran.append(go()) or ["Vault-Skript x: ok"]
    )
    assert k.run_day()[-1] == "Vault-Skript x: ok" and ran == [True]
    kill.on = True
    k.run_day()
    assert ran == [True]


def test_the_vault_scripts_run_once_a_day_not_every_round(vault: Path, tmp_path: Path) -> None:
    """20.11.: the clock calls run_day every 10 min — the scripts ran (and noted „aktualisiert“) 91 times in 3
    days and held the lock the learning runs need. Once per day."""
    ran: list[bool] = []
    k, clock, _ = keeper(
        vault, Runner(), tmp_path, scripts=lambda go: ran.append(go()) or ["Vault-Skript x: ok"]
    )
    k.run_day()
    assert "Vault-Skript x: ok" not in (k.run_day() or []) and ran == [True]  # the next round: nothing
    clock.now += timedelta(days=1)
    k.run_day()
    assert ran == [True, True]


def test_an_ace_restart_does_not_run_the_vault_scripts_again(vault: Path, tmp_path: Path) -> None:
    """21.11.: „Vault-Skript aktualisiert“ came 4× — the day was kept in memory, every restart ran them."""
    ran: list[bool] = []
    first, _, _ = keeper(vault, Runner(), tmp_path, scripts=lambda go: ran.append(go()) or ["x"])
    first.run_day()
    again, _, _ = keeper(vault, Runner(), tmp_path, scripts=lambda go: ran.append(go()) or ["x"])
    again.run_day()  # a fresh keeper on the same database: Ace started again the same day
    assert ran == [True]


def test_links_to_notes_that_do_not_exist_become_plain_text() -> None:
    """M10 (live 17.11.: 4 of 5 links of a learning page were invented) — no ghost notes in Noah's graph."""
    from ace_desktop.brain_keeper import keep_known_links

    body = "- [[Viral-Video-Playbook]]\n- [[Roblox Luau Grundlagen]]\n"
    body += "- [[ClipCutter|der Clipper]] · [[Erfunden|Text]]"
    out = keep_known_links(body, {"viral-video-playbook", "clipcutter"})
    assert out == "- [[Viral-Video-Playbook]]\n- Roblox Luau Grundlagen\n- [[ClipCutter|der Clipper]] · Text"


def test_a_learning_page_links_only_to_real_notes(vault: Path, tmp_path: Path) -> None:
    from ace_desktop.brain_keeper import save_brain_plan

    plan = tmp_path / "brain_plan.json"
    save_brain_plan(plan, 1, ("Virale Kurzvideos",))
    body = BODY + "## Verwandt\n- [[Viral-Video-Playbook]]\n- [[Hooks Bibel]]\n"
    runner = Runner(answer(body=body))
    names = ["Viral-Video-Playbook", "Markt-Puls-2026-10-02", "Ace-Doc PLAN"]
    k, clock, _ = keeper(vault, runner, tmp_path, plan=plan, link_names=lambda: names)
    clock.now = datetime(2026, 11, 17, 10, 0, tzinfo=UTC)
    k.learn_due()
    prompt = runner.calls[0][1]
    assert "[[Viral-Video-Playbook]]" in prompt and "Ace-Doc PLAN" not in prompt  # dated/doc pages: no offer
    page = read(vault, "sources/Wissen-Virale-Kurzvideos-2026-11-17.md")
    assert "- [[Viral-Video-Playbook]]" in page and "- Hooks Bibel" in page and "[[Hooks Bibel]]" not in page


def test_a_sentence_written_into_the_brain_shows_up_in_the_hud_galaxy_at_once(
    vault: Path, tmp_path: Path
) -> None:
    """Noah 17.11.: „wenn das Gehirn wächst, wächst es im HUD“ — brain.write tells the HUD to redraw now."""
    from types import SimpleNamespace

    from ace_desktop.tools.brain import register

    k, _, kill = keeper(vault, Runner(), tmp_path)
    tools: dict[str, Any] = {}
    posted: list[dict[str, Any]] = []
    hud = SimpleNamespace(connected=True, post=posted.append)
    registry = SimpleNamespace(tool=lambda **_: lambda f: tools.setdefault(f.__name__, f))
    register(registry, SimpleNamespace(brain=k, killswitch=kill, hud=hud))  # type: ignore[arg-type]
    assert "Steht im Brain" in tools["write"](text="Casey streamt am Freitag GTA")
    assert posted == [{"kind": "brain.changed", "payload": {}}]
    assert "Zu lang" in tools["write"](text="x" * 5000)
    assert len(posted) == 1  # nothing written → nothing to redraw


def test_a_long_topic_is_cut_at_a_word_boundary() -> None:
    from ace_desktop.brain_keeper import topic_slug

    assert (
        topic_slug("Website-Business und KI-Integrationen für Kunden")
        == "Website-Business-und-KI-Integrationen"
    )
    assert topic_slug("Roblox-Spiele programmieren (Luau, Game-Design)") == "Roblox-Spiele-programmieren"
    assert len(topic_slug("x" * 60)) == 40


def test_m10e_scheduled_claude_work_waits_at_85_percent_of_the_week(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from ace_desktop import limits
    from ace_desktop.services import BrainClock

    class K:
        runs = 0

        def run_day(self, go: Any) -> list[str]:
            K.runs += 1
            return []

    heard: list[str] = []

    async def quiet(text: str) -> None:
        heard.append(text)

    now = datetime(2026, 10, 4, 9, 0, tzinfo=UTC)  # 11:00 Berlin
    reset = datetime(2026, 10, 5, 20, 0, tzinfo=UTC)  # Mo 22:00 Berlin
    w = limits.LimitWatch(clock=lambda: now)
    monkeypatch.setattr(limits, "WATCH", w)
    w._week["claude"] = (0.87, reset)
    braked = BrainClock(K(), killswitch=Kill(), quiet=quiet, hour=10, clock=lambda: now, claude=True)
    other = BrainClock(K(), killswitch=Kill(), hour=10, clock=lambda: now)  # no Claude (e.g. Video-Zahlen)
    asyncio.run(braked.round())
    asyncio.run(braked.round())
    assert K.runs == 0
    assert heard == ["Brain-Lauf: pausiert — Claude-Woche bei 87 %, weiter Mo 22:00 (Bremse bei 85 %)"]
    asyncio.run(other.round())
    assert K.runs == 1
    w._week["claude"] = (0.5, reset)  # a fresh report below the brake: the work goes on
    asyncio.run(braked.round())
    assert K.runs == 2


def test_m10e_research_streams_so_every_run_reports_the_week() -> None:
    from ace_desktop.brain_keeper import Researcher, _claude_argv
    from ace_desktop.limits import streams

    argv = _claude_argv("claude")
    at = argv.index("--output-format")
    assert argv[at + 1] == "stream-json" and "--verbose" in argv and streams(argv)
    stream = "\n".join([
        '{"type":"system","subtype":"init"}',
        '{"type":"rate_limit_event","rate_limit_info":{"unifiedWindows":{}}}',
        json.dumps({"type": "result", "is_error": False, "result": "die Antwort"}),
    ])  # fmt: skip

    class Route:
        def allowed(self, *_: Any) -> bool:
            return True

    r = Researcher(router=Route(), runner=lambda argv, stdin, timeout: stream)
    assert r.ask("Frage") == "die Antwort"


def test_trading_is_learned_every_day_first(vault: Path, tmp_path: Path) -> None:
    """Noah 14.12.: „Hauptpriorität ist mehr und mehr Trading lernen“ — the trading topics take the first
    slots every day, the others take turns."""
    from ace_desktop.brain_keeper import save_brain_plan

    plan = tmp_path / "brain_plan.json"
    save_brain_plan(plan, 3, ("Roblox-Spiele", "Trading: Strategien", "Videos", "Trading: News", "KI"))
    for day in (17, 18, 19):
        runner = Runner()
        k, clock, _ = keeper(vault, runner, tmp_path / str(day), plan=plan)
        clock.now = datetime(2026, 11, day, 11, 0, tzinfo=UTC)  # 12:00 Berlin: one slot (10) due
        k.learn_due()
        clock.now = datetime(2026, 11, day, 14, 30, tzinfo=UTC)  # 15:30: the second slot
        k.learn_due()
        assert len(runner.calls) == 2
        assert all("Trading" in call[1] for call in runner.calls), day
