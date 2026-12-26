"""Approval cards in the HUD overlay (M4, PLAN §12 channel "HUD-Karte").

A tool call that needs Noah's approval is offered to the HUD with its full, bound request. The nonce travels
to the HUD *main process* only (it strips it before the renderer sees the card). Noah's click comes back as
``approval.decide`` over the token-protected socket; the kernel's ``ApprovalStore`` checks nonce, expiry and
single use, and on "approved" exactly the stored call runs — with the approval id, so the executor re-checks
tool, target and args hash right before execution. The result comes back as a toast.

Telegram (PLAN §12 channel "Telegram-Button"): when Noah gave the command by Telegram, or when no Ace-OS
received the card (Noah is away), the request also goes to his Telegram chat with ✅/❌ buttons. A button has
just a random one-use reference; nonce, expiry and single use stay here and in the kernel. Sensitive matters
(mail, shop, trading, orders — or anything a sensitive source touched) and anything that cannot be shown
faithfully are announced only generically: decided in Ace-OS, never from the phone.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from ace_kernel.approvals import ApprovalError
from ace_kernel.clock import from_wire
from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext
from loguru import logger

from .hub import HudHub

MAX_PENDING = 50
#: a stalled HUD never holds up a decision or the Telegram question (Codex)
HUD_SEND_TIMEOUT_S = 2.0
#: their contents never go to Telegram (PLAN §14: mail/shop/trading only generically outside the HUD), and
#: steering the screen (pc.do, clicks, typing) is approved only by someone who can see it
REMOTE_BLOCKED_DOMAINS = frozenset(
    {"mail", "shopify", "trading", "projects", "revenue", "memory", "analytics", "connector", "connectors",
     "crm", "pc", "input"}
)  # fmt: skip
#: Unicode categories that could make a phone text look different from what it approves: controls (incl.
#: tab/newline/C1), format characters (bidi marks, zero-width, word joiner, ALM …), private use, surrogates,
#: line/paragraph separators (Codex review: an explicit policy, not a hand-made list)
_HIDDEN = frozenset({"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"})  # Cn: unassigned (incl. reserved ignorables)
#: default-ignorable characters outside those categories (Unicode DerivedCoreProperties): they draw nothing
_IGNORABLE = frozenset(
    [0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0, *range(0x180B, 0x1810),
     *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)]
)  # fmt: skip
#: a question with buttons is never cut (Telegram allows 4096) — too long → the generic notice
MAX_REMOTE_TEXT = 3500
GENERIC = "Eine Freigabe wartet auf dich — bitte in Ace-OS entscheiden (Inhalt nur dort)."


def _visible(value: str) -> bool:
    return not any(unicodedata.category(ch) in _HIDDEN or ord(ch) in _IGNORABLE for ch in value)


@dataclass(frozen=True)
class _Remote:
    approval_id: str
    nonce: str
    expires_at: datetime


@dataclass(frozen=True)
class _Pending:
    tool: str
    args: dict[str, Any]
    ctx: ExecContext
    expires_at: datetime
    card: dict[str, Any]  # exactly what the HUD got — sent again when a restarted HUD connects


def _toast(tone: str, text: str) -> dict[str, Any]:
    return {"kind": "toast", "payload": {"tone": tone, "text": text[:300]}}


class HudApprovals:
    def __init__(self, kernel, hub: HudHub) -> None:  # noqa: ANN001 — ace_kernel.Kernel
        self._kernel = kernel
        self._hub = hub
        self._pending: dict[str, _Pending] = {}
        self._remote: dict[str, _Remote] = {}  # one-use button reference → the bound approval
        self._ask: Callable[[str, str], Awaitable[bool]] | None = None
        self._tell: Callable[[str], Awaitable[bool]] | None = None

    def use_telegram(
        self, ask: Callable[[str, str], Awaitable[bool]], tell: Callable[[str], Awaitable[bool]]
    ) -> None:
        """``ask(text, ref)`` sends a question with buttons, ``tell(text)`` a plain message (Noah's chat)."""
        self._ask, self._tell = ask, tell

    def _prune(self) -> None:
        now = datetime.now(UTC)
        for approval_id in [k for k, p in self._pending.items() if p.expires_at <= now]:
            del self._pending[approval_id]
        for ref in [k for k, r in self._remote.items() if r.expires_at <= now]:
            del self._remote[ref]

    def _remote_text(self, request: dict[str, Any], ctx: ExecContext) -> str | None:
        """What Telegram may show for this approval — None = only the generic notice."""
        spec = self._kernel.registry.get(request["tool"])
        if spec is None or spec.domain in REMOTE_BLOCKED_DOMAINS or spec.data_class_out == "sensitive":
            return None
        if ctx.derived_data_class() == "sensitive":
            return None
        risk, what = str(request["risk_text"]), spec.description.splitlines()[0] if spec.description else ""
        tool, target, args = str(request["tool"]), str(request["target"]), str(request["args_preview"])
        if not all(_visible(part) for part in (risk, what, tool, target, args)):
            return None  # it could read differently on the phone than what it approves
        until = from_wire(request["expires_at"]).astimezone().strftime("%H:%M")
        text = (
            f"Freigabe nötig: {risk}\n\nWerkzeug: {tool} — {what}\nZiel: {target}\n"
            f"Genau diese Angaben: {args}\n\nGilt bis {until} Uhr, einmal."
        )
        return text if len(text) <= MAX_REMOTE_TEXT else None  # complete or not at all

    async def _offer_remote(self, request: dict[str, Any], ctx: ExecContext) -> bool:
        if self._ask is None or self._tell is None:
            return False
        text = self._remote_text(request, ctx)
        try:
            if text is None:
                return await self._tell(GENERIC)
            ref = secrets.token_hex(16)
            self._remote[ref] = _Remote(request["id"], request["nonce"], from_wire(request["expires_at"]))
            if await self._ask(text, ref):
                return True
            self._remote.pop(ref, None)
        except Exception as exc:  # noqa: BLE001 — Telegram down: the HUD card and voice still work
            logger.warning(f"Freigabe nicht per Telegram gesendet ({type(exc).__name__})")
        return False

    async def decide_remote(self, ref: str, decision: str, *, channel: str = "telegram") -> str:
        """Noah pressed ✅/❌ in Telegram: the one-use reference → the same bound path as a card click. The
        answer says only what really happened — never an error text (it could hold content, Codex)."""
        self._prune()
        remote = self._remote.pop(ref, None)
        if remote is None:
            return "Diese Freigabe ist abgelaufen oder schon entschieden."
        try:
            accepted, outcome = await self._decide(
                remote.approval_id, remote.nonce, decision, channel=channel
            )  # „telegram_server“: the press reached the PC through the core (M5d) — audited as such
        except Exception as exc:  # noqa: BLE001 — never a silent end, never the error's text
            logger.warning(f"Telegram-Freigabe: Ausgang unklar ({type(exc).__name__})")
            return "Unklar, ob es lief — bitte in Ace-OS (Audit) nachsehen, nicht einfach wiederholen."
        if not accepted:
            return "Die Freigabe wurde nicht angenommen (abgelaufen oder schon entschieden)."
        if decision != "approved":
            return "Abgelehnt — nichts ausgeführt."
        if outcome is not None and outcome.ok:
            return "Erledigt."
        return "Das ging nicht — Details in Ace-OS."

    async def offer(self, outcome: Outcome, ctx: ExecContext, *, remote: bool = False) -> bool:
        """Show a card for a ``needs_approval`` outcome. False = no HUD received it (ask another way).
        ``remote`` = the command came by Telegram: the question goes there too. Without any Ace-OS
        receiving the card, it goes to Telegram anyway (Noah is away)."""
        request = outcome.approval
        if outcome.status != "needs_approval" or not request:
            return False
        self._prune()
        if len(self._pending) >= MAX_PENDING:
            return False
        if outcome.approval_args is None:  # only the executor may say what was bound
            logger.warning("Freigabe ohne gebundene Argumente — keine Karte")
            return False
        payload = {
            key: request[key]
            for key in ("id", "tool", "risk_text", "args_preview", "target", "expires_at", "nonce")
        }
        self._pending[request["id"]] = _Pending(
            tool=request["tool"],
            args=dict(outcome.approval_args),
            ctx=ctx,
            expires_at=from_wire(request["expires_at"]),
            card=payload,
        )
        try:
            shown = (
                await asyncio.wait_for(
                    self._hub.broadcast({"kind": "approval", "payload": payload}), HUD_SEND_TIMEOUT_S
                )
                > 0
            )
        except Exception as exc:  # noqa: BLE001 — a broken HUD never blocks the Telegram question (Codex)
            logger.warning(f"Freigabe-Karte nicht zugestellt ({type(exc).__name__})")
            shown = False
        if remote or not shown:
            await self._offer_remote(request, ctx)
        return shown

    async def replay(self) -> int:
        """A HUD (re)connected: the cards still open go to it again — a restarted HUD forgot them. Same id,
        nonce and expiry, so nothing new becomes approvable; a HUD that still shows a card keeps it once."""
        sent = 0
        for approval_id in list(self._pending):
            self._prune()
            pending = self._pending.get(
                approval_id
            )  # decided or expired during an earlier send → skip (Codex)
            if pending is None:
                continue
            try:
                message = {"kind": "approval", "payload": pending.card}
                sent += await asyncio.wait_for(self._hub.broadcast(message), HUD_SEND_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 — a broken HUD never stops the voice server
                logger.warning(f"Offene Freigabe nicht erneut zugestellt ({type(exc).__name__})")
                break
        return sent

    async def handle_message(self, raw: str) -> None:
        """One text message from a HUD socket. Anything but a well-formed decision is ignored."""
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if not isinstance(message, dict) or message.get("kind") != "approval.decide":
            return
        payload = message.get("payload")
        if not isinstance(payload, dict):
            return
        approval_id, nonce, decision = payload.get("id"), payload.get("nonce"), payload.get("decision")
        if not (
            isinstance(approval_id, str) and isinstance(nonce, str) and decision in ("approved", "denied")
        ):
            return
        await self.decide(approval_id, nonce, decision)

    async def decide(
        self, approval_id: str, nonce: str, decision: str, channel: str = "hud"
    ) -> Outcome | None:
        """Card click (``hud``) or Noah's spoken ja/nein (``voice``) — the same bound, single-use path."""
        return (await self._decide(approval_id, nonce, decision, channel=channel))[1]

    async def _broadcast(self, message: dict[str, Any]) -> None:
        """Best effort: a HUD hiccup never interrupts a decision that is already stored (Codex)."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._hub.broadcast(message), HUD_SEND_TIMEOUT_S)

    async def _decide(
        self, approval_id: str, nonce: str, decision: str, *, channel: str
    ) -> tuple[bool, Outcome | None]:
        """(accepted by the store, outcome of the run — None when nothing ran)."""
        pending = self._pending.get(approval_id)
        try:
            await asyncio.to_thread(
                self._kernel.approvals.decide,
                approval_id=approval_id,
                decision=decision,
                decided_by="noah",
                nonce=nonce,
                channel=channel,
            )
        except ApprovalError as exc:
            await self._closed(approval_id)
            await self._broadcast(_toast("alarm", f"Freigabe nicht angenommen: {exc}"))
            return False, None
        self._pending.pop(approval_id, None)
        await self._closed(approval_id)
        if decision != "approved":
            await self._broadcast(_toast("info", "Abgelehnt — nichts ausgeführt."))
            return True, None
        if pending is None:  # approved in the store, but this process no longer knows the call (restart)
            await self._broadcast(_toast("warn", "Freigabe gespeichert, Auftrag bitte neu geben."))
            return True, None
        ctx = replace(pending.ctx, approval_id=approval_id)
        outcome = await asyncio.to_thread(self._kernel.executor.execute, pending.tool, pending.args, ctx)
        if outcome.ok:
            await self._broadcast(_toast("live", f"Ausgeführt: {pending.tool}"))
        else:
            message = (outcome.error or {}).get("message_de", "Fehler")
            await self._broadcast(_toast("alarm", message))
        logger.info(f"Freigabe ({channel}) {approval_id}: {pending.tool} → {outcome.status}")
        return True, outcome

    async def _closed(self, approval_id: str) -> None:
        await self._broadcast({"kind": "approval.closed", "payload": {"id": approval_id}})
