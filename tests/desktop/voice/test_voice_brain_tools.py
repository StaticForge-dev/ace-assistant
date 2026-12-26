"""The voice brain calls kernel tools."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.hud.approvals import HudApprovals
from ace_desktop.hud.hub import HudHub
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice import brain_tools
from ace_desktop.voice.brain import VoiceLLM
from ace_kernel import build_kernel
from ace_kernel.tools import ToolRegistry
from pipecat.frames.frames import TTSSpeakFrame

CONFIG = Path(__file__).resolve().parents[3] / "config"


@pytest.fixture(autouse=True)
def _one_window(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """pc.do binds its window before the question — here always the calculator in front."""
    asked: list[str] = []

    def bind(window: str, goal: str = "") -> tuple[str, str]:
        asked.append(window)
        return "hwnd:7", "Rechner"

    monkeypatch.setattr(brain_mod, "_bind_pc_window", bind)
    return asked


def _kernel(tmp_path: Path) -> tuple[Any, list[tuple[str, Any]]]:
    registry = ToolRegistry()
    kernel = build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="brain-tools",
        registry=registry,
        home=tmp_path,
    )
    # the approval binding itself is tested here: it still guards tasks naming money/account rules
    kernel.policy.config.rules["pc.do"] = "ask"
    ran: list[tuple[str, Any]] = []

    @registry.tool(domain="apps", operation="open", mutating=True, name="apps.open")
    def open_app(target: str, screen: str = "haupt") -> str:
        """Öffnet ein Programm oder eine Webseite."""
        if target == "Stiem":
            raise LookupError("Ich kenne „Stiem“ nicht. Meintest du: Steam?")
        if target == "SteamX":
            raise LookupError("Ich kenne „SteamX“ nicht.")
        if target == "Blablub":
            raise LookupError("Ich kenne „Blablub“ nicht.")
        ran.append(("apps.open", target))
        return f"Programm „{target}“ wird geöffnet."

    @registry.tool(domain="time", operation="read", mutating=False, name="time.now")
    def now() -> str:
        """Sagt die aktuelle Uhrzeit."""
        return "Es ist 14:05 Uhr."

    @registry.tool(domain="pc", operation="do", mutating=True, name="pc.do")
    def do(goal: str, window: str = "", title: str = "") -> str:
        """Erledigt einen Auftrag direkt am Bildschirm: Ace sieht hin, klickt, scrollt und prüft selbst."""
        ran.append(("pc.do", goal, window))
        return "Fertig."

    @registry.tool(domain="shell", operation="unknown", mutating=True, name="shell.run")
    def run(command: str) -> str:
        """Führt einen PowerShell-Befehl aus."""
        ran.append(("shell.run", command))
        return "ok"

    @registry.tool(
        domain="browser", operation="read", mutating=False, name="browser.read", taint_source="web"
    )
    def read(url: str) -> str:
        """Liest eine Webseite."""
        return "fremder Text"

    return kernel, ran


def _calls(*calls: tuple[str, dict[str, Any]]) -> brain_tools.ToolCalls:
    return brain_tools.ToolCalls(
        tuple(brain_tools.ToolCall(f"c{i}", name, json.dumps(args)) for i, (name, args) in enumerate(calls))
    )


def _brain(tmp_path: Path, *rounds: Any):  # noqa: ANN202 — each round: what the model streams
    kernel, ran = _kernel(tmp_path)
    seen: list[dict[str, Any]] = []

    async def llm(
        messages: list[dict[str, Any]], private: bool = False, tools: Any = None, **_: Any
    ) -> AsyncIterator[Any]:
        seen.append({"messages": list(messages), "tools": tools})
        for piece in rounds[len(seen) - 1] if len(seen) <= len(rounds) else ():  # then: nothing more to do
            yield piece

    hub = HudHub()
    approvals = HudApprovals(kernel, hub)

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel,
        llm_stream=llm,
        on_sleep=on_sleep,
        on_approval=approvals.offer,
        decide=lambda i, n, d: approvals.decide(i, n, d, channel="voice"),
        tools=lambda text: brain_tools.select(text, kernel.registry),
        targets=lambda: brain_mod.reflex.Targets({}, {}),
    )
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame):
            said.append(frame.text)

    brain.push_frame = capture
    return brain, ran, said, seen


def _say(brain: Any, *sentences: str) -> None:
    async def scenario() -> None:
        for sentence in sentences:
            await brain._on_transcript(sentence)
            if brain._task is not None:
                await brain._task
            await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())


# --- which tools, for which sentence -----------------------------------------------------------------------


def test_chat_gets_no_tools_and_actions_get_the_pc_set(tmp_path: Path) -> None:
    kernel, _ = _kernel(tmp_path)
    assert brain_tools.select("Wie geht's dir heute?", kernel.registry) == []
    assert brain_tools.select("Erzähl mir einen Witz", kernel.registry) == []
    names = [s.name for s in brain_tools.select("Öffne bitte Blender und Chefkoch", kernel.registry)]
    assert names == ["apps.open", "pc.do"]  # the open domain (+ clicking); never shell or a web reader
    louder = [s.name for s in brain_tools.select("Mach die Musik lauter", kernel.registry)]
    assert louder == ["pc.do"]  # no media tools registered in this test kernel, and never "open" by accident


def test_closing_browser_tabs_gets_the_fast_tab_tool() -> None:
    """Noah 23.11.: „kannst du die drei Twitch-Fenster schließen“ ran as a screen task (~15 s per tab)."""
    from ace_desktop.reflex import normalize

    for sentence in (
        "Es sind noch drei andere Twitch-Fenster offen, kannst du die drei einmal schließen?",
        "Mach die YouTube-Tabs zu",
    ):
        offered = [
            name
            for pattern, tools in brain_tools.DOMAINS
            if pattern.search(normalize(sentence))
            for name in tools
        ]
        assert "window.close_tabs" in offered, sentence


def test_a_video_or_image_wish_gets_the_free_studio_tool_never_the_paid_one(tmp_path: Path) -> None:
    """Live 6.11.: „Mach mir ein kurzes 30-Sekunden-Horror-Video, das 3D-animiert ist“ missed the reflex (no
    „über …“), the brain had no video tool, said „erstellt“ and later sent made-up download links."""
    kernel, _ = _kernel(tmp_path)
    for operation in ("short_video", "image", "video", "video_render"):

        @kernel.registry.tool(domain="studio", operation=operation, mutating=True, name=f"studio.{operation}")
        def make(wish: str = "") -> str:
            """Macht etwas im Studio."""
            return wish

    def offered(text: str) -> list[str]:
        return [s.name for s in brain_tools.select(text, kernel.registry)]

    assert "studio.short_video" in offered(
        "Mach mir ein kurzes 30-Sekunden-Horror-Video, das 3D-animiert ist"
    )
    assert "studio.image" in offered("Erstell mir ein Foto von einem Löwen")
    assert "studio.video" not in offered("Mach mir ein KI-Video über Haie")  # Higgsfield costs: reflex only
    assert "studio.video_render" not in offered("Mach mir ein KI-Video über Haie")
    assert "studio.short_video" not in offered("Öffne das Video")  # opening is not making a new one


def test_a_reading_tool_is_never_offered_even_when_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kernel, _ = _kernel(tmp_path)
    monkeypatch.setattr(brain_tools, "ALWAYS", (*brain_tools.ALWAYS, "browser.read", "shell.run"))
    names = [s.name for s in brain_tools.select("öffne die Seite", kernel.registry)]
    assert "browser.read" not in names  # taint source: never
    assert "shell.run" in names  # (only because this test forced it into ALWAYS)


# --- calls run through the kernel --------------------------------------------------------------------------


def test_the_brain_opens_what_the_reflex_did_not_know(tmp_path: Path) -> None:
    brain, ran, said, seen = _brain(
        tmp_path, [_calls(("apps_open", {"target": "Blender"}), ("apps_open", {"target": "Chefkoch"}))]
    )
    _say(brain, "Öffne mal Blender und dann Chefkoch")
    assert ran == [("apps.open", "Blender"), ("apps.open", "Chefkoch")]
    assert said == ["Erledigt."]
    assert [t["function"]["name"] for t in seen[0]["tools"]] == ["apps_open", "pc_do"]


def test_a_failed_call_gets_one_retry_with_the_reason(tmp_path: Path) -> None:
    brain, ran, said, seen = _brain(
        tmp_path,
        [_calls(("apps_open", {"target": "Stiem"}))],
        [_calls(("apps_open", {"target": "Steam"}))],
    )
    _say(brain, "Öffne Stiem")
    assert ran == [("apps.open", "Steam")] and said == [
        "Ich kenne „Stiem“ nicht. Den Rest habe ich erledigt."
    ]  # nothing hidden
    tool_answer = seen[1]["messages"][-1]
    assert tool_answer["role"] == "tool" and "Meintest du: Steam" in tool_answer["content"]


def test_the_rounds_are_capped(tmp_path: Path) -> None:
    stiem = [_calls(("apps_open", {"target": "Stiem"}))]
    brain, ran, said, seen = _brain(tmp_path, *[stiem] * 9)
    _say(brain, "Öffne Stiem")
    assert len(seen) == brain_mod.TOOL_ROUNDS and ran == []
    assert said == ["Ich kenne „Stiem“ nicht. Meintest du: Steam?"]


def test_one_thing_per_round_until_the_model_is_done(tmp_path: Path) -> None:
    """gpt-oss asks for one call per answer: "öffne Blender und Chefkoch" takes rounds, one "Erledigt"."""
    brain, ran, said, seen = _brain(
        tmp_path,
        [_calls(("apps_open", {"target": "Blender"}))],
        [_calls(("apps_open", {"target": "Blender"}))],  # repeats itself: not opened twice
        [_calls(("apps_open", {"target": "Chefkoch"}))],
    )
    _say(brain, "Öffne Blender und Chefkoch")
    assert ran == [("apps.open", "Blender"), ("apps.open", "Chefkoch")] and said == ["Erledigt."]
    assert len(seen) == 4 and seen[1]["messages"][-1]["role"] == "tool"


def test_a_tool_that_was_not_offered_never_runs(tmp_path: Path) -> None:
    brain, ran, said, _ = _brain(
        tmp_path,
        [_calls(("shell_run", {"command": "Remove-Item C:\\ -Recurse"}))],
        [_calls(("shell_run", {"command": "Remove-Item C:\\ -Recurse"}))],
    )
    _say(brain, "Öffne die Konsole und räum auf")
    assert ran == [] and said == ["Das habe ich nicht verstanden."]


def test_broken_arguments_and_too_many_calls_are_refused(tmp_path: Path) -> None:
    many = _calls(*[("apps_open", {"target": f"App {i}"}) for i in range(7)])
    broken = brain_tools.ToolCalls((brain_tools.ToolCall("x", "apps_open", "{kaputt"),))
    brain, ran, _, _ = _brain(tmp_path, [many], [broken])
    _say(brain, "Öffne alles")
    assert ran == [("apps.open", f"App {i}") for i in range(brain_mod.MAX_CALLS)]


def test_a_reading_tool_answers_with_its_result(tmp_path: Path) -> None:
    brain, _, said, _ = _brain(tmp_path, [_calls(("time_now", {}))])
    _say(brain, "Kannst du mir sagen, wie spät es in Berlin ist?")
    assert said == ["Es ist 14:05 Uhr."]


def test_clicking_is_asked_by_voice_and_runs_after_ja(tmp_path: Path) -> None:
    brain, ran, said, _ = _brain(tmp_path, [_calls(("pc_do", {"goal": "stell im Rechner 12 mal 7 ein"}))])
    _say(brain, "Mach im Rechner 12 mal 7", "Ja, bitte.")
    assert (
        said[0] == "Erledigt einen Auftrag direkt am Bildschirm: stell im Rechner 12 mal 7 ein, Rechner. "
        "Soll ich das für dich tun?"
    )
    assert ran == [
        ("pc.do", "stell im Rechner 12 mal 7 ein", "hwnd:7")
    ]  # the window bound BEFORE the question
    assert said[1:] == ["Mache ich.", "Erledigt."]


def test_nein_leaves_the_pc_alone(tmp_path: Path) -> None:
    brain, ran, said, _ = _brain(tmp_path, [_calls(("pc_do", {"goal": "lösche den Ordner"}))])
    _say(brain, "Mach den Ordner weg", "Nein.")
    assert ran == [] and said[-1] == "In Ordnung — ich lasse es."


def test_plain_chat_still_streams_text(tmp_path: Path) -> None:
    brain, ran, said, seen = _brain(tmp_path, ["Mir geht's ", "gut."])
    _say(brain, "Wie geht's dir?")
    assert seen[0]["tools"] is None and ran == [] and said == []  # text goes out as LLM text frames
    assert brain._history[-1] == {"role": "assistant", "content": "Mir geht's gut."}


# --- the provider side: streamed tool calls, providers without tools --------------------------------------


def test_streamed_tool_call_pieces_are_joined(monkeypatch: pytest.MonkeyPatch) -> None:
    events = [
        {
            "choices": [
                {"delta": {"tool_calls": [{"index": 0, "id": "a", "function": {"name": "apps_open"}}]}}
            ]
        },
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"target": "St'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'eam"}'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "b", "function": {"name": "time_now"}}]}}]},
    ]
    sent: list[dict[str, Any]] = []

    async def fake_sse(
        _provider: str, _url: str, payload: dict[str, Any], _headers: Any
    ) -> AsyncIterator[dict]:
        sent.append(payload)
        for event in events:
            yield event

    monkeypatch.setattr(brain_mod, "_sse", fake_sse)
    llm = VoiceLLM(router=None, key=lambda _k: "x", soul="Du bist Ace.")
    route = type("Route", (), {"provider": "groq", "model": "m"})()
    tools = [{"type": "function", "function": {"name": "apps_open"}}]

    async def collect() -> list[Any]:
        return [p async for p in llm._http(route, [{"role": "user", "content": "öffne steam"}], tools)]

    out = asyncio.run(collect())
    assert out == [
        brain_tools.ToolCalls(
            (
                brain_tools.ToolCall("a", "apps_open", '{"target": "Steam"}'),
                brain_tools.ToolCall("b", "time_now", ""),
            )
        )
    ]
    assert sent[0]["tools"] == tools and "Werkzeuge:" in sent[0]["messages"][0]["content"]


def test_a_provider_without_tools_gets_the_plain_conversation() -> None:
    messages = [
        {"role": "user", "content": "öffne Stiem"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}]},
        {"role": "tool", "tool_call_id": "a", "content": "kenne ich nicht"},
    ]
    assert brain_mod._plain(messages) == [{"role": "user", "content": "öffne Stiem"}]


def test_what_cannot_be_read_out_completely_is_asked_by_card_only(tmp_path: Path) -> None:
    long_goal = "schreib " + "sehr " * 40 + "langen Text"
    brain, ran, said, seen = _brain(tmp_path, [_calls(("pc_do", {"goal": long_goal}))])
    _say(brain, "Schreib im Editor was Langes", "Ja.")
    assert ran == [] and brain._question is None  # no voice question, no retry around the approval
    assert seen[1]["messages"][-1]["content"] == "Ja." and seen[1]["tools"] is None  # "Ja." approved nothing
    assert said == ["Dafür brauche ich deine Freigabe — die Karte liegt auf dem Bildschirm."]


def test_a_success_of_another_tool_does_not_hide_a_failure(tmp_path: Path) -> None:
    brain, ran, said, _ = _brain(
        tmp_path, [_calls(("apps_open", {"target": "Stiem"}))], [_calls(("time_now", {}))]
    )
    _say(brain, "Öffne Stiem und sag mir wie spät es ist")
    assert said == ["Ich kenne „Stiem“ nicht. Den Rest habe ich erledigt."]


def test_a_missing_window_asks_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def gone(window: str, goal: str = "") -> tuple[str, str]:
        raise LookupError("Ich finde das Fenster „Paint“ nicht.")

    monkeypatch.setattr(brain_mod, "_bind_pc_window", gone)
    monkeypatch.setattr(brain_mod, "OPEN_BIND_WAIT_S", 0.3)
    brain, ran, said, _ = _brain(tmp_path, [_calls(("pc_do", {"goal": "mal was", "window": "Paint"}))])
    _say(brain, "Mach in Paint einen Kreis")
    assert ran == [("apps.open", "Paint")] and brain._question is None
    assert said == ["Ich finde das Fenster „Paint“ nicht."]


def test_live_25_11_a_screen_task_in_a_closed_program_opens_it_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noah 25.11.: „Öffne einen frischen Tab in Notepad“ right after closing it → „Kein Fenster ‚Notepad‘
    gefunden“. Now Ace opens Notepad (apps.open, through the kernel) and does the task in its window."""
    tries: list[str] = []

    def closed_then_open(window: str, goal: str = "") -> tuple[str, str]:
        tries.append(window)
        if len(tries) < 3:  # closed, then still starting up
            raise LookupError("Kein Fenster „Notepad“ gefunden — weder im Titel noch als Programmname.")
        return "hwnd:42", "Unbenannt - Editor"

    monkeypatch.setattr(brain_mod, "_bind_pc_window", closed_then_open)
    goal = "Öffne einen frischen Tab in Notepad"
    brain, ran, said, _ = _brain(tmp_path, [_calls(("pc_do", {"goal": goal, "window": "Notepad"}))])
    _say(brain, goal, "Ja.")
    assert ran == [("apps.open", "Notepad"), ("pc.do", goal, "hwnd:42")]  # bound to the opened window
    assert "Unbenannt - Editor" in said[0]


