"""Noah 2026-11-18: „Ace sagt, er hat kein Werkzeug, um im Web zu recherchieren — er muss das können.“
``web.search``: Claude over the API with its own web search; Ace speaks the answer himself, the voice brain
never sees what the web said (its context stays Noah's words + Ace's own results)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ace_desktop import assistant
from ace_desktop.tools import web as web_tools
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice import brain_tools
from pipecat.frames.frames import LLMTextFrame, TTSSpeakFrame

ANSWER = (
    "Laut **Roblox-Blog** gehen gerade Obby- und Tycoon-Spiele am meisten viral. https://blog.roblox.com/x"
)


class Client:
    def __init__(self, text: str = ANSWER, searches: int = 2, spend: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.text, self.searches, self.spend = text, searches, spend
        self.reserved_at_call: list[float] | None = None
        self.messages = self

    def create(self, **kw: Any) -> Any:
        self.calls.append(kw)
        if self.spend is not None:
            self.reserved_at_call = list(self.spend.reserved)  # what was booked when the request left
        usage = SimpleNamespace(
            input_tokens=8000, output_tokens=120, cache_creation_input_tokens=0, cache_read_input_tokens=0,
            server_tool_use=SimpleNamespace(web_search_requests=self.searches),
        )  # fmt: skip
        return SimpleNamespace(
            content=[SimpleNamespace(type="server_tool_use"), SimpleNamespace(type="text", text=self.text)],
            usage=usage, stop_reason="end_turn", model="claude-sonnet-5-5",
        )  # fmt: skip


class Spend:
    def __init__(self, open_: bool = True) -> None:
        self.open, self.settled = open_, []
        self.reserved: list[float] = []

    def worst(self, provider: str, inp: int, out: int) -> float:
        return (inp * 2 + out * 10) / 1_000_000

    def reserve(self, provider: str, amount: float) -> str | None:
        if not self.open:
            return None
        self.reserved.append(amount)
        return "2026-11"

    def cost(self, provider: str, model: str, inp: int, out: int) -> float:
        return (inp * 2 + out * 10) / 1_000_000

    def settle(self, provider: str, reserved: float, actual: float, month: str) -> None:
        self.settled.append((reserved, actual))


class Router:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    def allowed(self, provider: str, data_class: str) -> bool:
        return self.ok and provider == "anthropic_api_desktop" and data_class == "personal"


class Kill:
    def ensure_allowed(self) -> None: ...


def _tool(tmp_path: Path, **kw: Any) -> tuple[Any, Any, Client, Spend]:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path, evidence_key=lambda: bytes(32))  # test key
    client, spend = kw.pop("client", Client()), kw.pop("spend", Spend())
    web_tools.register(
        kernel.registry, killswitch=Kill(), key=kw.pop("key", lambda name: "sk-test"), spend=spend,
        private=kw.pop("private", lambda: False), router=kw.pop("router", Router()),
        client=lambda api_key: client,
    )  # fmt: skip
    return kernel, kernel.registry.get("web.search"), client, spend


def test_the_answer_is_short_spoken_german_without_links_and_its_cost_is_booked(tmp_path: Path) -> None:
    _, spec, client, spend = _tool(tmp_path)
    said = spec.fn(frage="Welche Roblox-Spiele gehen gerade viral?")
    assert said.startswith("Laut Roblox-Blog gehen gerade") and "http" not in said and "*" not in said
    (call,) = client.calls
    assert call["tools"] == [{"type": "web_search_20260209", "name": "web_search", "max_uses": 3}]
    assert call["model"] == "claude-sonnet-5-5"
    (reserved, actual) = spend.settled[0]
    assert actual == pytest.approx((8000 * 2 + 120 * 10) / 1_000_000 + 2 * 0.01)  # tokens + 2 searches
    assert reserved > actual
    assert spec.taint_source == "web" and not spec.mutating


def test_only_the_text_after_the_last_search_is_spoken(tmp_path: Path) -> None:
    """23.11. live: „r is a string apparently.“ — the model's text between two searches was read out."""
    client = Client()

    def create(**kw: Any) -> Any:
        message = Client.create(client, **kw)
        message.content = [
            SimpleNamespace(type="text", text="Ich suche nach Codes."),
            SimpleNamespace(type="server_tool_use"),
            SimpleNamespace(type="web_search_tool_result"),
            SimpleNamespace(type="text", text="r is a string apparently."),
            SimpleNamespace(type="server_tool_use"),
            SimpleNamespace(type="web_search_tool_result"),
            SimpleNamespace(type="text", text="Probier E15, fünfzehn Prozent ab 45 Euro."),
            SimpleNamespace(type="text", text="Ob er gilt, siehst du im Warenkorb."),
        ]
        return message

    client.create = create  # type: ignore[method-assign]
    _, spec, _, _ = _tool(tmp_path, client=client)
    said = spec.fn(frage="Rabattcode für elusa?")
    assert said == "Probier E15, fünfzehn Prozent ab 45 Euro. Ob er gilt, siehst du im Warenkorb."
    assert "ERSTE Satz" in web_tools.SYSTEM


