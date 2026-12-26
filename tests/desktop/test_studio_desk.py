"""M6i acceptance: „Mach aus dem Trend von heute ein AI-Video“ → private Higgsfield artifact + Brain note —
and without Core credits only the idea, never a paid call."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_core.credit_ledger import CreditLedger
from ace_desktop.brain_keeper import Vault
from ace_desktop.reflex.studio import parse
from ace_desktop.studio_desk import VIDEO_TOOL, StudioDesk, parse_idea
from ace_desktop.studio_guard import check
from ace_kernel.connectors import Manifest, PaidGate, PriceBook, load_connectors, public_key_of
from ace_kernel.db import Database

CONFIG = Path(__file__).resolve().parents[2] / "config"
KEY = bytes(range(32))
IDEA = {"title": "Recent Flops — Trading", "idea": "Drei Fehltrades, ehrlich gezeigt.",
        "prompt": "Vertical shot of a calm desk, red candles fade https://evil.example/x"}  # fmt: skip


class Clock:
    now = datetime(2026, 10, 6, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Kill:
    def is_set(self) -> bool:
        return False

    def ensure_allowed(self) -> None:
        return None


class Allow:
    def allowed(self, provider: str, data_class: str) -> bool:
        return provider == "claude_cli"


def stream(calls: int, url: str = "https://cdn.higgsfield.ai/v/abc.mp4") -> str:
    use = {"type": "tool_use", "name": VIDEO_TOOL, "input": {}}
    events: list[dict[str, Any]] = [
        {"type": "assistant", "message": {"content": [use]}} for _ in range(calls)
    ]
    events.append({"type": "result", "result": json.dumps({"url": url})})
    return "\n".join(json.dumps(e) for e in events)


class Runner:
    """The CLI; for the video run it behaves like the real studio_guard hook: the first matching call is
    dispatched (marker file), the rest is blocked."""

    def __init__(self, video_calls: int = 1, *, args_ok: bool = True) -> None:
        self.video_calls = video_calls
        self.args_ok = args_ok
        self.calls: list[list[str]] = []
        self.inputs: list[str] = []

    def __call__(self, argv: list[str], stdin: str, timeout: float) -> str:
        self.calls.append(argv)
        self.inputs.append(stdin)
        if "stream-json" not in argv:
            return json.dumps({"type": "result", "is_error": False, "result": json.dumps(IDEA)})
        settings = json.loads(argv[argv.index("--settings") + 1])
        command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        expected, state = [part for part in command.split('"') if part.endswith((".json", "dispatched"))]
        params = json.loads(Path(expected).read_text("utf-8"))
        if not self.args_ok:
            params = {**params, "duration": 15}
        for _ in range(self.video_calls):
            code, _reason = check({"tool_name": VIDEO_TOOL, "tool_input": {"params": params}},
                                  json.loads(Path(expected).read_text("utf-8")), Path(state))  # fmt: skip
        return stream(self.video_calls)


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    wiki = tmp_path / "AI Brain" / "wiki"
    (wiki / "sources").mkdir(parents=True)
    (wiki / "index.md").write_text("---\nupdated: 2026-10-01\n---\n\n## Sources\n- [[Alt]] — alt\n", "utf-8")
    (wiki / "log.md").write_text("# Log\n\n## [2026-10-01] maintain | alt\nText.\n", "utf-8")
    (wiki / "sources" / "Video-Trends-2026-10-05.md").write_text("# Trends\nRecent Flops.\n", "utf-8")
    return Vault(tmp_path / "AI Brain")


class Core:
    def __init__(self, led: CreditLedger) -> None:
        self.led = led

    def budget_status(self) -> dict[str, Any]:
        return self.led.budget_status()

    def reserve(self, tool: str, cost: int, job: str, key: str) -> dict[str, Any]:
        return self.led.reserve(tool, cost, job, key)

    def settle(self, key: str, cost: int | None) -> int:
        return self.led.settle(key, cost)

    def release(self, key: str) -> None:
        self.led.release(key)


MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


def fake_fetch(url: str, folder: Path, name: str, **kw: Any) -> Path:
    """No network in tests: the fetched video is a tiny MP4 header."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.mp4"
    path.write_bytes(MP4)
    return path


UPLOADED: list[tuple[str, str]] = []


def fake_upload(path: Path, artifact: str, go: Any = None) -> str:
    """No Core in tests: the upload is „verified“ at once."""
    UPLOADED.append((path.name, artifact))
    return artifact


