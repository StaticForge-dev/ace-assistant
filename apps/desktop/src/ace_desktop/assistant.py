"""Vertical path: text command → reflex → policy → tool(s) → audit (PLAN build plan, M1/M2).

Only sentences the reflex layer (``reflex/``, port of Ace 1 ``brain/fastpath.py``) fully recognises
are executed; nothing is guessed. One sentence can yield several tool calls ("Öffne YouTube und
Twitch"); each runs through the kernel executor, so policy, kill switch and audit apply per call.
The LLM brain arrives with voice in M3.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ace_kernel import Kernel, build_kernel, pc_guard
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.executor import RUNNING_CONTEXT, Outcome
from ace_kernel.reminders import day_bounds, day_text, spoken_moment
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from loguru import logger

from . import keys, reflex
from .paths import data_dir as default_data_dir
from .paths import repo_root
from .reflex.reminders import BERLIN
from .reflex.reminders import resolve as resolve_reminder
from .tools import (
    Spoken,
    ToolEnv,
    analytics,
    apps,
    brain,
    browser,
    budget,
    clipboard,
    connectors,
    content,
    crm,
    dev,
    files,
    focus,
    hands,
    load_apps_config,
    macro,
    mail,
    media,
    news,
    pine,
    places,
    register_all,
    screen,
    shell,
    shop,
    studio,
    trading,
    ui,
    uia,
    windows,
)

CHAIN = "desktop-noah"
STOP_REASON = "Not-Aus (Stimme)"
STOPPED_TEXT = "Not-Aus ist aktiv. Ich ändere nichts mehr, bis du „Not-Aus aufheben“ sagst."
#: Every M2 tool module (PLAN §10). Registered into the kernel's registry, so the executor sees them.
#: ``screen``/``hands`` are M2b: Ace looks at the screen and clicks himself when nothing cleaner works.
DESKTOP_TOOLS = (
    apps.register,
    windows.register,
    files.register,
    places.register,
    shell.register,
    media.register,
    browser.register,
    uia.register,
    focus.register,
    macro.register,
    mail.register,
    shop.register,
    content.register,
    analytics.register,
    budget.register,
    clipboard.register,
    crm.register,
    dev.register,
    brain.register,
    connectors.register,
    studio.register,
    trading.register,
    pine.register,
    news.register,
    ui.register,
    screen.register,
    hands.register,
)


def build_registry(notes_dir: Path, calendar: Calendar | None = None) -> ToolRegistry:
    registry = ToolRegistry()

    @registry.tool(domain="notes", operation="write", mutating=True, name="notes.add")
    def add(text: str) -> str:
        """Hängt eine Notiz an Noahs Notizdatei an."""
        notes_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        with (notes_dir / "notizen.md").open("a", encoding="utf-8") as fh:
            fh.write(f"- {stamp} {text.strip()}\n")
        return Spoken("Notiert.")

    @registry.tool(domain="time", operation="read", mutating=False, name="time.now")
    def now() -> str:
        """Sagt die aktuelle Uhrzeit."""
        return datetime.now().strftime("Es ist %H:%M Uhr.")

    if calendar is None:
        return registry

    @registry.tool(domain="calendar", operation="write", mutating=True, name="calendar.remind")
    def remind(text: str, day: str = "", time: str = "", in_minutes: int = 0) -> str:
        """Legt eine Erinnerung an (gesprochene Zeit, z. B. morgen um 10:00 oder in 20 Minuten)."""
        args: dict[str, object] = {"text": text}
        if in_minutes:
            args["in_minutes"] = in_minutes
        if day:
            args["day"] = day
        if time:
            args["time"] = time
        current = datetime.now(BERLIN)
        moment = resolve_reminder(args, current)  # ValueError → the executor reports it in German
        calendar.add_reminder(text, moment)
        return Spoken(f"Ich erinnere dich {spoken_moment(moment, current)}.")

    @registry.tool(domain="calendar", operation="write", mutating=True, name="calendar.timer")
    def timer(minutes: int) -> str:
        """Startet einen Timer über die angegebenen Minuten."""
        calendar.add_timer(minutes)
        unit = "Minute" if minutes == 1 else "Minuten"
        return Spoken(f"Timer läuft: {minutes} {unit}.")

    @registry.tool(domain="calendar", operation="read", mutating=False, name="calendar.day")
    def day_plan(day: str = "heute") -> str:
        """Sagt, was heute oder morgen im Kalender steht."""
        return Spoken(day_text(day, calendar.between(*day_bounds(day, datetime.now(BERLIN)))))

    return registry


_targets_cache: dict[tuple[Path, Path], tuple[tuple[int, int], reflex.Targets]] = {}


def _mtime(path: Path) -> int:
    return path.stat().st_mtime_ns if path.exists() else -1


def installed_programs(cache: Path) -> list[str]:
    """Display names from the app index cache ``apps.open`` keeps (Start menu + shortcuts); [] if none."""
    try:
        data = json.loads(cache.read_text("utf-8"))
        return [str(entry[0]) for entry in (*data.get("start_apps", ()), *data.get("shortcuts", ()))]
    except (OSError, ValueError, TypeError, IndexError, AttributeError):
        return []  # no cache yet (first start) or a broken one: config targets still work


def load_targets(config_dir: Path | None = None, data_dir: Path | None = None) -> reflex.Targets:
    """Open targets from ``config/apps.yaml`` plus every installed program (app index cache); re-read only
    when one of the files changed (mtime)."""
    path = (config_dir or repo_root() / "config") / "apps.yaml"
    cache = (data_dir or repo_root() / "data") / "cache" / "app_index.json"
    stamp = (_mtime(path), _mtime(cache))
    cached = _targets_cache.get((path, cache))
    if cached is None or cached[0] != stamp:
        targets = reflex.Targets.from_config(load_apps_config(path), installed_programs(cache))
        cached = (stamp, targets)
        _targets_cache[(path, cache)] = cached
    return cached[1]


def build_desktop_kernel(
    data_dir: Path | None = None,
    config_dir: Path | None = None,
    *,
    desktop_tools: bool = False,
    hud: Any = None,
    evidence_key: Any = None,
    ask_noah: Any = None,
) -> Kernel:
    """``desktop_tools=True`` registers the real PC tools (apps, windows, files, shell, media, browser,
    UIA, focus, ui); without it only notes/time exist (tests bring their own stand-ins). ``hud`` is the
    HudHub of the voice server — without it ``ui.open_window`` answers "Ace-OS ist nicht verbunden".
    ``ask_noah`` = the voice server's way to put a call from a background thread on Noah's card
    (``ToolEnv.ask_noah``; the Higgsfield price question, M9c)."""
    data = data_dir or default_data_dir()
    config = config_dir or repo_root() / "config"
    db = Database(data / "desktop.db")
    calendar = Calendar(db)
    kernel = build_kernel(
        config_dir=config,
        data_dir=data,
        host="desktop",
        chain=CHAIN,
        registry=build_registry(data / "notes", calendar),
        secret_values=keys.secret_values,
        # the real PC: the key from the Credential Manager; a caller with its own folder brings its own key
        # (none → sensitive changes are refused, PLAN §12)
        evidence_key=(lambda: keys.evidence_key(data / "evidence.lock"))
        if data_dir is None
        else evidence_key,
    )
    keys.secret_values()
    kernel.executor.epoch = epoch_gate(data, config)  # None until the PC is enrolled at a core (PLAN §13)
    from .tools import memory as memory_tools

    env = build_tool_env(kernel, data, config, hud=hud, ask_noah=ask_noah) if desktop_tools else None
    memory_tools.register(kernel, hud, keys.secret_values, brain=env.brain if env is not None else None)
    if env is not None:
        register_all(kernel.registry, env, DESKTOP_TOOLS)
        register_operator(kernel, data, hud)
    return kernel


def epoch_gate(data: Path, config: Path) -> Any:
    """Policy-Epoch (PLAN §13): once the PC is enrolled at a core (``link.json`` exists), autonomous changes
    need a fresh signed epoch from the core. Enrolled stays enrolled (Codex review 2026-10-17): an unreadable
    ``link.json``, a missing or broken key: the gate then never sees a valid epoch, autonomous changes stay
    paused; leaving the core means deleting ``link.json`` on purpose. Noah's live actions are never affected.
    The highest epoch seen is kept in ``data/epoch_state.json`` so no old statement counts after a restart."""
    from ace_kernel.epoch import EpochGate, policy_hash

    path = data / "link.json"
    if not path.exists():
        return None
    key = b""
    try:
        link = json.loads(path.read_text("utf-8"))
        key = bytes.fromhex(str(link["core_signing_key"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass  # enrolled, but no usable key yet: paused, never free
    return EpochGate(
        public_key=key, own_policy=policy_hash(config / "policy.yaml"), state=data / "epoch_state.json"
    )


def register_operator(kernel: Kernel, data: Path, hud: Any = None, build: Any = None) -> None:
    """``pc.do``: the operator loop as ONE tool, so the voice brain can hand over anything that needs looking
    and clicking. Policy asks once per task; inside the run the operator
    itself keeps to that task (``operator.outside_task``). The camera/vision stack is built on first use."""
    made: list[Any] = []
    decide = pc_guard.decider(kernel.policy)

    def task_rules(args: dict[str, Any]) -> set[str]:
        """The money/account rules the task names — in Noah's words or in the window title read out with the
        approval. Exactly these (if the policy only asks for them) are covered inside the run."""
        goal = str(args.get("goal") or "")
        # the run types only text that stands literally in the goal: a card number or IBAN there = typing it
        return (
            pc_guard.action_rules(goal)
            | pc_guard.typed_rules(goal)
            | ({"ace.self"} if uia.touches_ace(goal) else set())  # "ändere policy.yaml …" is never a task
            | pc_guard.place_rules(str(args.get("title") or ""))
        )

    def unbound(args: dict[str, Any]) -> str | None:
        """Only a task bound to ONE concrete window may be approved (``operator.bind_window``) — and never a
        task that is about something ``policy.yaml`` blocks ("lösch mein Konto", "zahl mir das aus")."""
        rules = task_rules(args)
        found = pc_guard.verdict(rules, decide)
        if found is not None:
            return f"rule:{found[1]}"
        return None if re.fullmatch(r"hwnd:\d+", str(args.get("window", ""))) else "blocked"

    @kernel.registry.tool(domain="pc", operation="do", mutating=True, name="pc.do", risk_for=unbound)
    def do(goal: str, window: str = "", title: str = "") -> str:
        """Erledigt einen Auftrag direkt am Bildschirm: Ace sieht hin, klickt, scrollt und prüft selbst.

        goal: der Auftrag in Noahs Worten, inklusive jedes Textes, der getippt werden soll. window: Titel oder
        Programm (leer = das Fenster vorn) — Ace legt es vor der Freigabe auf genau ein Fenster fest. title:
        wird dabei gesetzt, nur zum Vorlesen.
        """
        if not made:
            made.append((build or build_screen_operator)(kernel, data, hud))
        from .agents import activity
        from .operator import Finished

        # the approval covers the steps in THIS window, and only while it runs — plus the money/account rules
        # the task itself named (never a blocked one: every step is checked again, plan-audit 3.23)
        rules = task_rules({"goal": goal, "title": title})
        with hands.task_grant(window, rules), activity("operator", "Auftrag am Bildschirm"):
            run = made[0].run(goal, window)
        if not run.done:
            raise RuntimeError(run.summary())
        answer = Finished(run.summary())
        answer.run = run
        return answer

    # no rule in policy.yaml: ``default: ask``, and a new rule would change the policy hash the core signs
    @kernel.registry.tool(domain="pc", operation="replay", mutating=True, name="pc.replay", risk_for=unbound)
    def replay(goal: str, window: str, program: str, steps: list[dict[str, Any]], title: str = "") -> str:
        """Spielt eine gespeicherte Bildschirm-Aufgabe ab: genau diese Schritte in diesem Fenster.

        Ohne Modell. Ruft nur ``routines.play`` auf; die Freigabe bindet Auftrag, Schritte und Fenster.
        """
        from .agents import activity
        from .operator import OperatorError, repeatable
        from .tools.locate import no_model

        if not repeatable(goal, steps):
            raise OperatorError("Diese gespeicherten Schritte gehören nicht zum Auftrag — nichts ausgeführt.")
        if not made:
            made.append((build or build_screen_operator)(kernel, data, hud))
        rules = task_rules({"goal": goal, "title": title})
        with hands.task_grant(window, rules), no_model(), activity("operator", "Routine am Bildschirm"):
            run = made[0].replay(goal, window, steps, program, ctx=RUNNING_CONTEXT.get())
        if not run.done:
            raise RuntimeError(run.summary())
        return Spoken(run.summary())


def _arena_rules() -> Any:
    """Noah 25.11.: the arena reads his Brain's trading rulebook before every look — no vault, no rulebook."""
    from . import arena as arena_mod
    from .paths import local_paths

    vault_root = local_paths().get("vault")
    return arena_mod.brain_rules(vault_root) if vault_root is not None else None


