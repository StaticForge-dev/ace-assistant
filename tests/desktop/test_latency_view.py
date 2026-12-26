"""Antwortzeit im HUD (PLAN §9 „P50/P95 im HUD“, M3: P50 ≤ 1,2 s, P95 ≤ 2,5 s)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.hud.apps import HudApps
from ace_desktop.latency_view import LAST, latency_window, load, percentiles, system_item
from ace_kernel import build_kernel
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Hub:
    """Records what was sent; which buttons were issued is decided by the real HudHub logic."""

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


def write(path: Path, totals: list[float], **extra: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for total in totals:
            fh.write(json.dumps({"stt_ms": 400, "brain_ms": 300, "tts_first_audio_ms": 350, "total_ms": total,
                                 "engine": "elevenlabs", **extra}) + "\n")  # fmt: skip
    return path


def test_percentiles_match_the_cli() -> None:
    assert percentiles([]) is None
    assert percentiles([1000.0]) == (1000.0, 1000.0)
    p50, p95 = percentiles([float(v) for v in range(1, 101)])  # 1..100
    assert p50 == 50.5 and p95 == 95.0


def test_only_the_newest_well_formed_lines_count(tmp_path: Path) -> None:
    path = write(tmp_path / "l.jsonl", [5000.0] * 10 + [1000.0] * LAST)
    with path.open("a", encoding="utf-8") as fh:
        fh.write("kaputt\n[1, 2]\n" + "x" * 5000 + "\n")
    rows = load(path)
    assert len(rows) == LAST and all(r["total_ms"] == 1000.0 for r in rows)  # the old slow ones dropped
    assert load(tmp_path / "fehlt.jsonl") == []


def test_odd_values_are_ignored() -> None:
    from ace_desktop.latency_view import _values

    rows = [{"total_ms": v} for v in (900, None, True, -5, "1200", 10**9, 1100)]
    assert _values(rows, "total_ms") == [900.0, 1100.0]


def test_the_system_line_is_green_only_when_both_goals_are_met(tmp_path: Path) -> None:
    assert system_item(tmp_path / "fehlt.jsonl")["chip"]["label"] == "—"
    fast = system_item(write(tmp_path / "a.jsonl", [1000.0] * 20))
    assert fast["chip"] == {"label": "im Ziel", "tone": "ok"} and "P50 1,0 s · P95 1,0 s" in fast["detail"]
    slow_tail = system_item(write(tmp_path / "b.jsonl", [1000.0] * 18 + [4000.0] * 2))
    assert slow_tail["chip"]["tone"] == "warn"  # P50 fine, P95 not → not green


def test_the_window_shows_every_stage_and_validates(tmp_path: Path) -> None:
    empty = latency_window(tmp_path / "fehlt.jsonl")
    Window.model_validate(empty)
    assert empty["data"]["rows"] == [] and "Noch keine Messung" in empty["data"]["empty_text"]
    window = latency_window(write(tmp_path / "l.jsonl", [1200.0, 1300.0, 5000.0]))
    Window.model_validate(window)
    rows = {r["stufe"].split()[0]: r for r in window["data"]["rows"]}
    assert set(rows) == {"Verstehen", "Denken", "Stimme", "Gesamt", "Hörbar"}
    assert rows["Hörbar"]["p50"] == "—" and rows["Hörbar"]["n"] == "0"  # no Ace-OS report in this log
    assert (
        rows["Gesamt"]["p50"] == "1,3 s" and rows["Gesamt"]["p95"] == "5,0 s" and rows["Gesamt"]["n"] == "3"
    )
    assert "elevenlabs" in window["title"]


def test_the_system_window_button_opens_exactly_the_latency_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACE_ROOT", str(tmp_path))
    write(tmp_path / "data" / "voice_latency.jsonl", [1000.0, 1100.0])
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="lat",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    hub = Hub()
    apps = HudApps(kernel, hub, checks=lambda: [])
    assert asyncio.run(apps.open("system"))
    system = hub.sent[-1]["payload"]
    assert any(i["id"] == "sys-latency" for i in system["data"]["items"])
    assert asyncio.run(apps.action("app-system", "show:latency"))
    assert hub.sent[-1]["payload"]["id"] == "app-latency"
    assert not asyncio.run(apps.action("app-system", "show:audit"))  # never a free window name


def test_a_huge_log_is_read_only_at_its_end_and_a_read_error_is_no_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 1: years of lines must not slow the System window; an unreadable log never breaks it."""
    path = write(tmp_path / "l.jsonl", [9000.0] * 20_000 + [1000.0] * LAST)
    reads: list[int] = []
    real_open = Path.open

    def counting_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        fh = real_open(self, *args, **kwargs)
        real_read = fh.read

        def read(n: int = -1) -> bytes:
            data = real_read(n)
            reads.append(len(data))
            return data

        fh.read = read
        return fh

    monkeypatch.setattr(Path, "open", counting_open)
    rows = load(path)
    assert len(rows) == LAST and {r["total_ms"] for r in rows} == {1000.0}
    assert sum(reads) <= LAST * 2000 < path.stat().st_size
    monkeypatch.setattr(Path, "open", lambda *a, **k: (_ for _ in ()).throw(PermissionError("gesperrt")))
    assert load(path) == [] and system_item(path)["chip"]["label"] == "—"
