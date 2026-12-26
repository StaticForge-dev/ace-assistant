"""Reflex → kernel executor wiring in ``assistant.handle_text`` (fake desktop tools)."""

from __future__ import annotations

from pathlib import Path

from ace_desktop import assistant
from ace_kernel import Kernel


def _kernel_with_fake_tools(tmp_path: Path) -> tuple[Kernel, list[tuple[str, object]]]:
    """Kernel with stand-ins for workstream B's tools, recording what was called."""
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    calls: list[tuple[str, object]] = []
    registry = kernel.registry

    @registry.tool(domain="apps", operation="open", mutating=True, name="apps.open")
    def open_target(target: str) -> str:
        calls.append(("apps.open", target))
        return f"{target} geöffnet."

    @registry.tool(domain="media", operation="volume", mutating=True, name="media.volume_step")
    def volume_step(direction: str, step: int = 15) -> str:
        calls.append(("media.volume_step", direction))
        return "Lautstärke geändert."

    return kernel, calls


def test_multi_target_runs_every_call_in_order(tmp_path: Path) -> None:
    kernel, calls = _kernel_with_fake_tools(tmp_path)
    outcomes = assistant.handle_text(kernel, "Öffne YouTube, Twitch und Reddit")
    assert outcomes is not None and [o.ok for o in outcomes] == [True, True, True]
    assert calls == [("apps.open", "youtube"), ("apps.open", "twitch"), ("apps.open", "reddit")]
    events = kernel.audit.events()
    assert [e["kind"] for e in events] == ["tool.started", "tool.finished"] * 3
    assert len({e["correlation_id"] for e in events}) == 1  # one sentence, one correlation
    assert all(e["provenance"][0]["source"] == "noah" for e in events)
    assert kernel.audit.verify() == 6


def test_mixed_sentence(tmp_path: Path) -> None:
    kernel, calls = _kernel_with_fake_tools(tmp_path)
    outcomes = assistant.handle_text(kernel, "starte Spotify und mach lauter")
    assert outcomes is not None and all(o.ok for o in outcomes)
    assert calls == [("apps.open", "spotify"), ("media.volume_step", "up")]


def test_partly_unknown_sentence_runs_nothing(tmp_path: Path) -> None:
    kernel, calls = _kernel_with_fake_tools(tmp_path)
    assert assistant.handle_text(kernel, "öffne YouTube und Blablub") is None
    assert calls == [] and kernel.audit.events() == []


def test_stop_triggers_the_kill_switch_and_blocks_what_follows(tmp_path: Path) -> None:
    kernel, calls = _kernel_with_fake_tools(tmp_path)
    outcomes = assistant.handle_text(kernel, "Ace, Not-Aus!")
    assert outcomes is not None and outcomes[0].ok
    assert kernel.killswitch.is_set()
    assert (tmp_path / "STOP").exists()  # persisted
    assert [e["kind"] for e in kernel.audit.events()] == ["killswitch.triggered"]

    blocked = assistant.handle_text(kernel, "öffne YouTube und Twitch")
    assert blocked is not None
    assert [o.error["code"] for o in blocked if o.error] == ["KILL_SWITCH", "KILL_SWITCH"]
    assert calls == []
    assert kernel.audit.verify() == 3


def test_tool_not_built_yet_is_refused_not_crashed(tmp_path: Path) -> None:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)  # no apps.open registered
    outcomes = assistant.handle_text(kernel, "öffne YouTube")
    assert outcomes is not None and outcomes[0].error and outcomes[0].error["code"] == "TOOL_UNKNOWN"


def test_cli_say_prints_each_outcome(tmp_path: Path, monkeypatch, capsys) -> None:  # noqa: ANN001
    kernel, _ = _kernel_with_fake_tools(tmp_path)
    monkeypatch.setattr(assistant, "build_desktop_kernel", lambda **_: kernel)
    assert assistant.cli_say("öffne YouTube und Twitch") == 0
    assert capsys.readouterr().out.splitlines() == ["youtube geöffnet.", "twitch geöffnet."]
    assert assistant.cli_say("Bestell mir ein Auto") == 2
