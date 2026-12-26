"""apps.open / apps.list: app index (config + StartApps + shortcuts), launching, latency."""

from __future__ import annotations

import os
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import apps as apps_mod
from ace_desktop.tools import windows as win
from ace_desktop.tools.apps import AppIndex, AppNotFound, normalize
from ace_kernel.executor import Outcome
from ace_kernel.tools import ToolRegistry
from conftest import live_desktop

START_APPS = [
    ("TradingView", "TradingView.Desktop_n534cwy3pjxzj!TradingView.Desktop"),
    ("Discord", "com.squirrel.Discord.Discord"),
    ("Visual Studio Code", "Microsoft.VisualStudioCode"),
    ("Rechner", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),
]


class FakeLauncher:
    def __init__(self, fail: set[str] | None = None) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.fail = fail or set()

    def __call__(self, file: str, params: str | None) -> int | None:
        self.calls.append((file, params))
        if file in self.fail:
            raise OSError(2, "Das System kann die angegebene Datei nicht finden.", file)
        return 4242


@pytest.fixture
def launcher() -> FakeLauncher:
    return FakeLauncher()


@pytest.fixture
def make_index(
    apps_config: dict[str, Any], tmp_path: Path, launcher: FakeLauncher
) -> Callable[..., AppIndex]:
    menu = tmp_path / "menu"
    (menu / "Tools").mkdir(parents=True)
    (menu / "Tools" / "Foo Bar.lnk").write_bytes(b"")

    def _make(**overrides: Any) -> AppIndex:
        kwargs: dict[str, Any] = {
            "cache_path": tmp_path / "cache" / "app_index.json",
            "home": tmp_path,
            "start_apps": lambda: list(START_APPS),
            "shortcut_roots": lambda: [menu],
            "desktop_roots": lambda: [],
            "launcher": launcher,
        }
        kwargs.update(overrides)
        return AppIndex(
            overrides.pop("config", apps_config), **{k: v for k, v in kwargs.items() if k != "config"}
        )

    return _make


def test_normalize_ignores_case_spaces_dashes_and_exe() -> None:
    assert normalize("Task-Manager") == normalize("task manager") == normalize("TASKMANAGER")
    assert normalize("notepad.exe") == "notepad"


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ("Editor", "notepad.exe"),
        ("notepad.exe", "notepad.exe"),
        ("Taschenrechner", "calc.exe"),
        ("Task Manager", "taskmgr.exe"),
        ("Datei Explorer", "explorer.exe"),
    ],
)
def test_config_names_and_aliases_resolve(
    make_index: Callable[..., AppIndex], spoken: str, expected: str
) -> None:
    target = make_index().resolve(spoken)
    assert (target.kind, target.value, target.source) == ("path", expected, "config")


def test_home_tilde_is_expanded(make_index: Callable[..., AppIndex], tmp_path: Path) -> None:
    target = make_index().resolve("obsidian")
    assert target.value == str(tmp_path) + r"\AppData\Local\Programs\Obsidian\Obsidian.exe"


def test_sites_open_in_the_default_browser(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher
) -> None:
    index = make_index()
    first, second = index.open("YouTube"), index.open("twitch")
    assert launcher.calls == [("https://www.youtube.com", None), ("https://www.twitch.tv", None)]
    assert first.target.kind == second.target.kind == "site"


def test_explicit_https_url_is_opened_as_is(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher
) -> None:
    make_index().open("https://example.org/page?x=1")
    assert launcher.calls == [("https://example.org/page?x=1", None)]


def test_appsfolder_config_entry_uses_the_start_apps_id(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher
) -> None:
    launch = make_index().open("Trading View")
    assert launcher.calls == [
        (r"shell:AppsFolder\TradingView.Desktop_n534cwy3pjxzj!TradingView.Desktop", None)
    ]
    assert launch.target.display == "TradingView" and launch.pid == 4242


