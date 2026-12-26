"""M2 acceptance measurement: ``ace bench "Öffne YouTube und Twitch"``.

Runs the sentence through the real path (reflex → policy → audit → ``apps.open``) and measures two
things per target (PLAN build plan, M2):

* **dispatch** — command in → all starts handed to Windows (must be < 300 ms),
* **visible** — command in → a top-level window shows the target: a new window of the program, or a
  browser window whose title now shows the site (sites open as tabs in the default browser).

"kalt/warm" is reported as found, not forced: Ace never closes Noah's browser just to measure a cold
start. A site counts as cold if no browser window was open before, an app if its process was not running.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext

from . import assistant, reflex
from .tools import load_apps_config
from .tools import windows as win

DISPATCH_LIMIT_MS = 300.0
BROWSERS = ("chrome", "msedge", "firefox", "brave", "opera")


@dataclass
class Probe:
    target: str
    hint: str  # lower-case text expected in the window title or program name
    cold: bool
    dispatched_ms: float | None = None
    visible_ms: float | None = None
    background_tab: bool = False  # site opened, but another tab of the same command is in front

    @property
    def shown(self) -> bool:
        return self.visible_ms is not None or self.background_tab


@dataclass
class Result:
    text: str
    dispatch_ms: float
    outcomes: list[str] = field(default_factory=list)
    probes: list[Probe] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.dispatch_ms < DISPATCH_LIMIT_MS and all(p.shown for p in self.probes)


def _hint(target: str, sites: dict[str, str]) -> str:
    """``youtube`` → "youtube" (from www.youtube.com), ``tradingview`` → "tradingview"."""
    url = sites.get(target)
    if url:
        labels = (urlsplit(url).hostname or target).split(".")
        return (labels[-2] if len(labels) >= 2 else labels[0]).lower()
    return target.lower().replace("-", "")


def _stem(process: str) -> str:
    return process.removesuffix(".exe")


def run(text: str, *, timeout_s: float = 15.0) -> Result:
    kernel = assistant.build_desktop_kernel(desktop_tools=True)
    hit = reflex.match(text, assistant.load_targets())
    if hit is None or hit is reflex.STOP or not all(call.tool == "apps.open" for call in hit):
        raise ValueError("Der Satz muss nur Programme/Seiten öffnen, z. B. „Öffne YouTube und Twitch“.")
    sites = {
        str(k): str(v)
        for k, v in (
            load_apps_config(assistant.repo_root() / "config" / "apps.yaml").get("sites") or {}
        ).items()
    }

    before = {w.hwnd: w.title for w in win.enum_windows()}
    browser_open = any(_stem(w.process) in BROWSERS for w in win.enum_windows())
    running = {_stem(w.process) for w in win.enum_windows()}
    probes = []
    for call in hit:
        target = str(call.args["target"])
        hint = _hint(target, sites)
        probes.append(Probe(target, hint, cold=not browser_open if target in sites else hint not in running))

    site_hints = [p.hint for p in probes if p.target in sites]
    tabs_before = _tab_counts(site_hints) if site_hints and browser_open else {}

    done = threading.Event()
    started = time.perf_counter()

    front_before = win._foreground()

    def watch() -> None:
        while not done.is_set() and time.perf_counter() - started < timeout_s:
            front = win._foreground()
            for window in win.enum_windows():
                # A running app is only brought to the front — same window, same title.
                came_to_front = window.hwnd == front != front_before
                if before.get(window.hwnd) == window.title and not came_to_front:
                    continue  # unchanged since before the command
                for probe in probes:
                    if probe.visible_ms is None and (
                        probe.hint in window.title.casefold() or probe.hint in _stem(window.process)
                    ):
                        probe.visible_ms = (time.perf_counter() - started) * 1000
            if all(p.visible_ms is not None for p in probes):
                return
            time.sleep(0.015)

    # Per-call timestamps: shadow the executor method on this instance only — the real path still runs.
    execute = kernel.executor.execute

    def timed(name: str, args: dict[str, Any], ctx: ExecContext) -> Outcome:
        outcome = execute(name, args, ctx)
        for probe in probes:
            if probe.target == args.get("target") and probe.dispatched_ms is None:
                probe.dispatched_ms = (time.perf_counter() - started) * 1000
        return outcome

    kernel.executor.execute = timed  # type: ignore[method-assign]
    watcher = threading.Thread(target=watch, name="ace-bench", daemon=True)
    watcher.start()
    outcomes = assistant.handle_text(kernel, text) or []
    dispatch_ms = (time.perf_counter() - started) * 1000
    watcher.join(timeout_s)
    done.set()
    # Opened as a tab behind another one: the window title only shows the active tab, so count matching
    # tabs in the tab strip — more than before the command = opened by it.
    unseen = [p for p in probes if p.visible_ms is None and p.target in sites]
    if unseen:
        counts = _tab_counts([p.hint for p in unseen])
        for probe in unseen:
            probe.background_tab = counts[probe.hint] > tabs_before.get(probe.hint, 0)
    return Result(text, dispatch_ms, [assistant._describe(o) for o in outcomes], probes)


def _tab_counts(hints: list[str], wait_s: float = 3.0) -> dict[str, int]:
    """How many open browser tabs contain each hint. Chrome builds its UIA tree only after the first
    client asks, so an empty first look is retried briefly."""
    deadline = time.perf_counter() + wait_s
    names = [name.casefold() for name in _browser_tabs()]
    while not names and time.perf_counter() < deadline:
        time.sleep(0.2)
        names = [name.casefold() for name in _browser_tabs()]
    return {hint: sum(hint in name for name in names) for hint in hints}


def _browser_tabs() -> list[str]:
    """Tab titles of all open browser windows via UIA (slow, only after the timing is done)."""
    from .tools import uia

    names: list[str] = []
    for ref in uia.list_windows():
        if ref.process not in BROWSERS:
            continue
        try:
            root = uia._uia_window(ref.hwnd)
            names += [str(tab.element_info.name) for tab in root.descendants(control_type="TabItem")]
        except Exception:  # noqa: BLE001 — a browser without a UIA tab strip just yields nothing
            continue
    return names


def cli_bench(text: str) -> int:
    try:
        result = run(text)
    except ValueError as exc:
        print(exc)
        return 2
    for line in result.outcomes:
        print(line)
    mark = "✅" if result.dispatch_ms < DISPATCH_LIMIT_MS else "❌"
    limit = f"Ziel < {DISPATCH_LIMIT_MS:.0f}"
    print(f"\nBefehl → alle Starts abgesetzt: {result.dispatch_ms:.0f} ms ({limit}) {mark}")
    for probe in result.probes:
        if probe.visible_ms is not None:
            seen = f"sichtbar nach {probe.visible_ms:.0f} ms"
        elif probe.background_tab:
            seen = "als Tab hinter dem nächsten geöffnet (im Tab-Streifen gefunden)"
        else:
            seen = "nicht gesehen ❌"
        sent = f"{probe.dispatched_ms:.0f} ms" if probe.dispatched_ms is not None else "–"
        print(f"  {probe.target:<14} {'kalt' if probe.cold else 'warm'}  abgesetzt nach {sent}, {seen}")
    return 0 if result.ok else 1
