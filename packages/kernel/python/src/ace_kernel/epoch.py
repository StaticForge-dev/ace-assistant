"""Policy-Epoch (PLAN §13 "VPS weg"): autonomous changes need a fresh authorization from the core.

When the PC is enrolled at a core, the core signs a small statement every few minutes — epoch number, the
SHA-256 of its policy.yaml, whether its kill switch is set, the time — with its Ed25519 key (the PC holds only
the public key, so it can never mint one itself). The desktop's ``EpochGate`` decides:

* Noah's own live actions (voice, HUD — ``ExecContext.live`` and actor ``noah``) always run under the local
  policy and the local kill switch, core or not.
* Autonomous or core-originated changes (posting, sending, uploads, Shopify, files/shell without Noah) run
  only while the newest statement is valid, at most ``MAX_AGE`` old, not stopped, and names the SAME policy
  as the desktop's own policy.yaml — otherwise they pause ("Core nicht erreichbar", "weicht ab").
* Epochs only go up: an older or replayed statement never replaces a newer one.

Not enrolled (no ``link.json``) → no gate: today's PC-only Ace runs as before (the VPS is not booked yet).
Enrolled → always a gate, even without a usable key (then autonomous changes simply stay paused).
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .clock import Clock, system_clock
from .connectors import _sign, _valid  # the same Ed25519 scheme as the budget status

MAX_AGE = timedelta(minutes=10)
KIND = "policy_epoch"


def policy_hash(path: Path) -> str:
    # same policy, whatever the line endings: Windows checkout (CRLF) vs the server's copy (LF)
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def sign_epoch(key: bytes, epoch: int, policy: str, stopped: bool, issued_at: datetime) -> dict[str, Any]:
    payload = {"kind": KIND, "epoch": epoch, "policy": policy, "stopped": stopped,
               "issued_at": issued_at.isoformat()}  # fmt: skip
    return {**payload, "sig": _sign(key, payload)}


@dataclass(frozen=True)
class Epoch:
    number: int
    policy: str
    stopped: bool
    issued_at: datetime
    valid_until: float  # monotonic deadline: a clock set back or frozen cannot stretch the authorization


class EpochGate:
    """``state`` keeps the highest epoch ever accepted across restarts (Codex review 2026-10-17): after a
    restart there is NO valid epoch until the core sends a NEWER one: an old "ok" never comes back."""

    def __init__(
        self,
        *,
        public_key: bytes,
        own_policy: str,
        clock: Clock = system_clock,
        monotonic: Callable[[], float] = time.monotonic,
        state: Path | None = None,
    ) -> None:
        self._key = public_key
        self._policy = own_policy
        self._clock = clock
        self._mono = monotonic
        self._state = state
        self._lock = threading.Lock()
        self._latest: Epoch | None = None
        #: latched closed: the memory of the highest epoch is unreadable or could not be written — nothing
        #: autonomous runs until that is repaired (restart with a readable state file)
        self._poisoned = False
        self._high: tuple[int, datetime] | None = self._load()

    def _load(self) -> tuple[int, datetime] | None:
        if self._state is None:
            return None
        try:
            raw = json.loads(self._state.read_text("utf-8"))
            return int(raw["epoch"]), datetime.fromisoformat(str(raw["issued_at"]))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            self._poisoned = True  # unreadable memory of the past: refuse everything (Codex round 2)
            return None

    def _save(self, number: int, issued: datetime, policy: str) -> None:
        if self._state is None:
            return
        tmp = self._state.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"epoch": number, "issued_at": issued.isoformat(), "policy": policy}))
            fh.flush()
            os.fsync(fh.fileno())  # the new mark is on the disk before it counts; a crash right in the rename
            # window can still leave the previous mark (no directory fsync on Windows) — accepted residual
        os.replace(tmp, self._state)

    def accept(self, signed: Any) -> bool:
        """A statement from the core. False = refused (bad signature, malformed, not newer, future)."""
        if not _valid(self._key, signed, KIND):
            return False
        try:
            number, policy, stopped = signed["epoch"], signed["policy"], signed["stopped"]
            issued = datetime.fromisoformat(str(signed["issued_at"]))
        except (KeyError, ValueError, TypeError):
            return False
        if type(number) is not int or number < 0 or not isinstance(policy, str) or type(stopped) is not bool:
            return False
        now = self._clock()
        if issued.tzinfo is None or issued - now > timedelta(minutes=1):
            return False
        age = max(now - issued, timedelta(0))
        if age > MAX_AGE:
            return False
        with self._lock:
            if self._poisoned:
                return False
            high = self._high
            if high is not None and (number < high[0] or (number == high[0] and issued <= high[1])):
                return False  # older or a replay — also across restarts
            try:
                self._save(number, issued, policy)
            except OSError:
                # not remembered = not accepted, AND an earlier "ok" no longer counts: this could have been a
                # stop (Codex round 2) — latched closed until repaired
                self._poisoned = True
                self._latest = None
                return False
            self._high = (number, issued)
            remaining = (MAX_AGE - age).total_seconds()
            self._latest = Epoch(number, policy, stopped, issued, self._mono() + remaining)
        return True

    def blocks(self, *, live: bool, actor: str, mutating: bool) -> str | None:
        """None = may run; else the reason it pauses. Checked like the kill switch: before the approval and
        again right before the tool runs (the same microsecond window as the kill switch, by design)."""
        if not mutating or (live and actor == "noah"):
            return None
        with self._lock:
            latest, poisoned = self._latest, self._poisoned
        if poisoned:
            return "Speicher der Core-Freigaben defekt (data/epoch_state.json) — Autonomes pausiert"
        if latest is None:
            return "Core nicht erreichbar — selbstständige Änderungen pausieren, bis der Core sich meldet"
        age = self._clock() - latest.issued_at
        if age > MAX_AGE or age < -timedelta(minutes=1) or self._mono() > latest.valid_until:
            return "Core-Freigabe zu alt — selbstständige Änderungen pausieren, bis der Core sich meldet"
        if latest.stopped:
            return "Not-Aus auf dem Core — selbstständige Änderungen pausieren"
        if latest.policy != self._policy:
            return "Policy-Stand von PC und Core weicht ab — selbstständige Änderungen pausieren"
        return None