def _arena_library() -> Any:
    """Noah 18.12.: the arena reads the tactics Ace's daily trading research wrote into the Brain."""
    from . import tactics
    from .paths import local_paths

    vault_root = local_paths().get("vault")
    return (lambda: tactics.library(vault_root)) if vault_root is not None else None


def _arena_brake() -> str | None:
    """The weekly brake the Brain run already has (M10e): at 85 % of Noah's Claude week the arena pauses
    until the reset — his own words to Ace never run through it."""
    from zoneinfo import ZoneInfo

    from .limits import WATCH

    week = WATCH.braked("claude")
    if week is None:
        return None
    used, reset = week
    local = reset.astimezone(ZoneInfo("Europe/Berlin"))
    day = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")[local.weekday()]
    return f"pausiert — Claude-Woche bei {used * 100:.0f} %, weiter {day} {local:%H:%M} (Bremse bei 85 %)"


def _arena_db(data: Path) -> Database | None:
    """The Paper-Arena's own account (``arena.db``) — None until the arena ever ran."""
    path = data / "arena.db"
    return Database(path) if path.is_file() else None


def build_tool_env(
    kernel: Kernel, data: Path, config: Path, *, hud: Any = None, ask_noah: Any = None
) -> ToolEnv:
    """What the desktop tools get to work with. Built the same way wherever it is needed (services too);
    all state lives in the database, so a second env is a second handle, never a second truth."""
    db = Database(data / "desktop.db")
    env = ToolEnv(
        policy=kernel.policy,
        killswitch=kernel.killswitch,
        data_dir=data,
        apps_config=load_apps_config(config / "apps.yaml"),
        hud=hud,
        news=build_news_service(db, config),
        macro=(macro := build_macro_service(db, config)),
        radar=build_macro_radar(db, macro) if macro is not None else None,
        calendar=Calendar(db),
        config_dir=config,
        router=kernel.router,
        mail=build_mail_desk(kernel, db, data, config),
        shop=build_shop_desk(kernel, db, config),
        content=(content_desk := build_content_desk(kernel, db, config)),
        crm=(leads := build_crm(db)),
        demo=build_demo_desk(kernel, leads, data),
        scout=build_lead_scout(kernel, db, leads),
        dev=build_dev_desk(kernel, db),
        analytics=build_analytics_desk(kernel, db, config, content_desk, leads),
        brain=build_brain_keeper(kernel, db, config),
        connectors=build_connector_desk(kernel, config, data),
        studio=build_studio_desk(kernel, config, data),
        trading=build_trading_desk(kernel, db, config, macro),
        ask_noah=ask_noah,
    )
    if env.analytics is not None and env.trading is not None:  # paper result beside revenue (Codex 6.30)
        env.analytics.paper = env.trading.paper
    return env