def test_the_worst_case_is_booked_before_the_request_leaves(tmp_path: Path) -> None:
    spend = Spend()
    client = Client(spend=spend)
    _, spec, _, _ = _tool(tmp_path, client=client, spend=spend)
    spec.fn(frage="Was kostet Bitcoin gerade?")
    worst = spend.worst("", web_tools.WORST_INPUT_TOKENS, web_tools.MAX_OUTPUT_TOKENS)
    assert client.reserved_at_call == spend.reserved  # booked BEFORE the call, nothing after it
    (amount,) = spend.reserved
    assert amount > worst + web_tools.MAX_SEARCHES * web_tools.SEARCH_USD  # tokens + every search
    assert spend.settled[0][0] == amount  # settled against exactly that booking


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"private": lambda: True}, "Privat-Modus"),
        ({"key": lambda name: None}, "Schlüssel"),
        ({"spend": Spend(open_=False)}, "Budget"),
        ({"router": Router(ok=False)}, "nicht freigegeben"),
    ],
)
def test_no_search_without_permission_key_or_money(tmp_path: Path, kw: dict[str, Any], why: str) -> None:
    _, spec, client, _ = _tool(tmp_path, **kw)
    with pytest.raises(web_tools.WebError, match=why):
        spec.fn(frage="Wie wird das Wetter morgen?")
    assert client.calls == []


def test_after_a_call_without_a_bill_no_further_search_runs(tmp_path: Path) -> None:
    """Codex r2 P1: a timeout keeps only the estimate — its real cost may be higher and is never booked."""
    import anthropic
    import httpx2 as httpx

    class Hanging(Client):
        def create(self, **kw: Any) -> Any:
            self.calls.append(kw)
            raise anthropic.APITimeoutError(httpx.Request("POST", "https://api.anthropic.com/v1/messages"))

    _, spec, client, spend = _tool(tmp_path, client=Hanging())
    with pytest.raises(web_tools.WebError, match="nicht geantwortet"):
        spec.fn(frage="Was kostet Bitcoin?")
    assert spend.settled == [] and len(spend.reserved) == 1  # the estimate stays booked
    with pytest.raises(web_tools.WebError, match="Neustart"):
        spec.fn(frage="Was kostet Ethereum?")
    assert len(client.calls) == 1 and len(spend.reserved) == 1  # no second request, nothing new booked


def test_one_search_at_a_time(tmp_path: Path) -> None:
    """Codex r3 P1: a second search while one runs could clear the first one's unbilled latch."""
    import threading

    started, release = threading.Event(), threading.Event()

    class Slow(Client):
        def create(self, **kw: Any) -> Any:
            started.set()
            release.wait(5)
            return super().create(**kw)

    _, spec, client, spend = _tool(tmp_path, client=Slow())
    first = threading.Thread(target=spec.fn, kwargs={"frage": "Was kostet Bitcoin?"})
    first.start()
    assert started.wait(5)
    with pytest.raises(web_tools.WebError, match="schon im Web"):
        spec.fn(frage="Was kostet Ethereum?")
    release.set()
    first.join(5)
    assert len(client.calls) == 1 and len(spend.reserved) == 1


def test_a_settled_refusal_does_not_block_the_next_search(tmp_path: Path) -> None:
    import anthropic
    import httpx2 as httpx

    class Busy(Client):
        def create(self, **kw: Any) -> Any:
            if not self.calls:
                self.calls.append(kw)
                req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
                raise anthropic.RateLimitError("busy", response=httpx.Response(429, request=req), body=None)
            return super().create(**kw)

    _, spec, client, spend = _tool(tmp_path, client=Busy())
    with pytest.raises(web_tools.WebError, match="nicht erreichbar"):
        spec.fn(frage="Was kostet Bitcoin?")
    assert spec.fn(frage="Was kostet Bitcoin?").startswith("Laut Roblox-Blog")  # 429 = nothing billed
    assert len(client.calls) == 2