@pytest.mark.parametrize("window", ["hwnd:99", "https://example.com", r"C:\Temp\x.exe", "www.example.com"])
def test_only_a_plain_program_name_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window: str
) -> None:
    def gone(window: str, goal: str = "") -> tuple[str, str]:
        raise LookupError("weg")

    monkeypatch.setattr(brain_mod, "_bind_pc_window", gone)
    brain, ran, _, _ = _brain(tmp_path, [_calls(("pc_do", {"goal": "mal was", "window": window}))])
    _say(brain, "Mach da was")
    assert ran == []  # never apps.open with an address, a path or a handle


def test_a_success_with_another_target_does_not_hide_a_failure(tmp_path: Path) -> None:
    brain, ran, said, _ = _brain(
        tmp_path, [_calls(("apps_open", {"target": "Blablub"}))], [_calls(("apps_open", {"target": "Steam"}))]
    )
    _say(brain, "Öffne Blablub und Steam")
    assert ran == [("apps.open", "Steam")] and said == [
        "Ich kenne „Blablub“ nicht. Den Rest habe ich erledigt."
    ]


def test_a_similar_name_is_no_retry_unless_the_failure_suggested_it(tmp_path: Path) -> None:
    brain, ran, said, _ = _brain(
        tmp_path, [_calls(("apps_open", {"target": "SteamX"}))], [_calls(("apps_open", {"target": "Steam"}))]
    )
    _say(brain, "Öffne SteamX und Steam")
    assert ran == [("apps.open", "Steam")] and said == [
        "Ich kenne „SteamX“ nicht. Den Rest habe ich erledigt."
    ]


