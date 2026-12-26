"""Geführte Einrichtung (PLAN §11 Onboarding-Assistent): one next step at a time, „Später“, re-check."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import doctor
from ace_desktop.hud.apps import HudApps, setup_window
from ace_desktop.onboarding import SKIP_DAYS, Onboarding, open_steps, step_key
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"
F = doctor.Finding
FINDINGS = [
    F("Werkzeuge", doctor.OK, "git da"),
    F("Dienste", doctor.WARN, "E-Mail: nicht verbunden", "Postfach-Daten eintragen"),
    F("Dienste", doctor.WARN, "Shopify (alter fester Token): nicht verbunden (optional)", "x"),
    F("Konnektoren", doctor.WARN, "Goodnotes: nicht prüfbar", "x"),
    F("Werkzeuge", doctor.BAD, "Claude CLI fehlt", "Claude Code installieren"),
]


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 17, 22, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def test_errors_first_and_optional_or_uncheckable_never_count() -> None:
    assert [f.text for f in open_steps(FINDINGS)] == ["Claude CLI fehlt", "E-Mail: nicht verbunden"]


def test_one_next_step_with_what_to_do_and_how_many_are_left() -> None:
    items, buttons = Onboarding(Database(":memory:")).guide(FINDINGS)
    assert items[0]["title"] == "Nächster Schritt (2 offen): Werkzeuge: Claude CLI fehlt"
    assert "Claude Code installieren" in items[0]["detail"] and items[0]["chip"]["tone"] == "error"
    assert buttons == [{"id": f"skip:{step_key(FINDINGS[4])}", "label_de": "Später"}]


def test_later_puts_a_step_aside_for_a_week() -> None:
    clock = Clock()
    guide = Onboarding(Database(":memory:"), clock)
    assert guide.skip(step_key(FINDINGS[4]), FINDINGS)
    items, _ = guide.guide(FINDINGS)
    assert "E-Mail" in items[0]["title"] and "(1 offen)" in items[0]["title"]
    assert guide.skip(step_key(FINDINGS[1]), FINDINGS)
    items, buttons = guide.guide(FINDINGS)
    assert "auf später gelegt" in items[0]["title"] and buttons == []
    clock.now += timedelta(days=SKIP_DAYS, minutes=1)
    assert "Nächster Schritt (2 offen)" in guide.guide(FINDINGS)[0][0]["title"]  # asked again


def test_only_a_step_that_is_open_now_can_be_put_aside() -> None:
    guide = Onboarding(Database(":memory:"))
    assert not guide.skip(step_key(FINDINGS[2]), FINDINGS)  # optional: never a step
    assert not guide.skip("0" * 16, FINDINGS)


def test_a_step_keeps_its_key_when_its_detail_changes() -> None:
    a = F("Konnektoren", doctor.WARN, "Higgsfield: deaktiviert (tool x not available)")
    b = F("Konnektoren", doctor.WARN, "Higgsfield: deaktiviert (tool y missing)")
    assert step_key(a) == step_key(b)


def test_all_done_is_said() -> None:
    items, buttons = Onboarding(Database(":memory:")).guide([FINDINGS[0]])
    assert items[0]["title"] == "Alles eingerichtet" and buttons == []


def test_the_window_validates_and_starts_with_the_guide() -> None:
    guide = Onboarding(Database(":memory:")).guide(FINDINGS)
    window = setup_window(FINDINGS, ([], []), guide)
    Window.model_validate(window)
    assert window["data"]["items"][0]["id"] == "guide-next"
    assert [a["id"] for a in window["actions"]] == [guide[1][0]["id"], "refresh"]


class Hub:
    connected = True

    def __init__(self) -> None:
        from ace_desktop.hud.hub import HudHub

        self.sent: list[dict[str, Any]] = []
        self._real = HudHub()

    async def broadcast(self, message: dict[str, Any]) -> None:
        self.sent.append(message)
        self._real._remember_buttons(message)  # noqa: SLF001

    def issued(self, window_id: str, action_id: str) -> bool:
        return self._real.issued(window_id, action_id)


def test_the_later_button_in_the_hud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACE_ROOT", str(tmp_path))
    (tmp_path / "data").mkdir()
    (tmp_path / "config").mkdir()
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="onb",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    hub = Hub()
    apps = HudApps(kernel, hub, checks=lambda: FINDINGS)
    assert asyncio.run(apps.open("setup"))
    first = hub.sent[-1]["payload"]
    later = next(a["id"] for a in first["actions"] if a["id"].startswith("skip:"))
    assert asyncio.run(apps.action("app-setup", later))
    second = hub.sent[-1]["payload"]
    assert "E-Mail" in second["data"]["items"][0]["title"]  # the next one is shown now
    assert not asyncio.run(apps.action("app-setup", "skip:" + "1" * 16))  # never issued


def test_an_old_later_button_after_the_step_was_done_skips_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 1: the findings are measured again — a step done meanwhile is never put aside."""
    monkeypatch.setenv("ACE_ROOT", str(tmp_path))
    (tmp_path / "data").mkdir()
    (tmp_path / "config").mkdir()
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="onb2",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    current = list(FINDINGS)
    hub = Hub()
    apps = HudApps(kernel, hub, checks=lambda: current)
    assert asyncio.run(apps.open("setup"))
    later = next(a["id"] for a in hub.sent[-1]["payload"]["actions"] if a["id"].startswith("skip:"))
    current.remove(FINDINGS[4])
    asyncio.run(apps.action("app-setup", later))
    assert Onboarding(Database(tmp_path / "data" / "desktop.db")).skipped() == set()