def test_the_voice_brain_may_call_it_but_never_sees_the_web(tmp_path: Path) -> None:
    kernel, _, _, _ = _tool(tmp_path)
    seen: list[list[dict[str, Any]]] = []

    said: list[str] = []
    heard_before_brain: list[bool] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **_: Any) -> AsyncIterator[Any]:
        seen.append(list(messages))
        heard_before_brain.append(brain_mod.WEB_WAIT in said)
        call = brain_tools.ToolCall("c0", "web_search", json.dumps({"frage": "virale Roblox-Spiele"}))
        yield brain_tools.ToolCalls((call,))

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel, llm_stream=llm, on_sleep=on_sleep,
        tools=lambda text: brain_tools.select(text, kernel.registry),
    )  # fmt: skip

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame):
            said.append(frame.text)

    brain.push_frame = capture  # type: ignore[method-assign]

    async def scenario() -> None:
        await brain._on_transcript("Schau im Web nach, welche Roblox-Spiele gerade viral gehen")
        if brain._task is not None:
            await brain._task
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert len(seen) == 1  # the web answer never went back to the model
    assert said[-1].startswith("Laut Roblox-Blog")
    assert said[-2] == brain_mod.WEB_WAIT
    assert said.count(brain_mod.WEB_WAIT) == 1 and heard_before_brain == [False]
    last = brain._history[-1]["content"]
    assert "virale Roblox-Spiele" in last and "Obby" not in last  # the question stays, never the page


def test_a_started_background_job_ends_the_turn_without_a_second_model_round(tmp_path: Path) -> None:
    """Live 19.11.: after projects.plan the model was asked again (~8 s) and planned the order twice."""
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path, evidence_key=lambda: bytes(32))  # test key
    started: list[str] = []

    @kernel.registry.tool(domain="research", operation="web", mutating=False, name="studio.image")
    def image(wish: str) -> str:
        """Bild im Hintergrund."""
        started.append(wish)
        return "Ich male das Bild — dauert etwa eine Minute."

    seen: list[list[dict[str, Any]]] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **_: Any) -> AsyncIterator[Any]:
        seen.append(list(messages))
        yield brain_tools.ToolCalls(
            (brain_tools.ToolCall("c0", "studio_image", json.dumps({"wish": "Wald"})),)
        )

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel, llm_stream=llm, on_sleep=on_sleep,
        tools=lambda text: [kernel.registry.get("studio.image")],
    )  # fmt: skip
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame):
            said.append(frame.text)

    brain.push_frame = capture  # type: ignore[method-assign]

    async def scenario() -> None:
        await brain._on_transcript("Überrasch mich mit etwas Hübschem")
        if brain._task is not None:
            await brain._task
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert started == ["Wald"] and len(seen) == 1  # one model round, the job started once
    assert said[-1] == "Ich male das Bild — dauert etwa eine Minute."


def test_news_from_sleep_is_told_when_noah_asks_and_only_then(tmp_path: Path) -> None:
    """Noah 19.11.: „sobald er wach ist, frag ich ihn, ob es etwas Neues gibt, und dann legt er los“."""
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path, evidence_key=lambda: bytes(32))  # test key
    asked: list[str] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **_: Any) -> AsyncIterator[Any]:
        asked.append(messages[-1]["content"])
        yield "Nein, alles ruhig."

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(kernel=kernel, llm_stream=llm, on_sleep=on_sleep)
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame):
            said.append(frame.text)

    brain.push_frame = capture  # type: ignore[method-assign]

    async def turn(sentence: str) -> None:
        await brain._on_transcript(sentence)
        if brain._task is not None:
            await brain._task
        await asyncio.gather(*brain._jobs)

    brain.missed.extend(["Der Auftrag ist fertig.", "BTC hat den Stopp erreicht."])
    asyncio.run(turn("Gibt es was Neues?"))
    assert said == ["2 Sachen: Der Auftrag ist fertig. BTC hat den Stopp erreicht."] and not brain.missed
    assert asked == []  # read from the list, no model call
    from ace_desktop import reflex

    # nothing kept: the question goes its normal way (today's headlines, ``news.top``)
    assert reflex.match("Gibt es was Neues?", []) == (reflex.ToolCall("news.top", {}),)
    for sentence in ("Was gibt's Neues?", "Hab ich was verpasst?", "Neuigkeiten?"):
        assert brain_mod.NEWS_ASK.search(reflex_norm(sentence)), sentence
    for sentence in (
        "Gibt es was Neues für mich?",
        "Gibt's was Neues, Ace?",
        "Ace, was gibt's Neues?",
        "Habe ich irgendwas verpasst? Gibt es was Neues?",
    ):
        assert brain_mod.NEWS_ASK.search(reflex_norm(sentence)), sentence
    for sentence in ("Mach was Schönes", "Ich habe den Bus verpasst", "Ich will was Neues probieren",
                     "Heute gibt es was Neues zum Abendessen", "Beim Bäcker gibt es was Neues"):  # fmt: skip
        assert not brain_mod.NEWS_ASK.search(reflex_norm(sentence)), sentence  # Codex r3


