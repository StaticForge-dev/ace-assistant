"""Is this PC enrolled at its core, and is the core's authorization fresh? (PLAN §13, M5d)

One line for the dock „System“ and one check for ``ace doctor``. Since the PC is enrolled, autonomous
changes (Brain-Lauf, Aufträge, Content-Paket, Bestell-Ordner, geplante Posts, Mail-Autoantworten) run only
while a fresh Policy-Epoch from the core is in — so Noah must SEE when they pause, and why. The most likely
cause after an update is a ``policy.yaml`` that differs between PC and server: the line then says how to
bring the server up.

Read-only: ``link.json`` (enrolled?), ``epoch_state.json`` (the gate's highest accepted epoch) and, in the
running Ace, the gate itself (its reason is the truth; the files only add number and age).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ace_kernel.epoch import MAX_AGE

SERVER_UPDATE = "Server nachziehen: Runbook §3a"
SKEW = timedelta(minutes=1)  # same tolerance as the gate for a statement from the future


@dataclass(frozen=True)
class CoreStatus:
    tone: str  # ok | warn | neutral — the HUD chip colours
    label: str
    detail: str


def _latest(data: Path) -> tuple[int, datetime] | None:
    try:
        state = json.loads((data / "epoch_state.json").read_text("utf-8"))
        issued = datetime.fromisoformat(str(state["issued_at"]))
        number = state["epoch"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if type(number) is not int or issued.tzinfo is None:
        return None
    return number, issued


def _server_policy(data: Path) -> str | None:
    """The policy hash the core signed in its last accepted statement (written by the gate since 23.11.)."""
    try:
        policy = json.loads((data / "epoch_state.json").read_text("utf-8")).get("policy")
    except (OSError, ValueError, AttributeError):
        return None
    return policy if isinstance(policy, str) and policy else None


def _ago(issued: datetime, now: datetime) -> str:
    if issued - now > SKEW:
        return "mit Zeit in der Zukunft — Uhr prüfen"
    minutes = max(int((now - issued).total_seconds() // 60), 0)
    return "gerade eben" if minutes == 0 else f"vor {minutes} min"


def status(
    data: Path,
    gate: Any = None,
    *,
    now: datetime | None = None,
    running: bool = True,
    own_policy: str | None = None,
) -> CoreStatus:
    """``gate`` = the running executor's EpochGate (None when not enrolled at start) — its answer is the
    truth. ``running`` False = asked from outside Ace (``ace doctor``): only the files, so only „last epoch
    fresh or not“ — never „connected“ or „paused“, which only the running gate knows (Codex)."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now braucht eine Zeitzone")
    enrolled = (data / "link.json").exists()
    latest = _latest(data)
    seen = f"Freigabe Nr. {latest[0]} {_ago(latest[1], now)}" if latest else "noch keine Freigabe empfangen"
    if running:
        if gate is None:
            if not enrolled:
                return CoreStatus("neutral", "–", "nicht angemeldet — Ace arbeitet nur auf dem PC")
            return CoreStatus(
                "warn", "neu starten", "angemeldet — Ace kennt den Server erst nach einem Neustart"
            )
        reason = gate.blocks(live=False, actor="system", mutating=True)
        missing = "" if enrolled else " · link.json fehlt"
        if reason is None:
            return CoreStatus("ok", "ok", f"verbunden · {seen}{missing}")
        hint = f" → {SERVER_UPDATE}" if "Policy" in reason else " → läuft ace-core? Tailscale an?"
        return CoreStatus("warn", "Pause", f"{reason} ({seen}){hint}{missing}"[:300])
    # from outside: what the files say, nothing about the running gate (the caller points to „System“)
    if not enrolled:
        return CoreStatus("neutral", "–", "keine link.json — nicht angemeldet")
    if latest is None:
        return CoreStatus("warn", "alt", f"{seen} — läuft Ace, ist der Server erreichbar?")
    if latest[1] - now > SKEW or now - latest[1] > MAX_AGE:
        return CoreStatus("warn", "alt", f"letzte {seen} — nicht frisch (Ace aus, Server/Tailscale weg?)")
    server = _server_policy(data)
    if own_policy and server and server != own_policy:
        return CoreStatus(
            "warn", "Pause", f"Policy-Stand von PC und Server weicht ab ({seen}) → {SERVER_UPDATE}"
        )
    return CoreStatus("ok", "frisch", f"letzte {seen}")
