"""Subscription watch (PLAN §7 „Limit-/Login-Erkennung … Meldung ‚Claude-Limit, weiter um 22:00‘ …
Abo-Wächter im HUD“).

Every place that runs the ``claude`` or ``codex`` CLI reports the outcome here (``note_cli``). Only what
the CLI itself says counts: its error stream, its output when it failed, or a JSON answer marked
``is_error`` — never the model's normal answer (a mail about „usage limits“ must not look like one). A
reset time is shown only when the CLI names one; otherwise the status bar says when the limit was seen. A
successful run clears the state.

Background work starts a CLI only through ``cli_slot`` (plan-audit 1.14): at most ``SLOTS`` runs per CLI at
once across all of Ace, and none while that CLI is at its limit — until the reset it names, or ``COOLDOWN``
after the limit was seen when it names none. After that exactly ONE run (the probe) may find out; the others
wait until it has reported, and a limit noted meanwhile ends their wait at once. Noah's live paths (voice
brain, screen vision) do not queue behind background jobs."""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

PROVIDERS = ("claude", "codex")
NAMES = {"claude": "Claude", "codex": "Codex"}
SLOTS = 2  # PLAN §7: 1-2 parallel per CLI
COOLDOWN = timedelta(minutes=30)  # a limit without a named reset: wait this long, then one run may try
WAIT_S = 900.0  # longest wait for a free slot
_LIMIT = re.compile(
    r"usage limit|rate[ _-]?limit|limit (?:reached|will reset)|hit your (?:usage )?limit"
    r"|quota (?:exceeded|exhausted)|too many requests|\b429\b",
    re.I,
)
_LOGIN = re.compile(
    r"not logged in|please run /login|log ?in again|oauth[^\n]{0,40}expired|invalid api key"
    r"|authentication (?:failed|error)",
    re.I,
)
_EPOCH = re.compile(r"\|(\d{10})\b")
BRAKE = 0.85


def weekly_usage(stdout: str, now: datetime) -> tuple[float, datetime] | None:
    """The weekly window from a ``--output-format stream-json --verbose`` run: the CLI's own
    ``rate_limit_event`` (2.1.312: ``rate_limit_info.unifiedWindows.seven_day`` = utilization 0..1 + reset
    epoch). Only top-level lines count: model text and web pages sit escaped inside JSON strings and can
    never start a line of their own. None = no usable report."""
    found: tuple[float, datetime] | None = None
    for line in stdout.splitlines():
        if '"rate_limit_event"' not in line[:80]:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        info = event.get("rate_limit_info") if isinstance(event, dict) else None
        windows = info.get("unifiedWindows") if isinstance(info, dict) else None
        week = windows.get("seven_day") if isinstance(windows, dict) else None
        if not isinstance(week, dict) or event.get("type") != "rate_limit_event":
            continue
        used, reset = week.get("utilization"), week.get("resetsAt")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 2:
            continue
        if isinstance(reset, bool) or not isinstance(reset, int):
            continue
        try:
            when = datetime.fromtimestamp(reset, UTC)
        except (OverflowError, OSError, ValueError):  # Codex r1: a wild epoch must not cost the whole report
            continue
        if now < when <= now + timedelta(days=8):
            found = (float(used), when)
    return found


def streams(argv: list[str]) -> bool:
    """Does this CLI run print a ``stream-json`` stream (``--output-format stream-json``)?"""
    at = argv.index("--output-format") + 1 if "--output-format" in argv else 0
    return 0 < at < len(argv) and argv[at] == "stream-json"