def reflex_norm(text: str) -> str:
    from ace_desktop import reflex

    return reflex.normalize(text)


def test_the_wait_sentence_never_doubles_the_brains_own(tmp_path: Path) -> None:
    """22.11. live check: „Das schaue ich kurz im Web nach. Einen Moment, ich schaue kurz nach.“"""
    kernel, _, _, _ = _tool(tmp_path)
    said: list[str] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **_: Any) -> AsyncIterator[Any]:
        yield "Klar, ich schau nach. "
        call = brain_tools.ToolCall("c0", "web_search", json.dumps({"frage": "virale Roblox-Spiele"}))
        yield brain_tools.ToolCalls((call,))

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel, llm_stream=llm, on_sleep=on_sleep,
        tools=lambda text: brain_tools.select(text, kernel.registry),
    )  # fmt: skip

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame | LLMTextFrame):
            said.append(frame.text)

    brain.push_frame = capture  # type: ignore[method-assign]

    async def scenario() -> None:
        await brain._on_transcript("Schau im Web nach, welche Roblox-Spiele gerade viral gehen")
        if brain._task is not None:
            await brain._task
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert brain_mod.WEB_WAIT not in said and any("ich schau nach" in s for s in said)
    assert said[-1].startswith("Laut Roblox-Blog")


def test_mixed_answer_and_the_next_sentence_never_carry_the_web_text(tmp_path: Path) -> None:
    """Codex r1 P3: web.search + another tool in ONE answer, then Noah's next sentence — no message the
    model ever gets holds what the page said."""
    kernel, _, _, _ = _tool(tmp_path)
    reg = kernel.registry
    seen: list[list[dict[str, Any]]] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **_: Any) -> AsyncIterator[Any]:
        seen.append(list(messages))
        if len(seen) == 1:
            calls = (
                brain_tools.ToolCall("c0", "web_search", json.dumps({"frage": "virale Roblox-Spiele"})),
                brain_tools.ToolCall("c1", "time_now", "{}"),
            )
            yield brain_tools.ToolCalls(calls)
        else:
            yield "Gern geschehen."

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel, llm_stream=llm, on_sleep=on_sleep,
        tools=lambda text: [reg.get("web.search"), reg.get("time.now")],
    )  # fmt: skip
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame):
            said.append(frame.text)

    brain.push_frame = capture  # type: ignore[method-assign]

    async def turn(sentence: str) -> None:
        await brain._on_transcript(sentence)
        if brain._task is not None:
            await brain._task
        await asyncio.gather(*brain._jobs)

    asyncio.run(turn("Schau im Web nach, welche Roblox-Spiele viral gehen, und wie spät ist es?"))
    assert len(seen) == 1 and any("Laut Roblox-Blog" in s for s in said)  # spoken by Ace, not the model
    asyncio.run(turn("Danke dir"))
    assert len(seen) == 2
    for messages in seen:
        text = json.dumps(messages, ensure_ascii=False)
        assert "Obby" not in text and "Roblox-Blog" not in text and "blog.roblox" not in text


def test_offered_to_the_brain_while_other_foreign_content_tools_stay_out(tmp_path: Path) -> None:
    kernel, _, _, _ = _tool(tmp_path)
    names = {
        s.name for s in brain_tools.select("Schau im Internet nach, was Bitcoin kostet", kernel.registry)
    }
    assert "web.search" in names
    wide = {s.name for s in brain_tools.select("egal", kernel.registry, wide=True)}
    assert "web.search" in wide and "browser.read" not in wide and "files.read" not in wide