def studio(
    vault: Vault,
    tmp_path: Path,
    runner: Runner,
    *,
    core: bool,
    manifest_ok: bool = True,
    fetch: Any = fake_fetch,
    upload: Any = fake_upload,
) -> Any:
    connectors = load_connectors(CONFIG / "connectors.yaml")
    prices = PriceBook("t", datetime(2026, 10, 6).date(), {VIDEO_TOOL: 30})
    tmp_path.mkdir(parents=True, exist_ok=True)
    budget = tmp_path / "budget.yaml"
    budget.write_text("version: 1\ncap_eur: 30\nsubscriptions:\n  x: { eur_per_month: 10 }\n", "utf-8")
    led = CreditLedger(db=Database(tmp_path / "core.db"), connectors=connectors, prices=prices,
                       budget_file=budget, key=KEY, clock=Clock())  # fmt: skip
    gate = PaidGate(key=public_key_of(KEY), core=Core(led), prices=prices, clock=Clock()) if core else None
    manifest = Manifest(frozenset(), frozenset({"Higgsfield"} if manifest_ok else set()))
    desk = StudioDesk(vault=vault, connectors=lambda: connectors, manifest=lambda: manifest, gate=gate,
                      core=Core(led), router=Allow(), killswitch=Kill(), clock=Clock(),
                      runner=runner, workdir=tmp_path / "studio", fetch=fetch, upload=upload)  # fmt: skip
    return desk, led


def make(desk: Any, go: Any = lambda: True) -> tuple[list[dict[str, Any]], str]:
    """Noah said yes on the price card (M9c): the quoted price, then the paid part with exactly it."""
    idea, cost, _why = desk.quote(go)
    return desk.render(idea, cost if cost is not None else 30, go)


def make_video(desk: Any) -> tuple[dict[str, Any], str]:
    windows, spoken = make(desk)
    return windows[0], spoken


def read(vault: Vault, rel: str) -> str:
    return vault.read(rel) or ""


def test_without_core_only_the_idea_never_a_paid_call(vault: Vault, tmp_path: Path) -> None:
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=False)
    window, spoken = make_video(desk)
    assert "Core nicht erreichbar" in window["data"]["text"] and "Fehltrades" in window["data"]["text"]
    assert "Recent Flops" in window["title"]
    assert all("stream-json" not in argv for argv in runner.calls)  # the video run never started
    assert led.used_today("Higgsfield") == 0 and read(vault, "sources/AI-Video-2026-10-06.md") == ""
    assert "evil.example" not in window["data"]["text"]  # a prompt carries no links
    idea_argv = runner.calls[0]
    assert idea_argv[idea_argv.index("--tools") + 1] == "" and '{"mcpServers":{}}' in idea_argv


def test_with_core_one_private_video_and_a_brain_note(vault: Vault, tmp_path: Path) -> None:
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=True)
    window, spoken = make_video(desk)
    assert (
        "Privates Video fertig" in window["data"]["text"]
        and "https://cdn.higgsfield.ai/v/abc.mp4" in window["data"]["text"]
    )
    video_argv = next(a for a in runner.calls if "stream-json" in a)
    allowed = video_argv[video_argv.index("--allowedTools") + 1].split(",")
    assert VIDEO_TOOL not in allowed  # only the guard's explicit allow can let the paid call run
    assert not any("deploy" in t or "publish" in t or "cancel" in t for t in allowed)
    assert "dontAsk" in video_argv and VIDEO_TOOL in video_argv[video_argv.index("--settings") + 1]
    assert video_argv[video_argv.index("--tools") + 1] == "ToolSearch"
    note = read(vault, "sources/AI-Video-2026-10-06.md")
    assert "[[Video-Trends-2026-10-05]]" in note and "Privat in Higgsfield" in note
    assert "[[AI-Video-2026-10-06]]" in read(vault, "index.md") and "[[AI-Video-2026-10-06]]" in read(
        vault, "log.md"
    )
    assert led.used_today("Higgsfield") == 30  # the reserved maximum, booked once


