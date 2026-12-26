"""PLAN §8/§11: agent profiles (config/agents/), the live board, pausing — HUD app „Agenten“."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import agents as agents_mod
from ace_desktop.agents import AgentBoard, agents_window, find_agent, load_profiles
from ace_desktop.hud.apps import HudApps
from ace_desktop.hud.hub import HudHub
from ace_desktop.reflex.agents import parse
from ace_desktop.reflex.fastpath import match
from ace_desktop.tools import agents as agent_tools
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"
PLAN_AGENTS = {
    "operator", "researcher", "producer", "business", "publisher", "analyst", "mail", "shop", "trader",
    "planner", "brain_keeper", "dev", "reviewer", "auftrag",
}  # fmt: skip


@pytest.fixture(autouse=True)
def _fast_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agents_mod, "PAUSED_WAIT_S", 0.0)


def profiles() -> Any:
    good, broken = load_profiles(CONFIG / "agents")
    return good, broken


def test_every_plan_agent_has_a_valid_profile() -> None:
    good, broken = profiles()
    assert broken == [] and {p.name for p in good} == PLAN_AGENTS
    assert {p.name for p in good if p.status == "geplant"} == set()


def test_a_broken_profile_is_shown_never_half_used(tmp_path: Path) -> None:
    (tmp_path / "trader.yaml").write_text("name: trader\ntitle: T\nrole: r\nlocation: mond\n", "utf-8")
    (tmp_path / "x.yaml").write_text("name: other\n", "utf-8")
    good, broken = load_profiles(tmp_path)
    assert good == [] and {b.file for b in broken} == {"trader.yaml", "x.yaml"}
    window = agents_window(good, broken, AgentBoard(Database(tmp_path / "d.db")))
    assert [i["chip"]["label"] for i in window["data"]["items"]] == ["Fehler", "Fehler"]


def test_an_agent_that_cannot_work_says_nicht_verbunden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop import assistant, paths
    from ace_desktop.limits import WATCH, SubState

    vault = tmp_path / "vault"
    monkeypatch.setattr(paths, "local_paths", lambda: {"vault": vault})
    assert "Vault nicht gefunden" in (assistant.brain_missing(CONFIG) or "")  # OneDrive not synced yet
    (vault / "wiki").mkdir(parents=True)
    assert assistant.brain_missing(CONFIG) is None
    assert "neu starten" in (
        assistant.brain_missing(CONFIG, started=False) or ""
    )  # vault came after the start
    monkeypatch.setitem(WATCH._states, "claude", SubState("login"))
    assert "Claude abgemeldet" in (assistant.brain_missing(CONFIG) or "")
    off = tmp_path / "off"
    off.mkdir()
    assert assistant.brain_missing(off) is None  # no brain.yaml = switched off, not „nicht verbunden“

    board = AgentBoard(Database(tmp_path / "d.db"))
    board.unconnected["brain_keeper"] = lambda: "Vault nicht gefunden"
    good, _ = profiles()
    items = {i["title"]: i for i in agents_window(good, [], board)["data"]["items"]}
    keeper = next(i for title, i in items.items() if "Brain" in title)
    assert keeper["chip"] == {"label": "nicht verbunden", "tone": "warn"} and "Vault" in keeper["detail"]


class Clock:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    async def round(self) -> str:
        self.calls += 1
        if self.fail:
            raise RuntimeError("Börse weg Bearer abcdefghijklmnop")
        return "ok"


def test_the_board_measures_rounds_and_errors_and_masks_tokens(tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"))
    clock = board.watch("trader", "Paper-Trading", Clock())
    assert asyncio.run(clock.round()) == "ok"
    clock.fail = True
    with pytest.raises(RuntimeError):
        asyncio.run(clock.round())
    [track] = board.tracks("trader")
    assert track.rounds == 2 and track.running_since is None
    assert (
        track.last_error and "abcdefghijklmnop" not in track.last_error and "RuntimeError" in track.last_error
    )


def test_a_paused_agent_skips_its_rounds_and_stays_paused_after_a_restart(tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"))
    clock = board.watch("trader", "Paper-Trading", Clock())
    assert board.pause("trader") and not board.pause("trader")
    assert asyncio.run(clock.round()) is False and clock.calls == 0
    again = AgentBoard(Database(tmp_path / "d.db"))  # Ace restarted
    assert again.paused("trader") is not None
    assert again.resume("trader") and board.paused("trader") is None
    assert asyncio.run(clock.round()) == "ok" and clock.calls == 1


def test_a_tick_clock_returns_zero_when_paused(tmp_path: Path) -> None:
    class Ticker:
        async def tick(self) -> int:
            return 5

    board = AgentBoard(Database(tmp_path / "d.db"))
    ticker = board.watch("planner", "Erinnerungen", Ticker())
    board.pause("planner")
    assert asyncio.run(ticker.tick()) == 0


def test_background_jobs_show_while_they_run(tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"))
    agents_mod.use_board(board)
    try:
        seen: list[Any] = []
        agents_mod.traced(
            "operator", "Auftrag am Bildschirm", lambda: seen.append(board.tracks("operator"))
        )()
        assert seen[0][0].running_since is not None and seen[0][0].active == 1
        assert board.tracks("operator")[0].running_since is None and board.tracks("operator")[0].rounds == 1
    finally:
        agents_mod.use_board(None)
    with agents_mod.activity("operator", "x"):  # no board: a no-op
        pass


@pytest.mark.parametrize(
    ("sentence", "tool", "agent"),
    [
        ("Pausier den Trader", "agents.pause", "trader"),
        ("Ace, pausiere den Brain-Keeper", "agents.pause", "brain_keeper"),
        ("Trading pausieren", "agents.pause", "trader"),
        ("Setz den Trader fort", "agents.resume", "trader"),
        ("Mail fortsetzen", "agents.resume", "mail"),
        ("Zeig mir die Agenten", "agents.show", None),
        ("Was machen die Agenten?", "agents.show", None),
    ],
)
def test_reflex(sentence: str, tool: str, agent: str | None) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool
    assert call.args == ({} if agent is None else {"agent": agent})
    result = match(sentence, {})
    assert isinstance(result, tuple) and result[0].tool == tool  # wired into the fast path


def test_a_sentence_without_a_known_agent_is_not_taken() -> None:
    assert parse("Pausiere Spotify") is None
    assert parse("Pausiere die Musik") is None
    assert find_agent(profiles()[0], "den Trader und die Mail") is None  # two at once: ask, never guess


@pytest.fixture
def kernel(tmp_path: Path) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="ag",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    return kernel


def noah() -> ExecContext:
    ctx = ExecContext(actor="noah")
    ctx.add_provenance("noah")
    return ctx


def test_pause_and_resume_through_the_kernel(kernel: Any, tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"))
    board.watch("trader", "Paper-Trading", Clock())
    good, broken = profiles()
    agent_tools.register(kernel, None, board, good, broken)
    out = kernel.executor.execute("agents.pause", {"agent": "trader"}, noah())
    assert out.ok and board.paused("trader") is not None
    assert kernel.executor.execute("agents.resume", {"agent": "trader"}, noah()).ok
    assert board.paused("trader") is None
    on_order = kernel.executor.execute("agents.pause", {"agent": "dev"}, noah())
    assert not on_order.ok and "auf Zuruf" in on_order.error["message_de"]
    on_call = kernel.executor.execute("agents.pause", {"agent": "analyst"}, noah())
    assert not on_call.ok and "auf Zuruf" in on_call.error["message_de"]
    kernel.killswitch.trigger("test")
    try:
        assert not kernel.executor.execute("agents.pause", {"agent": "trader"}, noah()).ok
    finally:
        kernel.killswitch.clear("noah")


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_str(self, data: str) -> None:
        import json

        self.sent.append(json.loads(data))


def test_the_window_buttons_pause_only_what_it_shows(kernel: Any, tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"), clock=lambda: datetime(2026, 10, 12, 8, tzinfo=UTC))
    board.watch("trader", "Paper-Trading", Clock())
    good, broken = profiles()
    hub, socket = HudHub(), FakeSocket()
    hub.add(socket)
    agent_tools.register(kernel, hub, board, good, broken)
    apps = HudApps(kernel, hub, checks=lambda: [])
    apps.use_agents(board, good, broken)
    assert asyncio.run(apps.open("agents"))
    window = socket.sent[-1]["payload"]
    ids = {a["id"] for a in window["actions"]}
    assert (
        "agents_pause:trader" in ids and "agents_pause:dev" not in ids and "agents_pause:analyst" not in ids
    )
    rows = {i["id"]: i for i in window["data"]["items"]}
    assert (
        rows["agent-dev"]["chip"]["label"] == "auf Zuruf"
        and rows["agent-trader"]["chip"]["label"] == "bereit"
    )
    assert asyncio.run(apps.action("app-agents", "agents_pause:mail")) is False  # not issued
    assert asyncio.run(apps.action("app-agents", "agents_pause:trader")) is True
    assert board.paused("trader") is not None
    rows = {i["id"]: i for i in socket.sent[-1]["payload"]["data"]["items"]}
    assert rows["agent-trader"]["chip"]["label"] == "pausiert" and "10:00" in rows["agent-trader"]["detail"]


def test_ace_can_never_write_the_profiles(kernel: Any) -> None:
    assert kernel.policy.is_protected(str(CONFIG / "agents" / "trader.yaml"))


@pytest.mark.parametrize(
    "sentence",
    [
        "Pausiere Spotify und den Trader",
        "Pausiere die Nachrichten auf Spotify",
        "Pausiere das Video vom Trader",
        "Setz die Musik fort",
    ],
)
def test_a_phrase_must_name_exactly_one_agent_and_nothing_else(sentence: str) -> None:
    """Codex round 1: a name somewhere inside the phrase stole compound/unrelated commands."""
    assert parse(sentence) is None


def test_fillers_and_the_word_agent_are_fine() -> None:
    assert parse("Pausiere bitte den Trader-Agenten").args == {"agent": "trader"}  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "field", ["location: []", "model: {}", "status: [1]", "capabilities: oops", "budget: 3"]
)
def test_malformed_field_types_are_a_broken_profile_never_a_crash(tmp_path: Path, field: str) -> None:
    good = (CONFIG / "agents" / "trader.yaml").read_text("utf-8")
    key = field.split(":")[0]
    lines = [line for line in good.splitlines() if not line.startswith(f"{key}:")]
    if key == "capabilities":
        lines = [line for line in lines if not line.startswith("  - ")]
    (tmp_path / "trader.yaml").write_text("\n".join(lines) + f"\n{field}\n", "utf-8")
    profiles_ok, broken = load_profiles(tmp_path)
    assert profiles_ok == [] and len(broken) == 1


def test_jobs_on_demand_are_shown_but_never_offered_a_pause(kernel: Any, tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"))
    with board.activity("operator", "Auftrag am Bildschirm"):
        pass
    good, broken = profiles()
    window = agents_window(good, broken, board)
    assert not any(a["id"].startswith("agents_pause:operator") for a in window["actions"])
    agent_tools.register(kernel, None, board, good, broken)
    out = kernel.executor.execute("agents.pause", {"agent": "operator"}, noah())
    assert not out.ok and "auf Zuruf" in out.error["message_de"]


def test_every_detail_fits_the_hud_and_shows_capabilities_and_budget(tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"))
    for agent, label in (("trader", "Paper-Trading"), ("mail", "Postfach"), ("planner", "Erinnerungen")):
        board.watch(agent, label, Clock())
    good, broken = profiles()
    items = agents_window(good, broken, board)["data"]["items"]
    assert all(len(i["detail"]) <= 500 and len(i["title"]) <= 200 for i in items)
    trader = next(i for i in items if i["id"] == "agent-trader")
    assert "kann: " in trader["detail"] and "Budget: " in trader["detail"]
    mail = next(i for i in items if i["id"] == "agent-mail")
    assert "Postfach fehlt" in mail["detail"]  # the profile's caveat is shown for built agents too


def test_the_board_version_grows_with_every_change(tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"))
    clock = board.watch("trader", "Paper-Trading", Clock())
    before = board.version
    asyncio.run(clock.round())
    after_round = board.version
    board.pause("trader")
    assert before < after_round < board.version


def test_a_live_update_records_the_new_buttons() -> None:
    hub = HudHub()
    hub._remember_buttons(
        {
            "kind": "window.update",
            "payload": {"id": "app-agents", "actions": [{"id": "agents_resume:trader"}]},
        }
    )
    assert hub.issued("app-agents", "agents_resume:trader")


def test_abort_stops_the_running_work_at_its_next_check_and_the_clock_goes_on(tmp_path: Path) -> None:
    """PLAN §8 „Abbruch per Klick/Stimme“ (Codex round 2): a running round sees should_stop(), also in its
    worker thread; the next round starts fresh."""
    board = AgentBoard(Database(tmp_path / "d.db"))
    seen: list[bool] = []

    class Slow:
        async def round(self) -> None:
            seen.append(agents_mod.should_stop())
            board.cancel("brain_keeper")
            seen.append(await asyncio.to_thread(agents_mod.should_stop))  # the worker thread sees it

    clock = board.watch("brain_keeper", "Brain-Lauf", Slow())
    asyncio.run(clock.round())
    assert seen == [False, True]
    asyncio.run(clock.round())  # the next round of the same clock starts fresh (then is aborted again)
    assert seen == [False, True, False, True]
    assert agents_mod.should_stop() is False  # outside a measured run: never


def test_abort_through_the_kernel_and_the_window(kernel: Any, tmp_path: Path) -> None:
    board = AgentBoard(Database(tmp_path / "d.db"))
    good, broken = profiles()
    agent_tools.register(kernel, None, board, good, broken)
    idle = kernel.executor.execute("agents.cancel", {"agent": "operator"}, noah())
    assert idle.ok and "läuft gerade nichts" in str(idle.result)
    stops: list[bool] = []
    with board.activity("operator", "Auftrag am Bildschirm"):
        window = agents_window(good, broken, board)
        assert "agents_cancel:operator" in {a["id"] for a in window["actions"]}
        out = kernel.executor.execute("agents.cancel", {"agent": "operator"}, noah())
        assert out.ok and "Auftrag am Bildschirm" in str(out.result)
        stops.append(agents_mod.should_stop())
    assert stops == [True]
    with board.activity("operator", "Auftrag am Bildschirm"):  # the next task is not aborted
        assert agents_mod.should_stop() is False


@pytest.mark.parametrize(
    ("sentence", "agent"),
    [("Brich den Operator ab", "operator"), ("Brain-Keeper abbrechen", "brain_keeper")],
)
def test_abort_by_voice(sentence: str, agent: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "agents.cancel" and call.args == {"agent": agent}