def brain_missing(config_dir: Path, *, started: bool = True) -> str | None:
    """PLAN 1.119: why the Brain-Keeper cannot work — None when it can (or brain.yaml switched it off).
    ``started``: Ace built the keeper at its start (a vault that only appears later needs a restart)."""
    from .brain_keeper import load_brain_settings
    from .limits import WATCH
    from .paths import local_paths

    if load_brain_settings(config_dir / "brain.yaml") is None:
        return None  # off on purpose, not „nicht verbunden“
    vault_root = local_paths().get("vault")
    if vault_root is None or not (vault_root / "wiki").is_dir():
        return "Vault nicht gefunden (OneDrive synchronisiert? config/paths.yaml → vault)"
    if WATCH.state("claude").state == "login":
        return "Claude abgemeldet — einmal „claude“ im Terminal starten und anmelden"
    return None if started else "Brain-Keeper beim Start nicht gestartet — Ace einmal neu starten"


def build_brain_keeper(kernel: Kernel, db: Database, config_dir: Path) -> Any:
    """The daily vault run (M6f) from ``config/brain.yaml``; off or no vault folder → None."""
    from .brain_keeper import RUBRICS, BrainKeeper, Researcher, Vault, collect_mistakes, load_brain_settings
    from .paths import local_paths

    settings = load_brain_settings(config_dir / "brain.yaml")
    vault_root = local_paths().get("vault")
    if settings is None or vault_root is None or not (vault_root / "wiki").is_dir():
        return None
    from .arena_rules import Rulebook
    from .brain_ingest import Ingest

    vault, researcher = Vault(vault_root), Researcher(router=kernel.router)
    rulebook = Rulebook(
        db=db, vault=vault, researcher=researcher, arena_db=lambda: _arena_db(default_data_dir())
    )
    return BrainKeeper(
        db=db,
        vault=vault,
        researcher=researcher,
        killswitch=kernel.killswitch,
        rubrics=tuple(r for r in RUBRICS if r.kind in settings.rubrics),
        hour=settings.hour,
        extras=_markt_puls_extras(db, config_dir),
        ingest=Ingest(db=db, vault=vault, researcher=researcher),
        plan=default_data_dir() / "brain_plan.json",
        mistakes=lambda day: collect_mistakes(
            kernel.audit, kernel.db, db, day, arena_db=_arena_db(default_data_dir())
        ),
        scripts=_vault_scripts(settings.scripts),
        link_names=_brain_names(),  # M10: learning pages link only to notes that exist
        rulebook=rulebook,
    )


