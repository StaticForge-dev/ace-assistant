"""Desktop tools (M2) — the contract every tool module follows.

Each module exposes ``register(registry: ToolRegistry, env: ToolEnv) -> None`` and registers its
tools with a ``domain`` and ``operation`` that match a rule in ``config/policy.yaml`` (e.g. ``apps``,
``window``, ``files.read``/``files.write``/``files.delete``, ``shell``, ``browser``, ``focus``, ``media``).
Tools never decide risk themselves (the kernel policy does) and never open files directly: file
access goes through ``env.policy.open_guarded``. Long-running tools check ``env.killswitch``.

The kernel is built first; tools are then registered into ``kernel.registry`` (the executor holds
the same registry object), so tools can use the kernel's policy and kill switch.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from ace_kernel.clock import system_clock
from ace_kernel.killswitch import KillSwitch
from ace_kernel.policy import Policy
from ace_kernel.tools import ToolRegistry


class Spoken(str):
    """A tool result that IS the answer ("Im Rechner steht 84.") — the voice reads it out instead of a plain
    "Erledigt". Still a ``str`` everywhere else (audit, HUD, CLI)."""


@dataclass(frozen=True)
class ToolEnv:
    policy: Policy
    killswitch: KillSwitch
    data_dir: Path
    apps_config: dict[str, Any] = field(default_factory=dict)
    #: ace_desktop.hud.hub.HudHub when a HUD bridge runs in this process (voice server), else None.
    hud: Any = None
    #: ace_core.news.NewsService — without it the news tools are not registered at all (no placeholders).
    news: Any = None
    #: ace_core.macro.MacroService — economic calendar (Forex Factory); None = no macro tools.
    macro: Any = None
    #: ace_core.macro_radar.MacroRadar — official actual values next to the calendar; None = none
    radar: Any = None
    #: ace_kernel.calendar.Calendar for the briefing (appointments + reminders).
    calendar: Any = None
    #: Now, injectable so tests can freeze it (ace_kernel.clock.Clock).
    clock: Callable[[], datetime] = system_clock
    #: Repository config directory (news.yaml, schedule.yaml, apps.yaml).
    config_dir: Path | None = None
    #: ace_kernel.router.Router — decides which model may see what (screenshots: subscription only).
    router: Any = None
    #: ace_desktop.mail_desk.MailDesk — the business mailbox (M6b); None = mail.yaml off (no mail tools).
    mail: Any = None
    shop: Any = None
    #: ace_desktop.content_desk.ContentDesk — clips + posting (M6d); None = no content tools.
    content: Any = None
    #: ace_desktop.analytics_desk.AnalyticsDesk — revenue + video numbers (M6e).
    analytics: Any = None
    #: ace_desktop.brain_keeper.BrainKeeper — the daily vault run (M6f); None = brain.yaml off / no vault.
    brain: Any = None
    #: ace_desktop.connectors.desk.ConnectorDesk — connector hub (M6i); None = no connectors.yaml.
    connectors: Any = None
    #: ace_desktop.studio_desk.StudioDesk — trend → AI video (M6i); paid part needs the Core.
    studio: Any = None
    #: ace_desktop.trading_view.TradingDesk — paper trading (M6g); None = no trading.yaml.
    trading: Any = None
    #: ace_core.crm.CrmStore — the small CRM for website sales (PLAN §8 Business).
    crm: Any = None
    #: ace_desktop.demo_desk.DemoDesk — demo websites for leads; None = no CRM.
    demo: Any = None
    scout: Any = None
    #: ace_desktop.dev_agent.DevDesk — Ace changes his own code (clone, tests, Codex, merge on approval).
    dev: Any = None
    ask_noah: Callable[[str, dict[str, Any], Any], bool] | None = None


Register = Callable[[ToolRegistry, ToolEnv], None]


def load_apps_config(path: Path) -> dict[str, Any]:
    """``config/apps.yaml`` — apps, sites, desktop allowlist, focus blocklists. Missing file = empty."""
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text("utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("config/apps.yaml must be a mapping")
    return data


def register_all(registry: ToolRegistry, env: ToolEnv, modules: Iterable[Register]) -> ToolRegistry:
    for register in modules:
        register(registry, env)
    return registry