def _last_line(stdout: str) -> str:
    """A stream's answer is its last line (the ``result`` event, same shape as ``--output-format json``)."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    return lines[-1] if lines else ""


LOGGED_OUT = "Claude ist abgemeldet (claude auth login)."


def logged_out(text: str) -> bool:
    return bool(_LOGIN.search(text))


#: „resets at 10pm (Europe/Berlin)“ — only with a named zone (Berlin or UTC); without one: no time shown
_AT = re.compile(
    r"\bresets?(?: at)?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*\(?\s*"
    r"(europe/berlin|cet|cest|mez|mesz|utc|gmt)\b",
    re.I,
)
#: „try again in 2 hours“ / „in 2h 30m“ / „in 45 minutes“ — the WHOLE duration, nothing after it
_IN = re.compile(
    r"\b(?:try again|resets?) in\s+(?:(\d{1,3})\s*(?:hours?|h)\b)?"
    r"\s*(?:(?:and\s+)?(\d{1,3})\s*(?:minutes?|min|m)\b)?(?!\s*(?:and\s+)?\d)",
    re.I,
)


@dataclass(frozen=True)
class SubState:
    state: str  # "ok" | "limit" | "login" | "unknown"
    seen_at: datetime | None = None
    until: datetime | None = None


def _messages(returncode: int, stdout: str, stderr: str) -> tuple[list[str], bool]:
    """The CLI's own words + whether the run failed (exit code OR a JSON answer marked ``is_error``)."""
    texts = [stderr or ""]
    failed = returncode != 0
    if failed:
        texts.append(stdout or "")
    try:
        parsed = json.loads(stdout) if stdout and stdout.lstrip().startswith("{") else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and parsed.get("is_error") is True:
        failed = True
        texts.append(str(parsed.get("result") or parsed.get("error") or ""))
    return [t[:4000] for t in texts if t], failed


def _reset_time(text: str, now: datetime, tz: Any) -> datetime | None:
    if m := _EPOCH.search(text):
        when = datetime.fromtimestamp(int(m.group(1)), UTC)
        return when if now < when < now + timedelta(days=8) else None
    if (m := _IN.search(text)) and (m.group(1) or m.group(2)):
        return now + timedelta(hours=int(m.group(1) or 0), minutes=int(m.group(2) or 0))
    if m := _AT.search(text):
        zone = UTC if m.group(4).lower() in ("utc", "gmt") else tz
        hour, minute, half = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if half == "pm" and hour < 12:
            hour += 12
        if half == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            return None
        local = now.astimezone(zone)
        when = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when <= local:
            when += timedelta(days=1)
        return when.astimezone(UTC)
    return None


