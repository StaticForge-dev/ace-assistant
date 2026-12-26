"""The mail desk (M6b, PLAN §14/§17): what Ace does with a new mail, on the PC (ADR 0002/G2).

    new mail → subscription worker proposes (reply / none / noah) → reply runs as the kernel tool
    ``mail.reply`` in a job tainted by exactly that mail → policy decides: autonomous (bound reply, nothing
    unusual) or Noah's approval (price/offer, link, number, limit, any other foreign content) → outbox → SMTP

* **Nothing sensitive leaves the PC by voice or Telegram:** ElevenLabs/Edge/Groq and Telegram are not allowed
  ``sensitive`` data (providers.yaml), so announcements stay generic ("eine Mail braucht deine Entscheidung");
  who wrote what is only in the HUD's mail window, which is local.
* **The model never sends:** it proposes a text; ``mail.reply`` takes the recipient from the stored mail (the
  ``to`` argument only puts it on the approval card and must match), and the deterministic checks in
  ``ace_core.mail`` and the policy decide.
* **Drafts survive:** a reply that needs Noah stays as a draft with the mail (``needs_noah``). Approval cards
  expire after 5 minutes; "Freigaben anfordern" in the mail window offers fresh ones.
"""

from __future__ import annotations

import contextvars
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from ace_core.mail import (
    SENDER_RULES,
    ImapMailbox,
    Inbound,
    MailAccount,
    MailError,
    MailSettings,
    MailStore,
    SendReport,
    SmtpTransport,
    account_from_keys,
    bound_to,
    file_sent_copies,
    mail_ref,
    mentions_terms,
    reconcile_sending,
    reply_concern,
    send_queued,
    sync_inbox,
    valid_address,
)
from ace_kernel.clock import Clock, system_clock
from ace_kernel.taint import ExecContext
from loguru import logger

from .mail_worker import MAX_MAIL_CHARS, MailWorkerError

_FENCE: contextvars.ContextVar[str | None] = contextvars.ContextVar("mail_fence", default=None)

MAX_TRIAGE_FAILURES = 3
WINDOW_ROWS = 15
STATE_DE = {
    "new": ("Neu", "live"),
    "triaging": ("Wird gelesen", "live"),
    "answered": ("Beantwortet", "ok"),
    "noted": ("Keine Antwort nötig", "neutral"),
    "needs_noah": ("Wartet auf dich", "warn"),
    "ignored": ("Ignoriert / Robot", "neutral"),
    "failed": ("Fehler", "error"),
}
OUTBOX_DE = {
    "queued": ("Antwort wartet auf Versand", "live"),
    "sending": ("Antwort wird gesendet", "live"),
    "sent": ("Antwort gesendet", "ok"),
    "uncertain": ("Versand unklar — bitte prüfen", "error"),
    "failed": ("Antwort nicht gesendet", "error"),
}


@dataclass(frozen=True)
class Notice:
    """Something Noah should hear about. ``text`` is generic (spoken, Telegram); ``offer`` = an approval
    card."""

    text: str
    loud: bool = True
    offer: tuple[Any, ExecContext] | None = None


def strictest(*verdicts: str | None) -> str | None:
    """``blocked`` beats any ``rule:…``/``ask``, which beats nothing."""
    found = [v for v in verdicts if v]
    if "blocked" in found:
        return "blocked"
    return found[0] if found else None