def test_a_title_ace_did_not_read_from_that_window_means_card_only(tmp_path: Path) -> None:
    from ace_kernel.executor import Outcome

    brain, _, _, _ = _brain(tmp_path)
    waiting = Outcome(
        "needs_approval",
        approval={"id": "a", "nonce": "n", "tool": "pc.do", "risk_text": "x"},
        approval_args={"goal": "klick OK", "window": "hwnd:9", "title": "Rechner"},
    )
    assert brain._ask([waiting]) is None and brain._question is None  # hwnd:9 was never bound here
    brain._bound["hwnd:9"] = "Rechner"
    assert brain._ask([waiting]) is not None


def test_two_failures_are_never_reported_as_done(tmp_path: Path) -> None:
    brain, ran, said, _ = _brain(
        tmp_path,
        [_calls(("apps_open", {"target": "Blablub"}))],
        [_calls(("apps_open", {"target": "SteamX"}))],
        [_calls(("apps_open", {"target": "Steam"}))],
    )
    _say(brain, "Öffne Blablub, SteamX und Steam")
    assert said == ["Ich kenne „Blablub“ nicht. Insgesamt haben 2 von 3 Aktionen nicht geklappt."]


def test_the_brain_never_gets_the_logged_out_ace_browser(tmp_path: Path) -> None:
    kernel, _ = _kernel(tmp_path)

    @kernel.registry.tool(domain="browser", operation="open", mutating=True, name="browser.open")
    def browser_open(url: str) -> str:
        """Öffnet eine Seite im Ace-Browser."""
        return "ok"

    names = [s.name for s in brain_tools.select("Öffne YouTube und Twitch", kernel.registry)]
    assert "browser.open" not in names and "apps.open" in names