def test_start_apps_and_shortcuts_fill_the_rest(make_index: Callable[..., AppIndex], tmp_path: Path) -> None:
    index = make_index()
    code = index.resolve("visual studio code")
    assert (code.kind, code.value) == ("appsfolder", "Microsoft.VisualStudioCode")
    foo = index.resolve("foo bar")
    assert (foo.kind, Path(foo.value)) == ("shortcut", tmp_path / "menu" / "Tools" / "Foo Bar.lnk")


def test_config_wins_over_start_apps(make_index: Callable[..., AppIndex]) -> None:
    assert make_index().resolve("Rechner").value == "calc.exe"


def test_unknown_target_is_never_guessed(make_index: Callable[..., AppIndex], launcher: FakeLauncher) -> None:
    index = make_index()
    with pytest.raises(AppNotFound) as excinfo:
        index.open("Twich")
    assert "Twich" in str(excinfo.value) and "twitch" in str(excinfo.value)
    with pytest.raises(AppNotFound, match="Visual Studio Code"):
        index.open("studio")
    assert launcher.calls == []


def test_path_that_does_not_start_falls_back_to_the_start_menu(
    make_index: Callable[..., AppIndex], tmp_path: Path
) -> None:
    launcher = FakeLauncher(fail={"discord.exe"})
    launch = make_index(launcher=launcher).open("discord")
    assert launcher.calls == [("discord.exe", None), (r"shell:AppsFolder\com.squirrel.Discord.Discord", None)]
    assert launch.target.kind == "appsfolder"


def test_missing_store_app_is_a_clear_error(make_index: Callable[..., AppIndex]) -> None:
    with pytest.raises(AppNotFound, match="nicht installiert"):
        make_index(start_apps=lambda: []).resolve("tradingview")


def test_index_is_built_once_and_cached_on_disk(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher
) -> None:
    builds: list[int] = []

    def counting() -> list[tuple[str, str]]:
        builds.append(1)
        return list(START_APPS)

    index = make_index(start_apps=counting)
    for name in ("visual studio code", "discord", "foo bar", "vs"):
        try:
            index.resolve(name)
        except AppNotFound:
            pass
    assert len(builds) == 1

    def must_not_run() -> list[tuple[str, str]]:
        raise AssertionError("cold start must use the disk cache, not Get-StartApps")

    restarted = make_index(start_apps=must_not_run)
    assert restarted.resolve("visual studio code").value == "Microsoft.VisualStudioCode"


def test_broken_cache_is_just_a_cold_start(make_index: Callable[..., AppIndex], tmp_path: Path) -> None:
    cache = tmp_path / "cache" / "app_index.json"
    cache.parent.mkdir(parents=True)
    cache.write_text("{kaputt", "utf-8")
    assert make_index().resolve("visual studio code").kind == "appsfolder"


def test_tools_run_through_the_policy_without_approval(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], make_index: Callable[..., AppIndex]
) -> None:
    apps_mod.register(registry, env, index=make_index())
    opened = call("apps.open", target="YouTube")
    assert opened.ok and "youtube" in opened.result and "geöffnet" in opened.result
    listed = call("apps.list")
    assert listed.ok and "youtube" in listed.result and "Visual Studio Code" in listed.result
    unknown = call("apps.open", target="Twich")
    assert unknown.status == "error" and "Meintest du" in unknown.error["message_de"]


def test_raw_url_needs_approval_config_site_does_not(
    registry: ToolRegistry,
    env: ToolEnv,
    call: Callable[..., Outcome],
    make_index: Callable[..., AppIndex],
    launcher: FakeLauncher,
) -> None:
    """Codex M2 #2: a raw URL opens in Noah's real, logged-in browser — since Noah 2026-11-11 a plain page
    opens without asking; one that hides login data still asks."""
    apps_mod.register(registry, env, index=make_index())
    assert call("apps.open", target="https://user:pw@bank.example/login").status == "needs_approval"
    assert call("apps.open", target="https://bank.example/login").ok
    assert call("apps.open", target="YouTube").ok
    assert launcher.calls[-1] == ("https://www.youtube.com", None)


def test_kill_switch_is_checked_right_before_the_start(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher
) -> None:
    """Codex M2 #3: the lookup can wait for the index — the stop is checked after it."""

    def stopped() -> None:
        raise RuntimeError("Not-Aus")

    with pytest.raises(RuntimeError):
        make_index().open("YouTube", before_dispatch=stopped)
    assert launcher.calls == []


