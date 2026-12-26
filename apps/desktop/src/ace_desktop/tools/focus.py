"""Focus mode (PLAN §10): "Ace, Fokus 30 Minuten".

While active, a watcher thread polls the process list (psutil, every ~2 s) and closes apps from
``focus.blocklist_apps``; the Ace browser refuses and blocks ``focus.blocklist_sites``
(``browser.py`` asks :func:`blocked_sites_for`). Deliberately NOT touched: the Windows hosts
file, firewall, Chrome policies or any other system setting — focus mode only acts on Noah's own
user processes and on Ace's own browser profile, and everything is undone by simply ending.

Closing is graceful first: WM_CLOSE to the app's windows (Discord/Steam then save their state
and go to the tray/quit), and only after a grace period — or at once for windowless processes —
``terminate``. System processes, other users' processes and Ace itself (and its parents) are never
touched, whatever the config says.

Stops automatically when the time is up and when the kill switch fires. Time comes from an
injectable clock so tests do not wait 30 minutes.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from pathlib import Path

import psutil
from ace_kernel.clock import Clock, system_clock
from ace_kernel.killswitch import KillSwitch
from ace_kernel.tools import ToolRegistry

from . import ToolEnv

log = logging.getLogger("ace.desktop.focus")

MIN_MINUTES = 1
MAX_MINUTES = 240
TOPICS = ("trading", "content", "business")  # = time_log.AREAS
POLL_S = 2.0
GRACE_S = 3.0

# Never closed, even if someone puts them on the blocklist (exe stems, lower case).
NEVER_CLOSE = frozenset(
    {
        "system",
        "idle",
        "registry",
        "memory compression",
        "smss",
        "csrss",
        "wininit",
        "winlogon",
        "services",
        "lsass",
        "lsaiso",
        "svchost",
        "dwm",
        "explorer",
        "fontdrvhost",
        "sihost",
        "taskhostw",
        "ctfmon",
        "runtimebroker",
        "searchapp",
        "searchui",
        "searchhost",
        "startmenuexperiencehost",
        "shellexperiencehost",
        "textinputhost",
        "applicationframehost",
        "conhost",
        "dllhost",
        "spoolsv",
        "audiodg",
        "wudfhost",
        "msmpeng",
        "nissrv",
        "securityhealthservice",
        "securityhealthsystray",
        "taskmgr",
        "lockapp",
        "logonui",
    }
)

_SESSIONS: dict[str, FocusMode] = {}
_SESSIONS_LOCK = threading.Lock()


def _key(data_dir: Path) -> str:
    return os.path.normcase(os.path.abspath(data_dir))


def session_for(data_dir: Path) -> FocusMode | None:
    """The focus mode registered for this data dir (``None`` before ``register``)."""
    with _SESSIONS_LOCK:
        return _SESSIONS.get(_key(data_dir))


def blocked_sites_for(data_dir: Path) -> tuple[str, ...]:
    """Sites the Ace browser of this data dir must block right now (empty when focus is off)."""
    mode = session_for(data_dir)
    return mode.blocked_sites() if mode is not None else ()


def _stem(name: str) -> str:
    return name.strip().lower().removesuffix(".exe")


def _identity(proc: psutil.Process) -> tuple[int, float] | None:
    """(pid, start time): a PID alone can be reused by another process in a long-running service."""
    try:
        return proc.pid, proc.create_time()
    except psutil.Error:
        return None


def _default_close_windows(pid: int) -> int:
    from .uia import close_windows_of

    return close_windows_of(pid)


def _fmt(delta: timedelta) -> str:
    seconds = max(0, int(delta.total_seconds() + 0.999))
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} Min {seconds:02d} s"


class FocusMode:
    def __init__(
        self,
        *,
        blocklist_apps: Iterable[str],
        blocklist_sites: Iterable[str],
        killswitch: KillSwitch | None = None,
        clock: Clock = system_clock,
        process_iter: Callable[[], Iterable[psutil.Process]] = psutil.process_iter,
        close_windows: Callable[[int], int] = _default_close_windows,
        poll_s: float = POLL_S,
        grace_s: float = GRACE_S,
    ) -> None:
        self.apps = frozenset(_stem(a) for a in blocklist_apps if str(a).strip()) - NEVER_CLOSE
        self.sites = tuple(s.strip().lower() for s in blocklist_sites if str(s).strip())
        self._killswitch = killswitch
        self._clock = clock
        self._process_iter = process_iter
        self._close_windows = close_windows
        self._poll_s = poll_s
        self._grace = timedelta(seconds=grace_s)
        self._lock = threading.RLock()
        self._ends_at: datetime | None = None
        self._topic: str | None = None  # „Fokus 30 Minuten Content“ → every active minute counts for it
        # (pid, start time) → when WM_CLOSE turns into terminate; a reused pid is another process (31.66)
        self._pending: dict[tuple[int, float] | None, datetime] = {}
        self._closed: list[str] = []
        self._last_end: str | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        me = psutil.Process()
        self._user = me.username()
        self._protected = frozenset(i for p in (me, *me.parents()) if (i := _identity(p)) is not None)
        if killswitch is not None:
            killswitch.register("focus", lambda: self.stop("Not-Aus"))

    # --- state ------------------------------------------------------------------------------------

    @property
    def active(self) -> bool:
        with self._lock:
            return self._ends_at is not None

    def remaining(self) -> timedelta | None:
        with self._lock:
            return None if self._ends_at is None else max(timedelta(0), self._ends_at - self._clock())

    def topic(self) -> str | None:
        """The running session's topic (trading/content/business) or None — read by the time count."""
        with self._lock:
            return self._topic if self._ends_at is not None and self._ends_at > self._clock() else None

    def blocked_sites(self) -> tuple[str, ...]:
        return self.sites if self.active else ()

    # --- control ----------------------------------------------------------------------------------

    def start(self, minutes: int, topic: str = "") -> str:
        if not MIN_MINUTES <= minutes <= MAX_MINUTES:
            raise ValueError(f"Fokus-Modus geht von {MIN_MINUTES} bis {MAX_MINUTES} Minuten.")
        topic = (topic or "").strip().lower()
        if topic and topic not in TOPICS:
            raise ValueError(f"Fokus-Thema bitte eins von: {', '.join(TOPICS)}.")
        if self._killswitch is not None:
            self._killswitch.ensure_allowed()
        with self._lock:
            extended = self._ends_at is not None
            self._ends_at = self._clock() + timedelta(minutes=minutes)
            if topic or not extended:  # extending without a topic keeps the one it had
                self._topic = topic or None
            if not extended:
                self._closed = []
                self._pending = {}
            self._last_end = None
        self._ensure_thread()
        self.poll_once()  # first sweep at once, not 2 s later
        apps = ", ".join(sorted(self.apps)) or "keine"
        sites = ", ".join(self.sites) or "keine"
        verb = "verlängert auf" if extended else "an für"
        return f"Fokus-Modus {verb} {minutes} Minuten. Gesperrt: {apps}; Seiten im Ace-Browser: {sites}."

    def stop(self, reason: str = "beendet") -> str:
        with self._lock:
            was_active = self._ends_at is not None
            self._finish(reason)
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        return "Fokus-Modus beendet." if was_active else "Fokus-Modus war nicht an."

    def status(self) -> str:
        with self._lock:
            if self._ends_at is None:
                return "Fokus-Modus ist aus." + (f" Zuletzt: {self._last_end}." if self._last_end else "")
            left = _fmt(self._ends_at - self._clock())
            closed = ", ".join(dict.fromkeys(self._closed)) or "nichts"
        return f"Fokus-Modus an: noch {left}. Geschlossen bisher: {closed}."

    def _finish(self, reason: str) -> None:
        with self._lock:
            if self._ends_at is not None:
                log.info("Fokus-Modus endet: %s", reason)
                self._last_end = reason
            self._ends_at = None
            self._topic = None
            self._pending = {}
            self._stop_event.set()

    # --- watcher ----------------------------------------------------------------------------------

    def _ensure_thread(self) -> None:
        if self._poll_s <= 0:  # manual mode (tests drive poll_once themselves)
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set():
                return
            self._stop_event = threading.Event()
            self._thread = threading.Thread(
                target=self._run, args=(self._stop_event,), name="ace-focus", daemon=True
            )
            self._thread.start()

    def _run(self, stop_event: threading.Event) -> None:
        while not stop_event.wait(self._poll_s):
            try:
                self.poll_once()
            except Exception:  # a broken sweep must not kill the watcher
                log.exception("Fokus-Watcher: Durchlauf fehlgeschlagen")
            if not self.active:
                return

    def poll_once(self) -> list[str]:
        """One sweep: end on timeout/kill switch, otherwise close blocklisted apps. Returns what it did."""
        with self._lock:
            if self._ends_at is None:
                return []
            if self._killswitch is not None and self._killswitch.is_set():
                self._finish("Not-Aus")
                return []
            now = self._clock()
            if now >= self._ends_at:
                self._finish("Zeit abgelaufen")
                return []
            done: list[str] = []
            seen: set[tuple[int, float] | None] = set()
            for proc in self._process_iter():
                try:
                    pid, name = proc.pid, proc.name()
                except psutil.Error:
                    continue
                if _stem(name) not in self.apps or _identity(proc) in self._protected or not self._own(proc):
                    continue
                ident = _identity(proc)
                if ident is None:
                    continue  # gone meanwhile
                # Not-Aus or the end time, right before acting: the looks above take time (31.65, R1.17)
                stopped = self._killswitch is not None and self._killswitch.is_set()
                if stopped or self._clock() >= self._ends_at:
                    break
                seen.add(ident)
                deadline = self._pending.get(ident)
                if deadline is None:
                    if self._close_windows(pid) > 0:
                        self._pending[ident] = now + self._grace
                        done.append(f"{name} (schließen)")
                        self._closed.append(name)
                        continue
                elif now < deadline:
                    continue
                if (
                    self._killswitch is not None and self._killswitch.is_set()
                ) or self._clock() >= self._ends_at:
                    break  # closing above may have taken a moment (Codex r2 R2.06)
                if self._terminate(proc):
                    done.append(f"{name} (beendet)")
                    self._closed.append(name)
            self._pending = {key: d for key, d in self._pending.items() if key in seen}
            return done

    def _own(self, proc: psutil.Process) -> bool:
        try:
            return proc.username() == self._user
        except psutil.Error:
            return False

    @staticmethod
    def _terminate(proc: psutil.Process) -> bool:
        try:
            proc.terminate()
            return True
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            log.warning("Fokus: %s ließ sich nicht beenden (Zugriff verweigert)", proc.pid)
            return False


