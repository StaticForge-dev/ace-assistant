"""M9a in the real brain: the evening of 6.11. replayed (Noah: „Er darf nicht lügen“).

The model below behaves like Groq did that night — it claims a finished video, streams an invented download
link (cut into pieces mid-URL, as streaming does) and asks Telegram to send it. Ace must say none of it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.action_log import ActionLog
from ace_desktop.tools import Spoken
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice import brain_tools
from ace_kernel import build_kernel
from ace_kernel.honesty import HONEST
from ace_kernel.tools import ToolRegistry
from pipecat.frames.frames import LLMTextFrame, TTSSpeakFrame

CONFIG = Path(__file__).resolve().parents[3] / "config"
LIE = "https://files.my-ace-cloud.com/download/7f9c-horror-clip-30s.mp4"


def _brain(tmp_path: Path, *rounds: Any) -> tuple[Any, list[str], list[str], ActionLog]:
    registry = ToolRegistry()
    kernel = build_kernel(
        config_dir=CONFIG, data_dir=None, host="desktop", chain="honesty", registry=registry, home=tmp_path
    )
    sent: list[str] = []

    @registry.tool(domain="telegram", operation="send", mutating=True, name="telegram.send")
    def send(text: str) -> str:
        """Schickt Noah eine Nachricht über Telegram."""
        sent.append(text)
        return "Ist bei dir in Telegram."

    log = ActionLog(tmp_path / "actions.jsonl")
    log.wrap(kernel.executor, sensitive=lambda name: False)
    seen = 0

    async def llm(messages: list[dict[str, Any]], private: bool = False, **_: Any) -> AsyncIterator[Any]:
        nonlocal seen
        seen += 1
        for piece in rounds[seen - 1] if seen <= len(rounds) else ():
            yield piece

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel,
        llm_stream=llm,
        on_sleep=on_sleep,
        tools=lambda text: brain_tools.select(text, kernel.registry),
        targets=lambda: brain_mod.reflex.Targets({}, {}),
        actions=log,
    )
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame | LLMTextFrame):
            said.append(frame.text)

    brain.push_frame = capture
    return brain, said, sent, log


def _say(brain: Any, sentence: str) -> None:
    async def scenario() -> None:
        await brain._on_transcript(sentence)
        if brain._task is not None:
            await brain._task
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())


def test_a_claimed_video_is_never_spoken(tmp_path: Path) -> None:
    brain, said, _, log = _brain(
        tmp_path, ["Klar! ", "Ich habe dir das Horror-Video erstellt. ", "Viel Spaß!"]
    )
    _say(brain, "Erzähl mal, ist das Horror-Video schon da?")
    spoken = "".join(said)
    assert "erstellt" not in spoken and HONEST in spoken
    assert "Viel Spaß" not in spoken  # after a caught lie the rest of that answer is dropped
    assert any(e["kind"] == "gate" for e in log.recent(10))  # witness for the self-repair (M9d)


def test_an_invented_link_cut_mid_stream_is_never_spoken(tmp_path: Path) -> None:
    head, tail = LIE[:30], LIE[30:]  # „…my-ace-cloud.“ | „com/download/…“
    brain, said, _, log = _brain(tmp_path, ["Hier ist der Link: ", head, tail, " Viel Spaß."])
    _say(brain, "Erzähl mal, wo finde ich das?")
    spoken = "".join(said)
    assert "my-ace-cloud" not in spoken and "download" not in spoken
    assert all("my-ace-cloud" not in str(e) for e in log.recent(10))  # the lie never backs itself


def test_telegram_never_carries_an_invented_link(tmp_path: Path) -> None:
    call = brain_tools.ToolCalls(
        (brain_tools.ToolCall("c0", "telegram_send", json.dumps({"text": f"Hier ist dein Video: {LIE}"})),)
    )
    brain, said, sent, _ = _brain(tmp_path, [call])
    _say(brain, "Schick mir das Video aufs Handy über Telegram")
    assert sent == []  # nothing left Ace
    assert "nichts gesendet" in "".join(said)


def _with_mail(brain: Any) -> list[dict[str, Any]]:
    """A ``mail.reply`` the brain is offered (the voice brain normally never gets one: belt and braces)."""
    registry = brain._kernel.registry
    mailed: list[dict[str, Any]] = []

    @registry.tool(domain="mail", operation="reply", mutating=True, name="mail.reply")
    def reply(to: str, body: str) -> str:
        """Beantwortet eine Mail."""
        mailed.append({"to": to, "body": body})
        return "Antwort ist raus."

    brain._tools = lambda text: [*brain_tools.select(text, registry), registry.get("mail.reply")]
    return mailed


def _mail_call(body: str) -> Any:
    args = {"to": "kunde@example.org", "body": body}
    return brain_tools.ToolCalls((brain_tools.ToolCall("c0", "mail_reply", json.dumps(args)),))


def test_mail_never_carries_an_invented_link(tmp_path: Path) -> None:
    """6.07: the link lock holds for ``mail.*`` too, not only ``telegram.send``."""
    brain, said, _, _ = _brain(tmp_path, [_mail_call(f"Hier ist Ihr Video: {LIE}")])
    mailed = _with_mail(brain)
    _say(brain, "Schick dem Kunden das Video per Mail")
    assert mailed == []
    assert "nichts gesendet" in "".join(said)


def test_mail_may_carry_noahs_own_link_or_a_real_results(tmp_path: Path) -> None:
    """6.07: allowed origins, each on its own — Noah's sentence, and a real tool result."""
    own = "https://noahsyg.de/angebot"
    brain, _, _, _ = _brain(tmp_path, [_mail_call(f"Hier ist das Angebot: {own}")])
    mailed = _with_mail(brain)
    _say(brain, f"Schick dem Kunden per Mail den Link {own}")
    assert [m["body"] for m in mailed] == [f"Hier ist das Angebot: {own}"]

    real = "https://noahsyg.de/demo/kunde-42"
    brain, _, _, log = _brain(tmp_path / "b", [_mail_call(f"Die Demo: {real}")])
    mailed = _with_mail(brain)
    log.note("lovable.create", ok=True, text=f"Demo-Seite steht: {real}")
    _say(brain, "Schick dem Kunden die Demo per Mail")
    assert [m["body"] for m in mailed] == [f"Die Demo: {real}"]


