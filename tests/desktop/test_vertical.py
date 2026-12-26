"""Vertical path on the desktop: text command → reflex → policy → tool → audit."""

from __future__ import annotations

from pathlib import Path

from ace_desktop import assistant


def test_text_command_runs_through_policy_tool_and_audit(tmp_path: Path) -> None:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    outcomes = assistant.handle_text(kernel, "Notiz: Gym um 15 Uhr")
    assert outcomes is not None and len(outcomes) == 1 and outcomes[0].ok
    assert "Gym um 15 Uhr" in (tmp_path / "notes" / "notizen.md").read_text("utf-8")
    events = kernel.audit.events()
    assert [e["kind"] for e in events] == ["tool.started", "tool.finished"]
    assert events[0]["provenance"][0]["source"] == "noah"
    assert kernel.audit.verify() == 2


def test_time_question(tmp_path: Path) -> None:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    outcomes = assistant.handle_text(kernel, "Wie spät ist es?")
    assert outcomes is not None and outcomes[0].ok and "Uhr" in outcomes[0].result


def test_unknown_sentence_is_not_guessed(tmp_path: Path) -> None:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    assert assistant.handle_text(kernel, "Bestell mir ein Auto") is None
    assert kernel.audit.events() == []


def test_stop_survives_a_restart(tmp_path: Path) -> None:
    first = assistant.build_desktop_kernel(data_dir=tmp_path)
    assert assistant.handle_text(first, "Ace, Not-Aus") is not None
    restarted = assistant.build_desktop_kernel(data_dir=tmp_path)
    outcomes = assistant.handle_text(restarted, "Notiz: sollte nicht gespeichert werden")
    assert outcomes is not None and outcomes[0].error and outcomes[0].error["code"] == "KILL_SWITCH"
    assert not (tmp_path / "notes" / "notizen.md").exists()
