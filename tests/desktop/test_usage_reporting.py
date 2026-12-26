"""PLAN §19: the capability manifest records which connector reports credits/usage (from the real probe call,
yes/no only); a reported cost is only ever booked for those — otherwise the reserved maximum (§13b)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.connectors import probe
from ace_desktop.connectors.desk import ConnectorDesk
from ace_kernel.connectors import Manifest, load_manifest


def cli(answer: Any, *, is_error: bool = False) -> str:
    result = answer if isinstance(answer, str) else json.dumps(answer)
    return "warnung vorweg\n" + json.dumps({"type": "result", "is_error": is_error, "result": result})


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (cli({"ok": True, "credits_shown": True}), "kontostand"),
        (cli('Fertig. {"ok":true,"credits_shown":true}'), "kontostand"),
        (cli({"ok": True, "credits_shown": False}), "keine"),
        (cli({"ok": True, "credits_shown": "true"}), "keine"),  # only the JSON boolean counts
        (cli({"ok": True}), "keine"),
        (cli({"ok": False, "credits_shown": True, "error": "x"}), "keine"),
        (cli({"ok": True, "credits_shown": True}, is_error=True), "keine"),
        ("kaputt", "keine"),
    ],
)
def test_only_a_clear_yes_counts_as_reporting(stdout: str, expected: str) -> None:
    assert probe.usage_reporting(stdout) == expected


def test_the_probe_asks_for_yes_or_no_and_never_for_numbers() -> None:
    prompt = probe.build_prompt(probe.PROBES[1])
    assert "credits_shown" in prompt and "no numbers" in prompt


def test_a_probe_run_records_it_and_a_failed_one_never_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([cli({"ok": True, "credits_shown": True}), cli({"ok": False, "error": "kein Login"})])

    def fake_call(args: list[str], *rest: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, next(answers), "")

    monkeypatch.setattr(probe, "_call", fake_call)
    ok = probe.run_probe(probe.PROBES[1], "claude", tmp_path)
    failed = probe.run_probe(probe.PROBES[2], "claude", tmp_path)
    assert (ok.ok, ok.usage_reporting) == (True, "kontostand")
    assert (failed.ok, failed.usage_reporting) == (False, "keine")


def test_the_manifest_lists_only_ok_connectors_that_report(tmp_path: Path) -> None:
    path = tmp_path / "m.json"
    results = [
        probe.ProbeResult("Higgsfield", "t1", "desktop", "2026-10-17T12:00:00Z", True, None, "kontostand"),
        probe.ProbeResult("Gamma", "t2", "desktop", "2026-10-17T12:00:00Z", True, None, "keine"),
        probe.ProbeResult("Lovable", "t3", "desktop", "2026-10-17T12:00:00Z", False, "x", "kontostand"),
    ]
    probe.write_manifest(results, path)
    manifest = load_manifest(path)
    assert manifest.reports_usage == frozenset({"Higgsfield"})
    old = json.loads(path.read_text("utf-8"))
    for entry in old["entries"]:
        entry.pop("usage_reporting")  # a manifest written before this field: nobody reports
    path.write_text(json.dumps(old), "utf-8")
    assert load_manifest(path).reports_usage == frozenset()
    assert load_manifest(tmp_path / "fehlt.json").reports_usage == frozenset()


def test_a_reported_cost_is_only_taken_from_a_reporting_connector() -> None:
    manifest = Manifest(frozenset(), frozenset({"Higgsfield", "Gamma"}), frozenset({"Higgsfield", "Lovable"}))
    assert manifest.booked_report("Higgsfield", 12) == 12
    assert manifest.booked_report("Gamma", 12) is None  # does not report → the ledger books the maximum
    assert manifest.booked_report("Lovable", 12) is None  # reports, but its probe is not ok right now
    assert manifest.booked_report("Higgsfield", None) is None


def test_the_hub_window_says_what_will_be_booked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Path(__file__).resolve().parents[2] / "config"
    desk = ConnectorDesk(config_dir=config, data_dir=tmp_path, killswitch=None)
    monkeypatch.setattr(desk, "_health", lambda: ({}, ""))
    monkeypatch.setattr(desk, "manifest", lambda: Manifest(frozenset(), frozenset({"Higgsfield"}),
                                                            frozenset({"Higgsfield"})))  # fmt: skip
    items = {i["title"]: i["detail"] for i in desk.window()["data"]["items"]}
    assert "meldet Kontostand" in items["Higgsfield"]
    paid_elsewhere = [d for t, d in items.items() if t != "Higgsfield" and "kostet" in d]
    assert all("reservierte Maximum" in d for d in paid_elsewhere)
