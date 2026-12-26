"""M6f: ``shop-marketing`` in Ace — two pieces per day as files, checked, nothing posted, never twice."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.marketing_desk import RETRY_AFTER, MarketingDesk, MarketingError, parse_package
from ace_kernel.db import Database

SCRIPT = (
    "**Hook (0–3s)**\n„8 Schritte. 15 Minuten.“\n*Text im Bild:* 8 SCHRITTE\n*Was gezeigt wird:* "
    "Bildschirm\n\n"
    "**Schleife (3–7s)**\n„Nummer 2 machen die meisten falsch.“\n\n**Inhalt (7–22s)**\n„Erst Rohschnitt, "
    "dann "
    "Hook hart schneiden, dann Untertitel.“\n\n**Abschluss (22–30s)**\n„Ablauf zum Ausdrucken im Kit.“\n"
)


def piece(**over: Any) -> dict[str, Any]:
    data = {
        "produkt": "Skript- & Schnitt-Kit (CNT-SKRIPT, 6 €)",
        "format": "Bildschirmaufnahme",
        "hook_formel": "Zahl/Liste",
        "zeigt": True,
        "hook": "8 Schritte 15 Minuten jedes Video schneiden heute",
        "sub": "So schneide ich",
        "thema": "content",
        "label": "Schnitt-Kit",
        "skript": SCRIPT,
        "captions": {
            "tiktok": "8 Schritte, 15 Minuten.",
            "instagram": "Mein Ablauf.",
            "youtube": "So geht's.",
        },
        "hashtags": ["contenttipps", "#videoschnitt", "capcut", "kurzvideo"],
    }
    data.update(over)
    return data


def package(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"pieces": [piece(), piece(zeigt=False, label="Rechnung", thema="freelance")]}
    data.update(over)
    return data


class Runner:
    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, argv: list[str], stdin: str, timeout: float) -> str:
        self.calls.append((argv, stdin))
        data = self.answers.pop(0) if self.answers else package()
        return json.dumps({"type": "result", "is_error": False, "result": json.dumps(data)})


class Allow:
    def allowed(self, provider: str, data_class: str) -> bool:
        return provider == "claude_cli"


class Kill:
    on = False

    def is_set(self) -> bool:
        return self.on

    def ensure_allowed(self) -> None:
        if self.on:
            raise RuntimeError("Not-Aus")


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 4, 8, 0, tzinfo=UTC)  # Sunday

    def __call__(self) -> datetime:
        return self.now


def fake_cover(tool: Path, p: Any, out: Path, go: Any = None) -> bool:
    out.write_bytes(b"jpg")
    return True


@pytest.fixture
def shop(tmp_path: Path) -> Any:
    root = tmp_path / "Shopify"
    (root / "marketing" / "ausgabe").mkdir(parents=True)
    (root / "marketing" / "LOG.md").write_text(
        "## 2026-09-30 | Trade Desk | Liste | Kontrast | bereit\n## 2026-09-01 | Alt | x | y | bereit\n",
        "utf-8",
    )
    (root / "PREISE.md").write_text("Skript- & Schnitt-Kit 6 €", "utf-8")
    return root


def desk(root: Path, tmp_path: Path, runner: Runner, **kw: Any) -> tuple[MarketingDesk, Clock, Kill]:
    clock, kill = Clock(), Kill()
    d = MarketingDesk(
        root=root, vault=None, db=Database(tmp_path / "m.db"), router=Allow(), killswitch=kill, clock=clock,
        runner=runner, cover=kw.pop("cover", fake_cover),
    )  # fmt: skip
    return d, clock, kill


def test_daily_package_lands_as_files_once(shop: Path, tmp_path: Path) -> None:
    runner = Runner()
    d, _, _ = desk(shop, tmp_path, runner)
    assert d.run_day() == ["Content-Paket 2026-10-04 liegt bereit — zwei Stücke, nichts gepostet."]
    out = shop / "marketing" / "ausgabe" / "2026-10-04"
    assert sorted(p.name for p in out.iterdir()) == [
        "01-cover.jpg", "01-skript.md", "02-cover.jpg", "02-skript.md", "PLAN.md",
    ]  # fmt: skip
    plan = (out / "PLAN.md").read_text("utf-8")
    assert "„8 Schritte 15 Minuten jedes Video“" in plan  # cover hook cut to 6 words
    assert "#videoschnitt" in plan and "##videoschnitt" not in plan and "nichts gepostet" in plan
    assert "## Skript (Vier-Block-Skelett)" in (out / "01-skript.md").read_text("utf-8")
    log = (shop / "marketing" / "LOG.md").read_text("utf-8")
    assert "## 2026-10-04 | Schnitt-Kit | Bildschirmaufnahme | Zahl/Liste | bereit (Ace)" in log
    argv, prompt = runner.calls[0]
    assert argv[argv.index("--tools") + 1] == "" and "2026-09-30 | Trade Desk" in prompt
    assert "2026-09-01" not in prompt  # only the last 14 days count for the rotation
    assert d.run_day() == [] and len(runner.calls) == 1


def test_profit_promise_is_flagged_and_bad_answers_refused() -> None:
    pieces, _ = parse_package(
        json.dumps(package(pieces=[piece(sub="Garantiert reich werden"), piece()])), False
    )
    assert "gesperrtes Wort" in pieces[0].warning and not pieces[1].warning
    with pytest.raises(MarketingError, match="zwei"):
        parse_package(json.dumps(package(pieces=[piece()])), False)
    with pytest.raises(MarketingError, match="zeigt"):
        parse_package(json.dumps(package(pieces=[piece(zeigt=False), piece(zeigt=False)])), False)
    with pytest.raises(MarketingError, match="unvollständig"):
        parse_package(json.dumps(package(pieces=[piece(thema="rm -rf"), piece()])), False)
    with pytest.raises(MarketingError, match="Montags"):
        parse_package(json.dumps(package()), True)
    hostile = piece(skript=SCRIPT + "\n<script>x</script>![a](https://evil.invalid/p.png)")
    pieces, _ = parse_package(json.dumps(package(pieces=[hostile, piece()])), False)
    assert "<script" not in pieces[0].skript and "![" not in pieces[0].skript


def test_monday_writes_the_week(shop: Path, tmp_path: Path) -> None:
    runner = Runner(package(woche=[f"Thema {i}" for i in range(5)]))
    d, clock, _ = desk(shop, tmp_path, runner)
    clock.now = datetime(2026, 10, 5, 8, 0, tzinfo=UTC)
    d.run_day()
    week = (shop / "marketing" / "ausgabe" / "2026-10-05" / "WOCHE.md").read_text("utf-8")
    assert "5. Thema 4" in week


def test_a_logout_does_not_use_up_the_days_attempts(shop: Path, tmp_path: Path) -> None:
    out = json.dumps({"type": "result", "is_error": True, "result": "Not logged in · Please run /login"})
    good = Runner()

    def runner(argv: list[str], stdin: str, timeout: float) -> str:
        return good(argv, stdin, timeout) if logged_in else out

    logged_in = False
    d, clock, _ = desk(shop, tmp_path, runner)
    clock.now += timedelta(days=2)  # Tuesday (Monday also wants the week)
    for _ in range(5):
        assert "abgemeldet" in d.run_day()[0]
        clock.now += RETRY_AFTER + timedelta(minutes=1)
    logged_in = True
    assert "liegt bereit" in d.run_day()[0]


def test_old_task_folder_is_left_alone_and_failures_retry(shop: Path, tmp_path: Path) -> None:
    (shop / "marketing" / "ausgabe" / "2026-10-04").mkdir()
    runner = Runner()
    d, clock, _ = desk(shop, tmp_path, runner)
    assert d.run_day() == [] and runner.calls == []
    clock.now += timedelta(days=2)  # Tuesday (Monday also wants the week)
    bad = Runner(package(pieces=[piece()]))
    d2, clock2, _ = desk(shop, tmp_path / "b", bad)
    clock2.now = clock.now
    assert "fehlgeschlagen" in d2.run_day()[0]
    assert not (shop / "marketing" / "ausgabe" / "2026-10-06").exists()
    assert d2.run_day() == []  # no hammering
    clock2.now += RETRY_AFTER + timedelta(minutes=1)
    assert "liegt bereit" in d2.run_day()[0]


def test_kill_switch_and_missing_cover(shop: Path, tmp_path: Path) -> None:
    d, clock, kill = desk(shop, tmp_path, Runner(), cover=lambda tool, p, out, go: False)
    kill.on = True
    assert "fehlgeschlagen" in d.run_day()[0]
    assert not (shop / "marketing" / "ausgabe" / "2026-10-04").exists()
    assert not list((shop / "marketing" / "ausgabe").glob(".ace-*"))
    kill.on = False
    clock.now += RETRY_AFTER + timedelta(minutes=1)
    assert d.run_day() == [
        "Content-Paket 2026-10-04 liegt bereit — zwei Stücke (Cover fehlt), nichts gepostet."
    ]


def test_a_paused_package_writes_nothing_and_comes_later(shop: Path, tmp_path: Path) -> None:
    runner = Runner()
    d, clock, _ = desk(shop, tmp_path, runner)
    d.run_day(lambda: False)  # the core's authorization is missing (PLAN §13)
    out = shop / "marketing" / "ausgabe"
    assert not (out / "2026-10-04").exists() and not list(out.glob(".ace-*"))
    clock.now += RETRY_AFTER + timedelta(minutes=1)
    assert d.run_day() == ["Content-Paket 2026-10-04 liegt bereit — zwei Stücke, nichts gepostet."]