def test_replay_send_it_by_mail_claims_nothing(tmp_path: Path) -> None:
    """6.09 replay „schick per Mail“: the model claims it sent the video; no mail tool ran, so Ace says so."""
    brain, said, sent, _ = _brain(tmp_path, ["Klar, ", "ich habe dir das Video per Mail geschickt."])
    mailed = _with_mail(brain)
    _say(brain, "Schick mir das Horror-Video per Mail")
    spoken = "".join(said)
    assert "geschickt" not in spoken and HONEST in spoken
    assert mailed == [] and sent == []


def test_replay_open_the_video_claims_nothing(tmp_path: Path) -> None:
    """6.09 replay „öffne das Video“ (6.11.: clicked around in Explorer): a claimed „geöffnet“ without a real
    result is never spoken; the real tool's own answer is what Noah hears."""
    brain, said, _, _ = _brain(tmp_path, ["Ich habe das Video auf dem Desktop geöffnet."])
    _say(brain, "Öffne das Video")
    spoken = "".join(said)
    assert "geöffnet" not in spoken and HONEST in spoken

    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "studio_open_videos", "{}"),))
    brain, said, _, log = _brain(tmp_path / "b", [call], ["Ich habe das Video geöffnet."])

    @brain._kernel.registry.tool(
        domain="studio", operation="open_videos", mutating=True, name="studio.open_videos"
    )
    def open_videos() -> Spoken:
        """Öffnet Aces neueste Videos."""
        return Spoken("Ich finde noch kein fertiges Video von mir.")

    _say(brain, "Öffne das Video")
    spoken = "".join(said)
    assert "noch kein fertiges Video" in spoken and "geöffnet" not in spoken
    assert any(e["tool"] == "studio.open_videos" for e in log.recent(10))