def register(registry: ToolRegistry, env: ToolEnv, *, mode: FocusMode | None = None) -> None:
    cfg = env.apps_config.get("focus") or {}
    focus_mode = mode or FocusMode(
        blocklist_apps=cfg.get("blocklist_apps") or (),
        blocklist_sites=cfg.get("blocklist_sites") or (),
        killswitch=env.killswitch,
    )
    with _SESSIONS_LOCK:
        _SESSIONS[_key(env.data_dir)] = focus_mode

    @registry.tool(domain="focus", operation="start", mutating=True, name="focus.start")
    def start(minutes: int, topic: str = "") -> str:
        """Startet den Fokus-Modus für 1–240 Minuten: schließt Ablenkungs-Apps, sperrt Ablenkungs-Seiten.
        ``topic`` (trading|content|business, optional) — die Minuten zählen dann im Zeitaufwand dafür.

        Nochmal aufrufen verlängert. Endet von selbst, bei focus.stop und beim Not-Aus.
        """
        return focus_mode.start(minutes, topic)

    @registry.tool(domain="focus", operation="stop", mutating=True, name="focus.stop", idempotent=True)
    def stop() -> str:
        """Beendet den Fokus-Modus sofort."""
        return focus_mode.stop("von Noah beendet")

    @registry.tool(domain="focus", operation="status", mutating=False, name="focus.status")
    def status() -> str:
        """Sagt, ob der Fokus-Modus läuft und wie lange noch (Countdown)."""
        return focus_mode.status()
