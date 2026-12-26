"""Standard apps of Ace-OS (M4, PLAN §11): the dock asks, the desktop answers with a protocol ``Window`` built
from REAL data — the same path as ``ui.open_window``. Apps whose data only arrives in later milestones (Shop,
Trading …) are not offered at all: no placeholders.

HUD → ``{"kind": "app.open", "payload": {"app": "<id>"}}`` → ``{"kind": "window", "payload": Window}``.
Every app has a fixed window id, so opening it again refreshes the window instead of stacking copies.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ace_kernel.calendar import Calendar
from ace_protocol.models import Window
from loguru import logger

from .. import doctor
from ..reflex.reminders import BERLIN
from .calendar_window import DAYS as CALENDAR_DAYS
from .calendar_window import calendar_window
from .hub import HudHub

REFRESH = [{"id": "refresh", "label_de": "Aktualisieren"}]
RELEASE_STOP = {"id": "release_stop", "label_de": "Not-Aus aufheben"}
#: System → „Antwortzeit-Details“ (PLAN §9: P50/P95 im HUD)
SHOW_LATENCY = {"id": "show:latency", "label_de": "Antwortzeit-Details"}
AUDIT_LINES = 200
JOB_ROWS = 100

_CHIP = {doctor.OK: ("verbunden", "ok"), doctor.WARN: ("fehlt", "warn"), doctor.BAD: ("Fehler", "error")}
_JOB_STATUS_DE = {
    "queued": "wartet",
    "leased": "vergeben",
    "running": "läuft",
    "succeeded": "fertig",
    "failed": "fehlgeschlagen",
    "timed_out": "Zeit abgelaufen",
    "cancelled": "abgebrochen",
    "needs_reconciliation": "Abgleich nötig",
}


def setup_window(
    findings: list[doctor.Finding],
    budget: tuple[list[dict[str, Any]], list[dict[str, str]]] = ([], []),
    guide: tuple[list[dict[str, Any]], list[dict[str, str]]] = ([], []),
) -> dict[str, Any]:
    """Onboarding (PLAN §11/§15): the next step first (``onboarding.Onboarding.guide``), Ace's monthly costs,
    then every service and tool with "verbunden / fehlt" and what to do."""
    items = [*guide[0], *({"id": f"budget-{i}", **item} for i, item in enumerate(budget[0]))]
    for f in findings[:200]:
        label, tone = _CHIP.get(f.status, ("?", "neutral"))
        if f.area == "Werkzeuge" and f.status == doctor.OK:
            label = "da"
        item: dict[str, Any] = {"title": f"{f.area}: {f.text}"[:200], "chip": {"label": label, "tone": tone}}
        if f.hint:
            item["detail"] = f.hint[:500]
        items.append(item)
    return {
        "id": "app-setup",
        "type": "list",
        "title": "Einrichtung",
        "workspace": "system",
        "monitor": "os",
        "data": {"items": items, "empty_text": "Keine Prüfungen gelaufen."},
        "actions": [*guide[1], *budget[1], *REFRESH],
    }


def _audit_level(kind: str) -> str:
    if kind.endswith((".failed", ".denied")) or kind.startswith("killswitch"):
        return "error"
    if kind.startswith("approval") or kind.endswith(".rejected"):
        return "warn"
    return "info"


def _audit_text(event: dict[str, Any]) -> str:
    payload = event.get("payload_redacted") or {}
    parts = [event["kind"]]
    for key in ("tool", "reason", "error", "approval_id"):
        value = payload.get(key)
        if value:
            parts.append(str(value))
    return " · ".join(parts)[:1000]


def audit_window(events: list[dict[str, Any]]) -> dict[str, Any]:
    """What Ace did and why it was allowed or refused — straight from the hash-chained audit log."""
    return {
        "id": "app-audit",
        "type": "log",
        "title": "Audit",
        "workspace": "system",
        "monitor": "os",
        "data": {
            "lines": [
                {"ts": e["ts"], "level": _audit_level(e["kind"]), "text": _audit_text(e)}
                for e in events[-AUDIT_LINES:]
            ]
        },
        "actions": REFRESH,
    }


def jobs_window(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": "app-jobs",
        "type": "table",
        "title": "Jobs",
        "workspace": "system",
        "monitor": "os",
        "data": {
            "columns": [
                {"key": "created", "label": "Erstellt"},
                {"key": "agent", "label": "Agent"},
                {"key": "goal", "label": "Auftrag"},
                {"key": "target", "label": "Ort"},
                {"key": "status", "label": "Status"},
            ],
            "rows": [
                [
                    str(job.get("created_at", ""))[:19].replace("T", " "),
                    str(job.get("agent", ""))[:200],
                    str(job.get("goal", ""))[:200],
                    "PC" if job.get("target") == "desktop" else "Server",
                    _JOB_STATUS_DE.get(str(job.get("status")), str(job.get("status"))),
                ]
                for job in jobs[:JOB_ROWS]
            ],
            "empty_text": "Keine Jobs in der Warteschlange.",
        },
        "actions": REFRESH,
    }


def system_window(kernel: Any, data: Path, config: Path) -> dict[str, Any]:
    """Dock „System“ (PLAN §11): Ace's own state, every line measured now — nothing assumed."""
    from ace_kernel.connectors import monthly_budget
    from ace_protocol import ChainError

    from .. import backup

    items: list[dict[str, Any]] = []

    def add(key: str, title: str, detail: str, tone: str, label: str) -> None:
        items.append(
            {"id": f"sys-{key}", "title": title, "detail": detail, "chip": {"label": label, "tone": tone}}
        )

    stopped = kernel.killswitch.is_set()
    add("stop", "Not-Aus", "aktiv — Ace ändert nichts, bis Noah ihn aufhebt" if stopped else "aus",
        "error" if stopped else "ok", "AN" if stopped else "aus")  # fmt: skip
    try:
        count = kernel.audit.verify()
        add("audit", "Audit-Kette", f"{count} Einträge geprüft, unverändert", "ok", "ok")
    except ChainError as exc:
        add("audit", "Audit-Kette", f"NICHT in Ordnung: {exc}"[:300], "error", "Fehler")
    budget = monthly_budget(config / "budget.yaml")
    if budget.valid:
        money = f"{budget.total_eur:.2f} € eingeplant (Abos + Deckel) von {budget.cap_eur:.0f} €".replace(
            ".", ","
        )
        add("budget", "Monatskosten (geplant, nicht verbraucht)", money, "error" if budget.spar else "ok",
            "Spar-Modus" if budget.spar else "ok")  # fmt: skip
    else:
        add(
            "budget",
            "Monatsbudget",
            f"budget.yaml ungültig → Spar-Modus ({budget.reason})"[:300],
            "error",
            "Fehler",
        )
    shots = backup.snapshots(data)
    try:
        when = datetime.strptime(shots[0].name, "%Y%m%d-%H%M%S").strftime("%d.%m.%Y %H:%M") if shots else ""
    except ValueError:
        when = shots[0].name if shots else ""
    add("backup", "Letzte Sicherung", when or "noch keine — Runbook → Sicherung",
        "ok" if shots else "warn", "ok" if shots else "fehlt")  # fmt: skip
    unclear = kernel.queue.count("needs_reconciliation")  # all of them, not just the newest page
    add("reconcile", "Unklare Aufträge", f"{unclear} warten auf Prüfung (Fenster „Jobs“)" if unclear
        else "keine", "warn" if unclear else "ok", str(unclear))  # fmt: skip
    from ..core_status import status

    core = status(data, getattr(kernel.executor, "epoch", None))  # PLAN §13: do autonomous changes run?
    add("core", "Server", core.detail, core.tone, core.label)
    from ..duties_pc import system_item as sync_item

    items.append(sync_item(data))  # conflicts found when the PC came back (PLAN §13 „Konflikt → HUD-Hinweis“)
    add("version", "Version", _version(config.parent), "neutral", "Git")
    from ..latency_view import system_item

    items.append(system_item(data / "voice_latency.jsonl"))
    from ..gaps import system_item as gaps_item

    items.append(gaps_item(data))
    return {
        "id": "app-system",
        "type": "list",
        "title": "System",
        "workspace": "system",
        "monitor": "os",
        "data": {"items": items, "empty_text": "—"},
        "actions": [RELEASE_STOP, SHOW_LATENCY, *REFRESH] if stopped else [SHOW_LATENCY, *REFRESH],
    }