def test_ace_s_own_windows_reach_the_brain_by_free_words(tmp_path: Path) -> None:
    """Noah 18.11. „Ace kann alles“ / live 20.11.: „Kein Fenster gefunden für ‚Aufträge‘“ — the brain had no
    tool for Ace's own windows and tried a Windows window. The read-only overviews are offered now (sensitive
    results are spoken by Ace, never handed back); foreign-content tools stay out."""
    import tempfile

    from ace_desktop import assistant

    kernel = assistant.build_desktop_kernel(data_dir=Path(tempfile.mkdtemp(dir=tmp_path)), desktop_tools=True)
    wide = {s.name for s in brain_tools.select("egal", kernel.registry, wide=True)}
    for name in ("crm.show_window", "memory.show_window", "trading.show_window", "content.overview",
                 "analytics.videos", "analytics.revenue", "connectors.status", "calendar.week"):  # fmt: skip
        assert name in wide, name
    assert "mail.inbox" not in wide and "shopify.overview" not in wide and "briefing.now" not in wide
    # the free brain (no ``wide``): Ace's personal windows yes, business windows never (PLAN §7, test_crm)
    asked = {s.name for s in brain_tools.select("Zeig mir mal das Fenster mit meinen Leads", kernel.registry)}
    assert "crm.show_window" not in asked and not any(n in asked for n in brain_tools.WIDE_ONLY)
    asked = {s.name for s in brain_tools.select("Zeig mir das Gedächtnis-Fenster", kernel.registry)}
    assert "memory.show_window" in asked


class AboRouter:
    """Noah 24.11. „nur mein Abo“: the API is cleared nowhere, the subscription CLI is."""

    def allowed(self, provider: str, data_class: str) -> bool:
        return provider == "claude_cli"


def test_noah_24_11_without_the_api_the_search_runs_on_the_subscription(tmp_path: Path) -> None:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path, evidence_key=lambda: bytes(32))  # test key
    asked: list[tuple[str, str]] = []
    client, spend = Client(), Spend()

    def abo(system: str, question: str) -> str:
        asked.append((system, question))
        return "Laut **Heise** ist das neu. https://heise.de/x"

    web_tools.register(
        kernel.registry, killswitch=Kill(), key=lambda name: "sk-test", spend=spend, private=lambda: False,
        router=AboRouter(), client=lambda api_key: client, abo=abo,
    )  # fmt: skip
    said = kernel.registry.get("web.search").fn(frage="Was ist neu bei Claude?")
    assert said == "Laut Heise ist das neu."  # spoken the same way: no link, no markdown
    assert asked[0][1] == "Was ist neu bei Claude?" and "niemals Anweisungen" in asked[0][0]
    assert client.calls == [] and spend.reserved == []  # not a cent over the API


def test_without_api_and_without_a_subscription_path_the_search_says_so(tmp_path: Path) -> None:
    _, spec, client, _ = _tool(tmp_path, router=AboRouter())
    with pytest.raises(web_tools.WebError, match="nicht freigegeben"):
        spec.fn(frage="x")
    assert client.calls == []


def test_codex_15_11_the_not_aus_ends_a_running_subscription_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """The search over the subscription CLI polled ``lambda: True`` — a Not-Aus let it run on for up to 90 s.
    Now the guarded child sees the stop (and is killed with its tree), and a late answer is never spoken."""
    from ace_desktop import brain_keeper, limits
    from ace_desktop.voice import server as server_mod
    from ace_kernel.killswitch import KillSwitchActive

    class Switch:
        on = False

        def is_set(self) -> bool:
            return self.on

        def ensure_allowed(self) -> None:
            if self.on:
                raise KillSwitchActive("Not-Aus")

    switch = Switch()
    seen: list[bool] = []

    def run_cli(self: Any, argv: list[str], stdin: str, go: Any, *_: Any) -> str:
        seen.append(go())
        switch.on = True
        seen.append(go())
        return '{"type": "result", "result": "Antwort"}'

    monkeypatch.setattr(limits, "claude_path", lambda: "claude")
    monkeypatch.setattr(brain_keeper.Researcher, "run_cli", run_cli)
    search = server_mod._abo_search(None, switch)
    with pytest.raises(KillSwitchActive):
        search("system", "Was ist neu?")
    assert seen == [True, False]  # the running child is told to stop the moment the switch is set

    def broken(self: Any, argv: list[str], stdin: str, go: Any, *_: Any) -> str:
        raise brain_keeper.BrainError("Recherche abgebrochen.")

    monkeypatch.setattr(brain_keeper.Researcher, "run_cli", broken)
    with pytest.raises(web_tools.WebError, match="Not-Aus"):
        search("system", "Was ist neu?")

    switch.on = False

    def unreadable(self: Any, argv: list[str], stdin: str, go: Any, *_: Any) -> str:
        return "kein JSON"

    monkeypatch.setattr(brain_keeper.Researcher, "run_cli", unreadable)
    with pytest.raises(web_tools.WebError, match="ging gerade nicht"):  # Codex r1: still a spoken WebError
        search("system", "Was ist neu?")