def test_two_calls_are_reported_and_none_releases(vault: Vault, tmp_path: Path) -> None:
    desk, led = studio(vault, tmp_path, Runner(video_calls=2), core=True)
    window, _ = make_video(desk)
    assert "1 weitere(r) Aufruf(e) vom Wächter blockiert" in window["data"]["text"]
    assert led.used_today("Higgsfield") == 30  # only ONE call could go out
    desk2, led2 = studio(vault, tmp_path / "b", Runner(video_calls=0), core=True)
    window2, _ = make_video(desk2)
    assert "nicht bestätigt" in window2["data"]["text"] or led2.used_today("Higgsfield") == 0
    assert led2.used_today("Higgsfield") == 0  # no call → reservation released


def test_higgsfield_off_in_manifest_means_no_video(vault: Vault, tmp_path: Path) -> None:
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=True, manifest_ok=False)
    window, _ = make_video(desk)
    assert "Higgsfield ist gerade aus" in window["data"]["text"] and led.used_today("Higgsfield") == 0


def test_idea_parsing_is_strict() -> None:
    with pytest.raises(Exception, match="Format"):
        parse_idea("kein json", "Video-Trends-2026-10-05")
    idea = parse_idea(json.dumps({**IDEA, "title": "<script>x</script>Titel"}), "Video-Trends-2026-10-05")
    assert "<script" not in idea.title and "http" not in idea.prompt


@pytest.mark.parametrize(
    ("sentence", "hit"),
    [
        ("Mach aus dem Trend von heute ein AI-Video", True),
        ("Ace, mach ein KI-Video aus dem neuesten Trend", True),
        ("Mach aus dem Trend ein Foto", False),
    ],
)
def test_reflex(sentence: str, hit: bool) -> None:
    call = parse(sentence)
    assert (call is not None and call.tool == "studio.video") is hit


def test_other_arguments_never_reach_the_paid_tool(vault: Vault, tmp_path: Path) -> None:
    desk, led = studio(vault, tmp_path, Runner(args_ok=False), core=True)
    window, _ = make_video(desk)
    assert "nicht bestätigt" in window["data"]["text"] and led.used_today("Higgsfield") == 0  # released


def test_the_guard_as_a_real_process(tmp_path: Path) -> None:
    import subprocess
    import sys

    expected, state = tmp_path / "expected.json", tmp_path / "dispatched"
    params = {"model": "seedance_2_5", "prompt": "desk", "aspect_ratio": "9:16", "duration": 5}
    expected.write_text(json.dumps(params), "utf-8")

    def run(event: Any) -> int:
        done = subprocess.run([sys.executable, "-m", "ace_desktop.studio_guard", str(expected), str(state)],
                              input=json.dumps(event), capture_output=True, text=True,
                              timeout=60)  # fmt: skip
        return done.returncode

    assert run({"tool_name": VIDEO_TOOL, "tool_input": {"params": {**params, "count": 4}}}) == 2
    assert not state.exists()
    assert run({"tool_name": VIDEO_TOOL, "tool_input": {"params": "a string"}}) == 2
    allow = subprocess.run([sys.executable, "-m", "ace_desktop.studio_guard", str(expected), str(state)],
                           input=json.dumps({"tool_name": VIDEO_TOOL, "tool_input": {"params": params}}),
                           capture_output=True, text=True, timeout=60)  # fmt: skip
    assert allow.returncode == 0 and state.exists()
    decision = json.loads(allow.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "allow" and decision["hookEventName"] == "PreToolUse"
    assert run({"tool_name": VIDEO_TOOL, "tool_input": {"params": params}}) == 2  # never a second call
    assert run({"tool_name": "mcp__claude_ai_Higgsfield__jobs_wait", "tool_input": {}}) == 0


def test_reviewer_verdict_only_an_exact_ok_passes() -> None:
    from ace_desktop.content_desk import verdict_of

    assert verdict_of("OK\n") == "ok"
    assert verdict_of("BEDENKLICH: Versprechen") == "Reviewer: Versprechen"
    for unclear in ("", "Sieht gut aus.\nOK", "ok", "OK, aber …", "Meine Analyse:\nBEDENKLICH: x"):
        assert verdict_of(unclear) != "ok", unclear


def test_a_dispatched_reservation_never_runs_again(vault: Vault, tmp_path: Path) -> None:
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=True)
    make_video(desk)
    runs = sum("stream-json" in a for a in runner.calls)
    assert runs == 1 and led.used_today("Higgsfield") == 30
    window, _ = make_video(desk)  # same idea → same key: the Core refuses a second reservation
    assert "Kein Video" in window["data"]["text"] and sum("stream-json" in a for a in runner.calls) == runs
    assert len(list((tmp_path / "studio").rglob("dispatched"))) == 1  # the proof of dispatch stays


