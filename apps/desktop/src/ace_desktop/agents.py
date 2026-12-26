"""Ace's agents (PLAN §8): who does what, and what each one is doing RIGHT NOW.

* Profiles: ``config/agents/<name>.yaml`` (protected) — title, role, where it runs, its tool domains, model
  tier and an honest build status (gebaut / teilweise / geplant). A broken file is shown, never guessed.
* The board measures, never assumes: every background clock is registered with its agent (``watch``); one
  round = one measured run (running since, last end, last error). Background jobs (``pc.do``, a vault run
  started by voice …) report through ``activity``.
* Pause (Noah: „Pausier den Trader“ / button): the agent's clocks skip their rounds until „Setz den Trader
  fort“. A round already running ends normally — said so in the window. Kept in the database (survives a
  restart). „Not-Aus“ stays the emergency brake for everything.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import re
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from ace_kernel.clock import to_wire
from ace_kernel.db import Database
from ace_kernel.redaction import redact_text
from ace_kernel.taint import _known_secrets
from loguru import logger

LOCATIONS = {"desktop": "PC", "core": "Core (bis zum VPS auf dem PC)", "beide": "PC + Core"}
MODELS = {
    "keins": "ohne KI (Regeln im Code)",
    "reflex": "Sofort-Erkennung, ohne KI",
    "voice_brain": "Sprach-Gehirn (Groq → Gemini → Claude-Abo)",
    "public_worker": "Gratis-Modelle, nur öffentliche Inhalte",
    "abo_worker": "Claude-Abo",
    "reviewer": "Codex (ChatGPT-Abo)",
}
STATUSES = {"gebaut", "teilweise", "geplant"}
_NAME = re.compile(r"^[a-z][a-z_]{1,30}$")
DETAIL_MAX = 500  # the HUD list item limit (renderer schema) — live state comes first
PAUSED_WAIT_S = 3.0
MAX_ACTIONS = 20  # the HUD window's action limit (renderer schema)
#: a clock round whose task was cancelled: its worker thread may still finish — never "bereit" (38.04)
CANCELLED_TEXT = "Runde abgebrochen — ein Teil kann im Hintergrund noch zu Ende laufen"
#: (board, agent, cancel generation at start) of the work running in THIS context — threads started with
#: ``asyncio.to_thread`` inherit it, so a clock's worker sees an abort meant for its agent (``should_stop``)
_RUN: contextvars.ContextVar[tuple[Any, str, int] | None] = contextvars.ContextVar(
    "ace_agent_run", default=None
)  # a paused clock idles this long per skipped round (never a busy loop)

_PATHS = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|/(?:home|root|Users|opt|var|tmp|mnt|srv|etc)/)[^\r\n]*")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_pause (
    agent TEXT PRIMARY KEY,
    since TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Profile:
    name: str
    title: str
    role: str
    location: str
    domains: tuple[str, ...]
    model: str
    status: str
    capabilities: tuple[str, ...] = ()
    budget: str = ""
    note: str = ""
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class BrokenProfile:
    file: str
    reason: str


def _text(value: Any, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ValueError("Text fehlt oder ist zu lang")
    return " ".join(value.split())


def _words(value: Any, what: str, max_len: int = 40, lower: bool = True) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{what} muss eine Liste kurzer Texte sein")
    words = tuple(
        " ".join(v.split()) for v in value
    )  # normalised FIRST: "   " is empty, never a word (38.10)
    if not all(0 < len(w) <= max_len for w in words):
        raise ValueError(f"{what} muss eine Liste kurzer Texte sein")
    return tuple(w.lower() for w in words) if lower else words


def _choice(raw: dict[str, Any], key: str, allowed: Any) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or value not in allowed:  # a list/dict never reaches the membership test
        raise ValueError(f"{key}: eins von {', '.join(sorted(allowed))}")
    return value


def parse_profile(raw: Any, stem: str) -> Profile:
    if not isinstance(raw, dict):
        raise ValueError("kein YAML-Objekt")
    unknown = set(raw) - {
        "name",
        "title",
        "role",
        "location",
        "domains",
        "model",
        "status",
        "capabilities",
        "budget",
        "note",
        "aliases",
    }
    if unknown:
        raise ValueError(f"unbekannte Felder: {', '.join(sorted(map(str, unknown)))}")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME.match(name) or name != stem:
        raise ValueError("name muss dem Dateinamen entsprechen")
    location = _choice(raw, "location", LOCATIONS)
    model = _choice(raw, "model", MODELS)
    status = _choice(raw, "status", STATUSES)
    capabilities = _words(raw.get("capabilities"), "capabilities", max_len=120, lower=False)
    if not capabilities:
        raise ValueError("capabilities: mindestens eine Fähigkeit (PLAN §8)")
    return Profile(
        name=name,
        title=_text(raw.get("title"), 40),
        role=_text(raw.get("role"), 300),
        location=location,
        domains=_words(raw.get("domains"), "domains"),
        model=model,
        status=status,
        capabilities=capabilities,
        budget=_text(raw.get("budget"), 300),
        note=_text(raw["note"], 300) if raw.get("note") is not None else "",
        aliases=_words(raw.get("aliases"), "aliases"),
    )


def load_profiles(folder: Path) -> tuple[list[Profile], list[BrokenProfile]]:
    """Every ``*.yaml`` in the folder; a broken one is reported (shown in the window), never half-used."""
    good: list[Profile] = []
    broken: list[BrokenProfile] = []
    if not folder.is_dir():
        return good, broken
    for path in sorted(folder.glob("*.yaml")):
        # the reason is OUR sentence, never the file's text or a path (a YAML error quotes the line; 38.08)
        try:
            good.append(parse_profile(yaml.safe_load(path.read_text("utf-8")), path.stem))
        except OSError:
            broken.append(BrokenProfile(path.name, "Datei nicht lesbar"))
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            where = f" (Zeile {mark.line + 1})" if mark is not None else ""
            broken.append(BrokenProfile(path.name, f"kein gültiges YAML{where}"))
        except ValueError as exc:
            broken.append(BrokenProfile(path.name, redact_text(str(exc), _known_secrets())[:200]))
    return good, broken


@dataclass
class Track:
    """One measured worker of an agent: a clock or a background job."""

    agent: str
    label: str
    running_since: datetime | None = None
    last_end: datetime | None = None
    last_error: str | None = None
    rounds: int = 0
    active: int = 0  # background jobs of this label running now
    inflight: int = 0  # clock rounds of this label running now (overlapping rounds each count; 38.05)
    services: int = 0  # live service tasks behind this clock (two launches of one label each count; r1)
    ended: str | None = None  # why the LAST of its service tasks stopped — a round never clears it (r1)
    clock: bool = False  # a timed clock (pausable) — else a job started on demand (not paused)
    cancellable: bool = True  # its work checks should_stop(); short rounds that do not just end by themselves


class AgentBoard:
    def __init__(self, db: Database, *, clock: Callable[[], datetime] | None = None) -> None:
        self._db = db
        self._db.script(_SCHEMA)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._tracks: dict[tuple[str, str], Track] = {}
        #: grows with every change (round start/end, job, pause) — the live HUD window republishes on it
        self.version = 0
        #: M9d: Ace is about to restart — no new background job starts (``close_if_idle``)
        self.closing = False
        #: per agent: bumped by „Abbrechen“ — work that started before the bump stops at its next check
        self._cancel_gen: dict[str, int] = {}
        #: per agent: why it cannot work right now (vault missing, CLI logged out …) or None — PLAN 1.119
        self.unconnected: dict[str, Callable[[], str | None]] = {}

    # --- pause -----------------------------------------------------------------------------------------

    def paused(self, agent: str) -> datetime | None:
        rows = self._db.query("SELECT since FROM agent_pause WHERE agent=?", (agent,))
        return datetime.fromisoformat(rows[0]["since"].replace("Z", "+00:00")) if rows else None

    def pause(self, agent: str) -> bool:
        """True = paused now; False = it already was. Under the board lock: a round is admitted either
        before (then it shows as running) or after the pause (then it skips) — never in between (38.03)."""
        with self._lock:
            with self._db.transaction() as conn:
                done = conn.execute(
                    "INSERT OR IGNORE INTO agent_pause (agent, since) VALUES (?, ?)",
                    (agent, to_wire(self._clock())),
                )
                changed = done.rowcount > 0
            self.version += 1
        return changed

    def resume(self, agent: str) -> bool:
        with self._lock:
            with self._db.transaction() as conn:
                changed = conn.execute("DELETE FROM agent_pause WHERE agent=?", (agent,)).rowcount > 0
            self.version += 1
        return changed

    def _bump(self) -> None:
        with self._lock:
            self.version += 1

    # --- measuring -------------------------------------------------------------------------------------

    def _track(self, agent: str, label: str, *, clock: bool, cancellable: bool = True) -> Track:
        key = (agent, label)
        with self._lock:
            if key not in self._tracks:
                self._tracks[key] = Track(agent, label, clock=clock, cancellable=cancellable)
            self.version += 1
            return self._tracks[key]

    def _admit(self, track: Track) -> int | None:
        """One clock round starts — unless the agent is paused (None). The pause check, the start and the
        cancel generation it runs under are ONE step under the lock (38.02, 38.03)."""
        with self._lock:
            if self.paused(track.agent) is not None:
                return None
            track.inflight += 1
            if track.running_since is None:
                track.running_since = self._clock()
            self.version += 1
            return self._cancel_gen.get(track.agent, 0)

    def _end(self, track: Track, error: BaseException | None, *, cancelled: bool = False) -> None:
        with self._lock:
            track.inflight = max(0, track.inflight - 1)
            if track.inflight == 0:
                track.running_since = None
            track.last_end = self._clock()
            track.rounds += 1
            if error is not None:
                track.last_error = _error_text(error)
            else:
                track.last_error = CANCELLED_TEXT if cancelled else None
            self.version += 1

    def service_ended(self, agent: str, label: str, error: BaseException | None) -> None:
        """The clock's service task itself ended (crash or stop): it is no clock any more — the window
        never keeps saying „bereit“ for it (38.06)."""
        with self._lock:
            track = self._tracks.get((agent, label))
            if track is None or track.services <= 0:
                return
            track.services -= 1
            if track.services > 0:
                return  # another task of this clock still runs
            track.clock = False
            reason = f" — {_error_text(error)}" if error is not None else ""
            track.ended = f"Zeitgeber beendet{reason}"
            track.last_end = self._clock()
            self.version += 1

    def generation(self, agent: str) -> int:
        with self._lock:
            return self._cancel_gen.get(agent, 0)

    def stop_requested(self, agent: str, generation: int) -> bool:
        with self._lock:
            return self._cancel_gen.get(agent, 0) > generation

    def cancel(self, agent: str) -> list[str]:
        """Abort what this agent is doing NOW (PLAN §8 „Abbruch per Klick/Stimme“): every round/job that
        started before stops at its next stop check — the same checks the kill switch uses, so half-done
        work takes the same safe paths (reconciliation, nothing sent twice). The clocks themselves keep
        running; the next round starts fresh. Returns the labels that were running ([] = nothing to abort)."""
        with self._lock:  # what runs and the bump in ONE step: a run started after it is never hit (38.02)
            running = [
                t.label
                for t in self._tracks.values()
                if t.agent == agent and t.running_since is not None and t.cancellable
            ]
            if running:
                self._cancel_gen[agent] = self._cancel_gen.get(agent, 0) + 1
                self.version += 1
        return running

    def has_clock(self, agent: str) -> bool:
        return any(t.clock for t in self.tracks(agent))

    def watch(self, agent: str, label: str, service: Any, *, cancellable: bool = True) -> Any:
        """Measures each round of a clock (its ``round`` or ``tick``) and lets a paused agent skip it.
        ``cancellable=False``: its rounds never look at should_stop() (a few seconds, then done) — the window
        then offers no „Abbrechen“ for them, so the button never claims more than it does."""
        name = "round" if hasattr(service, "round") else "tick" if hasattr(service, "tick") else None
        if name is None:  # nothing to measure: never listed as a clock that is „bereit“ (38.06)
            logger.warning(f"Zeitgeber {agent}/{label} hat weder round noch tick — nicht gemessen")
            return service
        track = self._track(agent, label, clock=True, cancellable=cancellable)
        with self._lock:
            track.services += 1
            track.clock = True
            track.ended = None
        original = getattr(service, name)
        skipped: Any = 0 if name == "tick" else False

        async def measured(*args: Any, **kwargs: Any) -> Any:
            generation = self._admit(track)
            if generation is None:
                await asyncio.sleep(PAUSED_WAIT_S)
                return skipped
            run = _RUN.set((self, agent, generation))
            try:
                result = await original(*args, **kwargs)
            except asyncio.CancelledError:
                # shortcut: a round's task is cancelled only when Ace shuts its services down (voice server
                # stop) — its worker thread cannot be measured past that; the round is shown as cancelled,
                # never „bereit“ (38.04). Upgrade: hand threads a stop handle if rounds get cancelled live
                self._end(track, None, cancelled=True)
                raise
            except BaseException as exc:
                self._end(track, exc)
                raise
            finally:
                _RUN.reset(run)
            self._end(track, None)
            return result

        setattr(service, name, measured)
        return service

    @contextlib.contextmanager
    def activity(self, agent: str, label: str) -> Iterator[None]:
        """A background job of an agent (``pc.do``, a vault run by voice …) — counted while it runs."""
        track = self._track(agent, label, clock=False)
        with self._lock:
            if self.closing:  # Ace restarts in a moment: never start what the restart would cut off
                raise RuntimeError("Ace startet gerade neu — bitte gleich noch einmal.")
            track.active += 1
            if track.running_since is None:
                track.running_since = self._clock()
            self.version += 1
            generation = self._cancel_gen.get(agent, 0)  # with the start, under the lock (38.02)
        error: BaseException | None = None
        run = _RUN.set((self, agent, generation))
        try:
            yield
        except BaseException as exc:
            error = exc
            raise
        finally:
            _RUN.reset(run)
            with self._lock:
                track.active -= 1
                if track.active == 0:
                    track.running_since = None
                track.last_end = self._clock()
                track.rounds += 1
                track.last_error = _error_text(error) if error is not None else None
                self.version += 1

    def close_if_idle(self) -> bool:
        """M9d restart gate: True = no background job (``activity``) runs and none can start any more until
        ``reopen``; False = one runs. The short clock rounds end cleanly with the shutdown anyway."""
        with self._lock:
            if any(t.active for t in self._tracks.values()):
                return False
            self.closing = True
            return True

    def reopen(self) -> None:
        with self._lock:
            self.closing = False

    def tracks(self, agent: str) -> list[Track]:
        with self._lock:
            return [
                Track(
                    t.agent,
                    t.label,
                    t.running_since,
                    t.last_end,
                    t.last_error,
                    t.rounds,
                    t.active,
                    t.inflight,
                    t.services,
                    t.ended,
                    t.clock,
                    t.cancellable,
                )
                for t in self._tracks.values()
                if t.agent == agent
            ]


def _error_text(error: BaseException) -> str:
    """Readable and short; token shapes masked (an exception may carry a URL with a key)."""
    # configured secrets too, then paths, before the cut (38.09)
    message = _PATHS.sub("<Pfad>", redact_text(str(error), _known_secrets()))[:120]
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


_FILLER = {
    "den",
    "die",
    "das",
    "dem",
    "der",
    "meinen",
    "meine",
    "mein",
    "bitte",
    "mal",
    "jetzt",
    "doch",
    "ace",
}
_SUFFIX = {"agent", "agenten"}


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-zäöüß ]", " ", text.lower().replace("-", " ").replace("_", " ")).split())


def find_agent(profiles: list[Profile], words: str) -> Profile | None:
    """„den Trader“, „Brain-Keeper“, „den Trader-Agenten“ → that profile. The WHOLE phrase must name one
    agent (only articles/„bitte“ around it) — „Spotify und den Trader“ or „die Nachrichten auf Spotify“ name
    something else too and are left to the other reflexes / the brain (Codex)."""
    tokens = _norm(words).split()
    while tokens and tokens[0] in _FILLER:
        tokens.pop(0)
    while tokens and (tokens[-1] in _FILLER or tokens[-1] in _SUFFIX):
        tokens.pop()
    phrase = " ".join(tokens)
    if not phrase:
        return None
    hits = [p for p in profiles if phrase in {_norm(n) for n in (p.name, p.title, *p.aliases)}]
    return hits[0] if len(hits) == 1 else None


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _clock_text(when: datetime | None) -> str:
    from .reflex.reminders import BERLIN

    return when.astimezone(BERLIN).strftime("%H:%M") if when else ""


def agents_window(profiles: list[Profile], broken: list[BrokenProfile], board: AgentBoard) -> dict[str, Any]:
    """HUD app „Agenten“ (PLAN §8/§11): every line is a profile or a measurement — nothing invented."""
    items: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = [{"id": "refresh", "label_de": "Aktualisieren"}]
    pauses: list[dict[str, Any]] = []  # after every „Abbrechen“: the urgent buttons first (38.11)
    for profile in profiles:
        tracks = board.tracks(profile.name)
        paused = board.paused(profile.name)
        running = [t for t in tracks if t.running_since is not None]
        failed = [t for t in tracks if t.last_error or t.ended]
        parts: list[str] = []
        missing = board.unconnected.get(profile.name, lambda: None)()
        if profile.status == "geplant":
            chip, tone = "geplant", "neutral"
            parts.append(profile.note or "noch nicht gebaut")
        elif missing:
            chip, tone = "nicht verbunden", "warn"
            parts.append(missing)
        elif paused is not None:
            chip, tone = "pausiert", "warn"
            parts.append(f"pausiert seit {_clock_text(paused)}")
            if running:
                parts.append("läuft gerade zu Ende: " + ", ".join(t.label for t in running))
        elif running:
            chip, tone = "arbeitet", "ok"
            parts.append(
                "arbeitet: " + ", ".join(f"{t.label} seit {_clock_text(t.running_since)}" for t in running)
            )
        elif failed:
            chip, tone = "Fehler", "error"
        elif any(t.clock for t in tracks):
            chip, tone = "bereit", "ok"
        else:
            chip, tone = "auf Zuruf", "neutral"
            parts.append("kein Zeitgeber aktiv — arbeitet auf Zuruf oder ist nicht eingerichtet")
        for t in failed:
            parts.append(f"{t.label}: {t.ended or 'zuletzt Fehler'} um {_clock_text(t.last_end)}")
            if t.last_error:
                parts.append(f"{t.label}: {t.last_error}")
        done = [
            t for t in tracks if t.last_end and not t.last_error and not t.ended and t.running_since is None
        ]
        if done:
            parts.append("zuletzt " + ", ".join(f"{t.label} {_clock_text(t.last_end)}" for t in done))
        parts.append("kann: " + ", ".join(profile.capabilities))
        parts.append(f"Budget: {profile.budget}")
        parts.append(f"{MODELS[profile.model]} · {LOCATIONS[profile.location]}")
        if profile.note and profile.status != "geplant":
            parts.append(profile.note)
        if any(t.clock for t in tracks):
            parts.append("Pausieren hält nur die Zeitgeber an; Aufträge auf Zuruf laufen weiter")
        items.append(
            {
                "id": f"agent-{profile.name}",
                "title": f"{profile.title} — {profile.role}"[:200],
                "detail": _clip(" · ".join(p for p in parts if p), DETAIL_MAX),
                "chip": {"label": chip, "tone": tone},
            }
        )
        if any(t.cancellable for t in running) and profile.status != "geplant":
            actions.append({"id": f"agents_cancel:{profile.name}", "label_de": f"Abbrechen: {profile.title}"})
        if profile.status != "geplant" and any(t.clock for t in tracks):
            if paused is None:
                pauses.append(
                    {"id": f"agents_pause:{profile.name}", "label_de": f"Pausieren: {profile.title}"}
                )
            else:
                pauses.append(
                    {"id": f"agents_resume:{profile.name}", "label_de": f"Fortsetzen: {profile.title}"}
                )
    actions += pauses
    if len(actions) > MAX_ACTIONS:
        # never silently: every button that does not fit becomes a clickable entry of its own — the click
        # runs the same action (the hub issues an entry's action like a button; 38.11)
        cut = actions[MAX_ACTIONS:]
        actions = actions[:MAX_ACTIONS]
        items[:0] = [
            {
                "id": f"agents-more-{a['id']}"[:128],
                "title": a["label_de"],
                "detail": "Knopf — passte nicht mehr in die Leiste; ein Klick hier wirkt genauso",
                "action": a["id"],
                "chip": {"label": "Knopf", "tone": "neutral"},
            }
            for a in cut
        ]
    for bad in broken:
        items.append(
            {
                "id": f"agent-broken-{bad.file}"[:120],
                "title": f"Profil {bad.file} ist ungültig",
                "detail": bad.reason,
                "chip": {"label": "Fehler", "tone": "error"},
            }
        )
    return {
        "id": "app-agents",
        "type": "list",
        "title": "Agenten",
        "workspace": "system",
        "monitor": "os",
        "data": {"items": items, "empty_text": "Keine Agenten-Profile in config/agents/."},
        "actions": actions,
    }


def warn_broken(broken: list[BrokenProfile]) -> None:
    for bad in broken:
        logger.warning(f"Agenten-Profil {bad.file} ungültig: {bad.reason}")


_CURRENT: AgentBoard | None = None


def use_board(board: AgentBoard | None) -> None:
    """The running voice server's board — tools in worker threads report their background jobs to it."""
    global _CURRENT
    _CURRENT = board