# --- real desktop -------------------------------------------------------------------------------


def _cleanup(result: dict[str, Any], spawned: list[Any]) -> None:
    if result.get("pid"):
        spawned.append(result["pid"])  # conftest kills it by PID if the graceful close failed
    if result.get("hwnd"):
        win.close_hwnd(result["hwnd"])


@live_desktop
def test_notepad_start_is_dispatched_under_300_ms_and_becomes_visible(
    apps_config: dict[str, Any], spawned: list[Any]
) -> None:
    index = AppIndex(apps_config, start_apps=lambda: [], shortcut_roots=lambda: [])
    result = apps_mod.measure_launch(index, "editor", title_hint="editor", timeout_s=10)
    try:
        assert result["dispatch_ms"] < 300, result
        assert result["visible_ms"] is not None and result["new_window"], result
        opened = next(w for w in win.enum_windows() if w.hwnd == result["hwnd"])
        assert opened.process == "notepad.exe"  # Store Notepad 11.2607 hands over: window pid ≠ started pid
    finally:
        _cleanup(result, spawned)
    assert not win.window_exists(result["hwnd"])


def _default_browser_exe() -> str | None:
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
        ) as key:
            prog_id = winreg.QueryValueEx(key, "ProgId")[0]
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command") as key:
            command = winreg.QueryValueEx(key, "")[0]
    except OSError:
        return None
    exe = command.split('"')[1] if command.startswith('"') else command.split()[0]
    return exe if os.path.basename(exe).lower() in {"chrome.exe", "msedge.exe"} else None


@live_desktop
def test_notepad_and_site_open_and_close_exactly_what_was_opened(
    apps_config: dict[str, Any], tmp_path: Path, spawned: list[Any]
) -> None:
    """Opens notepad + a local marker page via the real site path, then closes only those.

    The page must not land in one of Noah's existing browser windows (closing that would close his
    tabs), so a fresh browser window is opened first; the browser hands external URLs to the most
    recently active window — ours — and closing our window closes exactly our two tabs.
    """
    exe = _default_browser_exe()
    if exe is None:
        pytest.skip("default browser is not Chrome/Edge")
    marker = f"ace-m2-{uuid.uuid4().hex[:8]}"
    page = tmp_path / f"{marker}.html"
    page.write_text(f"<title>{marker}</title><h1>Ace M2 Test</h1>", "utf-8")
    config = {**apps_config, "sites": {"acetest": page.as_uri()}}
    index = AppIndex(config, start_apps=lambda: [], shortcut_roots=lambda: [])

    before = {w.hwnd for w in win.enum_windows()}
    subprocess.Popen([exe, "--new-window", "about:blank"])
    browser_window = win.wait_for_window(
        lambda w: w.hwnd not in before and w.process == os.path.basename(exe).lower(), 15
    )
    assert browser_window is not None, "dedicated browser window did not appear"
    notepad: dict[str, Any] = {}
    try:
        started = time.perf_counter()
        notepad = apps_mod.measure_launch(index, "editor", title_hint="editor")
        site = apps_mod.measure_launch(index, "acetest", title_hint=marker)
        both_ms = (time.perf_counter() - started) * 1000
        print(f"\nnotepad={notepad}\nsite={site}\nboth visible after {both_ms:.0f} ms")
        assert notepad["dispatch_ms"] < 300 and site["dispatch_ms"] < 300
        assert notepad["visible_ms"] is not None and site["visible_ms"] is not None
        assert site["hwnd"] == browser_window.hwnd, "page opened outside the dedicated window"
    finally:
        _cleanup(notepad, spawned)
        win.close_hwnd(browser_window.hwnd)
    assert not win.window_exists(browser_window.hwnd)


