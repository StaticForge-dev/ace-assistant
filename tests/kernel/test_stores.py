"""Memory, kill switch persistence and config loading."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_kernel.config import ConfigError, load_models, load_policy
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitch, KillSwitchActive
from ace_kernel.memory import MemoryStore

from .conftest import CONFIG


def test_memory_remembers_with_provenance() -> None:
    memory = MemoryStore(Database())
    memory.remember("gym_zeit", "Mo/Mi/Fr 15 Uhr", kind="routine")
    memory.remember("gym_zeit", "Mo/Mi/Fr 16 Uhr", kind="routine")
    memory.remember("btc_trend", "laut Artikel bullish", source="web")
    assert memory.get("gym_zeit")["value"] == "Mo/Mi/Fr 16 Uhr"
    assert memory.get("btc_trend")["source"] == "web"
    assert [m["key"] for m in memory.items(kind="routine")] == ["gym_zeit"]
    assert memory.search("16 Uhr")[0]["key"] == "gym_zeit"
    assert memory.search("%") == []  # LIKE wildcards are escaped
    assert memory.forget("gym_zeit") and memory.get("gym_zeit") is None
    with pytest.raises(ValueError):
        memory.remember("x", "y", kind="gossip")


def test_kill_switch_survives_a_restart(tmp_path: Path) -> None:
    flag = tmp_path / "STOP"
    first = KillSwitch(flag)
    first.trigger("Telegram /stop")
    second = KillSwitch(flag)
    assert second.is_set()
    with pytest.raises(KillSwitchActive):
        second.ensure_allowed()
    second.clear("noah")
    assert not KillSwitch(flag).is_set()


def test_kill_switch_handlers_are_isolated() -> None:
    switch = KillSwitch()
    stopped: list[str] = []
    switch.register("kaputt", lambda: 1 / 0)
    switch.register("tts", lambda: stopped.append("tts"))
    switch.trigger()
    assert stopped == ["tts"]


def test_real_config_loads() -> None:
    policy = load_policy(CONFIG / "policy.yaml")
    assert policy.unknown_tool == "blocked" and policy.rules["credentials.enter_password"] == "blocked"
    assert "voice_brain" in load_models(CONFIG / "models.yaml")


def test_invalid_decision_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text("rules:\n  payment.payout: maybe\n", "utf-8")
    with pytest.raises(ConfigError):
        load_policy(path)