def _markt_puls_extras(db: Database, config_dir: Path) -> dict[str, Any]:
    """PLAN §14: the Makro-Radar's „Event-Check“ goes into the Markt-Puls — written from Ace's own data."""
    macro = build_macro_service(db, config_dir)
    radar = build_macro_radar(db, macro) if macro is not None else None
    if radar is None:
        return {}

    def event_check_now() -> str:
        from ace_core.event_check import event_check

        return event_check(radar, datetime.now(UTC), BERLIN)

    return {"markt_puls": event_check_now}


def build_mail_desk(kernel: Kernel, db: Database, data: Path, config_dir: Path) -> Any:
    """The mail desk from ``config/mail.yaml`` (M6b); missing or ``enabled: false`` → None (no mail tools, no
    watcher). Missing keys do not stop it: the window then says "nicht verbunden"."""
    from ace_core.mail import MailStore, load_mail_settings

    from .mail_desk import MailDesk
    from .mail_worker import MailWorker

    settings = load_mail_settings(config_dir / "mail.yaml")
    if settings is None:
        return None
    return MailDesk(
        kernel=kernel,
        store=MailStore(db),
        settings=settings,
        keys_get=keys.get,
        secrets=keys.secret_values,
        data_dir=data,
        worker=MailWorker(router=kernel.router, soul_path=config_dir / "SOUL.md"),
    )


def build_crm(db: Database) -> Any:
    """The small CRM (PLAN §8 Business): leads + website deals, on the PC until the VPS core runs."""
    from ace_core.crm import CrmStore

    return CrmStore(db)


def build_dev_desk(kernel: Kernel, db: Database) -> Any:
    """The Dev agent (PLAN §8): its clone lives OUTSIDE the repository, under %LOCALAPPDATA%\\Ace\\dev."""
    import os

    from .dev_agent import DevDesk, DevStore

    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return None  # no place outside the repository for the clone → no Dev agent
    return DevDesk(
        store=DevStore(db),
        repo=repo_root(),
        workdir=Path(local) / "Ace" / "dev",
        router=kernel.router,
        killswitch=kernel.killswitch,
    )


def build_lead_scout(kernel: Kernel, db: Database, crm: Any) -> Any:
    """Lead research (PLAN §8, plan-audit 1.17): web-only Claude CLI → suggestions Noah takes into the CRM."""
    from .brain_keeper import Researcher
    from .lead_scout import LeadScout

    return LeadScout(db, crm, Researcher(router=kernel.router, timeout_s=600.0))


def build_demo_desk(kernel: Kernel, crm: Any, data: Path) -> Any:
    """Demo websites for leads (PLAN §8 Business): a sealed HTML page + offer outline (subscription)."""
    from .demo_desk import DemoDesk

    return DemoDesk(crm=crm, root=data / "demos", router=kernel.router, killswitch=kernel.killswitch)


_TIKTOK: list[Any] = []
_TIKTOK_LOCK = threading.Lock()


def tiktok_keys() -> Any:
    """ONE TikTok token renewal per process for drafts and stats (TikTok may rotate the refresh token) —
    created under a lock, also when both desks start at once (Codex 4.11.)."""
    from ace_core.social_platforms import TikTokTokens

    with _TIKTOK_LOCK:
        if not _TIKTOK:
            _TIKTOK.append(TikTokTokens(keys.get, keys.store).get)
        return _TIKTOK[0]


def build_analytics_desk(
    kernel: Kernel, db: Database, config_dir: Path, content_desk: Any = None, crm: Any = None
) -> Any:
    """Revenue + video numbers (M6e) from what is really there: the shop's orders, Noah's own entries, the
    post journal and YouTube Analytics once YouTube is connected."""
    from ace_core.shopify import ShopStore, load_shop_settings
    from ace_core.social_platforms import YouTube, YouTubeQuota

    from .analytics_desk import AnalyticsDesk
    from .ig_comments import CommentWatch
    from .social_stats import InstagramStats, TikTokStats, load_profiles
    from .time_log import TimeLog, TrackingConfig

    shop = ShopStore(db) if load_shop_settings(config_dir / "shopify.yaml") is not None else None
    posts = content_desk.posts if content_desk is not None else None
    instagram = InstagramStats(keys.get)
    desk = AnalyticsDesk(
        kernel=kernel, db=db, shop_store=shop, posts=posts, crm=crm,
        youtube=YouTube(keys.get, quota=YouTubeQuota(db)),
        time_log=TimeLog(db), tracking=TrackingConfig.load(config_dir / "time_tracking.yaml"),
        instagram=instagram, tiktok=TikTokStats(tiktok_keys()),
        profiles=load_profiles(config_dir / "analytics.yaml"),
    )  # fmt: skip
    desk.comments = CommentWatch(db=db, instagram=instagram)  # PLAN §14: IG comments by polling
    if kernel.registry.get("browser.read") is not None:
        desk.browser_read = lambda url: _browser_read(kernel, url)
    return desk