@pytest.mark.parametrize("name", ["Bitwarden", "KeePassXC", "TeamViewer", "Quick Assist", "Registry Editor"])
def test_restricted_installed_programs_never_launch_by_any_route(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, name: str
) -> None:
    index = make_index(start_apps=lambda: [(name, f"App.{name}")])
    index.refresh()
    with pytest.raises(AppNotFound, match="Sicherheitsgründen"):
        index.open(name)
    assert launcher.calls == []


def test_an_apps_yaml_entry_is_noah_s_explicit_choice(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, tmp_path: Path
) -> None:
    index = make_index(config={"apps": {"tresor": {"path": str(tmp_path / "keepass.exe")}}})
    index.open("tresor")
    assert launcher.calls == [(str(tmp_path / "keepass.exe"), None)]


def test_a_harmless_shortcut_name_pointing_at_a_restricted_program_is_refused(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, tmp_path: Path
) -> None:
    link = tmp_path / "menu2" / "Notizen.lnk"
    link.parent.mkdir()
    link.write_bytes(b"L\x00\x00\x00" + r"C:\Program Files\KeePassXC\KeePassXC.exe".encode("utf-16-le"))
    index = make_index(start_apps=lambda: [], shortcut_roots=lambda: [link.parent])
    index.refresh()
    with pytest.raises(AppNotFound, match="Sicherheitsgründen"):
        index.open("Notizen")
    assert launcher.calls == []


@pytest.mark.parametrize(
    ("launched", "opens"),
    [(r"C:\Program Files\KeePassXC\KeePassXC.exe", False), (r"C:\Windows\notepad.exe", True), (None, False)],
)
def test_a_shortcut_is_judged_by_what_windows_really_starts(
    make_index: Callable[..., AppIndex],
    launcher: FakeLauncher,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launched: str | None,
    opens: bool,
) -> None:
    link = tmp_path / "menu3" / "Notizen.lnk"
    link.parent.mkdir()
    link.write_bytes(b"")
    monkeypatch.setattr(apps_mod, "shortcut_launch", lambda _path: launched)
    index = make_index(start_apps=lambda: [], shortcut_roots=lambda: [link.parent])
    index.refresh()
    if opens:
        index.open("Notizen")
        assert launcher.calls == [(str(link), None)]
    else:
        with pytest.raises(AppNotFound, match="Sicherheitsgründen"):
            index.open("Notizen")
        assert launcher.calls == []


@pytest.mark.skipif(os.name != "nt", reason="Windows Shell")
def test_the_windows_shell_tells_where_a_real_shortcut_points(tmp_path: Path) -> None:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()  # the test writes the .lnk itself; never rely on an earlier test starting COM

    link = tmp_path / "Harmlos.lnk"
    shortcut = win32com.client.Dispatch("WScript.Shell").CreateShortcut(str(link))
    shortcut.TargetPath = r"C:\Windows\System32\cmd.exe"
    shortcut.Arguments = "/c regedit"
    shortcut.Save()
    launched = apps_mod.shortcut_launch(str(link))
    assert launched is not None and "cmd.exe" in launched.lower() and "regedit" in launched


@pytest.mark.skipif(os.name != "nt", reason="Windows Shell")
def test_a_shortcut_to_a_document_is_judged_by_the_program_that_opens_it(tmp_path: Path) -> None:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()

    document = tmp_path / "notiz.txt"
    document.write_text("hallo", "utf-8")
    link = tmp_path / "Notiz.lnk"
    shortcut = win32com.client.Dispatch("WScript.Shell").CreateShortcut(str(link))
    shortcut.TargetPath = str(document)
    shortcut.Save()
    launched = apps_mod.shortcut_launch(str(link))
    assert launched is not None and ".exe" in launched.lower() and "notiz.txt" in launched.lower()


