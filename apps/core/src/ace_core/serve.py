"""``ace-core serve`` — the core as one service (PLAN §4/§13, M5): runs on the VPS under systemd.

What it serves, all on ONE address that must be the core's Tailscale IP (PLAN §12: no public ports):

* ``GET /link`` + ``POST /enroll`` — the Desktop ↔ Core link (``link_server.py``).
* ``/artifacts/…`` — the artifact store for finished clips (``artifact_api.py``).
* ``GET /health`` — ``{"ok": true, "protocol": …}`` for a peer in the tailnet; nothing else, no state.

Every request's peer is identified by Tailscale ``whois`` (``tailscale.py``); a peer without a tailnet
identity gets 403 before anything is read. Messages from the PC are first written durably and idempotently
into ``core_inbox`` (the link's ``dispatch`` contract: the ledger has advanced, so a dropped message is never
redelivered) — what the core does with them comes in the next steps of M5 (queue, budget, credits).

Binding is checked before anything starts: only a tailnet address (or loopback for a local test, where
every request is refused anyway because loopback has no tailnet identity). ``0.0.0.0``, ``::`` or a LAN or
public address → refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ace_kernel.calendar import Calendar
from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox
from ace_kernel.reminders import ReminderClock
from ace_kernel.sync import SessionLedger
from ace_protocol import Envelope
from aiohttp import web
from loguru import logger

from .artifact_api import Whois, artifact_routes
from .artifacts import ArtifactStore, artifact_key
from .core_backup import RECIPIENT_FILE, backup_routes
from .duties import Duties
from .epochs import EpochSender, public_hex, signing_key
from .link_server import CORE, LinkServer
from .tailscale import in_tailnet
from .telegram import TelegramBot
from .telegram_answers import TelegramAnswers
from .telegram_relay import TelegramRelay

DEFAULT_PORT = 8770
PROTOCOL = "1"

_INBOX = """
CREATE TABLE IF NOT EXISTS core_inbox (
    device TEXT NOT NULL, envelope_id TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
    received_at TEXT NOT NULL, handled_at TEXT,
    PRIMARY KEY (device, envelope_id));
"""


class BindRefused(ValueError):
    """The address would expose the core outside the tailnet."""


def check_bind(host: str) -> str:
    """The host string to bind, or ``BindRefused``. Only a single tailnet address or loopback."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise BindRefused(
            f"„{host}“ ist keine IP-Adresse — bitte die Tailscale-IP des Servers angeben"
        ) from None
    if ip.is_loopback or in_tailnet(host):
        return host
    raise BindRefused(f"{host} liegt nicht im Tailnet — der Core lauscht nur auf seiner Tailscale-IP")


# shortcut: handled rows stay (they dedupe envelopes; mirrors read the newest), Codex 44.10 — fine for one
# PC over months (kilobytes a day); upgrade = compact handled payloads older than 30 days, keep the ids.
class CoreInbox:
    """Durable, idempotent landing place for everything the PC sends (one row per device + envelope id)."""

    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        self.on_fresh: Callable[[], None] = lambda: None  # e.g. the Telegram relay's wake-up
        db.script(_INBOX)

    def _store(self, device: str, envelope: Envelope) -> bool:
        payload = envelope.payload.model_dump(mode="json") if envelope.payload is not None else None
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO core_inbox (device, envelope_id, kind, payload, received_at)"
                " VALUES (?,?,?,?,?)",
                (device, envelope.id, envelope.kind, json.dumps(payload, ensure_ascii=False),
                 to_wire(self._clock())),
            )  # fmt: skip
            return cursor.rowcount == 1

    async def dispatch(self, device: str, envelope: Envelope) -> None:
        """The link's ``dispatch``: raises on a storage error (then the link closes and the PC resends)."""
        fresh = await asyncio.to_thread(self._store, device, envelope)
        if fresh:
            logger.info(f"Core: {envelope.kind} von {device} angenommen")
            self.on_fresh()

    def pending(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT * FROM core_inbox WHERE handled_at IS NULL ORDER BY received_at LIMIT ?", (limit,)
        )
        return [dict(r) for r in rows]