def _browser_read(kernel: Kernel, url: str) -> str:
    """PLAN §14 analytics fallback: one public page through the kernel's own ``browser.read`` (Ace's Chrome
    profile, policy, kill switch, audit) — the text only feeds fixed number patterns, never a model."""
    from ace_kernel.taint import ExecContext

    outcome = kernel.executor.execute("browser.read", {"url": url}, ExecContext(actor="ace", live=False))
    if not outcome.ok:
        raise RuntimeError((outcome.error or {}).get("message", "Browser-Lesen abgelehnt"))
    return str(outcome.result)


def build_performance_keeper(db: Database, content_desk: Any) -> Any:
    """PLAN §13b: the posted videos' YouTube numbers daily into the Brain (``performance.py``). The vault is
    looked up on every run — it may appear later (OneDrive)."""
    from ace_core.social_platforms import YouTube, YouTubeQuota

    from .brain_keeper import Vault
    from .paths import local_paths
    from .performance import PerformanceKeeper
    from .social_stats import TikTokStats

    def vault() -> Any:
        root = local_paths().get("vault")
        return Vault(root) if root is not None and (root / "wiki").is_dir() else None

    from .series_vote import SeriesVotes

    posts = content_desk.posts if content_desk is not None else None

    def own_channels() -> list[str]:  # Ace's own "A or B?" comment must never vote
        chans = content_desk.settings.channels.values() if content_desk is not None else ()
        return [c.account_id for c in chans if c.platform == "youtube" and c.account_id]

    return PerformanceKeeper(
        votes=SeriesVotes(default_data_dir() / "series_votes.json"),
        own_channels=own_channels,
        db=db,
        posts=posts,
        youtube=YouTube(keys.get, quota=YouTubeQuota(db)),
        vault=vault,
        tiktok=TikTokStats(tiktok_keys()),
    )


def build_content_desk(kernel: Kernel, db: Database, config_dir: Path) -> Any:
    """Clips + posting (M6d). Always there (ClipCutter works without any account); posting stays off until
    ``config/social.yaml`` is enabled with channels."""
    from ace_core.social import load_social_settings
    from ace_core.social_platforms import YouTubeQuota, platforms

    from .content_desk import ContentDesk, codex_reviewer

    return ContentDesk(
        kernel=kernel,
        db=db,
        settings=load_social_settings(config_dir / "social.yaml"),
        platforms=platforms(keys.get, quota=YouTubeQuota(db), tiktok_keys=tiktok_keys()),  # PLAN §3: YT quota
        reviewer=codex_reviewer,
        tiktok_lease=tiktok_keys().__self__.lease,
    )


def build_shop_desk(kernel: Kernel, db: Database, config_dir: Path) -> Any:
    """The shop desk from ``config/shopify.yaml`` (M6c); missing or ``enabled: false`` → None (no shop tools,
    no order clock). A missing token does not stop it: the window then says "nicht verbunden"."""
    from ace_core.shopify import ShopStore, load_shop_settings

    from .shop_desk import ShopDesk

    settings = load_shop_settings(config_dir / "shopify.yaml")
    if settings is None:
        return None
    from .shop_blockers import BlockerStore

    blockers = BlockerStore(db, config_dir / "shopify.yaml")
    return ShopDesk(
        kernel=kernel, store=ShopStore(db), settings=settings, keys_get=keys.get, blockers=blockers
    )


def arena_trading_config(cfg: Any) -> Any:
    """The paper arena's own rules out of the main trading config (which stays as it is).
    Noah 24.11.: the arena also trades the young markets (``arena_extra``)."""
    from dataclasses import replace
    from datetime import timedelta
    from decimal import Decimal

    wide = replace(cfg, allowlist=cfg.allowlist + cfg.arena_extra, arena_extra=())
    lim = cfg.arena
    if lim is None:
        return wide
    return replace(
        wide,
        risk_pct=lim.risk_pct,
        max_position_pct=lim.max_position_pct,
        daily_loss_pct=Decimal(100000),  # = no daily stop (the gate compares loss against equity × this)
        max_trades_per_day=lim.max_trades_per_day,
        min_stop_pct=lim.min_stop_pct,
        cooldown_after_loss=timedelta(0),
        session=None,
        tiers=False,
    )