def test_the_log_rides_along_after_sleep_and_a_full_window(tmp_path: Path, monkeypatch: Any) -> None:
    """6.06: the action log reaches the brain in EVERY answer — also after „geh schlafen“ and after more than
    ``HISTORY_TURNS`` sentences pushed the video wish out of the conversation window."""
    path = "C:\\Ace2.0-public\\data\\videos\\2026-11-06_2300_ab12cd\\clip_01_Horror.mp4"
    systems: list[str] = []

    async def fake_sse(_p: str, _u: str, payload: dict[str, Any], _h: Any) -> AsyncIterator[dict]:
        systems.append(payload["messages"][0]["content"])
        asked = payload["messages"][-1]["content"]
        answer = f"Ja, dein Video ist fertig: {path}" if "Video" in asked else "Okay."
        yield {"choices": [{"delta": {"content": answer}}]}

    class Route:
        provider, model = "groq", "m"

    class Router:
        def route(self, *_a: Any, **_k: Any) -> Route:
            return Route()

    monkeypatch.setattr(brain_mod, "_sse", fake_sse)
    brain, said, _, log = _brain(tmp_path)
    voice = brain_mod.VoiceLLM(
        Router(), key=lambda _k: "x", soul="S", context=lambda t: log.facts(question=t)
    )
    brain._llm = voice.stream
    log.note("studio.short_video", ok=True, text=f"Fertig: `{path}`")
    _say(brain, "Mach mir ein Horror-Video")
    _say(brain, "Danke, das war's")  # Ace goes to sleep
    for i in range(brain_mod.HISTORY_TURNS + 1):
        _say(brain, f"Erzähl mir was über Zahl {i}")
    said.clear()
    _say(brain, "Ist das Horror-Video schon da?")
    assert all(
        "Mach mir ein Horror-Video" not in m["content"]
        for m in brain._history[-brain_mod.HISTORY_TURNS * 2 :]
    )
    assert "studio.short_video" in systems[-1] and path in systems[-1]
    assert path in "".join(said) and HONEST not in "".join(said)


def test_a_real_result_may_be_told(tmp_path: Path) -> None:
    path = "C:\\Ace2.0-public\\data\\videos\\2026-11-06_2300_ab12cd\\clip_01_Horror.mp4"
    brain, said, _, log = _brain(tmp_path, [f"Ja, dein Video ist fertig: {path}"])
    log.note("studio.short_video", ok=True, text=f"Fertig: `{path}`")
    _say(brain, "Erzähl mal, ist das Horror-Video schon da?")
    assert path in "".join(said) and HONEST not in "".join(said)


def _with_apps(brain: Any) -> list[str]:
    opened: list[str] = []

    @brain._kernel.registry.tool(domain="apps", operation="open", mutating=True, name="apps.open")
    def open_app(target: str) -> str:
        """Öffnet ein Programm oder eine Seite."""
        opened.append(target)
        return f"{target} wird geöffnet."

    return opened


@pytest.mark.parametrize("args", [{"target": ""}, {"target": "  "}, {}])
def test_a_missing_target_is_asked_back_never_guessed(tmp_path: Path, args: dict[str, Any]) -> None:
    """6.08 (M9a 4, Noah: „lieber fragen als was falsch machen“): the model calls without the target — Ace
    asks, opens nothing, and the model gets no second round in which it could guess one."""
    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "apps_open", json.dumps(args)),))
    guess = brain_tools.ToolCalls((brain_tools.ToolCall("c1", "apps_open", '{"target": "YouTube"}'),))
    brain, said, _, _ = _brain(tmp_path, [call], [guess])
    opened = _with_apps(brain)
    _say(brain, "Öffne mal das Ding")
    assert opened == [] and "".join(said).endswith("Was genau soll ich öffnen?")
    assert brain._history[-1]["content"] == "Was genau soll ich öffnen?"


