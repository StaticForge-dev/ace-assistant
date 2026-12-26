"""Local voice server (PLAN §9): SmallWebRTC signaling on ``http://127.0.0.1:8766`` + one Pipecat pipeline
per connection.

    browser mic (AEC/NS/AGC) ─WebRTC→ WakeGate → Silero VAD → Whisper (local) → AceBrain → AceTTS
                                                                         → LatencyTracker ─WebRTC→ speaker

Security: binds to 127.0.0.1 only (the PC opens no port to the network, PLAN §4). Every request must name
exactly that host (``Host`` header — a DNS-rebinding page never gets an answer). ``/api/*`` need the session
token; it lives only in ``data/hud_token`` (Noah's account alone) and is read by the Electron main process.
No page ever carries it (Codex M8: the old browser test page handed it to any local client).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from loguru import logger

from .. import assistant, keys
from ..agents import close_if_idle, reopen
from ..hud import inbox
from ..hud.approvals import HudApprovals
from ..hud.apps import HudApps
from ..hud.hub import HudHub
from ..hud.token import clear_token, write_token
from ..paths import data_dir, local_paths, repo_root
from ..tools.places import last_prompt
from . import assets, brain_tools
from .brain import AceBrain, VoiceLLM, VoiceState, load_soul
from .claude_brain import ClaudeSession
from .gate import WakeGate
from .heard import HeardLog
from .latency import LatencyTracker
from .micprobe import MicProbe
from .spend import SpendGuard
from .stt import AceSTTService
from .tts import AceTTSService, close_elevenlabs, premium_voice, warm_voice
from .wakephrase import PhraseSpotter, silero_speech_prob, whisper_transcriber
from .wakeword import WakeWordDetector
from .wishes import WishKeeper

HOST = "127.0.0.1"
PORT = 8766
HUD_VOICE_TYPES = frozenset({"transcript", "say", "answer"})
VAD_START_SECS = 0.3
VAD_STOP_SECS = 0.2
HOTKEY_STOP_REASON = "Not-Aus-Taste"
MAX_HUD_JOBS = 16  # HUD messages in flight; a burst beyond that is dropped, never queued without end
#: M9d: ``cli_serve`` ends with this code to be started again by start-ace.cmd's loop (ACE_RESTARTABLE)
RESTART_EXIT = 75
RESTART_POLL_S = 10.0
RESTART_SAY_S = 8.0
ANNOUNCE_WAIT_S = 120.0
ANNOUNCE_POLL_S = 0.25
#: Codex 28.05: a crashed pipeline is dropped and the HUD connects again — but only this often per window,
#: so a pipeline that dies at once never loads the models every 5 s for ever
MAX_CRASHES = 3
CRASH_WINDOW_S = 600.0


def _graceful_exit() -> None:
    raise web.GracefulExit()  # run on the loop: ends run_app like Strg+C, every on_shutdown hook runs


def _abo_search(router: Any, killswitch: Any) -> Any:
    """Noah 24.11. „nur mein Abo“: ``web.search`` over the subscription CLI (WebSearch + WebFetch only, no
    MCP, no session) — the same guarded child process as the orders (``projects._argv``/``Researcher``).
    Codex 15.11: the Not-Aus ends a running search with its process tree (it ran on for up to 90 s), and an
    answer that arrives after it is never spoken."""

    def search(system: str, question: str) -> str:
        from ..brain_keeper import BrainError, Researcher
        from ..limits import claude_path
        from ..projects import ProjectError, _argv, _result
        from ..tools.web import WebError

        exe = claude_path()
        if exe is None:
            raise WebError("Für die Web-Suche fehlt die claude-CLI.")
        argv = _argv(exe, web=True, system=system)
        argv[argv.index("--max-turns") + 1] = "8"  # a few searches, never an order's 30 turns
        try:
            go = lambda: not killswitch.is_set()  # noqa: E731
            out = Researcher(router=router, timeout_s=90).run_cli(argv, question, go)
            killswitch.ensure_allowed()  # a stop in the last moment: the answer is not spoken
            return _result(out)
        except (BrainError, ProjectError) as exc:
            if killswitch.is_set():
                raise WebError("Not-Aus — die Web-Suche ist abgebrochen.") from None
            raise WebError(f"Die Web-Suche über dein Abo ging gerade nicht: {exc}") from None

    return search


def _api_allowed(router: Any) -> bool:
    """Is the paid Claude API cleared for Noah's sentences on this PC (``providers.yaml``)? Unclear = no."""
    try:
        return bool(router is not None and router.allowed("anthropic_api_desktop", "personal"))
    except Exception:  # noqa: BLE001
        return False