@pytest.mark.parametrize(
    ("url", "risk"),
    [
        ("https://www.chefkoch.de", None),
        ("https://www.chefkoch.de/", None),
        (
            "https://www.tradingview.com/chart/?symbol=BTCUSD",
            None,
        ),
        ("https://mail.google.com/mail/u/0/#inbox", None),
        ("https://www.youtube.com/about/", None),
        ("https://service.example/files/delete?id=123", "ask"),
        ("https://shop.example/checkout", "ask"),
        ("https://example.com/account?action=logout", "ask"),
        ("https://example.com/x?do=%64elete", "ask"),
        ("https://bank.example/ueberweisung/neu", "ask"),
        ("https://example.com/settings/security", "ask"),
        ("https://mail.example/compose?to=a@b.de", "ask"),
        ("https://service.example/files/bulk_delete?id=123", "ask"),  # Codex r2
        ("https://example.com/x?action=account_delete", "ask"),
        ("https://example.com/api/bulkDelete", "ask"),
        ("https://example.com/files/URLDelete?id=123", "ask"),  # Codex r3
        ("https://user:pw@example.com/", "ask"),
        ("https://example.com:8443/", "ask"),
        (r"https://example.com\logout", "ask"),
        ("https://example.com /x", "ask"),
        ("youtube", None),
    ],
)
def test_a_web_page_opens_in_noah_s_real_browser_only_hidden_parts_ask(url: str, risk: str | None) -> None:
    """Noah 2026-09-25: websites belong in HIS logged-in Chrome; 2026-11-11: any page opens without asking."""
    assert apps_mod.raw_url_risk({"target": url}) == risk


def test_clipcutter_running_opens_its_page(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher
) -> None:
    """27.11. live: „Ich kenne ClipCutter nicht“ — Noah's own local app was missing from apps.yaml."""
    index = make_index(probe=lambda url: True)
    launch = index.open("ClipCutter")
    assert launcher.calls == [("http://127.0.0.1:8000", None)]
    assert (launch.target.kind, launch.target.source, launch.target.display) == (
        "site",
        "local",
        "ClipCutter",
    )


def test_clipcutter_not_running_starts_run_bat(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, tmp_path: Path
) -> None:
    (tmp_path / "clipping").mkdir()
    (tmp_path / "clipping" / "run.bat").write_text("@echo off\n")
    launch = make_index(probe=lambda url: False).open("clip cutter")
    assert launcher.calls == [(str(tmp_path / "clipping" / "run.bat"), None)]
    assert launch.target.source == "start"


def test_clipcutter_without_run_bat_says_so(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher
) -> None:
    with pytest.raises(AppNotFound, match="run.bat fehlt"):
        make_index(probe=lambda url: False).open("clipcutter")
    assert launcher.calls == []


def test_local_probe_never_asks_another_host() -> None:
    assert apps_mod._local_alive("https://example.com/") is False


def test_named_folder_opens_in_explorer(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, tmp_path: Path
) -> None:
    (tmp_path / "clipping").mkdir()
    launch = make_index().open("ClipCutter Ordner")
    assert launcher.calls == [("explorer.exe", f'"{tmp_path / "clipping"}"')]
    assert launch.target.kind == "folder"


def test_full_folder_path_opens_in_explorer(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, tmp_path: Path
) -> None:
    """27.11. live: the brain had the right path and still got „Ich kenne …\\clipping nicht“."""
    folder = tmp_path / "clipping"
    folder.mkdir()
    make_index().open(str(folder))
    assert launcher.calls == [("explorer.exe", f'"{folder}"')]


def test_folder_path_errors_are_honest(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, tmp_path: Path
) -> None:
    index = make_index()
    with pytest.raises(AppNotFound, match="gibt es nicht"):
        index.open(str(tmp_path / "fehlt"))
    script = tmp_path / "evil.bat"
    script.write_text("@echo off\n")
    with pytest.raises(AppNotFound, match="Datei, kein Ordner"):
        index.open(str(script))  # a file could be a program — never started this way
    secret = tmp_path / ".ssh"
    secret.mkdir()
    with pytest.raises(AppNotFound, match="Sicherheitsgründen"):
        index.open(str(secret))
    with pytest.raises(AppNotFound):
        index.open(r"\\evil.example\share")
    assert launcher.calls == []