class LimitWatch:
    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        from .reflex.reminders import BERLIN

        self._clock = clock or (lambda: datetime.now(UTC))
        self._tz = BERLIN
        self._lock = threading.Lock()
        self._states: dict[str, SubState] = {p: SubState("unknown") for p in PROVIDERS}
        self._probes: dict[str, object] = {}  # provider → the one run finding out whether its limit is over
        self._generations: dict[str, int] = {p: 0 for p in PROVIDERS}  # +1 with every limit noted
        self._week: dict[str, tuple[float, datetime]] = {}  # provider → (utilization, reset) last reported

    def generation(self, provider: str) -> int:
        """Read right before a run starts and hand it to ``note_cli``: a run that began before the latest
        limit can then never clear it (its success says nothing about the time after the limit)."""
        with self._lock:
            return self._generations.get(provider, 0)

    def note_cli(
        self,
        provider: str,
        returncode: int,
        stdout: str = "",
        stderr: str = "",
        *,
        generation: int | None = None,
        stream: bool = False,
    ) -> None:
        """``stream``: ``stdout`` is a ``stream-json`` run — its weekly report is kept, and only its last line
        (the answer) is read for limit/login words (tool results in the stream may quote anything)."""
        if provider not in PROVIDERS:
            return
        now = self._clock()
        if stream:
            if (week := weekly_usage(stdout, now)) is not None:
                with self._lock:
                    old = self._week.get(provider)
                    # within one week the usage only grows: a run that ends late with an older, lower report
                    # never lowers it; a later reset is a new week (Codex r1)
                    if old is None or week[1] > old[1]:
                        self._week[provider] = week
                    elif week[1] == old[1]:
                        self._week[provider] = (max(week[0], old[0]), old[1])
            stdout = _last_line(stdout)
        texts, failed = _messages(returncode, stdout, stderr)
        limit = next((t for t in texts if _LIMIT.search(t)), None)
        if limit is not None:
            state = SubState("limit", now, _reset_time(limit, now, self._tz))
        elif any(_LOGIN.search(t) for t in texts):
            state = SubState("login", now)
        elif not failed:
            state = SubState("ok", now)
        else:
            return  # some other failure (also an is_error answer): nothing learned about the subscription
        with self._lock:
            if state.state == "limit":
                self._generations[provider] += 1
            elif (
                generation is not None
                and generation != self._generations[provider]
                and self._states[provider].state == "limit"
            ):
                return  # started before the latest limit: its answer must not erase that limit
            self._states[provider] = state

    def paused_until(self, provider: str) -> datetime | None:
        """Until when background runs of ``provider`` wait (None = they may run)."""
        with self._lock:
            current = self._states.get(provider, SubState("unknown"))
        return self._pause_end(current)

    def _pause_end(self, current: SubState) -> datetime | None:
        if current.state != "limit":
            return None
        end = current.until or (current.seen_at + COOLDOWN if current.seen_at else None)
        return end if end is not None and self._clock() < end else None

    def claim(self, provider: str) -> tuple[str, Any]:
        """May a background run of ``provider`` start now? ``("run", None)`` — yes; ``("probe", token)`` — yes
        as the one run that finds out whether the limit is over (hand ``token`` back via ``end_probe``);
        ``("wait", None)`` — another probe is still running; ``("limit", until)`` — paused until then."""
        with self._lock:
            current = self._states.get(provider, SubState("unknown"))
            if current.state != "limit":
                return "run", None
            until = self._pause_end(current)
            if until is not None:
                return "limit", until
            if provider in self._probes:
                return "wait", None
            token = object()
            self._probes[provider] = token
            return "probe", token

    def braked(self, provider: str) -> tuple[float, datetime] | None:
        """(utilization, week reset) while the last weekly report is at or above ``BRAKE`` — Ace's scheduled
        work waits. shortcut: a report is only as fresh as the last streamed run (Noah's own use since then is
        unseen; the next run reports again) — upgrade: a cheap usage probe before each scheduled round."""
        with self._lock:
            week = self._week.get(provider)
        if week is not None and week[0] >= BRAKE and self._clock() < week[1]:
            return week
        return None

    def end_probe(self, provider: str, token: object) -> None:
        """The probe is over (whatever it said) — if it learned nothing, the next run becomes the probe."""
        with self._lock:
            if self._probes.get(provider) is token:
                del self._probes[provider]

    def state(self, provider: str) -> SubState:
        with self._lock:
            current = self._states.get(provider, SubState("unknown"))
        if current.state == "limit" and current.until is not None and self._clock() >= current.until:
            return SubState("unknown", current.seen_at)  # past the reset: unknown until the next run says
        return current

    def summary(self) -> dict[str, dict[str, str | None]]:
        """For the HUD status bar: state + local clock times (``HH:MM``) — no guessing."""
        out: dict[str, dict[str, str | None]] = {}
        for provider in PROVIDERS:
            s = self.state(provider)
            out[provider] = {
                "state": s.state,
                "seen": s.seen_at.astimezone(self._tz).strftime("%H:%M") if s.seen_at else None,
                "until": s.until.astimezone(self._tz).strftime("%H:%M") if s.until else None,
            }
        return out


WATCH = LimitWatch()


_TICKETS = threading.local()  # provider → generation at the start of this thread's ``cli_slot`` run


def note_cli(
    provider: str,
    returncode: int,
    stdout: str = "",
    stderr: str = "",
    *,
    generation: int | None = None,
    stream: bool = False,
) -> None:
    """Best effort — watching the subscription must never break the call that is being watched. Inside
    ``cli_slot`` the run's start generation is known; live paths pass theirs (``WATCH.generation``)."""
    try:
        if generation is None:
            generation = getattr(_TICKETS, provider, None)
        WATCH.note_cli(provider, returncode, stdout or "", stderr or "", generation=generation, stream=stream)
    except Exception:  # noqa: BLE001
        pass


class CliUnavailable(RuntimeError):
    """The CLI may not start now (limit, busy, cancelled) — the message says why, in German."""


_SLOTS = {p: threading.BoundedSemaphore(SLOTS) for p in PROVIDERS}
_POLL_S = 0.5  # how often a waiting run looks again (limit, stop, probe)
_MISSING = object()