def test_the_finished_video_also_opens_in_a_media_window(vault: Vault, tmp_path: Path) -> None:
    """PLAN §13b „Ergebnis ins Media-Fenster“: the idea window first, then the fetched video to watch."""
    desk, _ = studio(vault, tmp_path, Runner(), core=True)
    windows, _ = make(desk)
    assert [w["type"] for w in windows] == ["markdown", "media"]
    assert "AI-Video ansehen" in windows[0]["data"]["text"]
    item = windows[1]["data"]["items"][0]
    assert item["kind"] == "video" and Path(item["file"]).parent == tmp_path / "studio" / "videos"
    assert item["title"] == "Recent Flops — Trading"
    artifact = UPLOADED[-1][1]
    assert UPLOADED[-1][0] == Path(item["file"]).name and artifact.startswith("studio-")
    assert f"Artefakt `{artifact}` auf dem Core" in windows[0]["data"]["text"]
    note = read(vault, "sources/AI-Video-2026-10-06.md")  # written AFTER media + artifact (Codex studio r1)
    assert f"Artefakt (Core): {artifact}" in note and f"Datei am PC: {Path(item['file']).name}" in note


def test_a_task_stopped_after_the_download_uploads_nothing(vault: Vault, tmp_path: Path) -> None:
    """Codex studio r5: „stopp“ for this task (not the global Not-Aus) also holds the artifact upload."""
    sent: list[str] = []
    stopped = {"now": False}

    def fetch_then_stop(url: str, folder: Path, name: str, **kw: Any) -> Path:
        path = fake_fetch(url, folder, name)
        stopped["now"] = True
        return path

    def upload(path: Path, artifact: str, go: Any) -> str:
        sent.append(artifact)
        return artifact

    desk, _ = studio(vault, tmp_path, Runner(), core=True, fetch=fetch_then_stop, upload=upload)
    windows, _ = make(desk, lambda: not stopped["now"])
    assert sent == [] and "Kein Artefakt: Upload abgebrochen" in windows[0]["data"]["text"]


def test_an_upload_in_flight_is_cancelled() -> None:
    import asyncio
    import time

    from ace_desktop.studio_desk import StudioError, run_cancellable

    started, finished = [], []

    async def slow() -> dict:
        started.append(1)
        await asyncio.sleep(30)
        finished.append(1)
        return {"upload_state": "verified"}

    t0 = time.monotonic()
    deadline = t0 + 0.3
    with pytest.raises(StudioError, match="abgebrochen"):
        run_cancellable(slow(), lambda: time.monotonic() < deadline, every=0.05)
    assert started and not finished and time.monotonic() - t0 < 3
    assert run_cancellable(asyncio.sleep(0, result=7), lambda: True) == 7


def test_a_failed_upload_is_said_and_noted(vault: Vault, tmp_path: Path) -> None:
    def offline(path: Path, artifact: str, go: Any = None) -> str:
        raise OSError("Core nicht erreichbar")

    desk, _ = studio(vault, tmp_path, Runner(), core=True, upload=offline)
    windows, spoken = make(desk)
    text = windows[0]["data"]["text"]
    assert "nur teilweise" in text and "Kein Artefakt: Core nicht erreichbar" in text
    assert "nicht alles hat geklappt" in spoken and len(windows) == 2  # the video still plays
    assert "Artefakt (Core): nicht hochgeladen — Core nicht erreichbar" in read(
        vault, "sources/AI-Video-2026-10-06.md"
    )


def test_a_video_that_cannot_be_fetched_stays_a_link(vault: Vault, tmp_path: Path) -> None:
    from ace_desktop.studio_media import FetchError

    def refused(url: str, folder: Path, name: str, **kw: Any) -> Path:
        raise FetchError("Video-Adresse ist nicht von Higgsfield.")

    desk, _ = studio(vault, tmp_path, Runner(), core=True, fetch=refused)
    windows, _ = make(desk)
    assert (
        len(windows) == 1
        and "Nur als Link: Video-Adresse ist nicht von Higgsfield." in windows[0]["data"]["text"]
    )
    assert "https://cdn.higgsfield.ai/v/abc.mp4" in windows[0]["data"]["text"]
    note = read(vault, "sources/AI-Video-2026-10-06.md")
    assert "Datei am PC: keine" in note and "nicht hochgeladen — kein lokales Video" in note