class VoiceServer:
    def __init__(self, *, host: str = HOST, port: int = PORT, start_awake: bool = False) -> None:
        self.host, self.port = host, port
        self.origin = f"http://{host}:{port}"
        self.token = secrets.token_urlsafe(32)
        self._start_awake = start_awake
        self.hud = HudHub()
        self.kernel = assistant.build_desktop_kernel(
            desktop_tools=True, hud=self.hud, ask_noah=lambda tool, args, ctx: self.ask_noah(tool, args, ctx)
        )
        self.approvals = HudApprovals(self.kernel, self.hud)
        self._hud_jobs: set[asyncio.Task[Any]] = set()
        self.apps = HudApps(self.kernel, self.hud)
        self.kernel.killswitch.register("hud-system", lambda: self.apps.show_from_thread("system"))
        from ..tools import telegram as telegram_tools

        self.telegram_link = telegram_tools.TelegramLink()
        self.core_link: Any = None  # link_client.LinkClient once enrolled at a core (core_link.build)
        # everything Ace says by himself, remembered across restarts — the brain sees it (voice/said.py)
        from ace_kernel.db import Database

        from .said import SaidLog

        self.said = SaidLog(Database(data_dir() / "desktop.db"))
        # memory by meaning (PLAN §14 sqlite-vec): the model loads in _warm_brain, until then the newest facts
        self.memory_search: Any = None
        self.vault_search: Any = None
        try:
            from ..vault_search import VaultSearch

            brain = local_paths().get("brain")
            if brain is not None and brain.is_dir():
                self.vault_search = VaultSearch(brain, data_dir() / "vault_vec.db")
                self.vault_search.on_hits = self._brain_focus
                from .. import vault_search

                vault_search.ACTIVE = self.vault_search  # M10b: the work tools (videos) read it too
        except Exception as exc:  # noqa: BLE001 — without the Brain index Ace still answers
            logger.warning(f"Brain-Suche aus: {type(exc).__name__}: {exc}")
        try:
            from ..memory_search import MemorySearch

            self.memory_search = MemorySearch(self.kernel.memory, data_dir() / "memory_vec.db")
        except Exception as exc:  # noqa: BLE001 — without the index the brain still gets the newest facts
            logger.warning(f"Gedächtnis-Suche nicht verfügbar: {type(exc).__name__}: {exc}")
        telegram_tools.register(self.kernel.registry, self.telegram_link, keys.secret_values)
        self._agents_setup()
        config = repo_root() / "config"
        soul = load_soul(config)
        self._claude = ClaudeSession(soul)
        spend = SpendGuard(config / "budget.yaml", data_dir() / "spend.json")
        self._telegram_bot: Any = None
        self._services_started = False
        self._llm = VoiceLLM(
            self.kernel.router,
            keys.get,
            soul,
            claude=self._claude,
            spend=spend,
            context=self._brain_facts,
            claude_api=_api_allowed(self.kernel.router),
        )
        self._session: tuple[Any, asyncio.Task[None], WakeGate] | None = None
        #: one session change at a time — two offers at once left an orphan pipeline listening (Codex M8)
        self._session_lock = asyncio.Lock()
        self._crashes: list[float] = []  # monotonic times of recent pipeline crashes (28.05)
        self.state = VoiceState()
        from ..tools import web as web_tools

        web_tools.register(
            self.kernel.registry, killswitch=self.kernel.killswitch, key=keys.get, spend=spend,
            private=lambda: self.state.private, router=self.kernel.router,
            abo=_abo_search(self.kernel.router, self.kernel.killswitch),
        )  # fmt: skip
        from .. import vision

        vision.API_FALLBACK = vision.ApiVision(
            key=keys.get, spend=spend, router=self.kernel.router, private=lambda: self.state.private
        )
        self._brain: AceBrain | None = None

    def _agents_setup(self) -> None:
        """HUD app „Agenten“ (PLAN §8): profiles from config/agents/, the live board, pause by voice/click."""
        from ace_kernel.db import Database

        from ..agents import AgentBoard, load_profiles, use_board, warn_broken
        from ..tools import agents as agent_tools

        self.agent_board = AgentBoard(Database(data_dir() / "desktop.db"))
        use_board(self.agent_board)
        profiles, broken = load_profiles(repo_root() / "config" / "agents")
        warn_broken(broken)
        self._agent_profiles, self._agent_broken = profiles, broken
        agent_tools.register(self.kernel, self.hud, self.agent_board, profiles, broken)
        agent_tools.register_reports(self.kernel, self.hud, self.apps)
        from ..tools import ace_windows

        ace_windows.register(self.kernel.registry, self.apps)
        from ..routines import Recorder, RoutineStore
        from ..tools import routines as routine_tools

        self.routines, self.recorder = RoutineStore(Database(data_dir() / "desktop.db")), Recorder()
        self.recorder.wrap(self.kernel.executor)
        from .. import action_log

        self.actions = action_log.ActionLog(data_dir() / "actions.jsonl")
        registry = self.kernel.registry

        def sensitive(name: str) -> bool:
            spec = registry.get(name)
            return spec is None or spec.data_class_out == "sensitive"

        self.actions.wrap(self.kernel.executor, sensitive)
        action_log.use(self.actions)
        from .. import self_repair

        self.repairs = self_repair.RepairWatch(self.actions)
        self_repair.use(self.repairs)
        self.restart_requested = False
        self._restart_pending = False
        self_repair.use_restart(self.restart_soon)

        def watch_repairs() -> None:
            while True:
                time.sleep(120)
                if self.kernel.killswitch.is_set():
                    continue
                try:
                    if said := self.repairs.check():
                        self._notify_from_thread(said)
                except Exception as exc:  # noqa: BLE001 — the watch must never take Ace down
                    logger.warning(f"Reparatur-Wächter: {type(exc).__name__}")

        threading.Thread(target=watch_repairs, name="repair-watch", daemon=True).start()
        routine_tools.register(self.kernel, self.hud, self.routines, self.recorder, self.apps.describe)
        self.apps.use_routines(self.routines, self.recorder, self.approvals.offer)
        from ..projects import ProjectDesk, ProjectStore, Worker
        from ..tools import projects as project_tools

        self._loop: asyncio.AbstractEventLoop | None = None
        brain_names, to_brain = assistant.order_brain()
        self.projects = ProjectDesk(
            ProjectStore(Database(data_dir() / "desktop.db")),
            Worker(
                router=self.kernel.router,
                brain_names=brain_names,
                abilities=assistant.order_abilities(repo_root() / "config"),
            ),
            data_dir() / "projects",
            killswitch=self.kernel.killswitch,
            audit=self.kernel.audit,
            on_done=self._notify_from_thread,
            to_brain=to_brain,
        )
        project_tools.register(self.kernel, self.hud, self.projects, self._notify_from_thread)
        self.apps.use_projects(self.projects)
        self.apps.use_agents(self.agent_board, profiles, broken)

    def _brain_facts(self, text: str = "") -> str:
        """Memory + Ace's true state for every brain answer (voice/context.py, live test 2026-10-13)."""
        from .context import brain_context

        facts = brain_context(
            self.kernel.memory,
            telegram_paired=self._telegram_paired,
            projects=getattr(self, "projects", None),
            stopped=self.kernel.killswitch.is_set,
            said=self.said,
            query=text,
            search=self.memory_search,
            vault=self.vault_search,
            draft=last_prompt(),
            lessons=self._lessons,
        )
        actions = getattr(self, "actions", None)  # M9a: what Ace really did — the brain claims nothing else
        done = actions.facts(question=text) if actions is not None else ""
        return "\n\n".join(p for p in (facts, done) if p)

    def _brain_focus(self, rels: list[str]) -> None:
        """HUD galaxy: the notes Ace reads right now light up and send signals (ids only, never names)."""
        from ..brain_graph import node_id

        if self.hud.connected:  # post, not publish: never waits, also from the event-loop thread (Codex)
            self.hud.post({"kind": "brain.focus", "payload": {"ids": [node_id(r) for r in rels[:8]]}})

    @staticmethod
    def _lessons() -> str:
        """M10d: the newest Fehler-Analyse's fix for the next work (vault_search.lesson_lines)."""
        from datetime import datetime

        from ..reflex.reminders import BERLIN
        from ..vault_search import lesson_lines

        vault = local_paths().get("vault")
        return lesson_lines(vault / "wiki" / "sources" if vault else None, datetime.now(BERLIN).date())

    def _warm_api(self) -> None:
        try:
            if self._llm is not None:
                self._llm.warm_up()
        except Exception as exc:  # noqa: BLE001 — the first answer then loads it, as before
            logger.warning(f"Claude-API nicht vorgeladen: {type(exc).__name__}")

    def _load_memory_search(self) -> None:
        try:
            if self.memory_search is not None:
                self.memory_search.load(assets.models_dir() / "sentences")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Gedächtnis-Suche nicht geladen: {type(exc).__name__}: {exc}")
        try:
            if self.vault_search is not None:
                started = time.monotonic()
                if self.vault_search.load(assets.models_dir() / "sentences"):
                    logger.info(f"Brain-Suche bereit ({time.monotonic() - started:.0f} s)")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Brain-Suche nicht geladen: {type(exc).__name__}: {exc}")

    def _telegram_paired(self) -> bool | None:
        if not self._services_started:
            return None  # not known yet — say nothing rather than something wrong
        bot = self._telegram_bot
        return False if bot is None else bot.owner is not None

    async def _agents_live(self) -> None:
        """The „Agenten“ window is live (PLAN §8): on every board change (at most once a second) a quiet
        ``window.update`` — the HUD applies it only to an OPEN window, in place, without focusing it."""
        from ..agents import agents_window

        seen: dict[str, int] = {}
        live: dict[str, Any] = {
            "agents": (
                lambda: self.agent_board.version,
                lambda: agents_window(self._agent_profiles, self._agent_broken, self.agent_board),
            ),
            # „Live-Aktivität“ follows the audit log
            "activity": (self.kernel.audit.last_index, lambda: self.apps.build("activity")),
            # an open „System“ window shows the Not-Aus and its button the moment it changes
            "system": (self.kernel.killswitch.is_set, lambda: self.apps.build("system")),
        }
        last_status: dict[str, Any] | None = None
        hud_generation = -1
        while True:
            await asyncio.sleep(1.0)
            if not self.hud.connected:
                continue
            if self.hud.generation != hud_generation:  # a (re)connected HUD gets the status again
                hud_generation, last_status = self.hud.generation, None
            try:  # status bar: jobs + subscriptions (PLAN §11), sent when something changed
                status = await asyncio.to_thread(self._status_bar)
                if status != last_status and await self.hud.broadcast({"kind": "status", "payload": status}):
                    last_status = status
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Statusleiste nicht aktualisiert: {exc}")
            for name, (version_of, build) in live.items():
                try:
                    version = await asyncio.to_thread(version_of)
                    if seen.get(name) == version:
                        continue
                    window = await asyncio.to_thread(build)
                    if await self.hud.broadcast({"kind": "window.update", "payload": window}):
                        seen[name] = version  # only once delivered — a failed push is retried next second
                except Exception as exc:  # noqa: BLE001 — a live refresh never takes the server down
                    logger.warning(f"Live-Fenster {name} nicht aktualisiert: {exc}")

    def _status_bar(self) -> dict[str, Any]:
        """Counted, never guessed: queue jobs by state + running board work; what the CLIs last said."""
        from ..limits import WATCH
        from ..watchdog import budget_status

        queue = self.kernel.queue
        board_running = sum(
            1
            for p in self._agent_profiles
            for t in self.agent_board.tracks(p.name)
            for _ in range(t.active + t.inflight)  # each running instance counts (38.12)
        )
        return {
            "jobs": {
                "running": queue.count("running") + queue.count("leased") + board_running,
                "queued": queue.count("queued"),
                "unclear": queue.count("needs_reconciliation"),
            },
            "subs": WATCH.summary(),
            "budget": budget_status(repo_root() / "config"),  # Spar-Modus → red in the bar (PLAN §15)
            "stopped": self.kernel.killswitch.is_set(),  # Not-Aus → red in the bar, click lifts it
        }

    def _launch(self, agent: str, label: str, service: Any, *, cancellable: bool = True) -> None:
        """Start a background clock — measured on the agents board, pausable per agent; ``cancellable`` =
        its work checks ``agents.should_stop()`` (else its short rounds simply end by themselves)."""
        self.agent_board.watch(agent, label, service, cancellable=cancellable)
        self._services.append(service)
        task = asyncio.create_task(service.run())
        board = self.agent_board

        def ended(done: asyncio.Task[Any]) -> None:  # the clock itself stopped: the window says so (38.06)
            error = None if done.cancelled() else done.exception()
            board.service_ended(agent, label, error)

        task.add_done_callback(ended)
        self._service_tasks.append(task)

    # --- HTTP -------------------------------------------------------------------------------------

    def _authorized(self, request: web.Request) -> bool:
        """Exact Origin (browsers always send it on POST) AND the session token. A missing Origin means a
        non-browser client — refused too; the M4 HUD brings its own token through the Electron preload."""
        same_origin = request.headers.get("Origin") == self.origin
        return same_origin and secrets.compare_digest(request.headers.get("X-Ace-Token", ""), self.token)

    def local_host(self, host: str | None) -> bool:
        """The Host header names exactly 127.0.0.1:<port> — anything else is a rebinding page or a typo."""
        return host == f"{self.host}:{self.port}"

    @web.middleware
    async def _only_local_host(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if not self.local_host(request.headers.get("Host")):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        return await handler(request)

    async def offer(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        body = await request.json()
        from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

        async with self._session_lock:  # teardown → new connection → installed, never interleaved
            # inside the lock: offers queued behind a loading model never slip past the bound (Codex r2)
            if self._recent_crashes() >= MAX_CRASHES:  # the HUD shows the error and asks again in 5 s
                return web.json_response({"error": "Sprach-Pipeline stürzt wiederholt ab"}, status=503)
            await self.close_session()
            connection = SmallWebRTCConnection()
            try:
                await connection.initialize(sdp=body["sdp"], type=body["type"])
                answer = connection.get_answer()
                # ONNX wake models load in a worker: the loop keeps serving the Not-Aus meanwhile (28.08)
                try:
                    gate = await asyncio.to_thread(self._gate)
                except Exception:  # a broken wake model counts toward the bound too (Codex r1)
                    logger.exception("Weckmodelle nicht ladbar")
                    await self._crashed()
                    raise
            except BaseException:
                with contextlib.suppress(Exception):
                    await connection.disconnect()  # a half-open connection never lingers
                raise
            task = asyncio.create_task(self._run_pipeline(connection, gate))
            self._session = (connection, task, gate)
        return web.json_response(answer)

    async def wake(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        if self._session is None:
            return web.json_response({"error": "keine Verbindung"}, status=409)
        await self._session[2].wake("hotkey", confirm=True)
        return web.json_response({"state": "awake"})

    async def sleep(self, request: web.Request) -> web.Response:
        """The HUD sends Ace to sleep."""
        if not self._authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        if self._session is None:
            return web.json_response({"error": "keine Verbindung"}, status=409)
        try:
            await self._session[2].sleep("button", confirm=True)
        finally:
            if self._brain is not None:
                await self._brain.stop_now()
        return web.json_response({"state": "sleeping"})

    async def stop(self, request: web.Request) -> web.Response:
        """Not-Aus from the HUD hotkey (PLAN §12: hotkey, „Ace stopp“, Telegram /stop). Works without a voice
        connection; the persisted kill switch first, then Ace falls silent. Audit line as for the reflex."""
        if not self._authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        try:
            assistant.trigger_stop(self.kernel, HOTKEY_STOP_REASON, channel="hotkey")
        finally:
            if self._brain is not None:
                await self._brain.stop_now()
        return web.json_response({"stopped": True})

    async def private(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        on = bool((await request.json()).get("on"))
        if self._brain is not None:
            await self._brain.set_private(on)  # also tells the page and says it
        else:
            self.state.private = on
        return web.json_response({"private": on})

    # --- HUD bridge (M4) ----------------------------------------------------------------------------

    def hud_authorized(self, headers: Any) -> str | None:
        """The accepted subprotocol, or None. Token as subprotocol `ace.<token>`; a browser page of any other
        origin is refused (the Electron main process sends no Origin)."""
        if headers.get("Origin") not in (None, self.origin):
            return None
        expected = f"ace.{self.token}"
        offered = [p.strip() for p in headers.get("Sec-WebSocket-Protocol", "").split(",")]
        return expected if any(secrets.compare_digest(p, expected) for p in offered) else None

    async def hud_socket(self, request: web.Request) -> web.StreamResponse:
        protocol = self.hud_authorized(request.headers)
        if protocol is None:
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        socket = web.WebSocketResponse(protocols=[protocol], heartbeat=20, max_msg_size=64_000)
        await socket.prepare(request)
        replaced = self.hud.add(socket)  # one HUD at a time: approvals must not reach a second client
        if replaced is not None:
            with contextlib.suppress(Exception):
                await replaced.close()
        replay = asyncio.create_task(self.approvals.replay())
        self._hud_jobs.add(replay)
        replay.add_done_callback(self._hud_jobs.discard)
        try:
            async for message in socket:
                if message.type == WSMsgType.TEXT:
                    if len(self._hud_jobs) >= MAX_HUD_JOBS:
                        logger.warning("HUD: zu viele offene Anfragen — Nachricht verworfen")
                        continue
                    # an approved card may run a long tool (pc.do: up to 3 min) — the socket keeps listening
                    job = asyncio.create_task(
                        inbox.dispatch(message.data, approvals=self.approvals, apps=self.apps)
                    )
                    self._hud_jobs.add(job)
                    job.add_done_callback(self._hud_jobs.discard)
        finally:
            self.hud.remove(socket)
        return socket

    async def _hud_voice(self, message: dict[str, Any]) -> None:
        """Subtitles for the overlay: what Noah said and what Ace says (nothing else leaves the pipeline)."""
        if message.get("type") in HUD_VOICE_TYPES:
            await self.hud.broadcast({"kind": "voice", "payload": message})

    def _cloud_stt_allowed(self) -> bool:
        """providers.yaml decides, as for the brain: Noah's sentences are `personal`; Privat-Modus → local"""
        from ace_kernel.router import NoProviderError

        try:
            route = self.kernel.router.route("stt", "personal", private_mode=self.state.private)
        except NoProviderError:
            return False
        return route.provider == "groq_stt"

    def _token_file(self) -> Path:
        return data_dir() / "hud_token"

    async def _start_hud_bridge(self, _app: web.Application) -> None:
        self.hud.bind_loop(asyncio.get_running_loop())
        write_token(self._token_file(), self.token)  # read by the HUD main process, never by its renderer

    async def _stop_hud_bridge(self, _app: web.Application) -> None:
        with contextlib.suppress(OSError):  # the data folder may already be gone (tests, cleanup)
            clear_token(self._token_file(), self.token)

    async def close_session(self) -> None:
        if self._session is None:
            return
        connection, task, _gate = self._session
        self._session = None
        task.cancel()
        try:
            await connection.disconnect()
        except Exception:  # noqa: BLE001 — already gone
            pass
        _, pending = await asyncio.wait({task}, timeout=5)  # the old pipeline really stopped (never raises)
        if pending:  # a slow teardown is waited for longer and said in the log, never taken as done (28.09)
            _, pending = await asyncio.wait(pending, timeout=25)
            if pending:
                logger.error("Alte Sprach-Pipeline hört nach 30 s nicht auf — neue Sitzung startet trotzdem")

    # --- pipeline -----------------------------------------------------------------------------------

    def _gate(self) -> WakeGate:
        detector = WakeWordDetector(assets.models_dir() / "wakeword")
        return WakeGate(detector, start_awake=self._start_awake, spotter=PhraseSpotter(silero_speech_prob()))

    def _recent_crashes(self) -> int:
        now = time.monotonic()
        self._crashes = [t for t in self._crashes if now - t < CRASH_WINDOW_S]
        return len(self._crashes)

    async def _run_pipeline(self, connection: Any, gate: WakeGate) -> None:
        """Building AND running in one frame (Codex 28.05: a crash while loading a model left Ace deaf, the
        dead session still registered and nothing said). A crash is logged, the dead session is taken out and
        its connection closed — the HUD sees it drop and connects again (bounded: ``MAX_CRASHES``)."""
        try:
            await self._pipeline(connection, gate)
        except asyncio.CancelledError:
            raise  # a new offer or the shutdown ended it: not a crash
        except Exception:
            logger.exception("Sprach-Pipeline abgestürzt")
            if self._session is not None and self._session[0] is connection:
                self._session = None
            with contextlib.suppress(Exception):
                await connection.disconnect()
            await self._crashed()

    async def _crashed(self) -> None:
        """Counted toward the bound and told in the HUD — for a pipeline and a wake model alike (Codex r2)."""
        self._crashes.append(time.monotonic())
        again = self._recent_crashes() < MAX_CRASHES
        with contextlib.suppress(Exception):
            await self._announce_in_hud(
                "Meine Stimme ist abgestürzt — ich verbinde neu."
                if again
                else "Meine Stimme stürzt immer wieder ab — neuer Versuch in 10 Minuten, "
                "ein Neustart von Ace hilft sofort."
            )

    def _voice_parts(self) -> tuple[Any, Any, Any, Any]:
        """VAD, Smart-Turn, Whisper and Piper load their models here — in a worker thread (Codex 28.08: on the
        loop they held the Not-Aus over HTTP for seconds)."""
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
        from pipecat.audio.vad.silero import SileroVADAnalyzer
        from pipecat.audio.vad.vad_analyzer import VADParams
        from pipecat.processors.audio.vad_processor import VADProcessor
        from pipecat.services.whisper.stt import WhisperSTTSettings
        from pipecat.transcriptions.language import Language
        from pipecat.turns.user_turn_processor import UserTurnProcessor
        from pipecat.turns.user_turn_strategies import (
            TurnAnalyzerUserTurnStopStrategy,
            UserTurnStrategies,
            VADUserTurnStartStrategy,
        )

        vad = VADProcessor(
            vad_analyzer=SileroVADAnalyzer(
                params=VADParams(start_secs=VAD_START_SECS, stop_secs=VAD_STOP_SECS)
            )
        )
        turns = UserTurnProcessor(
            user_turn_strategies=UserTurnStrategies(
                start=[VADUserTurnStartStrategy(enable_interruptions=False)],  # barge-in: AceBrain decides
                stop=[TurnAnalyzerUserTurnStopStrategy(turn_analyzer=LocalSmartTurnAnalyzerV3())],
            ),
            user_turn_stop_timeout=2.0,
        )
        stt = AceSTTService(  # Groq first (0.45 s), local Whisper for Privat-Modus and as fallback
            key=keys.get,
            cloud_allowed=self._cloud_stt_allowed,
            keep_dir=data_dir() / "stt_last",
            device="cpu",
            compute_type="int8",
            settings=WhisperSTTSettings(
                model=str(assets.whisper_dir()),
                language=Language.DE,
                hotwords=assets.STT_HOTWORDS,
                no_speech_prob=assets.STT_NO_SPEECH_PROB,
            ),
        )
        tts = AceTTSService(
            piper_model=assets.models_dir() / "piper" / "de_DE-thorsten-medium.onnx",
            private_mode=lambda: self.state.private,
            sensitive=self.state.speaking_sensitive,
            may_hear=self.kernel.router.allowed,  # asked before every online sentence (28.04)
            premium=premium_voice(keys.get, self.kernel.router),
        )
        return vad, turns, stt, tts

    async def _pipeline(self, connection: Any, gate: WakeGate) -> None:
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.runner import PipelineRunner
        from pipecat.pipeline.task import PipelineParams, PipelineTask
        from pipecat.transports.base_transport import TransportParams
        from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

        vad, turns, stt, tts = await asyncio.to_thread(self._voice_parts)
        transport = SmallWebRTCTransport(
            webrtc_connection=connection,
            params=TransportParams(
                audio_in_enabled=True, audio_out_enabled=True, audio_in_sample_rate=16_000
            ),
        )
        whisper = getattr(stt, "_model", None)  # pipecat keeps it private; share it, no second copy in RAM
        if whisper is not None:
            gate.transcribe = whisper_transcriber(whisper)
        else:
            logger.warning("Whisper nicht geladen — „wach auf“ geht nicht, nur „Hey Jarvis“ und der Knopf")
        brain = AceBrain(
            kernel=self.kernel,
            llm_stream=self._llm.stream,
            on_sleep=gate.sleep,
            state=self.state,
            wait_for_turn_end=True,  # Smart-Turn v3 (UserTurnProcessor) marks the end of the turn
            on_status=self._hud_voice,
            on_approval=self.approvals.offer,
            decide=lambda approval_id, nonce, decision: self.approvals.decide(
                approval_id, nonce, decision, channel="voice"
            ),
            tools=lambda text: brain_tools.select(
                text,
                self.kernel.registry,
                wide=bool(keys.get("ACE_SERVER_ANTHROPIC_KEY")) or self._llm.claude_ready(),
            ),
            is_awake=lambda: gate.state == "awake",
            backchannel=keys.get("ACE_BACKCHANNEL") == "1",
            actions=getattr(self, "actions", None),  # M9a: claims + sent links checked against what happened
            heard=HeardLog(data_dir() / "heard.jsonl"),
            said=HeardLog(data_dir() / "said.jsonl"),
        )
        self._brain = brain
        brain.sentence_hooks.append(self.projects.heard)  # „Los“ = only the reply to the announced plan
        brain.sentence_hooks.append(self.repairs.heard)  # a rough „ja, behebe das“ = only the reply
        self.wishes = WishKeeper(self.kernel, lambda: self.state.private)
        brain.sentence_hooks.append(self.wishes.heard)
        tracker = LatencyTracker(
            brain, data_dir() / "voice_latency.jsonl", engine=lambda: tts.last_engine, clock=time.monotonic,
            stt=lambda: stt.last_engine,
        )  # fmt: skip
        pipeline = Pipeline(
            [transport.input(), MicProbe(), gate, vad, stt, turns, brain, tts, tracker, transport.output()]
        )
        task = PipelineTask(
            pipeline, params=PipelineParams(enable_metrics=True), enable_rtvi=False, idle_timeout_secs=None
        )

        @transport.event_handler("on_app_message")
        async def _app_message(_transport: Any, message: Any, _sender: Any) -> None:
            tracker.audible(message)  # Ace-OS: when the answer became audible (latency „hörbar“)

        gone = False

        @transport.event_handler("on_client_disconnected")
        async def _gone(_transport: Any, _client: Any) -> None:
            nonlocal gone
            gone = True
            await task.cancel()

        try:
            await PipelineRunner(handle_sigint=False).run(task)
        except asyncio.CancelledError:
            await task.cancel()
            raise
        if not gone:  # e.g. a fatal error frame ended it quietly: as deaf as a crash
            raise RuntimeError("Sprach-Pipeline endete, obwohl das HUD noch verbunden war")

    # --- lifecycle -----------------------------------------------------------------------------------

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._only_local_host])
        app.router.add_post("/api/offer", self.offer)
        app.router.add_post("/api/wake", self.wake)
        app.router.add_post("/api/sleep", self.sleep)
        app.router.add_post("/api/private", self.private)
        app.router.add_post("/api/stop", self.stop)
        app.router.add_get("/api/hud", self.hud_socket)
        app.on_startup.append(self._start_hud_bridge)
        app.on_shutdown.append(self._stop_hud_bridge)
        app.on_startup.append(self._warm_brain)
        app.on_startup.append(self._start_services)
        app.on_shutdown.append(self._stop_services)
        app.on_shutdown.append(lambda _app: self.close_session())
        app.on_shutdown.append(lambda _app: self._claude.close())
        app.on_shutdown.append(lambda _app: close_elevenlabs())
        return app

    # --- background services (M5b/M6a): reminder clock + Telegram -----------------------------------

    async def _announce_by_voice(self, text: str) -> None:
        """PLAN §8 „meldet Ergebnisse in Sprechpausen“ (Codex audit 8.06): while Noah speaks, the news waits
        for his pause — at most ``ANNOUNCE_WAIT_S``; still talking → never over his words (Codex audit
        9.03): this channel raises (nothing went out), the HUD channel beside it shows the news; the
        macro/shop clocks retry voice later, the others count the HUD as delivered."""
        if self._brain is None or self._session is None:
            raise RuntimeError("Stimme nicht verbunden")
        waited = 0.0
        while self._brain._is_awake() and getattr(self._brain, "_speaking", False):  # noqa: SLF001
            if waited >= ANNOUNCE_WAIT_S:
                raise RuntimeError("Noah spricht noch — Ansage später")
            await asyncio.sleep(ANNOUNCE_POLL_S)
            waited += ANNOUNCE_POLL_S
        # checked right before speaking (Codex r1: he may fall asleep during the wait above)
        if not self._brain._is_awake():  # noqa: SLF001
            self._brain.missed.append(text)
            return
        await self._brain._say(text)  # noqa: SLF001 — the brain's own speak path (HUD subtitle + TTS)

    def ask_noah(self, tool: str, args: dict[str, Any], ctx: Any) -> bool:
        """From a background thread (the Higgsfield price question, M9c): the call goes through the kernel;
        only a ``needs_approval`` becomes Noah's card (HUD, else Telegram) — True = asked. Anything else
        (refused, ran, no loop) is False: the caller then says so and nothing is spent."""
        try:  # every failure of the handoff (closed loop, broken HUD) ends here, never in the worker (Codex)
            outcome = self.kernel.executor.execute(tool, args, ctx)
            loop = self._loop
            if outcome.status != "needs_approval" or loop is None or loop.is_closed():
                return False
            future = asyncio.run_coroutine_threadsafe(self.approvals.offer(outcome, ctx), loop)
            future.result(timeout=30)  # HUD card or, with no HUD, the Telegram question
        except Exception as exc:  # noqa: BLE001 — not offered: the caller says it honestly
            logger.warning(f"Freigabe nicht angeboten ({type(exc).__name__})")
            return False
        return True

    def _notify_from_thread(self, text: str) -> None:
        """A background worker (Auftrags-Agent) tells Noah something: voice if connected, HUD toast always."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        async def both() -> None:
            with contextlib.suppress(Exception):
                self.said.add(text, topic="auftrag")
            with contextlib.suppress(Exception):
                await self._announce_in_hud(text)
            with contextlib.suppress(Exception):
                await self._announce_by_voice(text)

        asyncio.run_coroutine_threadsafe(both(), loop)

    def restart_soon(self) -> bool:
        """M9d: a fix was merged — once no background job runs (and no Not-Aus holds), Ace closes the gate for
        new jobs, says so and ends with ``RESTART_EXIT``; start-ace.cmd's loop starts the new code. It waits
        as long as it takes (Codex: a long render must not cancel the restart). False = nobody would start
        him again (not launched by start-ace.cmd), so the fix waits for Noah's next start."""
        loop = self._loop
        if os.environ.get("ACE_RESTARTABLE") != "1" or loop is None:
            return False
        if self._restart_pending:  # a second merge meanwhile: the one restart loads both
            return True
        self._restart_pending = True
        refused = threading.Event()

        def finish() -> None:
            """On the loop, the very last step: a Not-Aus set by anything before it wins (Codex r2)."""
            if self.kernel.killswitch.is_set():
                reopen()
                refused.set()
                return
            self.restart_requested = True
            _graceful_exit()

        def run() -> None:
            time.sleep(RESTART_POLL_S)  # the merge's own job ends and its toast goes out first
            while self._restart_pending:  # only tests clear it, to end this thread
                if not self.kernel.killswitch.is_set() and close_if_idle():
                    self._notify_from_thread(
                        "Ich starte mich jetzt kurz neu, damit der Fix wirkt — bin gleich wieder da."
                    )
                    time.sleep(RESTART_SAY_S)  # the sentence is spoken before the voice goes
                    if self.kernel.killswitch.is_set():  # a Not-Aus during the sentence wins
                        reopen()
                    else:
                        refused.clear()
                        loop.call_soon_threadsafe(finish)
                        refused.wait()  # returns only when finish() refused; otherwise Ace ends now
                time.sleep(RESTART_POLL_S)

        self._restart_thread = threading.Thread(target=run, name="restart", daemon=True)
        self._restart_thread.start()
        return True

    def _told(self, channels: list[Any], topic: str, data_class: str = "personal") -> list[Any]:
        """The announcement channels of one clock — each announcement is remembered first (voice/said.py)."""
        from .said import recording

        return [recording(c, self.said, topic=topic, data_class=data_class) for c in channels]

    def _quiet(self, topic: str, data_class: str = "personal") -> Any:
        """HUD-only reports of one clock, remembered like the spoken ones."""
        return self._told([self._announce_in_hud], topic, data_class)[0]

    async def _announce_in_hud(self, text: str) -> None:
        await self.hud.broadcast({"kind": "toast", "payload": {"tone": "live", "text": text[:300]}})

    async def _start_services(self, _app: web.Application) -> None:
        from datetime import UTC, datetime

        from ace_kernel.calendar import Calendar
        from ace_kernel.db import Database

        from .. import services

        self._loop = asyncio.get_running_loop()  # background workers report through it
        db = Database(data_dir() / "desktop.db")
        self.apps.use_calendar(Calendar(db))  # dock button "Kalender" shows the same entries as the clock
        news = assistant.build_news_service(db, repo_root() / "config")
        if news is not None:
            self.apps.use_news(news)
        channels: list[Any] = [self._announce_by_voice, self._announce_in_hud]
        self._services: list[Any] = []
        self._service_tasks = []
        from .. import core_link
        from ..telegram_remote import TelegramRemote, TelegramRoute

        kernel, llm, state = self.kernel, self._llm, self.state
        projects, approvals = self.projects, self.approvals
        history = services.ChatHistory()  # the chat's last turns, in memory only
        loop = asyncio.get_running_loop()

        async def answer(text: str, research: str | None = None) -> str:
            projects.heard(text)  # a Telegram sentence withdraws a spoken „Los“-offer like any other
            return await services.telegram_answer(
                kernel, llm.stream, text, private=state.private, offer=approvals.offer, history=history,
                research=research,
            )  # fmt: skip

        def stop(reason: str) -> None:
            assistant.trigger_stop(kernel, reason, channel="telegram")

        def release() -> str:
            return assistant.release_stop(kernel, channel="telegram")

        def stop_via_core(reason: str) -> None:
            assistant.trigger_stop(kernel, reason, channel="telegram_server", relayed=True)

        def release_via_core(known_local: str) -> str:  # never lifts a newer stop triggered on this PC
            return assistant.release_stop(kernel, channel="telegram_server", known_local=known_local)

        async def decide_via_core(ref: str, decision: str) -> str:
            return await approvals.decide_remote(ref, decision, channel="telegram_server")

        token = keys.get("TELEGRAM_BOT_TOKEN")
        route = TelegramRoute(db)  # the PC's own bot — or, once the core's bot runs, the link (M5d)
        self._telegram_bot = route

        def start_local() -> None:
            """The PC polls itself — only while the core has not announced its own bot (one poller only)."""
            if not token or route.local is not None or route.on_core:
                return
            from ace_core.telegram import TelegramBot

            mine: dict[str, Any] = {}

            def release_local() -> str:
                """Only while THIS bot is the PC's poller: a /weiter a retired bot fetched before the core
                took over is never applied — not even after polling came back (that is a new bot, Codex)."""
                if route.on_core or route.local is not mine.get("bot"):
                    return "Dein /weiter kam beim Wechsel zum Server — bitte nochmal schicken."
                return release()

            bot = TelegramBot(
                token,
                db,
                on_text=answer,
                on_stop=stop,
                on_release=release_local,
                audit=lambda kind, data: kernel.audit.append(
                    kind=kind, domain="telegram", actor="system", payload=data
                ),
                on_decision=approvals.decide_remote,  # ✅/❌ under a question (PLAN §12)
            )
            mine["bot"] = bot
            route.local = bot
            self._services.append(bot)
            self._service_tasks.append(loop.create_task(bot.run()))
            if bot.owner is None:
                logger.info("Telegram: noch nicht gekoppelt — `ace telegram pair` ausführen")

        async def on_active(on: bool) -> None:
            """on: the PC's bot stops FETCHING at once (a fetch in flight is cancelled, nothing of it was
            confirmed) — then the core may poll without ever overlapping it. A message the bot is answering
            right now is finished by it (never cancelled half-run, never holding up /stop on the core)."""
            bot = route.local
            if on and bot is not None:
                await bot.stop_polling()
                route.local = None
                logger.info("Telegram: der PC hat aufgehört abzuholen — der Server-Bot übernimmt")
            elif not on:
                start_local()

        calendar = Calendar(db)
        spoken_too = self._told([self._announce_by_voice, self._announce_in_hud], "erinnerung")

        async def announce(text: str) -> None:
            """A reminder the core already sent by Telegram (part 2): voice and HUD here, never Telegram."""
            for channel in spoken_too:
                if kernel.killswitch.is_set():
                    return  # a Not-Aus in between: Ace says nothing by himself
                with contextlib.suppress(Exception):  # voice off: the HUD still shows it
                    await channel(text)

        def agenda(day: Any, theirs: list[Any]) -> str:
            """„Was steht an?“ on Telegram: this PC's entries joined with the core's (the asked date)."""
            from ace_kernel.reminders import BERLIN, date_bounds, day_label, day_text, entries_from

            start, end = date_bounds(day)
            label = day_label(day, datetime.now(BERLIN))
            return day_text(label, [*calendar.between(start, end), *entries_from(theirs, start, end)])

        remote = TelegramRemote(
            db, route, answer=answer, decide=decide_via_core, stop=stop_via_core, release=release_via_core,
            on_active=on_active, killswitch=kernel.killswitch, announce=announce, agenda=agenda,
            private=lambda: state.private,
        )  # fmt: skip
        state.listeners.append(remote.report_private)  # every switch of Privat-Modus reaches the core
        # only once enrolled at a core in the tailnet (M5); its Policy-Epochs feed the executor's gate
        from ..duties_pc import PcDuties

        self.duties = PcDuties(db)  # who delivers briefings/warnings: this PC or the core (M5d)
        hud_loop = asyncio.get_running_loop()

        def conflict_hint(text: str, data: dict[str, str]) -> None:
            """PLAN §13 „Core gewinnt, Konflikt → HUD-Hinweis“: called from the link's worker thread."""
            self.kernel.audit.append(kind="sync.conflict", domain="core", actor="system", payload=data)
            toast = {"kind": "toast", "payload": {"tone": "warn", "text": text[:300]}}
            asyncio.run_coroutine_threadsafe(self.hud.broadcast(toast), hud_loop)

        self.duties.on_conflict.append(conflict_hint)
        link = core_link.build(
            db, gate=getattr(self.kernel.executor, "epoch", None), telegram=remote, duties=self.duties
        )
        route.attach(link)
        self.duties.attach(link)
        start_local()
        if token or link is not None:
            channels.append(services.telegram_channel(route))
            self.approvals.use_telegram(services.telegram_asker(route), services.telegram_channel(route))
            self.telegram_link.attach(route, loop)
        if link is not None:
            self.core_link = link
            self._services.extend([link, remote])
            self._service_tasks.append(asyncio.create_task(link.run()))
            self._service_tasks.append(asyncio.create_task(remote.run()))
            # the core's database, age-encrypted, once a day onto this PC (M5) — quiet until the key is set up
            backups = services.CoreBackupClock(data_dir(), killswitch=self.kernel.killswitch)
            self._launch("core_backup", "Server-Sicherung", backups, cancellable=False)
            vault = local_paths().get("vault")
            if vault is not None:
                mirror = services.BrainSnapshotClock(
                    vault, repo_root() / "config" / "brain_snapshot.yaml", data_dir(),
                    killswitch=self.kernel.killswitch,
                )  # fmt: skip
                link.on_connect.append(mirror.wake)  # PLAN §13: also at every connection to the core
                self._launch("brain_keeper", "Brain-Snapshot zum Server", mirror, cancellable=False)
        paths = local_paths()
        if paths.get("brain") is not None and paths.get("vault_backup") is not None:  # M10: daily ZIP
            vault_zip = services.VaultBackupClock(
                paths["brain"], paths["vault_backup"], killswitch=self.kernel.killswitch
            )
            self._launch("brain_keeper", "Vault-Sicherung", vault_zip, cancellable=False)
        self._services_started = True
        reminder_kw: dict[str, Any] = {}
        if link is not None:
            # M5d: the pending entries go to the core (Telegram while the PC is off); before announcing one
            # the PC asks the core whether it already sent it
            from ..duties_pc import REMIND_WAIT_S
            from ..reminder_mirror import ReminderMirror

            duties, kill = self.duties, self.kernel.killswitch
            reminder_mirror = ReminderMirror(Calendar(db), link, killswitch=kill, db=db)
            self._launch("planner", "Erinnerungen zum Server", reminder_mirror, cancellable=False)

            async def ask(dues: list[Any]) -> dict[str, bool]:
                keys = [d.entry.id for d in dues]
                return await duties.ask_many("erinnerung", keys, wait_s=REMIND_WAIT_S, stop=kill.is_set)

            reminder_kw = {
                "permit": ask,
                "on_delivered": lambda due: duties.report("erinnerung", due.entry.id),
            }
        clock = services.ReminderClock(
            Calendar(db),
            self._told(channels, "erinnerung"),
            clock=lambda: datetime.now(UTC),
            killswitch=self.kernel.killswitch,
            **reminder_kw,
        )
        self._launch("planner", "Erinnerungen", clock, cancellable=False)
        from ..watchdog import Watchdog

        # PLAN §15: Spar-Modus reminder once a day + every change to protected config into the audit log
        watch = Watchdog(
            db, repo_root() / "config", self.kernel.audit, self._told(channels, "system"),
            killswitch=self.kernel.killswitch, evidence=data_dir() / "evidence.db",
            evidence_store=self.kernel.executor.evidence,
        )  # fmt: skip
        self._launch("reviewer", "Budget + Konfig-Wächter", watch, cancellable=False)
        briefings = self._briefing_clock(db, self._told(channels, "briefing"))
        if briefings is not None:
            self._launch("planner", "Briefings", briefings, cancellable=False)
        # mail, shop, content and trading are sensitive: the brain hears THAT, never what (PLAN §7)
        self._start_mail(db, self._told(channels, "mail", "sensitive"))
        self._start_shop(db, self._told(channels, "shop", "sensitive"))
        self._start_content(db, self._told(channels, "content", "sensitive"))
        self._start_brain(db)
        self._start_connectors()
        self._start_trading(db, self._told(channels, "trading", "sensitive"))
        self._start_time(db)
        from ..health import checks

        health = services.HealthClock(
            checks(self.kernel.executor.epoch),
            self._told(channels, "system"),
            killswitch=self.kernel.killswitch,
            at_once=("claude",),
        )
        self._services.append(health)
        self._service_tasks.append(asyncio.create_task(health.run()))
        self._service_tasks.append(asyncio.create_task(self._agents_live()))
        macro = assistant.build_macro_service(db, repo_root() / "config")
        if macro is not None:
            # Makro-Radar (PLAN §14): optional — whatever goes wrong there, the Forex Factory warner starts
            radar = t0 = words = None
            try:
                from ace_core.macro_t0 import T0Service, alert_text

                radar = assistant.build_macro_radar(db, macro)
                if radar is not None:
                    t0 = T0Service(radar, db)
                    from ace_core.trading import Market

                    # T−60 positioning (PLAN §14): BTC funding + open interest, public Bybit data
                    # + Fear & Greed (PLAN §14 „Sentiment“)
                    def positioning() -> dict[str, str]:
                        market = Market()
                        return {**market.context("BTC/USDT"), **market.liquidations(), **market.sentiment()}

                    words = alert_text(radar, macro, positioning=positioning)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Makro-Radar aus: {exc}")
                radar = t0 = words = None
            from ace_core.server_macro import macro_key

            duties = getattr(self, "duties", None)
            linked = duties is not None and duties.linked  # the core decides who warns (M5d)
            warner = services.MacroClock(
                macro,
                self._told(channels, "makro"),
                clock=lambda: datetime.now(UTC),
                killswitch=self.kernel.killswitch,
                text=words,
                permit=(lambda at, left: duties.permit("makro", macro_key(at), left)) if linked else None,
                on_delivered=(lambda at: duties.report("makro", macro_key(at))) if linked else None,
            )
            self._launch("trader", "Wirtschaftskalender", warner, cancellable=False)
            if radar is not None and t0 is not None:
                rounds = services.RadarClock(radar, killswitch=self.kernel.killswitch)
                announcer = services.MacroClock(
                    t0,
                    self._told(channels, "makro"),
                    clock=lambda: datetime.now(UTC),
                    killswitch=self.kernel.killswitch,
                    text=t0.text(),
                )
                self._launch("trader", "Makro-Radar", rounds, cancellable=False)
                self._launch("trader", "Ist-Werte-Ansage", announcer, cancellable=False)
                from ace_core.prices import binance_closes

                now = lambda: datetime.now(UTC)  # noqa: E731
                self.apps.use_macro(radar, binance_closes, now)
                chart = services.ReactionClock(
                    radar, self.hud, clock=now, killswitch=self.kernel.killswitch, prices=binance_closes
                )
                self._launch("trader", "T+0-Chart", chart, cancellable=False)

    def _start_mail(self, db: Any, channels: list[Any]) -> None:
        """The business mailbox (M6b): watcher + dock button "Mail". ``mail.yaml`` off → neither."""
        from .. import services

        desk = assistant.build_mail_desk(self.kernel, db, data_dir(), repo_root() / "config")
        if desk is None:
            return

        async def offer(outcome: Any, ctx: Any) -> None:
            await self.approvals.offer(outcome, ctx)

        async def request_approvals() -> None:
            for notice in await asyncio.to_thread(desk.reoffer):
                if notice.offer is not None:
                    await offer(*notice.offer)

        self.apps.use_mail(desk, request_approvals)
        watcher = services.MailClock(
            desk,
            channels,
            killswitch=self.kernel.killswitch,
            quiet=self._quiet("mail", "sensitive"),
            offer=offer,
        )
        self._launch("mail", "Postfach", watcher)

    def _start_content(self, db: Any, channels: list[Any]) -> None:
        """Clips + posting (M6d): dock button "Content" + post clock (idle until social.yaml is on)."""
        from .. import services

        desk = assistant.build_content_desk(self.kernel, db, repo_root() / "config")
        if self.core_link is not None:  # planned posts go to the core too (out with the PC off)
            desk.use_core(self.duties)
        self.apps.use_content(desk)

        def watch() -> None:  # GTA 6: ClipCutter's chat watcher follows the creator list in social.yaml
            try:
                logger.info(desk.sync_watch())
            except Exception as exc:  # noqa: BLE001 — ClipCutter missing/down: the next start tries again
                logger.warning(f"Chat-Wächter nicht gestartet: {exc}")

        threading.Thread(target=watch, name="clip-watch", daemon=True).start()
        leads = assistant.build_crm(db)
        self.apps.use_crm(leads)
        if (dev_desk := assistant.build_dev_desk(self.kernel, db)) is not None:
            self.apps.use_dev(dev_desk, self.approvals.offer)
        self.apps.use_demo(assistant.build_demo_desk(self.kernel, leads, data_dir()))
        self.apps.use_leadscout(assistant.build_lead_scout(self.kernel, db, leads))
        analytics = assistant.build_analytics_desk(self.kernel, db, repo_root() / "config", desk, leads)
        self.apps.use_analytics(analytics)
        from ..ig_comments import CommentClock

        # PLAN §14: Instagram comments every 15 min; HUD gets the number only, the texts stay in the window
        comments = CommentClock(
            analytics.comments, killswitch=self.kernel.killswitch, quiet=self._quiet("content", "sensitive")
        )
        self._launch("publisher", "Instagram-Kommentare", comments, cancellable=False)
        clock = services.PostClock(
            desk, channels, killswitch=self.kernel.killswitch, quiet=self._quiet("content", "sensitive"),
            epoch=self.kernel.executor.epoch,
        )  # fmt: skip
        self._launch("publisher", "Geplante Posts", clock)
        from ..creator_feed import CreatorFeedClock

        epoch = self.kernel.executor.epoch
        feed = CreatorFeedClock(
            desk, db, killswitch=self.kernel.killswitch, allowed=lambda: services.core_allows(epoch),
            quiet=self._quiet("content", "sensitive"),
        )  # fmt: skip
        self._launch("producer", "Creator-Videos", feed)
        # PLAN §13b: the posted videos' numbers back into the Brain, once a day
        keeper = assistant.build_performance_keeper(db, desk)
        numbers = services.BrainClock(
            keeper, killswitch=self.kernel.killswitch, quiet=self._quiet("content", "sensitive"),
            hour=keeper.hour, epoch=self.kernel.executor.epoch, label="Video-Zahlen",
        )  # fmt: skip
        self._launch("analyst", "Video-Zahlen", numbers)

    def _start_trading(self, db: Any, channels: list[Any]) -> None:
        """Paper trading (M6g): dock button "Trading" + the minute clock for stops/targets and notices."""
        from .. import services

        macro = assistant.build_macro_service(db, repo_root() / "config")
        desk = assistant.build_trading_desk(self.kernel, db, repo_root() / "config", macro)
        if desk is None:
            return
        self.apps.use_trading(desk)
        duties = getattr(self, "duties", None)
        duties = duties if duties is not None and duties.linked else None  # the core may have told it
        clock = services.PaperClock(desk, channels, killswitch=self.kernel.killswitch, duties=duties)
        self._launch("trader", "Paper-Trading", clock)
        if self.core_link is not None:
            from ace_kernel.db import Database

            from ..paper_mirror import PaperMirror

            accounts = [db] + ([Database(data_dir() / "arena.db")] if desk.arena is not None else [])
            mirror = PaperMirror(accounts, self.core_link, killswitch=self.kernel.killswitch, db=db)
            self._launch("trader", "Paper-Trades zum Server", mirror, cancellable=False)
        if desk.scanner is not None:
            scan = services.ScannerClock(
                desk.scanner, killswitch=self.kernel.killswitch, quiet=self._quiet("trading", "sensitive")
            )
            self._launch("trader", "Playbook-Scanner", scan, cancellable=False)
            lab = services.BrainClock(  # Setup-Forscher: one round a week, waits for the core like the others
                desk.scanner.lab,
                killswitch=self.kernel.killswitch,
                quiet=self._quiet("trading", "sensitive"),
                hour=desk.scanner.lab.hour,
                label="Setup-Forscher",
                epoch=self.kernel.executor.epoch,
            )
            self._launch("trader", "Setup-Forscher", lab)
        if desk.arena is not None:
            quiet = self._quiet("trading", "sensitive")
            self._launch("trader", "Paper-Arena", services.ScannerClock(
                desk.arena, killswitch=self.kernel.killswitch, quiet=quiet), cancellable=False)  # fmt: skip
            self._launch("trader", "Arena-Trades", services.PaperClock(
                desk.arena, [quiet], killswitch=self.kernel.killswitch, duties=duties))  # fmt: skip

    def _start_time(self, db: Any) -> None:
        """Zeitaufwand (PLAN §8 Analyst): one local look per minute — area minutes only, nothing else."""
        from ..time_log import TimeClock, TimeLog, TrackingConfig
        from ..tools import focus

        config = TrackingConfig.load(repo_root() / "config" / "time_tracking.yaml")
        if not config.enabled:
            return

        def topic() -> str | None:
            mode = focus.session_for(data_dir())
            return mode.topic() if mode is not None else None

        clock = TimeClock(
            TimeLog(db), config, killswitch=self.kernel.killswitch, policy=self.kernel.policy,
            focus_topic=topic,
        )  # fmt: skip
        self._launch("analyst", "Zeitaufwand", clock)

    def _start_connectors(self) -> None:
        """Connector hub (M6i): dock button + daily capability check (also at start when older than 20 h)."""
        from .. import services

        desk = assistant.build_connector_desk(self.kernel, repo_root() / "config", data_dir())
        if desk is None:
            return
        self.apps.use_connectors(desk)

        class Daily:
            hour = 0

            def run_day(self, go: Any) -> list[str]:
                return desk.refresh() if go() and desk.stale() else []

        clock = services.BrainClock(
            Daily(),
            killswitch=self.kernel.killswitch,
            quiet=self._quiet("system"),
            hour=0,
            label="Konnektoren",
            claude=True,
        )
        self._launch("reviewer", "Konnektoren-Prüfung", clock)

    def _start_brain(self, db: Any) -> None:
        """The daily vault run (M6f): Markt-Puls + Video-Trends from 10:00; brain.yaml off → no clock."""
        from .. import services

        config = repo_root() / "config"
        keeper = assistant.build_brain_keeper(self.kernel, db, config)
        started = keeper is not None
        self.agent_board.unconnected["brain_keeper"] = lambda: assistant.brain_missing(
            config, started=started
        )
        if keeper is None:
            return
        epoch = self.kernel.executor.epoch  # enrolled at a core: these runs wait for its authorization
        clock = services.BrainClock(
            keeper,
            killswitch=self.kernel.killswitch,
            quiet=self._quiet("brain"),
            hour=keeper.hour,
            epoch=epoch,
            claude=True,
        )
        self._launch("brain_keeper", "Brain-Lauf", clock)

        class Learning:
            hour = 0

            def run_day(self, go: Any) -> list[str] | None:
                return keeper.learn_due(go)

        learn = services.BrainClock(
            Learning(), killswitch=self.kernel.killswitch, quiet=self._quiet("brain"), hour=0, epoch=epoch,
            label="Gehirn lernt", claude=True,
        )  # fmt: skip
        self._launch("brain_keeper", "Gehirn lernt", learn)
        from ..projects import DAILY_HOUR
        from ..tools.projects import DailyOrders

        daily = services.BrainClock(
            DailyOrders(self.projects),
            killswitch=self.kernel.killswitch,
            quiet=self._quiet("auftrag"),
            hour=DAILY_HOUR,
            label="Aufträge",
            epoch=epoch,
            claude=True,
        )
        self._launch("auftrag", "Tägliche Aufträge", daily)
        marketing = assistant.build_marketing_desk(self.kernel, db, repo_root() / "config")
        if marketing is not None:  # the daily shop content package (ex shop-marketing)
            pack = services.BrainClock(
                marketing,
                killswitch=self.kernel.killswitch,
                quiet=self._quiet("shop", "sensitive"),
                hour=marketing.hour,
                label="Content-Paket",
                epoch=epoch,
                claude=True,
            )
            self._launch("producer", "Content-Paket", pack)

    def _start_shop(self, db: Any, channels: list[Any]) -> None:
        """Noah's Shopify shop (M6c): order clock + dock button "Shop". ``shopify.yaml`` off → neither."""
        from .. import services

        desk = assistant.build_shop_desk(self.kernel, db, repo_root() / "config")
        if desk is None:
            return
        self.apps.use_shop(desk, self.approvals.offer)
        if self.duties is not None and self.duties.linked:  # stage changes to the core (plan audit 6.29)
            desk.report = self.duties.send
        clock = services.ShopClock(
            desk,
            channels,
            killswitch=self.kernel.killswitch,
            quiet=self._quiet("shop", "sensitive"),
            folders=assistant.build_order_folders(self.kernel, desk),
            epoch=self.kernel.executor.epoch,
        )
        self._launch("shop", "Bestellungen", clock, cancellable=False)
        if (builder := assistant.build_order_builder(self.kernel)) is not None:
            building = services.OrderBuildClock(
                builder,
                killswitch=self.kernel.killswitch,
                quiet=self._quiet("shop", "sensitive"),
                epoch=self.kernel.executor.epoch,
            )
            self._launch("shop", "Aufträge bauen", building, cancellable=False)

    def _briefing_clock(self, db: Any, channels: list[Any]) -> Any:
        """Briefings 10:00 + 18:30 — nothing configured (or no tools) means no clock, not a guessed time."""
        from datetime import UTC, datetime

        from ace_core.briefing import BriefingLog, load_schedule

        from .. import services
        from ..tools.news import briefing_window, build_briefing

        config = repo_root() / "config"
        schedule = load_schedule(config / "schedule.yaml")
        env = assistant.build_tool_env(self.kernel, data_dir(), config, hud=self.hud)
        if not schedule.slots or env.calendar is None:
            return None

        async def publish(briefing: Any) -> None:
            await self.hud.broadcast({"kind": "window", "payload": briefing_window(briefing)})

        log = BriefingLog(db)
        duties = getattr(self, "duties", None)
        linked = duties is not None and duties.linked
        return services.BriefingClock(
            lambda slot, late: build_briefing(env, slot_name=slot, late=late),
            log,
            schedule,
            channels,
            clock=lambda: datetime.now(UTC),
            killswitch=self.kernel.killswitch,
            publish=publish,
            on_delivered=(lambda slot, day: duties.report("briefing", f"{slot}:{day}")) if linked else None,
            permit=(lambda slot, day, left: duties.permit("briefing", f"{slot}:{day}", left))
            if linked
            else None,  # the core decides who delivers (M5d)
        )

    async def _stop_services(self, _app: web.Application) -> None:
        warm = getattr(self, "_warm_task", None)
        if warm is not None and not warm.done():
            warm.cancel()
        for service in getattr(self, "_services", []):
            service.stop()
        for task in getattr(self, "_service_tasks", []):
            task.cancel()

    async def _warm_brain(self, _app: web.Application) -> None:
        """Start the Claude process now, so Noah's first question does not pay its start-up time."""
        try:
            await self._claude.start()
            # The CLI initialises on its first message (~1.8 s) — pay that now with a tiny throwaway turn.
            asyncio.create_task(self._claude.warm_up())
        except Exception as exc:  # noqa: BLE001 — no CLI: commands still work, the brain says so
            logger.warning(f"Claude-Gehirn nicht startbar: {exc}")
        self._memory_task = asyncio.create_task(asyncio.to_thread(self._load_memory_search))
        self._api_task = asyncio.create_task(asyncio.to_thread(self._warm_api))
        self._warm_task = asyncio.create_task(
            warm_voice(premium_voice(keys.get, self.kernel.router), lambda: not self.state.private)
        )


def port_in_use(host: str = HOST, port: int = PORT) -> bool:
    """Another Ace voice server already listens here (quick check for a friendly message)."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex((host, port)) == 0


def claim_port(host: str = HOST, port: int = PORT) -> Any:
    """Binds the port EXCLUSIVELY before anything starts (Codex M8: two launches could both pass the
    check, and the loser overwrote — then deleted — the winner's HUD token). None = someone else has it."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: no second bind on the same port, ever
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind((host, port))
        sock.listen(128)
    except OSError:
        sock.close()
        return None
    return sock


LOG_FORMAT = "{time:YYYY-MM-DD HH:mm:ss} | {level: <7} | {name}:{line} | {message}"
LOG_MAX_BYTES = 2_000_000


def _masked(write: Callable[[str], Any]) -> Callable[[Any], None]:
    """A loguru sink that writes the FINISHED line masked (keys.redact) — message, error and traceback
    alike — and never raises: loguru would otherwise print the unmasked record (Codex 20.11.)."""

    def sink(message: Any) -> None:
        try:
            write(keys.redact(str(message)))
        except Exception:  # noqa: BLE001, S110 — a log line never breaks the voice
            pass

    return sink


def _append(path: Path) -> Callable[[str], None]:
    def write(text: str) -> None:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_suffix(".old.log"))  # one older file: 2 x 2 MB at most
        with path.open("a", encoding="utf-8") as f:
            f.write(text)

    return write


def log_to_file(path: Path) -> int | None:
    """20.11.: the voice server's warnings lived only in its console window — after a restart nobody could
    see why something had failed quietly. Warnings and errors, masked, in data/logs. The sink id."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # no log file never stops the voice
        logger.warning(f"Log-Datei nicht angelegt: {type(exc).__name__}")
        return None
    return logger.add(
        _masked(_append(path)), level="WARNING", format=LOG_FORMAT, backtrace=False, diagnose=False
    )


def mask_console() -> None:
    """The console window masked too (Codex 20.11.: it printed keys inside error texts unmasked)."""

    def write(text: str) -> None:
        try:
            sys.stderr.write(text)
        except UnicodeEncodeError:  # a console without UTF-8: „?“ instead of a lost line
            enc = sys.stderr.encoding or "utf-8"
            sys.stderr.write(text.encode(enc, "replace").decode(enc))

    logger.remove()
    logger.add(_masked(write), level="DEBUG", format=LOG_FORMAT, backtrace=False, diagnose=False)


def cli_serve(start_awake: bool = False) -> int:
    missing = assets.missing()
    if missing:
        print(f"Es fehlen Sprachmodelle: {', '.join(missing)} — erst `ace voice models` ausführen.")
        return 2
    sock = None if port_in_use() else claim_port()  # the port is OURS before any token is written
    if sock is None:
        print(
            f"Ace läuft schon ({HOST}:{PORT}) — im anderen Fenster weiterreden oder dort mit Strg+C beenden."
        )
        return 1
    assets.configure_nltk()
    mask_console()
    log_to_file(data_dir() / "logs" / "voice.log")
    server = VoiceServer(start_awake=start_awake)
    print(f"Ace hört zu: {server.origin}  (Ace-OS starten: start-ace.cmd hud)")
    print("Wecken mit „Ace, wach auf“, „Hey Jarvis“ oder dem Knopf · Strg+C beendet.")
    web.run_app(server.app(), sock=sock, print=None)
    return RESTART_EXIT if server.restart_requested else 0


_ = Path  # re-exported type for callers that build paths next to the server
