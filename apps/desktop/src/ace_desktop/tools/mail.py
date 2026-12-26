"""Mail as kernel tools (M6b, PLAN §12/§14): ``mail.inbox`` and ``mail.reply``.

* ``mail.inbox`` reads foreign content (``taint_source="mail"``, ``sensitive``): it opens the mail window in
  the HUD and SAYS only counts — senders and subjects never go to the voice (providers.yaml).
* ``mail.reply`` is the only way a mail leaves Ace. It is autonomous only when the policy says so: the job
  read exactly this one mail (``taint_binding``, opted in under ``taint.bound_tools`` in policy.yaml) and
  the deterministic checks find no price/offer, link, number, address, limit or secret. The recipient comes
  from the stored mail; ``to`` is there so the approval card shows it, and must match.

Neither tool is offered to the voice brain (``voice/brain_tools.py``) — mail content never reaches a free
model.
"""

from __future__ import annotations

from typing import Any

from ace_kernel.executor import RUNNING_DECISION
from ace_kernel.tools import ToolRegistry

from . import Spoken, ToolEnv


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    desk: Any = env.mail
    if desk is None:  # no mailbox configured: no mail tools at all (no placeholders)
        return

    @registry.tool(
        domain="mail", operation="read", mutating=False, data_class_out="sensitive", taint_source="mail"
    )
    def inbox() -> str:
        """Zeigt das Mail-Fenster (Absender, Betreff, was Ace getan hat) und sagt, wie viele Mails warten."""
        hub = env.hud
        if hub is not None and hub.connected:
            env.killswitch.ensure_allowed()
            hub.publish({"kind": "window", "payload": desk.window()})
        return Spoken(desk.summary())

    @registry.tool(
        domain="mail",
        operation="reply",
        mutating=True,
        data_class_out="sensitive",
        idempotent=True,
        risk_for=desk.reply_risk,
        taint_binding=desk.reply_bound,
    )
    def reply(inbound_id: str, to: str, body: str) -> str:
        """Beantwortet genau eine eingegangene Mail (eine Antwort pro Mail) an ihren Absender."""
        return desk.queue_reply(inbound_id, body, approved=RUNNING_DECISION.get() == "ask")

    @registry.tool(domain="mail", operation="sender_rule", mutating=True, data_class_out="personal")
    def sender_rule(who: str, rule: str) -> str:
        """Noahs Absender-Regel: auto (immer selbst antworten), ask (erst fragen), ignore, default (weg)."""
        return Spoken(desk.set_sender_rule(who, rule))