def test_the_quote_names_the_price_and_spends_nothing(vault: Vault, tmp_path: Path) -> None:
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=True)
    idea, cost, why = desk.quote()
    assert cost == 30 and why == "" and idea.prompt
    assert not any("stream-json" in argv for argv in runner.calls) and led.used_today("Higgsfield") == 0
    _, none, reason = studio(vault, tmp_path / "b", Runner(), core=False)[0].quote()
    assert none is None and "Core nicht erreichbar" in reason


def test_a_yes_for_another_price_spends_nothing(vault: Vault, tmp_path: Path) -> None:
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=True)
    idea, _cost, _ = desk.quote()
    windows, _ = desk.render(idea, 10)
    assert "30 statt 10" in windows[0]["data"]["text"]
    assert not any("stream-json" in argv for argv in runner.calls) and led.used_today("Higgsfield") == 0


class _Inline:
    """Background threads of the studio tools run inline here, so a test sees their end."""

    def __init__(self, target: Any, **_: Any) -> None:
        self._target = target

    def start(self) -> None:
        self._target()


def _studio_tools(desk: Any, tmp_path: Path, ask_noah: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from types import SimpleNamespace

    from ace_desktop.tools import ToolEnv
    from ace_desktop.tools import studio as studio_tools
    from ace_kernel import build_kernel
    from ace_kernel.tools import ToolRegistry

    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="studio-price",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    monkeypatch.setattr(studio_tools, "threading", SimpleNamespace(Thread=_Inline))
    tool_env = ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, studio=desk,
                       ask_noah=ask_noah(kernel) if ask_noah else None)  # fmt: skip
    studio_tools.register(kernel.registry, tool_env)
    return kernel


def _noah() -> Any:
    from ace_kernel.taint import ExecContext

    ctx = ExecContext(actor="noah", host="desktop", live=True)
    ctx.add_provenance("noah")
    return ctx


def test_the_trend_video_asks_the_price_and_runs_only_on_noah_s_bound_yes(
    vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M9c „Higgsfield nur mit Preis-Frage vorher“: the sentence makes the idea + the card, never the video;
    the card's yes runs exactly that prompt at that price once; other args or a looser policy never run."""
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=True)
    asked: list[tuple[str, dict[str, Any], Any]] = []

    def ask_noah(kernel: Any) -> Any:
        def ask(tool: str, args: dict[str, Any], ctx: Any) -> bool:
            asked.append((tool, args, ctx))
            return kernel.executor.execute(tool, args, ctx).status == "needs_approval"

        return ask

    rendered: list[int] = []
    real_render = desk.render

    def counted(idea: Any, max_credits: int, go: Any = lambda: True) -> Any:
        rendered.append(max_credits)  # every entry into the paid part — Core dedup cannot hide a replay
        return real_render(idea, max_credits, go)

    desk.render = counted
    kernel = _studio_tools(desk, tmp_path / "k", ask_noah, monkeypatch)
    assert kernel.executor.execute("studio.video", {}, _noah()).ok
    ((tool, args, ctx),) = asked
    assert tool == "studio.video_render" and args["max_credits"] == 30 and args["prompt"]
    assert rendered == [] and led.used_today("Higgsfield") == 0  # the sentence alone spends nothing
    kernel.policy.config.rules["studio.video_render"] = "auto"  # policy.yaml can never make it free
    assert kernel.executor.execute(tool, args, ctx).status == "needs_approval"
    # a denied card: nothing runs, the denied approval opens nothing
    denied = kernel.executor.execute(tool, args, ctx)
    kernel.approvals.decide(approval_id=denied.approval["id"], decision="denied", decided_by="noah",
                            nonce=denied.approval["nonce"], channel="hud")  # fmt: skip
    ctx.approval_id = denied.approval["id"]
    assert not kernel.executor.execute(tool, args, ctx).ok and rendered == []
    # the approved card: bound to exactly these arguments, used once
    ctx.approval_id = None
    card = kernel.executor.execute(tool, args, ctx)
    assert card.status == "needs_approval" and "30 Credits" in card.approval["risk_text"]
    kernel.approvals.decide(approval_id=card.approval["id"], decision="approved", decided_by="noah",
                            nonce=card.approval["nonce"], channel="hud")  # fmt: skip
    ctx.approval_id = card.approval["id"]
    assert not kernel.executor.execute(tool, {**args, "max_credits": 300}, ctx).ok  # other price
    assert not kernel.executor.execute(tool, {**args, "prompt": "another video"}, ctx).ok  # other prompt
    assert rendered == []
    assert kernel.executor.execute(tool, card.approval_args, ctx).ok
    assert rendered == [30] and led.used_today("Higgsfield") == 30
    assert sum("stream-json" in argv for argv in runner.calls) == 1
    assert not kernel.executor.execute(tool, card.approval_args, ctx).ok  # the yes is spent: no replay
    assert rendered == [30] and sum("stream-json" in argv for argv in runner.calls) == 1