@dataclass(frozen=True)
class Core:
    app: web.Application
    db: Database
    registry: DeviceRegistry
    inbox: CoreInbox
    outbox: Outbox
    store: ArtifactStore
    killswitch: KillSwitch
    data_dir: Path
    epochs: EpochSender | None = None
    telegram: TelegramBot | None = None
    relay: TelegramRelay | None = None
    reminders: ReminderClock | None = None
    duties: Duties | None = None
    briefings: Any = None  # server_briefing.ServerBriefings — only with a Telegram bot
    macro: Any = None  # server_macro.ServerMacro — economic-data warnings, only with a Telegram bot
    brain: Any = None
    pc_reminders: Any = None  # server_reminders.ServerReminders — the PC's voice reminders, only with a bot
    artifact_watch: Any = None  # artifact_watch.ArtifactWatch — daily cleanup + 80/90 % warnings (PLAN §13)
    shop: Any = None  # server_shop.ServerShop — new orders with the PC off, only with a bot + Shopify keys
    posts: Any = (
        None  # server_posts.ServerPosts — planned posts with the PC off, only with a bot + a channel key
    )
    mail: Any = None  # server_mail.ServerMail — "a mail came" with the PC off, only with a bot + login
    paper: Any = None


REUSE_ADDRESS = sys.platform.startswith("linux")


def credential(name: str) -> str | None:
    """A secret systemd hands the service (``LoadCredentialEncrypted=`` → ``$CREDENTIALS_DIRECTORY/<name>``,
    decrypted only for this process; on disk it stays encrypted with the host key). None when absent."""
    folder = os.environ.get("CREDENTIALS_DIRECTORY")
    if not folder:
        return None
    try:
        value = (Path(folder) / name).read_text("utf-8").strip()
    except OSError:
        return None
    return value or None


#: the policy the core signs (PLAN §13): the same checkout's config as the code it runs
POLICY = Path(__file__).resolve().parents[4] / "config" / "policy.yaml"


