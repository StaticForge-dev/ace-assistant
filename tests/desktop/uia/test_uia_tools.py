"""uia.*: AutomationId anchors, sensitive windows, allowlist by process, and the M2 acceptance run on the
real (German) Rechner: one UIA task 5x without error."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.tools import ToolEnv, browser, focus, hands, uia
from ace_desktop.tools.uia import WindowRef, is_allowed_process, parse_tradingview_title, resolve_window
from ace_kernel import Kernel
from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

windows_only = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("ACE_LIVE_DESKTOP") != "1",
    reason="set ACE_LIVE_DESKTOP=1 to run tests that open real windows",
)

EDITOR = WindowRef(1, 10, "Einkauf.txt - Editor", "notepad", 500_000)
CALC = WindowRef(2, 11, "Rechner", "calculatorapp", 300_000)
NEWS = WindowRef(3, 12, "Tagesschau - Google Chrome", "chrome", 1_500_000)
BANK = WindowRef(4, 13, "Sparkasse Online-Banking - Google Chrome", "chrome", 1_500_000)
TV = WindowRef(5, 14, "GOLZ2026 ▼ 4,337.40 −0.06% / Unnamed", "tradingview", 2_000_000)
TV_POPUP = WindowRef(6, 14, "Alarm", "tradingview", 20_000)
EDGE = WindowRef(7, 15, "Tagesschau - Microsoft Edge", "msedge", 1_500_000)  # a browser NOT allowed


def test_resolve_by_title_then_by_program() -> None:
    assert resolve_window("editor", [EDITOR, NEWS]) is EDITOR
    assert resolve_window("TradingView", [TV_POPUP, TV]) is TV  # title hides the app; largest window
    with pytest.raises(LookupError, match="Kein Fenster"):
        resolve_window("photoshop", [EDITOR])


def test_allowlist_is_by_process_prefix_never_title() -> None:
    allowed = ("calculator", "notepad", "tradingview")
    assert is_allowed_process("calculatorapp", allowed) and is_allowed_process("notepad", allowed)
    assert not is_allowed_process("chrome", allowed) and not is_allowed_process("", allowed)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        (
            "GOLZ2026 ▼ 4,337.40 −0.06% / Unnamed",
            {"symbol": "GOLZ2026", "price": "4,337.40", "change": "−0.06%", "layout": "Unnamed"},
        ),
        (
            "BTCUSDT 64,210.5 +1.2% / Scalping",
            {"symbol": "BTCUSDT", "price": "64,210.5", "change": "+1.2%", "layout": "Scalping"},
        ),
        ("TradingView", None),
    ],
)
def test_tradingview_title(title: str, expected: dict[str, str] | None) -> None:
    assert parse_tradingview_title(title) == expected


@pytest.mark.parametrize(
    ("tool", "pool", "window", "expected"),
    [
        ("uia.tree", [EDITOR], "Editor", "auto"),
        ("uia.tree", [BANK], "chrome", "blocked"),  # sensitive: not even reading
        ("uia.read", [NEWS], "chrome", "auto"),  # reading a non-sensitive window is fine
        ("uia.tree", [], "nirgends", "auto"),  # not found: the tool itself reports it
    ],
)
def test_policy_verdicts(
    registry: ToolRegistry,
    env: ToolEnv,
    kernel: Kernel,
    ctx: ExecContext,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    pool: list[WindowRef],
    window: str,
    expected: str,
) -> None:
    real = resolve_window

    def fake(query: str, windows: object = None) -> WindowRef:
        if query.startswith("hwnd:"):
            return next(w for w in pool if f"hwnd:{w.hwnd}" == query)
        return real(query, pool)

    monkeypatch.setattr(uia, "resolve_window", fake)
    uia.register(registry, env)
    spec = registry.get(tool)
    assert spec is not None
    args: dict[str, Any] = {"window": window, "automation_id": "x", "text": "t"}
    params = spec.params["properties"]
    assert (
        kernel.policy.decide(spec, {k: v for k, v in args.items() if k in params}, ctx).decision == expected
    )


def test_blocked_window_never_runs_through_the_executor(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uia, "resolve_window", lambda query, windows=None: BANK)
    uia.register(registry, env)
    outcome = call("uia.read", window="Sparkasse", automation_id="pw")
    assert outcome.status == "error" and outcome.error and outcome.error["code"] == "POLICY_BLOCKED"


def test_operating_goes_only_through_the_hands(registry: ToolRegistry, env: ToolEnv) -> None:
    """Codex 31.01/31.02/31.05/31.07: the direct uia.invoke/uia.set_text skipped the hands' 12-digit rule,
    the empty-field rule, the unread-dialog rule and the foreground/occlusion checks — they are gone; UIA
    operating runs through input.click_on/input.type (``test_hands.py``)."""
    uia.register(registry, env)
    names = {spec.name for spec in registry.all()}
    assert not names & {"uia.invoke", "uia.set_text"}


EXPECTED_KEYS = {
    "uia.tree": "desktop.uia_tree",
    "uia.read": "desktop.uia_read",
    "uia.tradingview_status": "desktop.tradingview_status",
    "uia.tradingview_focus": "window.focus",
    "browser.open": "browser.open",
    "browser.read": "browser.read",
    "browser.close": "browser.close",
    "focus.start": "focus.start",
    "focus.stop": "focus.stop",
    "focus.status": "focus.status",
}


def test_workstream_c_contract(registry: ToolRegistry, env: ToolEnv, kernel: Kernel) -> None:
    uia.register(registry, env)
    browser.register(registry, env, browser=browser.AceBrowser(env.data_dir / "p"))
    focus.register(registry, env, mode=focus.FocusMode(blocklist_apps=(), blocklist_sites=(), poll_s=0))
    assert {spec.name: spec.key for spec in registry.all()} == EXPECTED_KEYS
    for spec in registry.all():
        decision, rule = kernel.policy.rule_for(spec.key)
        assert rule != "default" and decision == "auto", (spec.name, rule)
        assert spec.description, spec.name


def test_the_ace_browser_cannot_click_or_type(registry: ToolRegistry, env: ToolEnv) -> None:
    """plan-audit 3.23: ``browser.*`` (autonomous, Ace's own profile) only opens, reads and closes — no tool
    there could press "Auszahlen" or fill a form. A new browser action must bring the money/account guard."""
    browser.register(registry, env, browser=browser.AceBrowser(env.data_dir / "p"))
    assert {spec.name for spec in registry.all()} == {"browser.open", "browser.read", "browser.close"}


# --- real desktop: the M2 UIA acceptance ------------------------------------------------------------


@pytest.fixture
def own_calculator() -> Iterator[Callable[[], WindowRef]]:
    """Starts Rechner windows for the test and closes exactly those (by hwnd) — never Noah's own."""
    opened: list[int] = []

    def start() -> WindowRef:
        before = {w.hwnd for w in uia.list_windows()}
        subprocess.Popen(["calc.exe"])
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            for ref in uia.list_windows():
                if ref.hwnd not in before and ref.process.startswith("calculator"):
                    opened.append(ref.hwnd)
                    return ref
            time.sleep(0.1)
        raise AssertionError("Rechner-Fenster erschien nicht")

    yield start
    for hwnd in opened:
        if uia.win32().visible(hwnd):
            uia.win32().user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE to our window only


@windows_only
def test_uia_task_on_german_rechner_five_times_without_error(
    registry: ToolRegistry,
    env: ToolEnv,
    call: Callable[..., Outcome],
    own_calculator: Callable[[], WindowRef],
) -> None:
    """Start Rechner, compute a + b via AutomationIds (no localized names, no mouse), read the result."""
    uia.register(registry, env)
    hands.register(registry, env, secrets=lambda: ())
    durations = []
    for a, b in [(7, 5), (3, 9), (8, 8), (1, 2), (6, 4)]:
        started = time.perf_counter()
        ref = own_calculator()
        window = f"hwnd:{ref.hwnd}"  # pinned: the approval/policy binds exactly this window
        for automation_id in ("clearButton", f"num{a}Button", "plusButton", f"num{b}Button", "equalButton"):
            # the AutomationId is matched exactly and the click goes through UIA Invoke (no mouse)
            outcome = call("input.click_on", window=window, what=automation_id)
            assert outcome.ok, (automation_id, outcome.status, outcome.error)
        result = call("uia.read", window=window, automation_id="CalculatorResults")
        assert result.ok, result.error
        assert result.result.split()[-1] == str(a + b), result.result
        uia.win32().user32.PostMessageW(ref.hwnd, 0x0010, 0, 0)
        durations.append(time.perf_counter() - started)
    print(f"\nUIA-Aufgabe 5x: {', '.join(f'{d:.1f}s' for d in durations)}")


@windows_only
def test_set_text_and_read_back_in_our_own_editor(
    registry: ToolRegistry,
    kernel: Kernel,
    tmp_path: Path,
    apps_config: dict[str, Any],
    call: Callable[..., Outcome],
) -> None:
    """input.type into a labelled EDIT field of a window only this test owns (own_editor.py) - never Noah's
    Notepad (Win11 opens new tabs in his window, Codex r2 5.12.). Its process is allowlisted only here."""
    import psutil  # noqa: PLC0415

    title = f"Ace Test-Editor {uuid.uuid4().hex[:8]}"
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("own_editor.py")), title])
    root = psutil.Process(proc.pid)
    ours = {root.pid: root}  # objects, not pids: psutil refuses to kill a reused pid (Codex)
    try:
        ref = None
        deadline = time.monotonic() + 15
        while ref is None and time.monotonic() < deadline:
            with contextlib.suppress(psutil.Error):
                ours.update({child.pid: child for child in root.children(recursive=True)})
            ref = next((w for w in uia.list_windows() if w.title == title and w.pid in ours), None)
            time.sleep(0.1)
        assert ref is not None, "Test-Editor erschien nicht"
        config = {**apps_config, "desktop": {**apps_config["desktop"], "allowed_apps": [ref.process]}}
        env = ToolEnv(
            policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, apps_config=config
        )
        uia.register(registry, env)
        hands.register(registry, env, secrets=lambda: ())
        tree = call("uia.tree", window=f"hwnd:{ref.hwnd}", max_depth=2)
        assert tree.ok and "#15" in tree.result, tree  # Edit control, id is language independent
        written = call("input.type", window=f"hwnd:{ref.hwnd}", text="Grüße von Ace\nZeile 2")
        assert written.ok and "weicht ab" not in written.result, (written.result, written.error)
        read = call("uia.read", window=f"hwnd:{ref.hwnd}", automation_id="15")
        assert read.ok and read.result.replace("\r\n", "\n") == "Grüße von Ace\nZeile 2", read
    finally:
        for started in ours.values():  # only the processes this test started
            with contextlib.suppress(psutil.Error):
                started.kill()
        proc.wait(timeout=10)


@windows_only
def test_tradingview_status_is_honest(
    registry: ToolRegistry, env: ToolEnv, call: Callable[..., Outcome]
) -> None:
    uia.register(registry, env)
    status = call("uia.tradingview_status")
    assert status.ok and status.result.startswith("TradingView")