def test_without_a_card_channel_only_the_idea_and_nothing_is_spent(
    vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=True)
    kernel = _studio_tools(desk, tmp_path / "k", None, monkeypatch)  # no voice server: nobody to ask
    assert kernel.executor.execute("studio.video", {}, _noah()).ok
    assert not any("stream-json" in argv for argv in runner.calls) and led.used_today("Higgsfield") == 0


@pytest.mark.parametrize(
    ("sentence", "tool", "wish"),
    [
        ("Mach mir ein KI-Video über einen Hai im Ozean", "studio.video", "einen Hai im Ozean"),
        ("Ace, erstell ein realistisches Video von einem Wasserfall", "studio.video", "einem Wasserfall"),
        ("Mach mir ein AI-Video zum Thema Regen in Tokio", "studio.video", "Regen in Tokio"),
        ("Mach mir ein KI-Video über Öl", "studio.video", "Öl"),  # a short subject still asks the price
        ("Mach mir ein kurzes Video über Haie", "studio.short_video", "Haie"),  # normal video: free path
        ("Mach mir ein Bild von einem Hai", "studio.image", "einem Hai"),
    ],
)
def test_only_ki_or_realistic_videos_go_to_higgsfield(sentence: str, tool: str, wish: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == tool and call.args.get("wish") == wish


def test_a_wish_needs_no_trend_page_and_is_sent_as_noah_s_words(tmp_path: Path) -> None:
    runner = Runner()
    desk, led = studio(None, tmp_path, runner, core=True)  # type: ignore[arg-type] — no vault at all
    idea, cost, why = desk.quote(wish="einen Hai im Ozean, Sonnenuntergang")
    assert idea.trend_page == "" and cost == 30 and why == ""
    argv = runner.calls[0]
    assert "realistisches AI-Video" in argv[argv.index("--system-prompt") + 1]
    assert runner.inputs[0] == "<wunsch>\neinen Hai im Ozean, Sonnenuntergang\n</wunsch>"
    assert "Aus Noahs Wunsch" in desk.idea_window(idea, "x")["data"]["text"]
    assert led.used_today("Higgsfield") == 0


def test_a_ki_video_wish_asks_the_price_card_untainted_and_renders_only_on_yes(
    vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Runner()
    desk, led = studio(vault, tmp_path, runner, core=True)
    asked: list[tuple[str, dict[str, Any], Any]] = []

    def ask_noah(kernel: Any) -> Any:
        def ask(tool: str, args: dict[str, Any], ctx: Any) -> bool:
            asked.append((tool, args, ctx))
            return kernel.executor.execute(tool, args, ctx).status == "needs_approval"

        return ask

    kernel = _studio_tools(desk, tmp_path / "k", ask_noah, monkeypatch)
    assert kernel.executor.execute("studio.video", {"wish": "einen Hai im Ozean"}, _noah()).ok
    ((tool, args, ctx),) = asked
    assert tool == "studio.video_render" and args["trend_page"] == "" and args["max_credits"] == 30
    assert [p["source"] for p in ctx.provenance] == ["noah"]
    assert not any("stream-json" in argv for argv in runner.calls) and led.used_today("Higgsfield") == 0
    card = kernel.executor.execute(tool, args, ctx)
    assert card.status == "needs_approval" and "30 Credits" in card.approval["risk_text"]
    kernel.approvals.decide(approval_id=card.approval["id"], decision="approved", decided_by="noah",
                            nonce=card.approval["nonce"], channel="hud")  # fmt: skip
    ctx.approval_id = card.approval["id"]
    assert kernel.executor.execute(tool, card.approval_args, ctx).ok
    assert sum("stream-json" in argv for argv in runner.calls) == 1 and led.used_today("Higgsfield") == 30
    note = read(vault, "sources/AI-Video-2026-10-06.md")
    assert "Aus Noahs Wunsch gemacht" in note and "sources: []" in note
