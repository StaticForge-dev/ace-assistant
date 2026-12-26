"""Messages from the HUD (token-protected socket): five kinds are understood, everything else is ignored."""

from __future__ import annotations

import json

from loguru import logger

from .approvals import HudApprovals
from .apps import HudApps

MAX_MESSAGE_CHARS = 24_000
MAX_DEPTH = 32  # HUD messages are flat (kind → payload → values); far deeper is never a real message


def _too_deep(raw: str) -> bool:
    """Bracket depth outside strings above ``MAX_DEPTH``? Checked before ``json.loads``."""
    depth = 0
    in_string = escaped = False
    for char in raw:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif char in "]}":
            depth -= 1
    return False


async def dispatch(raw: object, *, approvals: HudApprovals, apps: HudApps) -> None:
    """One message. Never raises (Codex 18.18): a broken message or a failing handler costs that message,
    never the HUD connection."""
    try:
        await _dispatch(raw, approvals=approvals, apps=apps)
    except Exception:  # noqa: BLE001 — the socket loop must go on
        logger.exception("HUD-Nachricht nicht verarbeitet")


async def _dispatch(raw: object, *, approvals: HudApprovals, apps: HudApps) -> None:
    if not isinstance(raw, str) or len(raw) > MAX_MESSAGE_CHARS:
        return
    if _too_deep(raw):  # deeply nested JSON would raise RecursionError in the parser (Codex 18.18)
        return
    try:
        message = json.loads(raw)
    except (ValueError, RecursionError):
        return
    if not isinstance(message, dict):
        return
    kind, payload = message.get("kind"), message.get("payload")
    if kind == "approval.decide":
        await approvals.handle_message(raw)
    elif kind == "app.open" and isinstance(payload, dict) and isinstance(payload.get("app"), str):
        if not await apps.open(payload["app"]):
            await apps.say_no(f"Die App „{payload['app']}“ gibt es noch nicht.")
    elif kind == "brain.graph":
        await apps.galaxy()  # the background galaxy: silent when the vault is missing
    elif kind == "window.action" and isinstance(payload, dict):
        window_id, action_id = payload.get("window_id"), payload.get("action_id")
        values = payload.get("values")  # only a form's „Speichern“ sends values
        if isinstance(window_id, str) and isinstance(action_id, str):
            if not await apps.action(window_id, action_id, values):
                await apps.say_no("Diese Aktion kennt der Desktop nicht.")