def _at_limit(provider: str, until: datetime) -> CliUnavailable:
    from .reflex.reminders import BERLIN

    return CliUnavailable(f"{NAMES[provider]}-Limit — weiter um {until.astimezone(BERLIN):%H:%M}")


def refuse_if_paused(provider: str, watch: LimitWatch | None = None) -> None:
    """``CliUnavailable`` when ``provider`` is at its limit now — e.g. right after a run that just hit it."""
    if (until := (watch or WATCH).paused_until(provider)) is not None:
        raise _at_limit(provider, until)


def claude_path() -> str | None:
    """The real ``claude`` program. npm installs a ``claude.cmd`` shim; through cmd.exe a newline in an
    argument ends the command line (a multi-line ``--system-prompt`` cut off ``--output-format json``,
    2026-10-28) and ``%…%`` expands — the shim's own ``claude.exe`` gets every argument exactly."""
    import shutil

    found = shutil.which("claude")
    if found and found.lower().endswith(".cmd"):
        native = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if native.is_file():
            return str(native)
    # shortcut: without the native exe the shim stays (works for one-line arguments); upgrade: fail closed
    # if Anthropic moves the exe out of the npm package
    return found


def provider_of(exe: str) -> str | None:
    """``claude`` / ``codex`` from the program path; anything else (git, python) is not limited here."""
    stem = Path(exe).stem.lower()
    return stem if stem in PROVIDERS else None


@contextlib.contextmanager
def cli_slot(
    provider: str | None,
    go: Callable[[], bool] = lambda: True,
    *,
    wait_s: float = WAIT_S,
    watch: LimitWatch | None = None,
    slots: dict[str, threading.BoundedSemaphore] | None = None,
) -> Iterator[None]:
    """One of the ``SLOTS`` runs of ``provider`` — or ``CliUnavailable`` (at its limit, still busy after
    ``wait_s``, or ``go()`` False). Limit and ``go()`` are checked again on every wait step AND after the slot
    is taken, so neither a limit noted while waiting nor a stop with a free slot is missed. After a pause only
    the probe starts; the others wait for its report. ``provider`` None: no limit (no subscription CLI).

    Callers report the run (``note_cli``) INSIDE the block, so the probe's answer is known before it ends."""
    if provider is None or provider not in PROVIDERS:
        yield
        return
    watch = watch or WATCH
    semaphore = (slots or _SLOTS)[provider]
    deadline = time.monotonic() + wait_s
    held = False
    token: object | None = None
    ticket = _MISSING
    try:
        while not held:  # 1. a free slot — a limit noted or a stop meanwhile ends the wait at once
            if (until := watch.paused_until(provider)) is not None:
                raise _at_limit(provider, until)
            if not go():
                raise CliUnavailable("Abgebrochen, bevor die CLI frei wurde.")
            left = deadline - time.monotonic()
            if left <= 0:
                raise CliUnavailable(f"{NAMES[provider]} ist gerade ausgelastet — später noch einmal.")
            held = semaphore.acquire(timeout=min(_POLL_S, left))  # never past the deadline
        while True:  # 2. slot taken (maybe at once): limit, stop and probe decided right before the start
            generation = watch.generation(provider)  # before the verdict: errs towards „started earlier“
            verdict, detail = watch.claim(provider)
            if verdict == "probe":
                token = detail
            if verdict == "limit":
                raise _at_limit(provider, detail)
            if not go():
                raise CliUnavailable("Abgebrochen, bevor die CLI startete.")
            if verdict != "wait":
                break
            if time.monotonic() + _POLL_S > deadline:  # the next look would be past the deadline
                raise CliUnavailable(
                    f"{NAMES[provider]}: der Probelauf nach dem Limit läuft noch — später noch einmal."
                )
            time.sleep(_POLL_S)  # another run is finding out whether the limit is over
        ticket = getattr(_TICKETS, provider, None)
        setattr(_TICKETS, provider, generation)
        yield
    finally:
        if ticket is not _MISSING:
            setattr(_TICKETS, provider, ticket)
        if token is not None:
            watch.end_probe(provider, token)
        if held:
            semaphore.release()