def build(
    data_dir: Path,
    whois: Whois,
    *,
    killswitch: KillSwitch | None = None,
    policy: Path = POLICY,
    backup_recipient: Path = RECIPIENT_FILE,
    telegram_token: str | None = None,
    telegram_api: str | None = None,
    groq_key: str | None = None,
    groq: Any = None,
    anthropic_key: str | None = None,
    db_key: str | None = None,
    shop_keys: Callable[[str], str | None] | None = None,
) -> Core:
    """The whole core app on one aiohttp application (no network yet — ``serve`` binds it).
    ``db_key``: core.db is SQLCipher-encrypted with it (the VPS always passes one, PLAN §12)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(data_dir / "core.db", key=db_key)
    kill = killswitch or KillSwitch(data_dir / "STOP")
    registry = DeviceRegistry(db)
    inbox = CoreInbox(db)
    outbox = Outbox(db, sender=CORE)
    # clips encrypted at rest with a key derived from core.db's (PLAN §12, plan-audit 3.24)
    store = ArtifactStore(db, data_dir / "artifacts", key=artifact_key(db_key) if db_key else None)
    key = signing_key(data_dir)
    link = LinkServer(
        registry, SessionLedger(db), outbox, whois, inbox.dispatch, signing_public=public_hex(key)
    )
    epochs = EpochSender(db, outbox, key, policy, kill)
    calendar = Calendar(db)
    brain = groq
    if brain is None and groq_key:
        from .groq import GroqBrain

        try:
            brain = GroqBrain(groq_key)
        except Exception as exc:  # noqa: BLE001 — broken models.yaml: no Groq, everything else runs
            logger.warning(f"Groq auf dem Server aus ({type(exc).__name__})")
    if anthropic_key:
        try:
            from ace_kernel.spend import SpendGuard

            from .claude_api import ClaudeBrain, ServerBrain

            spend = SpendGuard(policy.parent / "budget.yaml", data_dir / "spend.json")
            brain = ServerBrain(ClaudeBrain(anthropic_key, spend=spend), brain)
        except Exception as exc:  # noqa: BLE001 — no Claude: Groq alone, everything else runs
            logger.warning(f"Claude-API auf dem Server aus ({type(exc).__name__})")
    duties = Duties(db, outbox, connected=link.connected)  # who delivers briefings/warnings: PC or core
    from .server_reminders import PcReminders

    mirror = PcReminders(db, duties.devices, killswitch=kill)  # the PC's voice entries (M5d)
    snapshot = _brain(db, policy.parent)  # the PC's brain pages: also the Telegram answers' public context
    answers = TelegramAnswers(calendar, killswitch=kill, brain=brain, mirror=mirror, snapshot=snapshot)
    relay = TelegramRelay(db, outbox, connected=link.connected, killswitch=kill, answers=answers)
    from .shop_pipeline import ShopPipeline

    pipeline = ShopPipeline(db, duties.devices, killswitch=kill)  # order stages the PC reports (6.29)

    def connected_hook(device: str) -> None:
        try:  # present from now on: a briefing due meanwhile is its job, not the core's
            duties.connected(device)
        except Exception:  # noqa: BLE001 — never break the link over it
            logger.exception("Anwesenheit des PCs nicht vermerkt")
        relay.on_connected(device)  # every PC (also one enrolled later) hears who polls Telegram

    link.on_connect = connected_hook

    def fresh() -> None:  # something new from a PC: the Telegram relay, and a PC's question is answered now
        relay.wake()
        try:
            mirror.handle()
            pipeline.handle()
            for clock in post_clock:
                clock.handle()
            if paper_store is not None:
                paper_store.handle()
            duties.handle_pc()
        except Exception:  # noqa: BLE001 — the briefing clock handles it on its next round
            logger.exception("Frage vom PC nicht beantwortet")

    post_clock: list[Any] = []  # filled below, once the bot is known
    paper_store: Any = None
    inbox.on_fresh = fresh
    link.on_disconnect = duties.disconnected  # it was there until this moment
    bot = None
    if telegram_token:
        bot = TelegramBot(
            telegram_token,
            db,
            on_text=relay.on_text,
            on_stop=relay.on_stop,
            on_release=relay.on_release,
            status=lambda: f"{relay.status()} {pipeline.summary()}",
            audit=lambda kind, data: logger.info(f"Telegram: {kind} {data}"),  # chat ids only, never text
            on_decision=relay.on_decision,
            **({"api": telegram_api} if telegram_api else {}),
        )
        relay.attach(bot)

    async def by_telegram(text: str) -> None:
        if bot is None:
            raise ConnectionError("kein Telegram-Bot auf dem Server")
        import aiohttp

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            if kill.is_set():  # right before sending: a Not-Aus that came meanwhile holds it
                raise ConnectionError("Not-Aus")
            if not await bot.send(http, text):
                raise ConnectionError("Telegram nicht gekoppelt")

    # due reminders: delivered = Telegram; the connected PC says it too (voice/HUD), never counted as delivery
    reminders = ReminderClock(
        calendar, [by_telegram], clock=system_clock, killswitch=kill, also=[relay.announce_reminder]
    )
    briefings = macro = pc_reminders = shop = posts = mail = paper = None
    if bot is not None:
        send = _sender(by_telegram)
        briefings = _optional(
            "Briefings", lambda: _server_briefings(db, duties, calendar, send, kill, policy.parent, mirror)
        )
        macro = _optional("Makro", lambda: _server_macro(db, duties, send, kill, policy.parent))
        from .server_reminders import ServerReminders

        pc_reminders = _optional(
            "PC-Erinnerungen",
            lambda: ServerReminders(mirror, duties, send, clock=system_clock, killswitch=kill),
        )
        pc_here = lambda: any(link.connected(d) for d in duties.devices())  # noqa: E731
        shop = _optional("Shop", lambda: _server_shop(db, send, kill, policy.parent, shop_keys, pc_here))
        posts = _optional(
            "Posten",
            lambda: _server_posts(db, duties, send, kill, policy.parent, store, data_dir, shop_keys),
        )
        post_clock.extend([posts] if posts is not None else [])
        mail = _optional("Mail", lambda: _server_mail(db, send, kill, policy.parent, shop_keys, pc_here))
        from . import server_paper

        built = _optional(
            "Paper-Wache", lambda: server_paper.build(db, duties, send, kill, policy.parent, pc_here)
        )
        if built is not None:
            paper_store, paper = built
    from .artifact_watch import ArtifactWatch

    # always: the store is cleaned without Telegram too; a warning waits until a bot can say it
    artifact_watch = ArtifactWatch(store, db, _sender(by_telegram), clock=system_clock, killswitch=kill)
    app = link.app()
    app.add_routes(artifact_routes(store, registry, whois, killswitch=kill))
    app.add_routes(backup_routes(db, registry, whois, recipient_file=backup_recipient))  # age, for the PC
    brain = snapshot
    if brain is not None:  # PLAN §13: the PC mirrors its brain pages here (read-only, classified again)
        from .brain_snapshot import brain_routes

        app.add_routes(brain_routes(brain, registry, whois, killswitch=kill))

    async def health(request: web.Request) -> web.Response:
        if await whois(request.remote) is None:
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        return web.json_response({"ok": True, "protocol": PROTOCOL, "stopped": kill.is_set()})

    app.router.add_get("/health", health)
    return Core(
        app, db, registry, inbox, outbox, store, kill, data_dir, epochs, bot, relay, reminders, duties,
        briefings, macro, brain, pc_reminders, artifact_watch, shop, posts, mail, paper,
    )  # fmt: skip


def _brain(db: Database, config: Path) -> Any:
    """The brain-snapshot store with the rules of THIS checkout's ``brain_snapshot.yaml`` (protected; a change
    comes with a deployment, which restarts the service). Missing or broken → None (no upload accepted)."""
    from ace_kernel.brain_rules import SnapshotConfigError, load_rules

    from .brain_snapshot import BrainSnapshotStore

    try:
        rules = load_rules(config / "brain_snapshot.yaml")
    except SnapshotConfigError as exc:
        logger.warning(f"Brain-Snapshot aus: {exc}")
        return None
    return BrainSnapshotStore(db, rules)


def _optional(name: str, make: Callable[[], Any]) -> Any:
    """Build one optional server part; a broken one (config, key, bug) is off — logged, never fatal:
    Telegram, the kill switch and the link to the PC start regardless (Codex 44.13). Type only: texts may
    hold secrets."""
    try:
        return make()
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Server-Teil „{name}“ aus: {type(exc).__name__}")
        return None


def _sender(by_telegram: Any) -> Any:
    """``send(text) -> bool``: False when nothing went out for sure (no bot, not paired, Not-Aus right
    before Telegram); any other error is raised — it may have gone out (the caller decides)."""

    async def send(text: str) -> bool:
        try:
            await by_telegram(text)
        except ConnectionError as exc:
            if getattr(exc, "maybe_sent", False):  # Codex 44.08: it may have gone out — the caller decides
                raise
            return False
        return True

    return send


def _server_posts(
    db: Database,
    duties: Duties,
    send: Any,
    kill: KillSwitch,
    config: Path,
    artifacts: ArtifactStore,
    data_dir: Path,
    keys: Callable[[str], str | None] | None,
) -> Any:
    """Planned posts with the PC off, from ``config/social.yaml``; posting off or no channel key on the
    server → None (the PC alone posts, as before)."""
    from .server_posts import PcTokens, ServerPosts
    from .social import PostStore, load_social_settings
    from .social_platforms import YouTubeQuota, platforms

    settings = load_social_settings(config / "social.yaml")
    if settings is None or not settings.enabled or keys is None:
        return None
    tokens = PcTokens(db, system_clock, keys)
    found = platforms(keys, quota=YouTubeQuota(db), tiktok_keys=tokens.get)
    tiktok = any(c.platform == "tiktok" for c in settings.channels.values())
    if not tiktok and not any(platform.connected() for platform in found.values()):
        return None

    def reload() -> Any:
        try:
            return load_social_settings(config / "social.yaml")
        except Exception:  # noqa: BLE001 — a broken file posts nothing (fail-closed)
            return None

    return ServerPosts(
        db, PostStore(db), settings, found, artifacts, duties, send,
        killswitch=kill, clock=system_clock, workdir=data_dir / "post-tmp",
        reload=reload, policy_ok=lambda: publish_auto(config), tokens=tokens,
    )  # fmt: skip


def publish_auto(config: Path) -> bool:
    """Codex 30.02 r1: Noah's „social.publish: ask/deny“ stops the server too. The policy's protected paths
    use ``{repo}`` — without the repo root it raised, and the server read that as „off“ and never posted."""
    from ace_kernel.config import load_policy
    from ace_kernel.policy import Policy

    policy = Policy(load_policy(config / "policy.yaml"), repo_root=config.resolve().parent)
    return policy.rule_for("social.publish")[0] == "auto"


def _server_shop(
    db: Database,
    send: Any,
    kill: KillSwitch,
    config: Path,
    keys: Callable[[str], str | None] | None,
    pc_here: Callable[[], bool],
) -> Any:
    """New orders by Telegram when no PC is there — from ``config/shopify.yaml``; shop off or no keys on the
    server → None (the PC alone polls, as before)."""
    from .server_shop import ServerShop
    from .shopify import ShopClient, ShopStore, ShopTokens, load_shop_settings

    settings = load_shop_settings(config / "shopify.yaml")
    if settings is None or keys is None:
        return None
    tokens = ShopTokens(settings, keys)
    if not tokens.connected():
        return None
    return ServerShop(
        ShopStore(db),
        ShopClient(settings, tokens),
        send,
        pc_here=pc_here,
        clock=system_clock,
        killswitch=kill,
        poll_s=settings.poll_s,
    )


def _server_mail(
    db: Database,
    send: Any,
    kill: KillSwitch,
    config: Path,
    keys: Callable[[str], str | None] | None,
    pc_here: Callable[[], bool],
) -> Any:
    """A mail came by Telegram when no PC is there — from ``config/mail.yaml``; mail off or no login on the
    server → None (the PC alone reads mail, as before)."""
    from .mail import ImapMailbox, MailStore, account_from_keys, load_mail_settings
    from .server_mail import SERVER_MAIL_KEYS, ServerMail

    settings = load_mail_settings(config / "mail.yaml")
    if settings is None or keys is None:
        return None
    account, _missing = account_from_keys(keys, need=SERVER_MAIL_KEYS)
    if account is None:
        return None
    return ServerMail(
        MailStore(db), account.id, settings.inbox, lambda: ImapMailbox(account, settings), send,
        pc_here=pc_here, killswitch=kill,
    )  # fmt: skip


def _server_macro(db: Database, duties: Duties, send: Any, kill: KillSwitch, config: Path) -> Any:
    """Economic-data warnings by Telegram when no PC is there (PLAN §14) — from ``config/macro.yaml``;
    switched off there (or broken) → None."""
    from .macro import MacroService, MacroStore, load_macro_config
    from .server_macro import ServerMacro

    macro_config = load_macro_config(config / "macro.yaml")
    if macro_config is None:
        return None
    service = MacroService(macro_config, MacroStore(db))
    return ServerMacro(service, duties, send, clock=system_clock, killswitch=kill)


def _server_briefings(
    db: Database,
    duties: Duties,
    calendar: Calendar,
    send: Any,
    kill: KillSwitch,
    config: Path,
    mirror: Any = None,
) -> Any:
    """Briefings by Telegram when no PC is there (PLAN §14) — from ``config/schedule.yaml`` of this
    checkout; no slots configured → None. News from ``config/news.yaml`` if it has feeds."""
    from .briefing import BriefingLog, load_schedule
    from .news import NewsService, NewsStore, load_news_config
    from .server_briefing import ServerBriefings

    try:
        schedule = load_schedule(config / "schedule.yaml")
    except Exception as exc:  # noqa: BLE001 — a broken schedule: no server briefings, the rest runs
        logger.warning(f"Server-Briefings aus: schedule.yaml unlesbar ({type(exc).__name__})")
        return None
    if not schedule.slots:
        return None
    news = None
    try:
        news_config = load_news_config(config / "news.yaml")
        if news_config.feeds:
            news = NewsService(news_config, NewsStore(db))
    except Exception as exc:  # noqa: BLE001 — without news the briefing says so
        logger.warning(f"Server-Briefings ohne Nachrichten ({type(exc).__name__})")

    return ServerBriefings(
        schedule,
        BriefingLog(db),
        duties,
        calendar,
        send,
        clock=system_clock,
        killswitch=kill,
        news=news,
        mirror=mirror,
    )


async def serve(
    core: Core, host: str, port: int = DEFAULT_PORT, *, ready: asyncio.Event | None = None
) -> None:
    """Bind (after ``check_bind``) with the core's own TLS certificate (``tls.py``: the PC pins it) and run
    until cancelled (systemd stops the process with SIGTERM). There is no plain-HTTP listener."""
    from . import tls

    bind = check_bind(host)
    context = tls.server_context(core.data_dir)
    runner = web.AppRunner(core.app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, bind, port, reuse_address=REUSE_ADDRESS, ssl_context=context)
    await site.start()
    logger.info(f"Ace-Core lauscht auf https://{bind}:{port} (Link, Artefakte, Health)")
    if ready is not None:
        ready.set()
    ticking = asyncio.create_task(core.epochs.run()) if core.epochs is not None else None
    tasks: list[asyncio.Task[None]] = []
    if core.relay is not None:
        core.relay.announce(core.telegram is not None)  # the PC stops polling only when THIS bot runs
        if core.telegram is None:
            core.relay.hand_back()  # what the core's bot had fetched but not finished goes to the PC
        tasks.append(asyncio.create_task(core.relay.run()))
    if core.reminders is not None:
        tasks.append(asyncio.create_task(core.reminders.run()))
    if core.briefings is not None:
        tasks.append(asyncio.create_task(core.briefings.run()))
    if core.macro is not None:
        tasks.append(asyncio.create_task(core.macro.run()))
    if core.pc_reminders is not None:
        tasks.append(asyncio.create_task(core.pc_reminders.run()))
    if core.artifact_watch is not None:
        tasks.append(asyncio.create_task(core.artifact_watch.run()))
    if core.posts is not None:
        tasks.append(asyncio.create_task(core.posts.run()))
    if core.shop is not None:
        tasks.append(asyncio.create_task(core.shop.run()))
    if core.mail is not None:
        tasks.append(asyncio.create_task(core.mail.run()))
    if core.paper is not None:
        tasks.append(asyncio.create_task(core.paper.run()))
    if core.telegram is not None:
        bot, relay = core.telegram, core.relay

        async def poll_after_handover() -> None:
            if relay is not None:
                await relay.until_handed_over()  # never two pollers (they would run a message twice)
            await bot.run()

        tasks.append(asyncio.create_task(poll_after_handover()))
        paired = "" if core.telegram.owner else " — noch nicht gekoppelt"
        logger.info(f"Telegram läuft auf dem Server{paired}")
    try:
        # Codex 44.13: every loop catches its own errors and runs until stopped; one that ENDS is a bug.
        # The process then exits with an error and systemd (Restart=on-failure) starts the core again,
        # instead of running on without Telegram or reminders and nobody noticing.
        watched = [*tasks, *([ticking] if ticking is not None else [])]
        if watched:
            done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
            ended = next(iter(done))
            error = None if ended.cancelled() else ended.exception()
            reason = type(error).__name__ if error else "Ende"
            logger.error(f"Ein Server-Dienst hat aufgehört ({reason}) — Core startet neu")
            raise RuntimeError("Server-Dienst beendet")
        await asyncio.Event().wait()
    finally:
        for service in (
            core.telegram,
            core.relay,
            core.reminders,
            core.briefings,
            core.macro,
            core.pc_reminders,
            core.artifact_watch,
            core.shop,
            core.posts,
            core.mail,
            core.paper,
        ):
            if service is not None:
                service.stop()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if core.epochs is not None:
            core.epochs.stop()
        if ticking is not None:  # the round in its thread finishes before the database goes away: no timeout,
            with contextlib.suppress(Exception):  # cancelling would not stop that thread (Codex round 2)
                await ticking
        await runner.cleanup()
