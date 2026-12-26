"""Noah 17.11.: „Das Brain ist sein Gedächtnis … wenn ich ihm sage, ich will, dass du das und das machst, dann
hat er das erstens als Auftrag und zweitens schreibt er es direkt ins Brain.“

Every sentence of Noah's that states a wish or a standing order („ich will, dass du …“, „ab jetzt …“, „immer
wenn …“, „du sollst …“) is remembered while it is also carried out: ``memory.remember`` as Noah himself, which
puts it into Ace's memory AND as a note into his vault (a new star in the HUD). Deterministic (no model call),
in ONE background worker (the answer never waits); never in Privat-Modus, a question or a credential.

Codex high r2: only a sentence that STARTS as Noah's wish counts — a mail or page read aloud („Die Mail sagt:
ab jetzt …“) is no wish of his; no quotes, no colon. The same wish twice is remembered once; the queue is
bounded; Privat-Modus is checked again right before writing.
"""

from __future__ import annotations

import queue
import re
import threading
from collections import deque
from collections.abc import Callable
from typing import Any

from ace_kernel.taint import ExecContext
from loguru import logger

from ..reflex import brain as brain_reflex
from ..reflex import memory as memory_reflex
from ..tools.memory import MAX_TEXT, looks_like_credential

_LEAD = r"^(?:(?:ace|hey|also|und|okay|ok|gut|bitte|ja|so)\W+){0,3}"
_WISH = re.compile(
    _LEAD
    + r"(?:ich\s+(?:will|möchte|moechte|wünsche\s+mir|wuensche\s+mir|hätte\s+gern\w?|haette\s+gern\w?),?\s+"
    r"(?:nicht\s+)?dass\s+(?:du|er|ace|es|das|wir|sie)"
    r"|ich\s+will\s+(?:nicht\s+mehr|keine?n?|nie\s+wieder)"
    r"|du\s+musst\s+(?:immer|nie|jedes)"
    r"|du\s+sollst|ab\s+jetzt|ab\s+sofort|von\s+nun\s+an|in\s+zukunft|immer\s+wenn|jedes\s+mal,?\s+wenn"
    r"|nie\s+wieder|denk\s+(?:immer\s+)?dran|vergiss\s+nicht)\b",
    re.I,
)
_QUOTED = re.compile(r"[:„“”\"«»‚‘’]")
_REPORTED = re.compile(
    r"\b(?:schreibt|schrieb|sagt|sagte|steht|stand|meint|laut|zitat|heißt\s+es|heisst\s+es|absender)\b",
    re.I,
)
_END = re.compile(r"[.!?;]\s")
MIN_WORDS = 5
QUEUE = 8
RECENT = 50


def parse_wish(text: str) -> str | None:
    """The sentence as a fact to remember, or None (no wish of his own, a quote, a question, too short/long,
    a secret, or a sentence the „Merk dir“/„Schreib ins Brain“ reflexes already handle)."""
    words = " ".join((text or "").split())
    sentence = _END.split(words + " ", maxsplit=1)[0].strip(" .!") if not words.rstrip().endswith("?") else ""
    if not _WISH.search(sentence) or _QUOTED.search(sentence) or _REPORTED.search(sentence):
        return None
    if len(sentence.split()) < MIN_WORDS or len(sentence) > MAX_TEXT or looks_like_credential(sentence):
        return None
    if memory_reflex.parse(sentence) is not None or brain_reflex.parse_note(sentence) is not None:
        return None  # said with „merk dir“ / „ins Brain“: the reflex writes it already
    return sentence


class WishKeeper:
    """Voice hook (Codex r4: not Telegram — a forwarded message is not told apart from Noah's own words yet):
    a wish of Noah's is remembered (memory + vault) by one background worker."""

    def __init__(self, kernel: Any, is_private: Callable[[], bool] = lambda: False) -> None:
        self._kernel = kernel
        self._private = is_private
        self._queue: queue.Queue[str] = queue.Queue(QUEUE)
        self._recent: deque[str] = deque(maxlen=RECENT)
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None

    def heard(self, text: str) -> bool:
        """True when the wish was queued. Never raises into the voice loop."""
        try:
            fact = parse_wish(text)
            if fact is None or self._private():
                return False
            key = fact.lower()
            with self._lock:
                if key in self._recent:
                    return False  # said twice → remembered once
                if self._worker is None or not self._worker.is_alive():  # the worker first (Codex r3)
                    worker = threading.Thread(target=self._run, name="wishes", daemon=True)
                    worker.start()
                    self._worker = worker
                self._queue.put_nowait(fact)
                self._recent.append(key)
            return True
        except queue.Full:
            logger.info("Wunsch nicht gemerkt: Warteschlange voll")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Wunsch nicht gemerkt: {type(exc).__name__}")
        return False

    def _run(self) -> None:
        while True:  # one daemon worker for the whole session: never exits, so no wish is left behind
            fact = self._queue.get()
            done = False
            try:
                if not self._private():  # Privat-Modus may have been switched on while the wish waited
                    out = self._kernel.executor.execute(
                        "memory.remember", {"text": fact}, ExecContext(actor="noah", host="desktop")
                    )
                    done = bool(out.ok)
                    if not done:
                        logger.info(f"Wunsch nicht gemerkt: {out.status}")
            except Exception as exc:
                logger.warning(f"Wunsch nicht gemerkt: {type(exc).__name__}")
            finally:
                if not done:  # Codex r3: skipped or failed → saying it again tries again
                    with self._lock:
                        if fact.lower() in self._recent:
                            self._recent.remove(fact.lower())
                self._queue.task_done()

    def wait(self) -> None:
        """Tests: until every queued wish is handled."""
        self._queue.join()