def build_trading_desk(kernel: Kernel, db: Database, config_dir: Path, macro: Any = None) -> Any:
    """Paper trading (M6g) from ``config/trading.yaml`` (protected); missing → None. A broken file raises at
    every use (the gate never runs on guessed rules)."""
    from ace_core.trading import ARENA_WALK_TTL, Market, PaperDesk, load_trading_config

    from .trading_view import Scanner, TradingDesk, news_rule

    path = config_dir / "trading.yaml"
    if not path.is_file():
        return None

    def config() -> Any:
        return load_trading_config(path)

    paper = PaperDesk(
        db=db, config=config, market=Market(), killswitch=kernel.killswitch, news_block=news_rule(macro)
    )
    from ace_core.playbook import SignalBook, load_playbook_config

    from . import arena as arena_mod
    from .brain_keeper import Researcher
    from .paths import data_dir

    researcher = Researcher(router=kernel.router)
    news = news_rule(macro)
    arena_db = Database(data_dir() / "arena.db")

    def arena_config() -> Any:
        return arena_trading_config(config())

    def arena_news(now: Any, until: Any = None) -> str | None:
        """The shared news block, except in the loose arena: Noah wants trades INTO releases to learn how
        the market reacts (18.12.)."""
        if config().arena is not None:
            return None
        return news(now) if until is None else news(now, until)

    arena_desk = PaperDesk(
        db=arena_db,
        config=arena_config,
        market=Market(),
        killswitch=kernel.killswitch,
        news_block=arena_news,
        walk_ttl=ARENA_WALK_TTL,
    )
    from . import occasions as occasions_mod

    sources = [occasions_mod.TrumpPosts(), occasions_mod.Headlines(arena_db)]
    if macro is not None:
        sources.insert(0, occasions_mod.release_occasions(macro, build_macro_radar(db, macro)))
    live = Market()
    arena = arena_mod.Arena(
        arena_desk, arena_config,
        lambda text, go: researcher.ask(text, go, arena_mod.SYSTEM, "", "sensitive"),
        db=arena_db, rival=paper, news=arena_news, occasions=occasions_mod.combined(*sources),
        quote=lambda symbol: live.quote(symbol).price,
        rules=_arena_rules(),
        brake=_arena_brake,
        library=_arena_library(),
    )  # fmt: skip
    scanner = None
    if load_playbook_config(path) is not None:
        from ace_core.setup_lab import SYSTEM, SetupLab

        scanner = Scanner(
            paper,
            config,
            lambda: load_playbook_config(path),
            SignalBook(db),
            data_dir() / "playbook_report.json",
            lab=SetupLab(
                db,
                cfg=lambda: load_playbook_config(path),
                trading=config,
                ask=lambda text, go: researcher.ask(text, go, SYSTEM, "", "sensitive"),
                cache=data_dir() / "cache" / "candles",
            ),
        )
    return TradingDesk(paper, config, scanner, arena)


def build_studio_desk(kernel: Kernel, config_dir: Path, data: Path) -> Any:
    """Higgsfield studio (M6i): idea from the newest trend page; the paid video needs the Core — there is no
    Core client on the desktop until the VPS (M5d), so the gate is None and every paid call is refused."""
    from ace_kernel.connectors import load_connectors, load_manifest

    from .brain_keeper import Vault
    from .connectors import probe
    from .paths import local_paths
    from .studio_desk import StudioDesk

    vault_root = local_paths().get("vault")
    if not (config_dir / "connectors.yaml").is_file():
        return None
    vault = Vault(vault_root) if vault_root is not None and (vault_root / "wiki").is_dir() else None
    return StudioDesk(
        vault=vault,
        connectors=lambda: load_connectors(config_dir / "connectors.yaml"),
        manifest=lambda: load_manifest(data / probe.MANIFEST_FILE),
        gate=None,
        core=None,
        router=kernel.router,
        killswitch=kernel.killswitch,
        workdir=data / "studio",
    )


def build_connector_desk(kernel: Kernel, config_dir: Path, data: Path) -> Any:
    """Connector hub (M6i): status window, daily probe, read-only jobs; no connectors.yaml → None."""
    from .connectors.desk import ConnectorDesk

    if not (config_dir / "connectors.yaml").is_file():
        return None
    return ConnectorDesk(
        config_dir=config_dir, data_dir=data, killswitch=kernel.killswitch, audit=kernel.audit
    )


def build_marketing_desk(kernel: Kernel, db: Database, config_dir: Path) -> Any:
    """Daily shop content package (M6f, ex ``shop-marketing``); off or no marketing folder → None."""
    from .brain_keeper import Vault
    from .marketing_desk import MarketingDesk, load_marketing_settings
    from .paths import local_paths

    settings = load_marketing_settings(config_dir / "marketing.yaml")
    paths = local_paths()
    root, vault_root = paths.get("shop_work"), paths.get("vault")
    if settings is None or root is None or not (root / "marketing" / "ausgabe").is_dir():
        return None
    vault = Vault(vault_root) if vault_root is not None and (vault_root / "wiki").is_dir() else None
    return MarketingDesk(
        root=root, vault=vault, db=db, router=kernel.router, killswitch=kernel.killswitch, hour=settings.hour
    )


def build_order_folders(kernel: Kernel, shop_desk: Any) -> Any:
    """Order folders + intake mail (M6f, ex ``shop-auftraege`` stage 0); no shop or no folder → None."""
    from .order_folders import OrderFolders
    from .paths import local_paths

    root = local_paths().get("shop_work")
    if shop_desk is None or root is None or not (root / "auftraege").is_dir():
        return None
    return OrderFolders(root=root, store=shop_desk.store, killswitch=kernel.killswitch)


def build_order_builder(kernel: Kernel) -> Any:
    """Stages 2–4 of a service order (``order_build``); no shop folder → None."""
    from .order_build import OrderBuilder
    from .paths import local_paths

    root = local_paths().get("shop_work")
    if root is None or not (root / "auftraege").is_dir():
        return None
    return OrderBuilder(root=root, router=kernel.router, killswitch=kernel.killswitch)


def build_macro_service(db: Database, config_dir: Path) -> Any:
    """The economic calendar from ``config/macro.yaml``; missing or disabled → None (no tools, no clock)."""
    from ace_core.macro import MacroService, MacroStore, load_macro_config

    config = load_macro_config(config_dir / "macro.yaml")
    return MacroService(config, MacroStore(db)) if config is not None else None


def build_macro_radar(db: Database, macro: Any) -> Any:
    """The Makro-Radar (official T+0 values, event study, calibration) on top of the calendar. A broken
    methodology file means no radar — the calendar and its warnings keep working."""
    from ace_core.event_study import load_methodology
    from ace_core.macro_radar import MacroRadar

    try:
        methodology = load_methodology("v1")
        return MacroRadar(
            db,
            macro.config,
            methodology,
            bls_key=lambda: keys.get("BLS_API_KEY"),
            bea_key=lambda: keys.get("BEA_API_KEY"),
        )
    except Exception as exc:  # noqa: BLE001 — methodology, migration, anything: the calendar keeps working
        from loguru import logger

        logger.warning(f"Makro-Radar aus: {exc}")
        return None