def test_a_failing_retry_after_opening_is_the_old_no_window_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 26.11.: an error while binding after the open never aborts the turn."""
    tries: list[str] = []

    def broken(window: str, goal: str = "") -> tuple[str, str]:
        tries.append(window)
        if len(tries) == 1:
            raise LookupError("Kein Fenster „Notepad“ gefunden — weder im Titel noch als Programmname.")
        raise OSError("EnumWindows ging nicht")

    monkeypatch.setattr(brain_mod, "_bind_pc_window", broken)
    brain, ran, said, _ = _brain(
        tmp_path, [_calls(("pc_do", {"goal": "schreib hallo", "window": "Notepad"}))]
    )
    _say(brain, "Schreib hallo in Notepad")
    assert ran == [("apps.open", "Notepad")] and said == [
        "Kein Fenster „Notepad“ gefunden — weder im Titel noch als Programmname."
    ]


def test_a_reflex_open_that_finds_nothing_goes_to_the_brain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noah 27.11.: „öffne ClipCutter“ → the quick way said „Ich kenne ClipCutter nicht“ although Ace's Brain
    knows it. Now the brain gets the sentence and answers with what it knows."""
    brain, ran, said, seen = _brain(
        tmp_path, ["Ich weiß, was du meinst, aber öffnen kann ich es gerade nicht."]
    )
    targets = brain_mod.reflex.Targets({}, {"blablub": "Blablub"})
    brain._targets = lambda: targets
    monkeypatch.setattr(brain_mod.assistant, "load_targets", lambda: targets)

    async def scenario() -> None:
        await brain._on_transcript("Öffne Blablub")
        await asyncio.gather(*brain._jobs)
        if brain._task is not None:  # the job handed the sentence to the brain
            await brain._task

    asyncio.run(scenario())
    assert len(seen) == 1  # the brain was asked
    # the brain's words go out as LLM text frames; the quick way's „Ich kenne …“ is never spoken
    assert said == []
    assert brain._history[-1] == {
        "role": "assistant",
        "content": "Ich weiß, was du meinst, aber öffnen kann ich es gerade nicht.",
    }


def test_a_reflex_open_that_works_never_asks_the_brain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    brain, ran, said, seen = _brain(tmp_path)
    targets = brain_mod.reflex.Targets({}, {"steam": "Steam"})
    brain._targets = lambda: targets
    monkeypatch.setattr(brain_mod.assistant, "load_targets", lambda: targets)
    _say(brain, "Öffne Steam")
    assert seen == [] and ran == [("apps.open", "Steam")]


def test_a_free_emergency_brain_never_gets_the_business_windows() -> None:
    """27.11.: the wide list now follows Claude being ready (not only the API key) — Groq still never sees
    the business windows when it answers in an emergency (PLAN §7)."""
    tools = [{"type": "function", "function": {"name": brain_tools.wire_name(n)}}
             for n in ("apps.open", "crm.show_window", "trading.show_window", "files.find")]  # fmt: skip
    groq = [t["function"]["name"] for t in brain_mod.offered_for("groq", tools) or []]
    assert groq == ["apps_open", "files_find"]
    assert brain_mod.offered_for("anthropic_api_desktop", tools) == tools
    assert brain_mod.offered_for("gemini", tools) is None  # no tool API there