def cancel_running(agent: str) -> list[str]:
    """Abort what ``agent`` does right now on the running board (Noah's plain „Stopp“); [] without one."""
    board = _CURRENT
    return board.cancel(agent) if board is not None else []


def close_if_idle() -> bool:
    """The running board's restart gate (``AgentBoard.close_if_idle``); no board = nothing to cut off."""
    board = _CURRENT
    return board.close_if_idle() if board is not None else True


def reopen() -> None:
    board = _CURRENT
    if board is not None:
        board.reopen()


@contextlib.contextmanager
def activity(agent: str, label: str) -> Iterator[None]:
    """``with activity("operator", "Auftrag am Bildschirm"):`` — counted on the board, a no-op without one."""
    board = _CURRENT
    if board is None:
        yield
        return
    with board.activity(agent, label):
        yield


def should_stop() -> bool:
    """True when Noah aborted the agent whose round/job runs in this context (``agents.cancel``). Every
    long worker ORs it into its kill-switch check; outside a measured run it is always False."""
    run = _RUN.get()
    return run is not None and run[0].stop_requested(run[1], run[2])


def traced(agent: str, label: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """A thread target that shows up on the board while it runs."""

    def run(*args: Any, **kwargs: Any) -> Any:
        with activity(agent, label):
            return fn(*args, **kwargs)

    return run