def build_news_service(db: Database, config_dir: Path) -> Any:
    """The news service from ``config/news.yaml``; no feeds configured → None (the tools stay away)."""
    from ace_core.news import NewsService, NewsStore, load_news_config

    news_config = load_news_config(config_dir / "news.yaml")
    if not news_config.feeds:
        return None
    return NewsService(news_config, NewsStore(db))


def trigger_stop(kernel: Kernel, reason: str, *, channel: str, relayed: bool = False) -> None:
    """The Not-Aus from any of Noah's channels (voice, hotkey, Telegram): kill switch first, then the audit
    line — a failing audit must never keep the stop from holding."""
    if relayed:  # came from the core (Telegram, M5d): never counts as a stop triggered on this PC
        kernel.killswitch.trigger(reason, relayed=True)
    else:
        kernel.killswitch.trigger(reason)
    ctx = ExecContext(actor="noah", host="desktop")
    ctx.add_provenance("noah")
    kernel.audit.append(
        kind="killswitch.triggered",
        domain="killswitch",
        actor="noah",
        payload={"reason": reason, "channel": channel},
        provenance=ctx.provenance,
    )


#: a remote release (Telegram via the core) that came after a newer stop on this PC (M5d, Codex)
KEPT_STOP = (
    "Der Not-Aus wurde am PC neu ausgelöst, nachdem du /weiter gedrückt hast — er bleibt an. Aufheben am PC: "
    "„Not-Aus aufheben“ oder Knopf in Ace-OS, oder nochmal /weiter."
)


def release_stop(kernel: Kernel, *, channel: str, known_local: str | None = None) -> str:
    """Noah lifts the Not-Aus (voice „Not-Aus aufheben“, the button in Ace-OS, Telegram /weiter). Audited with
    the channel; says the TRUE state afterwards, never just „aus“ (live test 2026-10-14). ``known_local`` (a
    release relayed by the core): lift only if no stop was triggered on this PC after that one (atomic)."""
    if not kernel.killswitch.is_set():
        return "Der Not-Aus war nicht aktiv. Alles läuft normal."
    ctx = ExecContext(actor="noah", host="desktop")
    ctx.add_provenance("noah")
    try:
        kernel.audit.append(
            kind="killswitch.cleared",
            domain="killswitch",
            actor="noah",
            payload={"channel": channel},
            provenance=ctx.provenance,
        )
    except Exception as exc:  # noqa: BLE001 — every channel gets the same honest answer, none crashes
        logger.error(f"Not-Aus bleibt: Audit nicht schreibbar ({type(exc).__name__})")
        return "Der Not-Aus bleibt aktiv — ich kann das Aufheben nicht ins Audit-Log schreiben."
    try:
        if known_local is not None and not kernel.killswitch.clear_if_known("noah", known_local):
            return KEPT_STOP
        if known_local is None:
            kernel.killswitch.clear("noah")
    except OSError:
        pass  # the flag file stayed: said below, and the persisted stop holds after a restart
    if kernel.killswitch.is_set() or kernel.killswitch.persisted():  # flag file stayed: say so, never „aus“
        return "Den Not-Aus konnte ich nicht aufheben — die Datei data/STOP ließ sich nicht löschen."
    return "Not-Aus aufgehoben. Ich bin wieder einsatzbereit."


def hush(kernel: Kernel) -> str:
    """A plain „Stopp“: drop the task running on the screen (``pc.do``). No kill switch, nothing persisted —
    the next sentence works as always."""
    from .agents import cancel_running

    running = cancel_running("operator")
    return "Abgebrochen." if running else ""


def handle_text(
    kernel: Kernel,
    text: str,
    ctx: ExecContext | None = None,
    *,
    targets: reflex.Targets | None = None,
    channel: str = "voice",
) -> list[Outcome] | None:
    """Run a text command Noah typed or said; one outcome per tool call, in spoken order.

    ``None`` = no reflex knows this sentence (nothing ran, nothing was audited). "Not-Aus" triggers
    the persisted kill switch directly — not as a tool call, so no policy or tool can stand in its way.
    "Not-Aus aufheben" lifts it the same way; a plain "Stopp" (HUSH) only drops the running screen task.
    """
    hit = reflex.match(text, targets or load_targets())
    if hit is None:
        return None
    context = ctx or ExecContext(actor="noah", host="desktop")
    context.add_provenance("noah")
    if context.correlation_id is None:  # the calls of one sentence belong together in the audit log
        context.correlation_id = uuid.uuid4().hex
    if hit is reflex.STOP:
        trigger_stop(kernel, STOP_REASON if channel == "voice" else f"Not-Aus ({channel})", channel=channel)
        return [Outcome("ok", result=Spoken(STOPPED_TEXT))]
    if hit is reflex.RELEASE:
        return [Outcome("ok", result=Spoken(release_stop(kernel, channel=channel)))]
    if hit is reflex.HUSH:
        return [Outcome("ok", result=Spoken(hush(kernel) or "Okay."))]
    # Sequential and independent: one failing start must not swallow the others; the executor checks
    # the kill switch before every mutation, so a stop in between still halts the rest.
    return [kernel.executor.execute(call.tool, dict(call.args), context) for call in hit]


def _describe(outcome: Outcome) -> str:
    if outcome.ok:
        return str(outcome.result)
    if outcome.status == "needs_approval" and outcome.approval:
        return f"Freigabe nötig: {outcome.approval['risk_text']} (Freigabe {outcome.approval['id']})"
    return (outcome.error or {}).get("message_de", "Fehler")