class MailDesk:
    def __init__(
        self,
        *,
        kernel: Any,
        store: MailStore,
        settings: MailSettings,
        keys_get: Callable[[str], str | None],
        secrets: Callable[[], Iterable[str]],
        data_dir: Path,
        worker: Any = None,
        clock: Clock = system_clock,
        mailbox_factory: Callable[[MailAccount, MailSettings], Any] | None = None,
        smtp_factory: Callable[[MailAccount, MailSettings], Any] | None = None,
    ) -> None:
        self.kernel = kernel
        self.store = store
        self.settings = settings
        self._keys = keys_get
        self._secrets = secrets
        self.quarantine = data_dir / "mail" / "quarantine"
        self.worker = worker
        self._clock = clock
        self._mailbox_factory = mailbox_factory or (lambda a, s: ImapMailbox(a, s))
        self._smtp_factory = smtp_factory or (lambda a, s: SmtpTransport(a, s))
        self._failures: dict[str, int] = {}
        self.picked: str | None = None
        self.on_queued: Callable[[], None] = lambda: None

    # --- connection ------------------------------------------------------------------------------------
    def account(self) -> tuple[MailAccount | None, list[str]]:
        return account_from_keys(self._keys)

    def connect(self) -> Any:
        account, missing = self.account()
        if account is None:
            raise MailError(f"Postfach nicht verbunden — es fehlt: {', '.join(missing)}")
        return self._mailbox_factory(account, self.settings)

    @property
    def limits(self) -> dict[str, Any]:
        raw = self.kernel.policy.config.limits.get("mail") or {}
        return raw if isinstance(raw, dict) else {}

    # --- the reply tool's checks (deterministic, run by the policy) ---------------------------------------
    def reply_risk(self, args: dict[str, Any]) -> str | None:
        inbound = self.store.get(str(args.get("inbound_id", "")))
        account, _missing = self.account()
        if inbound is None or inbound.automatic or inbound.too_large or account is None:
            return "blocked"
        if inbound.account != account.id:
            return "blocked"  # Codex 39.10 r1: a mail of another mailbox is never answered from this one
        if inbound.decision.get("by_noah"):
            return "blocked"
        if (
            str(args.get("to", "")).lower() != inbound.answer_to.lower()
            or inbound.answer_to.lower() == account.id
        ):
            return "blocked"  # the card shows exactly where it goes; never to Ace himself
        existing = self.store.reply_for(inbound.id)
        if existing is not None and (existing.state != "queued" or existing.body != args.get("body")):
            return "blocked"  # one reply per mail
        limits = self.limits
        own = None if limits.get("auto_reply", False) is True else "rule:mail.auto_reply_off"
        trusted = self.sender_rule(inbound.from_addr) == "auto" == self.sender_rule(inbound.answer_to)
        trusted = trusted and inbound.authenticated  # Codex 17.03: DMARC passed for the From domain
        sender = None if trusted else "rule:mail.sender_ask"
        per_day = limits.get("replies_per_sender_per_day", 0)
        per_day = per_day if isinstance(per_day, int) and not isinstance(per_day, bool) else 0
        sent_today = self.store.replies_since(inbound.answer_to, self._clock() - timedelta(days=1))
        limit = "rule:mail.reply_limit" if sent_today - (existing is not None) >= per_day else None
        domains = limits.get("allowed_link_domains") or []
        # Codex 39.05: the subject goes out too („Re: <their subject>“) — checked with the body
        content = reply_concern(
            str(args.get("body", "")) + "\n" + inbound.subject,
            allowed_link_domains=[str(d) for d in domains] if isinstance(domains, list) else [],
            secrets=self._secrets(),
        )
        asked = mentions_terms(inbound.subject + " " + inbound.text)
        terms = "rule:mail.send_binding_offer" if asked else None
        noah = "rule:mail.noah_decides" if inbound.decision.get("noah") else None
        # Codex 17.02/17.04: unseen rest / no duplicate guard; 39.06: the worker saw only MAX_MAIL_CHARS of it
        if inbound.truncated or not inbound.message_id or len(inbound.text) > MAX_MAIL_CHARS:
            noah = "rule:mail.noah_decides"
        return strictest(content, terms, noah, own, sender, limit)  # the card names the most useful reason

    def sender_rule(self, address: str) -> str:
        """auto | ask | ignore for this address; without a rule: ``limits.mail.unknown_senders`` (ask)."""
        rule = self.store.rule_for(address)
        if rule is not None:
            return rule
        default = self.limits.get("unknown_senders", "ask")
        return default if default in ("auto", "ask") else "ask"

    def set_sender_rule(self, who: str, rule: str) -> str:
        """Noah: „Für Klaus immer automatisch antworten“. ``who`` = address, ``@domain``/domain or a name of
        someone who already wrote; ``rule`` auto | ask | ignore | default (= remove). The answer names only
        Noah's own word — the resolved address is sensitive and stays in the mail window."""
        if rule == "unclear":  # negated, a question or two rules at once: change nothing, ask back
            raise MailError(
                "Das habe ich nicht eindeutig verstanden — die Regel bleibt, wie sie ist. "
                "Sag z. B. „Für Klaus immer automatisch antworten“ oder „Bei Klaus erst fragen“."
            )
        if rule not in (*SENDER_RULES, "default"):
            raise MailError(f"Unbekannte Regel: {rule}")
        who = " ".join(who.split()).strip(" .,:;!?\"'„“")
        if not who:
            raise MailError("Für wen? Bitte einen Namen oder eine Adresse nennen.")
        pattern, by_name = self._pattern(who)
        if rule == "auto" and by_name:
            self.store.set_sender_rule(pattern, rule, label=who, pending=True)
            return (
                f"Bitte bestätige im Mail-Fenster die Adresse von {who} — erst dann antworte ich dort selbst."
            )
        self.store.set_sender_rule(pattern, None if rule == "default" else rule, label=who)
        return {
            "auto": f"Erledigt: Mails von {who} beantworte ich ab jetzt selbst.",
            "ask": f"Erledigt: bei Mails von {who} frage ich dich vorher.",
            "ignore": f"Erledigt: Mails von {who} ignoriere ich.",
            "default": f"Erledigt: für {who} gilt wieder die Standardregel.",
        }[rule]

    def _pattern(self, who: str) -> tuple[str, bool]:
        """(address or ``@domain``, resolved from a display name?)"""
        low = who.lower()
        if valid_address(low):
            return low, False
        domain = low.removeprefix("@")
        if re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,24}", domain):
            return "@" + domain, False
        words = re.findall(r"\w+", low)
        hits = sorted(
            {
                addr
                for addr, name in self.store.known_senders()
                if words
                and all(w in re.findall(r"\w+", f"{name} {addr.split('@')[0]}".lower()) for w in words)
            }
        )
        if not hits:
            raise MailError(f"Von „{who}“ kam noch keine Mail — bitte die Adresse nennen.")
        if len(hits) > 1:
            raise MailError(f"Mehrere Absender passen zu „{who}“ — bitte die Adresse nennen.")
        return hits[0], True

    def settle_rules(self, *, confirm: bool, digest: str) -> int:
        """Noah's click in the mail window on the proposed rules (name → address) — only the ones the window
        showed (``digest``); anything newer stays a proposal."""
        return self.store.settle_pending_rules(confirm=confirm, digest=digest)

    def still_automatic(self, out: Any) -> bool:
        """Right before an automatic reply is sent: would it still go out on its own NOW? (Noah may have
        lowered the sender rule or switched auto-replies off since it was queued.) Enrolled at a core and
        no fresh Policy-Epoch (PLAN §13 "VPS weg")? Then it goes back to Noah as a draft, not out alone."""
        gate = getattr(getattr(self.kernel, "executor", None), "epoch", None)
        if gate is not None and gate.blocks(live=False, actor="system", mutating=True):
            return False
        policy = getattr(self.kernel, "policy", None)
        try:  # Codex 17.07: mail.reply itself and its taint opt-in still allow it NOW (protected policy.yaml)
            if policy is None or policy.rule_for("mail.reply")[0] != "auto":
                return False
            if "mail.reply" not in policy.config.taint_bound_tools:
                return False
        except Exception:  # noqa: BLE001 — an unreadable policy never lets a mail out alone
            return False
        return self.reply_risk({"inbound_id": out.inbound_id, "to": out.to_addr, "body": out.body}) is None

    def reply_bound(self, args: dict[str, Any], ctx: ExecContext) -> bool:
        return bound_to(str(args.get("inbound_id", "")), ctx, self.kernel.policy.config.taint_sources)

    def queue_reply(self, inbound_id: str, body: str, *, approved: bool = False) -> str:
        """The tool's own work: put the ONE reply into the outbox (the watcher sends it). ``approved`` comes
        from the executor (Noah's approval for exactly this text was consumed) — without it the reply is
        "auto" and re-checked against the sender rules right before sending."""
        account, missing = self.account()
        if account is None:
            raise MailError(f"Postfach nicht verbunden — es fehlt: {', '.join(missing)}")
        inbound = self.store.get(inbound_id)
        if inbound is None:
            raise MailError("Diese Mail kenne ich nicht.")
        self.store.queue_reply(
            inbound,
            account,
            body,
            authorized="noah" if approved else "auto",
            answered=True,
            lease=_FENCE.get(),
        )
        self.on_queued()
        return "Antwort eingereiht — noch nicht verschickt; ob sie rausging, steht im Mail-Fenster."

    # --- one watcher round (blocking: called in a worker thread) ------------------------------------------
    def sync(self, mailbox: Any, keep_going: Callable[[], bool]) -> list[str]:
        account, _missing = self.account()
        if account is None:
            return []
        return sync_inbox(
            self.store, mailbox, account, self.settings, quarantine=self.quarantine, keep_going=keep_going
        )

    def _context(self, inbound_id: str) -> ExecContext:
        """A job that has read exactly this one mail — nothing else."""
        ctx = ExecContext(
            actor="system", host="desktop", live=False, correlation_id=f"mail-{inbound_id[:12]}"
        )
        ctx.add_provenance("mail", ref=mail_ref(inbound_id))
        return ctx

    def _reply_args(self, inbound: Inbound, body: str) -> dict[str, Any]:
        return {"inbound_id": inbound.id, "to": inbound.answer_to, "body": body}

    def process_new(self, keep_going: Callable[[], bool]) -> list[Notice]:
        """Triage what is new. A worker failure gives the mail back (next round), after a few → Noah."""
        notices: list[Notice] = []
        if self.worker is None:
            return notices
        for mail in self.store.claim_new():
            if not keep_going():
                self.store.release(mail.id, mail.lease)
                continue
            if self.sender_rule(mail.from_addr) == "ignore":
                self.store.finish(
                    mail.id,
                    "ignored",
                    {"summary": "", "reason": "Absender auf „ignorieren“"},
                    lease=mail.lease,
                )
                continue
            try:
                triage = self.worker.triage(mail)
            except MailWorkerError as exc:
                count = self._failures.get(mail.id, 0) + 1
                self._failures[mail.id] = count
                logger.warning(  # Codex 17.12: the type only — a model error may quote the mail
                    f"Mail-Triage fehlgeschlagen ({count}/{MAX_TRIAGE_FAILURES}): {type(exc).__name__}"
                )
                if count >= MAX_TRIAGE_FAILURES:
                    self.store.finish(
                        mail.id,
                        "needs_noah",
                        {"summary": "", "reason": f"Nicht gelesen: {exc}"},
                        lease=mail.lease,
                    )
                    notices.append(Notice("Eine neue Mail konnte ich nicht lesen — sie wartet auf dich."))
                else:
                    self.store.release(mail.id, mail.lease)
                continue
            self._failures.pop(mail.id, None)
            decision = {"summary": triage.summary, "reason": triage.reason, "by": triage.provider}
            if triage.decision == "none":
                self.store.finish(mail.id, "noted", decision, lease=mail.lease)
                notices.append(Notice("Neue Mail ohne Antwortbedarf.", loud=False))
                continue
            if triage.decision == "noah":
                self.store.finish(mail.id, "needs_noah", self._for_noah(decision, triage), lease=mail.lease)
                notices.append(Notice("Eine neue Mail braucht deine Entscheidung — Details im Mail-Fenster."))
                continue
            notices.append(self._answer(mail, triage.reply, decision))
        return notices

    @staticmethod
    def _for_noah(decision: dict[str, Any], triage: Any) -> dict[str, Any]:
        """Noah decides: the model's suggestion waits as a draft, marked ``noah`` — ``reply_risk`` then
        always asks (rule ``mail.noah_decides``), whatever the sender rules say."""
        if not triage.reply:
            return decision | {"noah": True}
        reason = f"Du entscheidest: {triage.reason}".strip()
        return decision | {"draft": triage.reply, "approval_reason": reason[:300], "noah": True}

    def suggest(self, mail_id: str) -> bool:
        """Noah's click „Vorschlag schreiben“ on a waiting mail without a draft: the model writes one (the
        same triage, one mail); it waits for Noah's card like every „noah“ draft. False = nothing to do."""
        mail = self.store.get(mail_id)
        if mail is None or mail.state != "needs_noah" or mail.decision.get("draft") or self.worker is None:
            return False
        triage = self.worker.triage(mail)
        if not triage.reply:
            return False
        decision = dict(mail.decision) | {"by": triage.provider}
        # only if the mail is still waiting WITHOUT a draft — „Erledigt“ in between wins
        return self.store.finish(
            mail.id, "needs_noah", self._for_noah(decision, triage), expect=("needs_noah", None)
        )

    def pick(self, mail_id: str) -> bool:
        """Noah clicked a waiting mail in the window: the footer buttons now act on it."""
        mail = self.store.get(mail_id)
        if mail is None or mail.state != "needs_noah":
            return False
        self.picked = mail.id
        return True

    def done_by_noah(self, mail_id: str) -> bool:
        """Noah's click „Erledigt“: he takes care of it himself — the draft is dropped, nothing is sent; a
        card still open for the old draft can no longer send it (``reply_risk`` blocks ``by_noah``)."""
        mail = self.store.get(mail_id)
        if mail is None or mail.state != "needs_noah":
            return False
        draft = mail.decision.get("draft")
        decision = {k: v for k, v in mail.decision.items() if k != "draft"} | {"by_noah": True}
        return self.store.finish(
            mail.id, "noted", decision, expect=("needs_noah", draft if isinstance(draft, str) else None)
        )

    def _answer(self, mail: Inbound, body: str, decision: dict[str, Any]) -> Notice:
        ctx = self._context(mail.id)
        fence = _FENCE.set(mail.lease or "")  # the tool queues only under THIS triage claim (39.07)
        try:
            outcome = self.kernel.executor.execute("mail.reply", self._reply_args(mail, body), ctx)
        finally:
            _FENCE.reset(fence)
        if outcome.ok:  # 39.02: queued, not sent — whether it went out is the outbox's word
            return Notice("Antwort auf eine neue Mail eingereiht — ob sie rausging, steht im Mail-Fenster.")
        if outcome.status == "needs_approval":
            reason = (outcome.approval or {}).get("risk_text", "")
            self.store.finish(
                mail.id, "needs_noah", decision | {"draft": body, "approval_reason": reason}, lease=mail.lease
            )
            return Notice(
                "Eine Antwort auf eine neue Mail braucht deine Freigabe — Details im Mail-Fenster.",
                offer=(outcome, ctx),
            )
        message = (outcome.error or {}).get("message_de", "Fehler")
        self.store.finish(
            mail.id, "needs_noah", decision | {"draft": body, "approval_reason": message}, lease=mail.lease
        )
        return Notice("Eine neue Mail wartet auf dich — meine Antwort durfte nicht raus.")

    def reoffer(self) -> list[Notice]:
        """Fresh approval cards for every waiting draft (the old ones expire after 5 minutes)."""
        notices: list[Notice] = []
        for mail in self.store.waiting_for_noah():
            draft = mail.decision.get("draft")
            if not isinstance(draft, str) or not draft:
                continue
            ctx = self._context(mail.id)
            outcome = self.kernel.executor.execute("mail.reply", self._reply_args(mail, draft), ctx)
            if outcome.status == "needs_approval":
                notices.append(Notice("", loud=False, offer=(outcome, ctx)))
            elif outcome.ok:
                notices.append(Notice("Antwort eingereiht.", loud=False))
        return notices

    def send(self, mailbox: Any, allowed: Callable[[], bool]) -> list[Notice]:
        account, _missing = self.account()
        if account is None:
            return []
        report = SendReport()
        if not allowed():  # Codex 17.13: a stop before the Sent folder is even asked
            return []
        reconciled = reconcile_sending(self.store, mailbox, self.settings, allowed, account=account.id)
        report.sent += reconciled.sent
        report.uncertain += reconciled.uncertain
        file_sent_copies(self.store, mailbox, account, self.settings, allowed=allowed)
        sent = send_queued(
            self.store, self._smtp_factory(account, self.settings), account, self.settings,
            owner="desktop", allowed=allowed, mailbox=mailbox, clock=self._clock,
            still_ok=self.still_automatic,
        )  # fmt: skip
        report.sent += sent.sent
        report.uncertain += sent.uncertain
        report.failed += sent.failed
        notices = []
        if sent.held:
            notices.append(
                Notice("Eine Mail-Antwort wartet jetzt auf deine Freigabe — Details im Mail-Fenster.")
            )
        if report.uncertain:
            notices.append(
                Notice("Bei einer Mail-Antwort ist unklar, ob sie rausging — bitte im Mail-Fenster prüfen.")
            )
        if report.failed:
            notices.append(
                Notice("Eine Mail-Antwort konnte nicht gesendet werden — Details im Mail-Fenster.")
            )
        return notices

    # --- HUD -------------------------------------------------------------------------------------------
    def window(self) -> dict[str, Any]:
        """The mail window: newest first, sender + subject + what Ace did (local HUD only)."""
        items: list[dict[str, Any]] = []
        account, missing = self.account()
        health = self.store.health(account.id) if account is not None else None
        if account is None:
            items.append(
                {
                    "title": "Postfach nicht verbunden",
                    "detail": f"Es fehlt: {', '.join(missing)} (in .env eintragen)",
                    "chip": {"label": "nicht verbunden", "tone": "warn"},
                }
            )
        elif health is not None and not health[0]:
            items.append(
                {
                    "title": "Postfach nicht erreichbar",
                    "detail": health[1],
                    "chip": {"label": "Fehler", "tone": "error"},
                }
            )
        drafts = 0
        rows = self.store.recent(WINDOW_ROWS)
        shown = {m.id for m in rows}
        rows += [m for m in self.store.waiting_for_noah() if m.id not in shown]  # never out of reach
        waiting = [m for m in rows if m.state == "needs_noah" and self.store.reply_for(m.id) is None]
        picked = next((m for m in waiting if m.id == self.picked), waiting[0] if waiting else None)
        for mail in rows:
            label, tone = STATE_DE.get(mail.state, (mail.state, "neutral"))
            if mail.state == "noted" and mail.decision.get("by_noah"):
                label, tone = "Erledigt (von dir)", "ok"
            out = self.store.reply_for(mail.id)
            if out is not None:
                label, tone = OUTBOX_DE.get(out.state, (out.state, "neutral"))
            detail = str(mail.decision.get("summary") or mail.decision.get("reason") or "")
            draft = mail.decision.get("draft")
            if mail.attachments:
                names = ", ".join(str(a.get("name")) for a in mail.attachments)
                detail = f"{detail}\nAnhänge in Quarantäne: {names}".strip()
            if mail.state == "needs_noah" and isinstance(draft, str) and draft:
                drafts += 1
                why = mail.decision.get("approval_reason", "")
                detail = f"{detail}\nEntwurf ({why}): {draft}".strip()
                if len(detail) > 500:  # the HUD list allows 500 — the full text is on the approval card
                    detail = detail[:470].rstrip() + " … (ganz auf der Freigabekarte)"
            title = f"{mail.sender_label} — {mail.subject or '(ohne Betreff)'}"
            item: dict[str, Any] = {"id": f"mail-{mail.id[:12]}", "detail": detail[:500]}
            if any(m.id == mail.id for m in waiting):
                item["action"] = f"pick:{mail.id}"
                if len(waiting) > 1 and mail is picked:
                    title = f"▶ {title}"
            items.append(item | {"title": title[:200], "chip": {"label": label[:40], "tone": tone}})
        rule_de = {"auto": "immer automatisch", "ask": "erst fragen", "ignore": "ignorieren"}
        rules = self.store.sender_rules()
        if rules:
            items.append(
                {
                    "id": "mail-rules",
                    "title": "Absender-Regeln",
                    "detail": "\n".join(
                        f"{label or pattern} ({pattern}): {rule_de[rule]}" for pattern, rule, label in rules
                    )[:500],  # fmt: skip
                    "chip": {"label": f"{len(rules)} Regeln", "tone": "neutral"},
                }
            )
        proposals, digest = self.store.proposals()
        for n, (pattern, rule, label) in enumerate(
            proposals
        ):  # each in full — the click confirms exactly these
            items.append(
                {
                    "id": f"mail-rule-proposal-{n}",
                    "title": f"Bestätigen? {label} = {pattern}"[:200],
                    "detail": f"Mails von {pattern}: {rule_de[rule]} (du sagtest „{label}“)",
                    "chip": {"label": "bitte prüfen", "tone": "warn"},
                }
            )
        actions = [{"id": "refresh", "label_de": "Aktualisieren"}]
        if proposals:
            actions.append(
                {"id": f"rules_confirm:{digest}", "label_de": f"Regeln bestätigen ({len(proposals)})"}
            )
            actions.append({"id": f"rules_drop:{digest}", "label_de": "Vorschläge verwerfen"})
        if drafts:
            actions.append({"id": "approvals", "label_de": f"Antwort prüfen + freigeben ({drafts})"})
        if picked is not None:
            short = (picked.subject or "ohne Betreff")[:30]
            draft = picked.decision.get("draft")
            if not (isinstance(draft, str) and draft) and self.worker is not None:
                actions.append({"id": f"suggest:{picked.id}", "label_de": f"Vorschlag schreiben: {short}"})
            actions.append({"id": f"done:{picked.id}", "label_de": f"Erledigt (mach ich selbst): {short}"})
        return {
            "id": "app-mail",
            "type": "list",
            "title": "Mail",
            "workspace": "business",
            "monitor": "os",
            "data": {"items": items, "empty_text": "Noch keine neuen Mails seit dem Start."},
            "actions": actions,
        }

    def summary(self) -> str:
        """Spoken: counts only — never a sender or subject (those are sensitive, the voice is not)."""
        counts = self.store.counts()
        waiting = counts.get("needs_noah", 0)
        answered = self.store.sent_replies()  # 39.02 r1: confirmed sent, not only queued
        account, _missing = self.account()
        if account is None:
            return "Das Postfach ist noch nicht verbunden."
        if not counts:
            return "Keine neuen Mails seit dem Start."
        parts = [f"{sum(counts.values())} Mails seit dem Start"]
        if answered:
            parts.append(f"{answered} beantwortet")
        if waiting:
            parts.append(f"{waiting} warten auf dich")
        return ", ".join(parts) + ". Details im Mail-Fenster."