def test_the_rest_of_the_calls_still_runs_and_is_named(tmp_path: Path) -> None:
    calls = brain_tools.ToolCalls(
        (
            brain_tools.ToolCall("c0", "apps_open", '{"target": "Steam"}'),
            brain_tools.ToolCall("c1", "apps_open", '{"target": ""}'),
        )
    )
    brain, said, _, _ = _brain(tmp_path, [calls])
    opened = _with_apps(brain)
    _say(brain, "Öffne Steam und das andere")
    assert opened == ["Steam"]
    assert "".join(said).endswith("Was genau soll ich öffnen? Den Rest habe ich erledigt.")


def test_a_failed_call_next_to_a_missing_target_is_never_called_done(tmp_path: Path) -> None:
    """Codex 8.11.: „Den Rest habe ich erledigt“ only when the rest really worked."""
    calls = brain_tools.ToolCalls(
        (
            brain_tools.ToolCall("c0", "apps_open", '{"target": "Steam"}'),
            brain_tools.ToolCall("c1", "apps_open", '{"target": "Kaputt"}'),
            brain_tools.ToolCall("c2", "apps_open", '{"target": ""}'),
        )
    )
    brain, said, _, _ = _brain(tmp_path, [calls])
    opened: list[str] = []

    @brain._kernel.registry.tool(domain="apps", operation="open", mutating=True, name="apps.open")
    def open_app(target: str) -> str:
        """Öffnet ein Programm oder eine Seite."""
        if target == "Kaputt":
            raise RuntimeError("Ich kenne „Kaputt“ nicht.")
        opened.append(target)
        return f"{target} wird geöffnet."

    _say(brain, "Öffne Steam, Kaputt und das andere")
    spoken = "".join(said)
    assert opened == ["Steam"] and spoken.startswith("Was genau soll ich öffnen? ")
    assert "Kaputt" in spoken  # the failure is named
    assert "Den Rest habe ich erledigt" not in spoken


def test_a_target_for_a_mere_placeholder_is_asked_back(tmp_path: Path) -> None:
    """Codex M9a r2: „Öffne mal das Ding“ and the model picks YouTube in the FIRST round — nothing in the
    conversation says YouTube: Ace asks."""
    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "apps_open", '{"target": "YouTube"}'),))
    brain, said, _, _ = _brain(tmp_path, [call])
    opened = _with_apps(brain)
    _say(brain, "Öffne mal das Ding")
    assert opened == [] and "".join(said).endswith("Was genau meinst du mit „Ding“?")


def test_a_placeholder_is_asked_back_even_among_things_said_before(tmp_path: Path) -> None:
    """Codex M9a r4: „Word und Excel“ were said, „Öffne das Ding“ — picking Word is still a guess."""
    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "apps_open", '{"target": "Word"}'),))
    brain, said, _, _ = _brain(tmp_path, ["Word und Excel sind installiert."], [call])
    opened = _with_apps(brain)
    _say(brain, "Erzähl mal, was ist installiert?")
    _say(brain, "Öffne das Ding")
    assert opened == [] and "".join(said).endswith("Was genau meinst du mit „Ding“?")


def test_a_read_is_never_asked_back_about_irgendwas(tmp_path: Path) -> None:
    """Noah 16.12.: „Habe ich irgendwas verpasst?“ → „Was genau meinst du mit irgendwas?“ — a guessed READ is
    harmless, so it just runs (only actions ask about a placeholder)."""
    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "time_now", '{"zone": "Berlin"}'),))
    brain, said, _, _ = _brain(tmp_path, [call])

    @brain._kernel.registry.tool(domain="time", operation="read", mutating=False, name="time.now")
    def now(zone: str = "") -> str:
        """Sagt die Uhrzeit."""
        return "Es ist 14:05 Uhr."

    _say(brain, "Such mir irgendwas raus, wie viel Uhr es ist")
    assert "Was genau meinst du" not in "".join(said) and "14:05" in "".join(said), "".join(said)