def _hold_focus(data: Path) -> None:
    """`ace say` is a short-lived process, but the focus watcher lives in it: keep it running until the
    time is up (or Ctrl+C), instead of claiming "focus on" and exiting a moment later."""
    mode = focus.session_for(data)
    if mode is None or not mode.active:
        return
    print("Fokus läuft — dieses Fenster offen lassen (Strg+C beendet ihn).")
    try:
        while mode.active:
            time.sleep(1)
    except KeyboardInterrupt:
        mode.stop("von Noah beendet")
    print(mode.status())


def cli_say(text: str) -> int:
    kernel = build_desktop_kernel(desktop_tools=True)
    outcomes = handle_text(kernel, text, channel="cli")
    if outcomes is None:
        print("Das kann ich noch nicht. (Kein Reflex kennt den Satz — das Gehirn kommt mit M3.)")
        return 2
    for outcome in outcomes:
        print(_describe(outcome))
    _hold_focus(default_data_dir())
    return 0 if all(outcome.ok for outcome in outcomes) else 1


def build_screen_operator(kernel: Kernel, data: Path | None = None, hud: Any = None) -> Any:
    """The operator loop with real eyes (screenshots) and the subscription worker as its vision."""
    from .operator import ScreenOperator
    from .tools.locate import Locator
    from .tools.screen import Camera
    from .vision import Vision

    directory = data or default_data_dir()
    sensitive = tuple(
        str(word).lower()
        for word in (load_apps_config(repo_root() / "config" / "apps.yaml").get("desktop") or {}).get(
            "sensitive_titles"
        )
        or ()
    )
    camera = Camera(directory, sensitive)
    vision = Vision(router=kernel.router)
    return ScreenOperator(
        executor=kernel.executor,
        camera=camera,
        vision=vision,
        locator=Locator(camera, vision),
        hud=hud,
        killswitch=kernel.killswitch,
    )


def cli_do(goal: str, window: str = "", max_steps: int = 8, budget_s: float = 180.0) -> int:
    """``ace do "…"`` — Ace looks at the screen and works through the task step by step (PLAN §10)."""
    kernel = build_desktop_kernel(desktop_tools=True)
    operator = build_screen_operator(kernel)
    print(f"Auftrag: {goal}\n(Abbruch mit Strg+C — „Not-Aus“ wirkt sofort.)")
    try:
        run = operator.run(goal, window, max_steps=max_steps, budget_s=budget_s)
    except KeyboardInterrupt:
        kernel.killswitch.trigger("Strg+C während ace do")
        print("Abgebrochen — Not-Aus gesetzt.")
        return 1
    for step in run.steps:
        print(step.line())
    print(run.summary())
    return 0 if run.done else 1


def cli_audit_verify() -> int:
    kernel = build_desktop_kernel()
    try:
        count = kernel.audit.verify()
    except ValueError as exc:
        print(f"Audit-Log BESCHÄDIGT: {exc}")
        return 1
    print(f"Audit-Log intakt: {count} Einträge, Hash-Kette geprüft.")
    return 0


def _vault_scripts(pins: tuple[tuple[str, str], ...]) -> Any:
    """M10: Noah's vault scripts, pinned in ``config/brain.yaml`` — None when none are pinned."""
    from .paths import local_paths
    from .vault_scripts import run_pinned

    root = local_paths().get("brain")
    if not pins or root is None:
        return None
    return lambda go: run_pinned(root, pins, go)


def order_brain() -> tuple[Any, Any]:
    """Noah 18.11.: the Auftrags-Agent builds the Brain without him — (note names of the whole vault, filing
    one ``Brain_*.md`` as a new page in ``AI Brain/wiki/sources``); (None, None) without a Brain."""
    from .brain_ingest import write_order_note
    from .brain_keeper import Vault
    from .paths import local_paths

    names = _brain_names()
    root = local_paths().get("vault")
    if names is None or root is None or not (root / "wiki").is_dir():
        return None, None

    def to_brain(file_name: str, text: str, order: str, go: Any) -> str:
        day = datetime.now(BERLIN).date().isoformat()
        known = {n.lower() for n in names()}
        return write_order_note(Vault(root), file_name, text, day, order, go, known)

    return names, to_brain


ABILITIES = (
    "Das kann Ace SELBST — dafür plane keinen Schritt für Noah und baue es nicht neu:",
    "- Roblox-Stil-Videos mit Stimme (Werkzeug studio.roblox_video: Geschichte, Vertonung, Bau, "
    "Serien mit A/B-Abstimmung)",
    "- Kurzvideos und Serien (studio.short_video), Bilder (studio.image), fertige Videos zeigen",
    "- echt aussehende KI-Videos über Higgsfield: kostet Geld, startet nur nach Noahs Preis-Karte",
    "- Clips schneiden (ClipCutter) und Posten PLANEN mit Noahs Freigabe; TikTok immer nur als Entwurf, "
    "den Noah selbst postet",
)


def order_abilities(config_dir: Path) -> Any:
    """The text block for the order agent: what Ace can do himself + the channels in ``social.yaml``
    (labels only, never an account id). A function, so a changed ``social.yaml`` shows at the next order."""
    from ace_core.social import load_social_settings

    def text() -> str:
        lines = list(ABILITIES)
        settings = load_social_settings(config_dir / "social.yaml")
        if settings is not None and settings.channels:
            lines.append("Konten, auf die Ace Posts planen kann (Noah muss sich nirgends neu anmelden):")
            for ch in settings.channels.values():
                mode = "Entwurf" if ch.platform == "tiktok" else ch.visibility
                lines.append(f"- {ch.platform}: {ch.label} ({mode})")
        return "\n".join(lines)

    return text


def _brain_names() -> Any:
    """M10: the note names of Noah's Brain for the learning pages' links — None without a Brain folder."""
    from .brain_keeper import brain_names
    from .paths import local_paths

    root = local_paths().get("brain")
    return None if root is None else (lambda: brain_names(root))