def _version(repo: Path) -> str:
    import subprocess

    try:
        done = subprocess.run(
            ["git", "log", "-1", "--format=%h · %cs · %s"], cwd=repo, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=5, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return "unbekannt"
    return done.stdout.strip()[:120] or "unbekannt"


class HudApps:
    def __init__(
        self,
        kernel,  # noqa: ANN001 — ace_kernel.Kernel
        hub: HudHub,
        checks: Callable[[], list[doctor.Finding]] = lambda: doctor.collect(doctor.FAST_CHECKS),
        calendar: Calendar | None = None,
    ) -> None:
        self._kernel = kernel
        self._hub = hub
        self._checks = checks
        #: Extra footer buttons beyond "refresh": (app, action id) → what the desktop does. The HUD can only
        #: name a button the desktop put there; nothing else is reachable.
        self._actions: dict[tuple[str, str], Callable[[], Awaitable[Any]]] = {}
        #: window actions that carry an argument ("rules_confirm:<digest>")
        self._arg_actions: dict[tuple[str, str], Callable[[str], Awaitable[Any]]] = {}
        #: a form's submit button: (argument, checked values) → the app to show next (or None)
        self._form_actions: dict[tuple[str, str], Callable[[str, dict[str, Any]], Awaitable[str | None]]] = {}
        self._editing: dict[str, tuple[str, str]] = {}
        self._choosing: str | None = None  # the entry whose form is to be built next
        self._edit_lock = asyncio.Lock()
        from ..latency_view import latency_window
        from ..paths import data_dir, repo_root
        from ..tools.memory import SHOWN, memory_window
        from .activity import ACTIVITY_LINES, activity_window

        self._builders: dict[str, Callable[[], dict[str, Any]]] = {
            "setup": self._setup,
            "audit": lambda: audit_window(kernel.audit.recent(AUDIT_LINES)),
            "jobs": lambda: jobs_window(kernel.queue.recent(JOB_ROWS)),
            "memory": lambda: memory_window(kernel.memory.items(limit=SHOWN)),
            "memoryedit": self._memory_edit,
            "activity": lambda: activity_window(kernel.audit.recent(ACTIVITY_LINES * 2), self.describe),
            "review": self._review,
            "system": lambda: system_window(kernel, data_dir(), repo_root() / "config"),
            "latency": lambda: latency_window(data_dir() / "voice_latency.jsonl"),
        }

        async def edit(key: str) -> str:
            from ..tools.memory import forget_buttons

            if key not in forget_buttons(kernel.memory.items(limit=SHOWN)):
                await self.say_no("Dieser Eintrag steht nicht mehr im Fenster — bitte aktualisieren.")
                return "memory"
            self._choosing = key
            return "memoryedit"

        async def save(ticket: str, values: dict[str, Any]) -> str | None:
            from ace_kernel.taint import ExecContext

            async with self._edit_lock:  # one save/forget at a time; the ticket is used up first
                entry = self._editing.pop(ticket, None)
                if entry is None or not isinstance(values.get("text"), str):
                    await self.say_no("Diese Erinnerung ist nicht mehr zum Ändern offen.")
                    return "memory"
                key, revision = entry
                ctx = ExecContext(actor="noah", host="desktop", live=True)
                ctx.add_provenance("noah")
                args = {"key": key, "text": values["text"], "revision": revision}
                outcome = await asyncio.to_thread(kernel.executor.execute, "memory.edit", args, ctx)
            if not outcome.ok:
                await self.say_no((outcome.error or {}).get("message_de", "Ändern ging nicht."))
                if self._editing:
                    return None
                self._choosing = key  # a fresh form for the same entry (new ticket, current revision)
                return "memoryedit"
            return None if self._editing else "memory"

        async def forget_edited(ticket: str) -> str:
            from ace_kernel.taint import ExecContext

            async with self._edit_lock:
                entry = self._editing.pop(ticket, None)
                if entry is None:
                    await self.say_no("Diese Erinnerung ist nicht mehr zum Ändern offen.")
                    return "memory"
                key, revision = entry  # only the revision the form showed (Codex)
                ctx = ExecContext(actor="noah", host="desktop", live=True)
                args = {"key": key, "revision": revision}
                outcome = await asyncio.to_thread(kernel.executor.execute, "memory.forget", args, ctx)
            if not outcome.ok:
                await self.say_no((outcome.error or {}).get("message_de", "Vergessen ging nicht."))
            return "memory"

        async def release_stop() -> None:
            from .. import assistant

            said = await asyncio.to_thread(assistant.release_stop, kernel, channel="hud")
            tone = "warn" if kernel.killswitch.is_set() else "ok"
            await self._hub.broadcast({"kind": "toast", "payload": {"tone": tone, "text": said}})

        self._actions[("system", "release_stop")] = release_stop

        async def show(app: str) -> str:
            return "latency" if app == "latency" else "system"  # only this one window, never a free name

        self._arg_actions[("system", "show")] = show

        async def budget_ok(shown: str) -> str:
            from ace_kernel.taint import ExecContext

            ctx = ExecContext(actor="noah", host="desktop", live=True)
            ctx.add_provenance("noah")
            outcome = await asyncio.to_thread(
                kernel.executor.execute, "budget.confirm", {"shown": shown}, ctx
            )
            if not outcome.ok:
                await self.say_no((outcome.error or {}).get("message_de", "Bestätigen ging nicht."))
            return "setup"

        self._arg_actions[("setup", "budget_ok")] = budget_ok

        async def skip(key: str) -> str:
            # the findings are measured again: only a step that is open NOW can be put aside
            done = await asyncio.to_thread(lambda: self._onboarding().skip(key, self._checks()))
            if not done:
                await self.say_no("Dieser Schritt ist nicht mehr offen.")
            return "setup"

        self._arg_actions[("setup", "skip")] = skip
        self._arg_actions[("memory", "memory_edit")] = edit
        self._arg_actions[("memoryedit", "memory_forget")] = forget_edited
        self._form_actions[("memoryedit", "memory_save")] = save
        if calendar is not None:
            self.use_calendar(calendar)

    def use_news(self, service: Any) -> None:
        """Dock button "Nachrichten": the same digest the voice speaks, as a window (M6a)."""
        from ..tools import news as news_tools

        self._builders["news"] = lambda: news_tools.story_window(service.digest(count=news_tools.SHOWN))

    def use_mail(self, desk: Any, request_approvals: Callable[[], Awaitable[Any]]) -> None:
        """Dock button "Mail" (M6b): the mail window; "Freigaben anfordern" offers fresh cards for drafts."""
        self._builders["mail"] = desk.window
        self._actions[("mail", "approvals")] = request_approvals

        async def confirm_rules(digest: str) -> None:
            await asyncio.to_thread(desk.settle_rules, confirm=True, digest=digest)

        async def drop_rules(digest: str) -> None:
            await asyncio.to_thread(desk.settle_rules, confirm=False, digest=digest)

        self._arg_actions[("mail", "rules_confirm")] = confirm_rules
        self._arg_actions[("mail", "rules_drop")] = drop_rules

        async def suggest(mail_id: str) -> None:
            try:
                made = await asyncio.to_thread(desk.suggest, mail_id)
            except Exception as exc:  # noqa: BLE001 — the worker's German message, never the mail text
                await self.say_no(f"Kein Vorschlag möglich: {exc}"[:200])
                return
            if made:
                await request_approvals()  # the card for exactly this text comes right away
            else:
                await self.say_no("Für diese Mail ist kein Vorschlag mehr nötig.")

        async def done(mail_id: str) -> None:
            if not await asyncio.to_thread(desk.done_by_noah, mail_id):
                await self.say_no("Diese Mail wartet nicht mehr auf dich.")

        async def pick(mail_id: str) -> None:  # a click on a waiting mail: the buttons act on it
            if not await asyncio.to_thread(desk.pick, mail_id):
                await self.say_no("Diese Mail wartet nicht mehr auf dich.")

        self._arg_actions[("mail", "suggest")] = suggest
        self._arg_actions[("mail", "done")] = done
        self._arg_actions[("mail", "pick")] = pick

    def use_trading(self, desk: Any) -> None:
        """Dock button "Trading" (M6g): paper account, trades, stage-3 progress; „Schließen: …“ closes one."""
        self._builders["trading"] = desk.window

        async def close(trade_id: str) -> None:
            try:
                await asyncio.to_thread(desk.close_now, trade_id)
            except Exception as exc:  # noqa: BLE001 — say it, never crash the HUD loop
                await self.say_no(str(exc)[:200])

        self._arg_actions[("trading", "paper_close")] = close
        arena = getattr(desk, "arena", None)
        if arena is not None:

            async def close_arena(trade_id: str) -> None:
                try:
                    await asyncio.to_thread(arena.desk.close_now, trade_id)
                except Exception as exc:  # noqa: BLE001
                    await self.say_no(str(exc)[:200])

            self._arg_actions[("trading", "arena_close")] = close_arena

    def show_from_thread(self, app: str) -> bool:
        """Open an app window from a worker thread (the Not-Aus handlers run in their own threads)."""
        try:
            payload = Window.model_validate(self._builders[app]()).model_dump(mode="json", exclude_none=True)
            return self._hub.publish({"kind": "window", "payload": payload}) > 0
        except Exception:  # noqa: BLE001 — a window that fails to show never touches the stop itself
            logger.exception(f"App {app} nicht gezeigt")
            return False

    def build(self, app: str) -> dict[str, Any]:
        """The window of one app, built now (tools call this from their worker thread)."""
        return self._builders[app]()

    def describe(self, tool: str) -> str | None:
        """The tool's own German one-line description (from its docstring) — never its arguments."""
        spec = self._kernel.registry.get(tool)
        return spec.description[:120] if spec is not None else None

    def _review(self) -> dict[str, Any]:
        from .activity import review_window, week_spans

        now = datetime.now(UTC)
        this, last = week_spans(now)
        return review_window(self._kernel.audit.between(*this), self._kernel.audit.between(*last), now)

    def use_routines(
        self, store: Any, recorder: Any, offer: Callable[[Any, Any], Awaitable[Any]] | None = None
    ) -> None:
        """Window „Routinen“ (voice: „Zeig mir die Routinen“): play or delete by click, through the kernel.
        A routine with a screen task answers with its approval card (``offer``)."""
        from ..routines import routines_window

        self._builders["routines"] = lambda: routines_window(store.all(), recorder.recording, self.describe)
        kernel = self._kernel

        def by_key(tool: str) -> Callable[[str], Awaitable[None]]:
            async def act(key: str) -> None:  # the button names a digest; the name comes from the store
                from ace_kernel.taint import ExecContext

                name = await asyncio.to_thread(store.name_for, key)
                if name is None:
                    await self.say_no("Diese Routine gibt es nicht mehr.")
                    return
                ctx = ExecContext(actor="noah", host="desktop", live=True)
                ctx.add_provenance("noah")
                outcome = await asyncio.to_thread(kernel.executor.execute, tool, {"name": name}, ctx)
                if outcome.status == "needs_approval" and offer is not None:
                    await offer(outcome, ctx)
                elif not outcome.ok:
                    await self.say_no((outcome.error or {}).get("message_de", "Das ging nicht."))

            return act

        self._arg_actions[("routines", "routine_play")] = by_key("routines.play")
        self._arg_actions[("routines", "routine_delete")] = by_key("routines.delete")

    def use_projects(self, desk: Any) -> None:
        """Dock „Aufträge“ (Auftrags-Agent): „Los“ and „Abbrechen“ are kernel calls as Noah; „Details“ shows
        the
        plan with every step. The button names the order's id — the order itself comes from the store."""
        from ..projects import project_detail_window, projects_window

        self._builders["projects"] = lambda: projects_window(desk.store.all())
        kernel = self._kernel

        def through_kernel(tool: str) -> Callable[[str], Awaitable[None]]:
            async def act(key: str) -> None:
                from ace_kernel.taint import ExecContext

                ctx = ExecContext(actor="noah", host="desktop", live=True)
                ctx.add_provenance("noah")
                args = {"project": key}
                if tool == "projects.start":  # the button proves itself with the secret only Ace holds
                    args["button"] = desk.button_secret(key)
                outcome = await asyncio.to_thread(kernel.executor.execute, tool, args, ctx)
                if not outcome.ok:
                    await self.say_no((outcome.error or {}).get("message_de", "Das ging nicht."))

            return act

        async def detail(key: str) -> None:
            row = await asyncio.to_thread(desk.store.get, key)
            if row is None:
                await self.say_no("Diesen Auftrag gibt es nicht mehr.")
                return
            payload = Window.model_validate(project_detail_window(row)).model_dump(
                mode="json", exclude_none=True
            )
            await self._hub.broadcast({"kind": "window", "payload": payload})

        self._arg_actions[("projects", "project_start")] = through_kernel("projects.start")
        self._arg_actions[("projects", "project_cancel")] = through_kernel("projects.cancel")
        self._arg_actions[("projects", "project_show")] = detail

    def use_agents(self, board: Any, profiles: list[Any], broken: list[Any]) -> None:
        """Dock button "Agenten" (PLAN §8): live board; „Pausieren/Fortsetzen: …“ is a kernel call."""
        from ..agents import agents_window

        self._builders["agents"] = lambda: agents_window(profiles, broken, board)
        kernel = self._kernel

        def through_kernel(tool: str) -> Callable[[str], Awaitable[None]]:
            async def act(agent: str) -> None:
                from ace_kernel.taint import ExecContext

                ctx = ExecContext(actor="noah", host="desktop", live=True)
                outcome = await asyncio.to_thread(kernel.executor.execute, tool, {"agent": agent}, ctx)
                if not outcome.ok:
                    await self.say_no((outcome.error or {}).get("message_de", "Das ging nicht."))

            return act

        self._arg_actions[("agents", "agents_pause")] = through_kernel("agents.pause")
        self._arg_actions[("agents", "agents_resume")] = through_kernel("agents.resume")
        self._arg_actions[("agents", "agents_cancel")] = through_kernel("agents.cancel")

    def use_connectors(self, desk: Any) -> None:
        """Dock button "Konnektoren" (M6i): what is connected, tested, and what costs credits."""
        self._builders["connectors"] = desk.window

    def use_macro(self, radar: Any, prices: Any, clock: Callable[[], Any]) -> None:
        """Makro-Radar windows (PLAN §14): Ace's own hit rate and the T+0 chart — „Aktualisieren“ rebuilds."""
        from ace_core.macro_views import reaction_window, record_window, week_window

        def reaction() -> dict[str, Any]:
            now = clock()
            release = radar.latest_official(now)
            if release is None:
                raise RuntimeError("Noch kein Termin mit offiziellem Wert")
            return reaction_window(release, now, prices)

        self._builders["macrorecord"] = lambda: record_window(radar)
        self._builders["macroreaction"] = reaction
        self._builders["macroweek"] = lambda: week_window(radar, clock())  # PLAN §14 „wöchentlich neu“

        async def show(app: str) -> str:
            return "macroweek" if app == "macroweek" else "macrorecord"  # only this one, never a free name

        self._arg_actions[("macrorecord", "show")] = show

    def use_analytics(self, desk: Any) -> None:
        """Dock buttons "Umsatz" and "Videos" (M6e): real numbers or an honest "keine Daten"."""
        self._builders["revenue"] = desk.revenue_window
        self._builders["videos"] = desk.video_window
        if getattr(desk, "comments", None) is not None:  # Instagram comments (PLAN §14), window + refresh
            self._builders["ig-comments"] = desk.comments.window

    def use_content(self, desk: Any) -> None:
        """Dock button "Content" (M6d): finished clips and planned/online posts."""

        def build() -> dict[str, Any]:
            desk.register_clips()
            return desk.window()

        self._builders["content"] = build

        async def approve(post_id: str) -> None:
            try:
                await asyncio.to_thread(desk.approve_held, post_id)
            except Exception as exc:  # noqa: BLE001 — say it, never crash the HUD loop
                await self.say_no(str(exc)[:200])

        self._arg_actions[("content", "post_ok")] = approve

        async def noahs_call(tool: str, args: dict[str, Any], failed: str) -> None:
            import uuid

            from ace_kernel.taint import ExecContext

            ctx = ExecContext(actor="noah", host="desktop", live=True, correlation_id=uuid.uuid4().hex)
            outcome = await asyncio.to_thread(self._kernel.executor.execute, tool, args, ctx)
            if not outcome.ok:
                await self.say_no((outcome.error or {}).get("message_de", failed))

        async def post_clip(clip_id: str) -> None:
            await noahs_call("social.plan_clip", {"clip_id": clip_id}, "Posten ging nicht.")

        async def call_off(post_id: str) -> None:  # „Absagen: …“: here the desk reaches the core too
            await noahs_call("social.cancel", {"post_id": post_id}, "Absagen ging nicht.")

        self._arg_actions[("content", "clip_post")] = post_clip
        self._arg_actions[("content", "post_no")] = call_off

    def use_shop(self, desk: Any, offer: Callable[[Any, Any], Awaitable[Any]] | None = None) -> None:
        """Dock button "Shop" (M6c): orders in the pipeline + the last changes. "Rückgängig: …" names exactly
        one change; it runs as Noah's own kernel call (an undo outside the price guardrail gets a card)."""
        self._builders["shop"] = desk.window

        async def undo(change_id: str) -> None:
            from ace_kernel.taint import ExecContext

            ctx = ExecContext(actor="noah", host="desktop", live=True)
            outcome = await asyncio.to_thread(
                desk.kernel.executor.execute, "shopify.undo", {"change_id": change_id}, ctx
            )
            if outcome.status == "needs_approval" and offer is not None:
                await offer(outcome, ctx)
            elif not outcome.ok:
                await self.say_no((outcome.error or {}).get("message_de", "Rückgängig ging nicht."))

        self._arg_actions[("shop", "undo")] = undo

    def use_calendar(self, calendar: Calendar) -> None:
        """Hand in the calendar once it exists (the voice server opens its database when it starts)."""

        def build() -> dict[str, Any]:
            now = datetime.now(UTC)
            start = now.astimezone(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
            return calendar_window(calendar.between(start, start + timedelta(days=CALENDAR_DAYS)), now)

        self._builders["calendar"] = build

    def use_crm(self, store: Any) -> None:
        """Dock „Leads“ (small CRM): „Ändern: …“ / „Neuer Lead“ open ONE form with a fresh ticket; „Speichern“
        goes through the kernel as Noah's ``crm.edit`` for exactly the lead and revision the form showed."""
        import secrets

        from ..tools.crm import crm_edit_window, crm_window, edit_buttons

        kernel = self._kernel
        forms: dict[str, tuple[str, int]] = {}  # ticket → (lead id or "" for a new one, revision shown)
        chosen: list[str | None] = [None]  # the lead whose form is built next ("" = new)

        def form() -> dict[str, Any]:
            rows = store.all()
            forms.clear()  # one CRM form at a time; re-sent = new instance, older tickets are void
            key = chosen[0]
            lead = next((r for r in rows if str(r["id"]) == key), None) if key else None
            if key is None or (key and lead is None):
                return crm_window(rows)
            ticket = secrets.token_hex(12)
            forms[ticket] = (str(lead["id"]), int(lead["rev"])) if lead else ("", 0)
            history = store.history(str(lead["id"])) if lead else []
            return crm_edit_window(lead, ticket, history)

        self._builders["crm"] = lambda: crm_window(store.all())
        self._builders["crmedit"] = form

        async def edit(key: str) -> str:
            if key != "new" and key not in edit_buttons(await asyncio.to_thread(store.all)):
                await self.say_no("Dieser Lead steht nicht mehr im Fenster — bitte aktualisieren.")
                return "crm"
            chosen[0] = "" if key == "new" else key
            return "crmedit"

        async def save(ticket: str, values: dict[str, Any]) -> str | None:
            from ace_kernel.taint import ExecContext

            async with self._edit_lock:
                entry = forms.pop(ticket, None)
                if entry is None:
                    await self.say_no("Dieses Formular ist nicht mehr offen — bitte neu öffnen.")
                    return "crm"
                lead, revision = entry
                ctx = ExecContext(actor="noah", host="desktop", live=True)
                ctx.add_provenance("noah")
                args = {k: str(values.get(k) or "") for k in
                        ("name", "stage", "contact", "value", "next_step", "next_day", "note")}  # fmt: skip
                args.update(lead=lead, revision=str(revision))
                outcome = await asyncio.to_thread(kernel.executor.execute, "crm.edit", args, ctx)
            if not outcome.ok:
                await self.say_no((outcome.error or {}).get("message_de", "Speichern ging nicht."))
                chosen[0] = lead  # a fresh form for the same lead (current revision)
                return "crmedit"
            return "crm"

        self._arg_actions[("crm", "crm_edit")] = edit
        self._form_actions[("crmedit", "crm_save")] = save

    def use_leadscout(self, scout: Any) -> None:
        """„Lead-Vorschläge“: „Übernehmen: …“ is Noah's own click → ``crm.take_lead`` through the kernel for
        exactly the suggestion the window showed (the HUD only names its id)."""
        from ..lead_scout import suggestions_window

        kernel = self._kernel

        async def take(suggestion: str) -> str:
            from ace_kernel.taint import ExecContext

            ctx = ExecContext(actor="noah", host="desktop", live=True)
            ctx.add_provenance("noah")
            outcome = await asyncio.to_thread(
                kernel.executor.execute, "crm.take_lead", {"suggestion": suggestion}, ctx
            )
            if not outcome.ok:
                await self.say_no((outcome.error or {}).get("message_de", "Übernehmen ging nicht."))
            return "leadscout"

        self._builders["leadscout"] = lambda: suggestions_window(scout.open())
        self._arg_actions[("leadscout", "lead_take")] = take

    def use_demo(self, desk: Any) -> None:
        """The „Demo-Website“ window: shows the last result again; „Im Browser öffnen“ is Noah's own click →
        ``crm.open_demo`` through the kernel for exactly the id the window showed."""
        kernel = self._kernel

        def last() -> dict[str, Any]:
            return desk.latest_window() or {
                "id": "app-demo", "type": "markdown", "title": "Demo-Website", "workspace": "business",
                "monitor": "os", "actions": [],
                "data": {"text": "Noch keine Demo gebaut. Sag „Bau eine Demo-Website für …“."},
            }  # fmt: skip

        async def open_demo(demo_id: str) -> str:
            from ace_kernel.taint import ExecContext

            ctx = ExecContext(actor="noah", host="desktop", live=True)
            ctx.add_provenance("noah")
            outcome = await asyncio.to_thread(
                kernel.executor.execute, "crm.open_demo", {"demo_id": demo_id}, ctx
            )
            if not outcome.ok:
                await self.say_no((outcome.error or {}).get("message_de", "Öffnen ging nicht."))
            return "demo"

        self._builders["demo"] = last
        self._arg_actions[("demo", "demo_open")] = open_demo

    def use_dev(self, desk: Any, offer: Callable[[Any, Any], Awaitable[Any]] | None = None) -> None:
        """App „Dev-Aufträge“: „Übernehmen“ asks Noah with an approval card bound to the run AND the commit
        the store holds (never one the page names); „Verwerfen“ is his own click."""
        self._builders["dev"] = desk.window
        kernel = self._kernel

        def through_kernel(tool: str) -> Callable[[str], Awaitable[None]]:
            async def act(run_id: str) -> None:
                from ace_kernel.taint import ExecContext

                row = await asyncio.to_thread(desk.store.get, run_id)
                if row is None:
                    await self.say_no("Diesen Dev-Auftrag gibt es nicht mehr.")
                    return
                ctx = ExecContext(actor="noah", host="desktop", live=True)
                ctx.add_provenance("noah")
                args = (
                    {"run": run_id, "commit": row["commit_sha"]} if tool == "dev.merge" else {"run": run_id}
                )
                outcome = await asyncio.to_thread(kernel.executor.execute, tool, args, ctx)
                if outcome.status == "needs_approval" and offer is not None:
                    await offer(outcome, ctx)
                elif not outcome.ok:
                    await self.say_no((outcome.error or {}).get("message_de", "Das ging nicht."))

            return act

        self._arg_actions[("dev", "dev_merge")] = through_kernel("dev.merge")
        self._arg_actions[("dev", "dev_discard")] = through_kernel("dev.discard")

    def _memory_edit(self) -> dict[str, Any]:
        """The edit form of the entry Noah chose, with a NEW ticket (any older form of it is void) — or the
        list again when it is gone."""
        import secrets

        from ..tools.memory import SHOWN, memory_edit_window, memory_window

        items = self._kernel.memory.items(limit=SHOWN)
        chosen = next((i for i in items if str(i["key"]) == self._choosing), None)
        self._editing.clear()  # one edit form at a time; re-sent = new instance
        if chosen is None:
            return memory_window(items)
        ticket = secrets.token_hex(12)
        self._editing[ticket] = (str(chosen["key"]), str(chosen["updated_at"]))
        return memory_edit_window(chosen, ticket)

    @property
    def names(self) -> list[str]:
        return list(self._builders)

    async def say_no(self, text: str) -> None:
        """A dock button or window action the desktop does not know: say so instead of doing nothing."""
        await self._hub.broadcast({"kind": "toast", "payload": {"tone": "warn", "text": text[:300]}})

    async def action(self, window_id: str, action_id: str, values: Any = None) -> bool:
        """A footer button of an app window. The HUD only names the window and the button — WHAT that means
        is decided here, so the renderer can never ask for an arbitrary tool call. ``values`` come only with
        a form's submit button and must fit the fields the desktop sent (``FormSpecs.check``)."""
        app = window_id.removeprefix("app-")
        if app not in self._builders or app == window_id:
            return False
        # every button but „Aktualisieren“ must be one the desktop put on that window (Codex M8 part 2)
        issued = getattr(self._hub, "issued", None)
        if action_id != "refresh" and (issued is None or not issued(window_id, action_id)):
            return False
        base, _, arg = action_id.partition(":")
        form_action = self._form_actions.get((app, base))
        if values is not None or form_action is not None:
            forms = getattr(self._hub, "forms", None)
            checked = (
                forms.check(window_id, action_id, values)
                if forms is not None and values is not None
                else None
            )
            if form_action is None or checked is None:
                return False  # values only for a form's own submit, and only fitting ones
            then = await form_action(arg, checked)
            return await self.open(then) if then else True
        extra = self._actions.get((app, action_id))
        if extra is not None:
            await extra()
            return await self.open(app)
        # "rules_confirm:<digest>" — the argument names WHAT was shown
        with_arg = self._arg_actions.get((app, base)) if arg else None
        if with_arg is not None:
            then = await with_arg(arg)  # a handler may name the window to show next (edit → its form)
            return await self.open(then if isinstance(then, str) else app)
        if action_id != "refresh":
            return False
        return await self.open(app)

    def _onboarding(self) -> Any:
        from ace_kernel.db import Database

        from ..onboarding import Onboarding
        from ..paths import data_dir

        return Onboarding(Database(data_dir() / "desktop.db"))

    def _setup(self) -> dict[str, Any]:
        """„Einrichtung“: ONE doctor run feeds the guide and the checklist."""
        findings = self._checks()
        try:
            guide = self._onboarding().guide(findings)
        except Exception:  # noqa: BLE001 — the checklist must still open
            logger.exception("Geführte Einrichtung nicht verfügbar")
            guide = ([], [])
        return setup_window(findings, self._budget_items(), guide)

    def _budget_items(self) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """Ace's monthly costs for „Einrichtung“ — never let a problem here hide the checklist."""
        from ace_kernel.db import Database

        from ..budget_review import BudgetReview, setup_items
        from ..paths import data_dir, repo_root

        try:
            review = BudgetReview(Database(data_dir() / "desktop.db"), repo_root() / "config" / "budget.yaml")
            return setup_items(review.review())
        except Exception as exc:  # noqa: BLE001 — the checklist must still open
            logger.exception("Ace-Kosten nicht lesbar")
            item = {
                "title": "Ace-Kosten: nicht lesbar",
                "detail": str(exc)[:200],
                "chip": {"label": "Fehler", "tone": "error"},
            }
            return [item], []

    async def open(self, app: str) -> bool:
        builder = self._builders.get(app)
        if builder is None:
            return False
        try:
            window = await asyncio.to_thread(builder)  # doctor runs CLI version checks: off the event loop
            payload = Window.model_validate(window).model_dump(mode="json", exclude_none=True)
        except Exception as exc:  # noqa: BLE001 — show the problem instead of a silent dock button
            logger.exception(f"App {app} fehlgeschlagen")
            await self._hub.broadcast(
                {"kind": "toast", "payload": {"tone": "alarm", "text": f"App „{app}“ fehlgeschlagen: {exc}"}}
            )
            return False
        await self._hub.broadcast({"kind": "window", "payload": payload})
        return True

    async def galaxy(self) -> bool:
        """Noah's Brain as the HUD's background galaxy: shape only — no
        names, no text. Silent on failure: the HUD keeps the last galaxy (or only the stars)."""

        def build() -> dict[str, Any] | None:  # all of it off the event loop (Codex r1: numpy import, disk)
            from ..brain_graph import galaxy
            from ..paths import data_dir, local_paths

            brain = local_paths().get("brain")
            if brain is None or not brain.is_dir():
                return None
            return galaxy(brain, data_dir() / "brain_galaxy.json")

        try:
            payload = await asyncio.to_thread(build)
        except Exception:  # noqa: BLE001 — never a toast on every refresh
            logger.exception("Brain-Galaxie fehlgeschlagen")
            return False
        if payload is None:
            return False
        await self._hub.broadcast({"kind": "brain.graph", "payload": payload})
        return True