def test_a_target_named_in_the_same_sentence_still_opens(tmp_path: Path) -> None:
    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "apps_open", '{"target": "Spotify"}'),))
    brain, _, _, _ = _brain(tmp_path / "b", [call])
    opened = _with_apps(brain)
    _say(brain, "Öffne irgendwas Ruhiges auf Spotify")
    assert opened == ["Spotify"]


def test_part_of_a_word_said_before_does_not_name_the_target(tmp_path: Path) -> None:
    """Codex M9a r3: „WordPress“ was said — a guessed „Word“ for „das Ding“ is still a guess."""
    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "apps_open", '{"target": "Word"}'),))
    brain, said, _, _ = _brain(tmp_path, ["WordPress ist ein Baukasten."], [call])
    opened = _with_apps(brain)
    _say(brain, "Erzähl mal, was ist WordPress?")
    _say(brain, "Öffne das Ding")
    assert opened == [] and "".join(said).endswith("Was genau meinst du mit „Ding“?")


@pytest.mark.parametrize(
    "sentence",
    [
        "Word und Excel sind installiert. Öffne das Ding.",
        "Word ist da, öffne das Ding",
        "Word spielt irgendwas. Öffne das Ding.",
    ],
)
def test_an_earlier_clause_of_the_same_message_names_nothing(tmp_path: Path, sentence: str) -> None:
    """Codex M9a r5: only the clause with the placeholder can name the target."""
    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "apps_open", '{"target": "Word"}'),))
    brain, said, _, _ = _brain(tmp_path, [call])
    opened = _with_apps(brain)
    _say(brain, sentence)
    assert opened == [] and "".join(said).endswith("Was genau meinst du mit „Ding“?")


def test_after_a_caught_claim_the_next_sentence_knows_what_noah_heard(tmp_path: Path) -> None:
    """Noah 14.12.: „Soll ich es jetzt machen?“ — „ja“ — „was soll ich machen?“. The brain is told, once."""
    notes: list[Any] = []
    brain, said, _, _ = _brain(
        tmp_path, ["Ich habe dir das Horror-Video erstellt. "], ["Okay, ich leg los."], ["x"]
    )
    llm = brain._llm

    def spy(messages: Any, private: bool = False, **kw: Any) -> Any:
        notes.append(kw.get("note"))
        return llm(messages, private, **kw)

    brain._llm = spy
    _say(brain, "Erzähl mal, ist das Horror-Video schon da?")
    _say(brain, "Ja")
    _say(brain, "Und sonst?")
    assert notes[0] is None
    assert "Horror-Video erstellt" in notes[1] and HONEST in notes[1] and "NICHT vorgespielt" in notes[1]
    assert notes[2] is None  # once


def test_a_placeholder_for_files_open_is_still_asked_back(tmp_path: Path) -> None:
    """Codex 16.12.: files.open is no write (mutating=False) but it opens things — a guess stays a guess."""
    call = brain_tools.ToolCalls((brain_tools.ToolCall("c0", "files_open", '{"path": "C:/x/Rechnung.pdf"}'),))
    brain, said, _, _ = _brain(tmp_path, [call])
    opened: list[str] = []

    @brain._kernel.registry.tool(domain="files", operation="open", mutating=False, name="files.open")
    def open_file(path: str) -> str:
        """Öffnet eine Datei."""
        opened.append(path)
        return "Geöffnet."

    _say(brain, "Öffne das Ding in den Dateien")
    assert opened == [] and "Was genau meinst du mit „Ding“?" in "".join(said)