def test_a_named_folder_gets_the_same_checks(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, tmp_path: Path
) -> None:
    """Codex 27.11.: a folder entry in apps.yaml must not skip the checks a spoken path gets."""
    (tmp_path / "tool.bat").write_text("@echo off\n")
    (tmp_path / ".ssh").mkdir()
    config = {"folders": {"werkzeug": "~/tool.bat", "schluessel": "~/.ssh"}}
    index = make_index(config=config)
    with pytest.raises(AppNotFound, match="Datei, kein Ordner"):
        index.open("werkzeug")
    with pytest.raises(AppNotFound, match="Sicherheitsgründen"):
        index.open("schluessel")
    assert launcher.calls == []


def test_a_link_to_a_network_share_is_refused_before_it_is_followed(
    make_index: Callable[..., AppIndex],
    launcher: FakeLauncher,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex 27.11. round 2: a junction/symlink to a share must be caught without walking it (SMB login)."""
    link = tmp_path / "teilen"
    monkeypatch.setattr(apps_mod.os.path, "islink", lambda p: Path(p) == link)
    monkeypatch.setattr(apps_mod.os, "readlink", lambda p: r"\\?\UNC\evil.example\share")
    walked: list[str] = []
    monkeypatch.setattr(apps_mod.os.path, "realpath", lambda *a, **k: walked.append(a[0]) or a[0])
    with pytest.raises(AppNotFound, match="Sicherheitsgründen"):
        make_index().open(str(link / "unter"))
    assert walked == [] and launcher.calls == []


def test_the_fallback_search_opens_only_a_sure_single_match(
    make_index: Callable[..., AppIndex], launcher: FakeLauncher, tmp_path: Path
) -> None:
    folder = tmp_path / "Steuer"
    folder.mkdir()
    sure = make_index(finder=lambda name: ([str(folder)], True))
    assert sure.open("Steuer").target.kind == "folder"
    unsure = make_index(finder=lambda name: ([str(folder)], False))  # the search did not see everything
    with pytest.raises(AppNotFound, match="nicht fertig"):
        unsure.open("Steuer")
    none = make_index(finder=lambda name: ([], True))
    with pytest.raises(AppNotFound, match="ist es installiert"):
        none.open("Gibtsnicht")


def test_desktop_game_links_and_shortcuts_are_known(tmp_path: Path) -> None:
    """27.11. open audit: Rocket League, Fortnite and Opera GX only exist as desktop shortcuts."""
    desk = tmp_path / "desk"
    desk.mkdir()
    (desk / "Fortnite.url").write_text(
        "[InternetShortcut]\nURL=com.epicgames.launcher://apps/fn%3A4fe7%3AFortnite?action=launch&silent=true\n"
    )
    (desk / "Phasmophobia.url").write_text("[InternetShortcut]\nURL=steam://rungameid/739630\n")
    (desk / "Böse.url").write_text("[InternetShortcut]\nURL=file:///C:/Windows/System32/cmd.exe\n")
    (desk / "Logout.url").write_text("[InternetShortcut]\nURL=https://example.com/logout\n")
    (desk / "Browser Opera GX.lnk").write_bytes(b"")
    found = dict(apps_mod.scan_desktop([desk]))
    assert found["Fortnite"].startswith("url:com.epicgames.launcher://")
    assert found["Phasmophobia"] == "url:steam://rungameid/739630"
    assert "Böse" not in found and "Logout" not in found  # other schemes and action links never start
    assert found["Opera GX"] == found["Browser Opera GX"]
    launched: list[tuple[str, str | None]] = []
    index = AppIndex({}, start_apps=list, shortcut_roots=list, desktop_roots=lambda: [desk],
                     launcher=lambda f, p: launched.append((f, p)) or 1)  # fmt: skip
    index.refresh()
    assert index.open("Phasmophobia").target.kind == "site"
    assert launched == [("steam://rungameid/739630", None)]


def test_a_non_steam_shortcut_id_never_starts(tmp_path: Path) -> None:
    """Codex 27.11.: steam://rungameid/<64-bit id> starts a non-Steam shortcut — any program."""
    desk = tmp_path / "desk"
    desk.mkdir()
    (desk / "Spiel.url").write_text("[InternetShortcut]\nURL=steam://rungameid/16140885163014782976\n")
    assert apps_mod.scan_desktop([desk]) == []
