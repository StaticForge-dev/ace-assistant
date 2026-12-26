"""Kill switch (PLAN §12, port of Ace 1 ``safety/killswitch.py``).

One global deny flag, checked directly before every mutation. Triggered by hotkey, the reflex
"Ace stopp" (before any network call), or Telegram ``/stop``. The flag is persisted, so a stop
survives a crash or restart. Only Noah can clear it.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("ace.kernel.killswitch")


class KillSwitchActive(RuntimeError):
    pass


HANDLER_WAIT_S = 2.0  # trigger() waits at most this long for all handlers together


class KillSwitch:
    def __init__(self, flag_path: Path | None = None) -> None:
        self._event = threading.Event()
        self._handlers: list[tuple[str, Callable[[], None]]] = []
        self._lock = threading.RLock()
        self._flag_path = flag_path
        #: every trigger counts (Telegram via the core, M5d): a release may name the newest LOCAL stop it knew
        self._boot = uuid.uuid4().hex[:12]  # the count restarts with the process: never compare across runs
        self._count = 0
        self._last_local = 0
        if flag_path is not None and flag_path.exists():
            self._event.set()
            self._count = self._last_local = 1  # restored: a local stop no earlier release can have known of

    @property
    def event(self) -> threading.Event:
        """Handed to running work so it can cancel itself."""
        return self._event

    def is_set(self) -> bool:
        return self._event.is_set()

    def ensure_allowed(self) -> None:
        if self._event.is_set():
            raise KillSwitchActive("Not-Aus aktiv — keine Änderungen.")

    def register(self, name: str, handler: Callable[[], None]) -> None:
        with self._lock:
            self._handlers.append((name, handler))

    @property
    def last_local_stop(self) -> str:
        """``<run>:<n>`` of the newest stop triggered HERE (not relayed) — what a remote release must know."""
        with self._lock:
            return f"{self._boot}:{self._last_local}"

    def trigger(self, reason: str = "Not-Aus", *, relayed: bool = False) -> None:
        log.warning("NOT-AUS ausgelöst: %s", reason)
        # counted, set and written together, under the lock ``clear`` takes too: a release can never miss this
        # stop, nor clear it between its own file delete and event clear (Codex 20.16)
        with self._lock:
            self._count += 1
            if not relayed:
                self._last_local = self._count
            self._event.set()
            try:  # a full disk must never skip the cancellation below (Codex M8)
                if self._flag_path is not None:
                    self._flag_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(self._flag_path, "w", encoding="utf-8") as fh:
                        fh.write(reason)
                        fh.flush()
                        os.fsync(fh.fileno())  # on disk before the handlers run: a power cut keeps it (20.18)
                    if os.name != "nt":  # Linux (server): the new directory entry must survive too (20.18 r2)
                        folder = os.open(self._flag_path.parent, os.O_RDONLY)
                        try:
                            os.fsync(folder)
                        finally:
                            os.close(folder)
            except OSError:
                log.exception("Not-Aus-Datei nicht geschrieben — der Stopp gilt trotzdem (im Speicher)")
            handlers = list(self._handlers)

        def run(name: str, handler: Callable[[], None]) -> None:
            try:
                handler()
            except Exception:
                log.exception("Not-Aus-Handler %s fehlgeschlagen", name)

        # every handler in its own thread, all started at once: one hanging handler delays nobody
        threads = [
            threading.Thread(target=run, args=item, daemon=True, name=f"stop-{item[0]}") for item in handlers
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + HANDLER_WAIT_S
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                log.error("Not-Aus-Handler %s hängt — läuft im Hintergrund weiter", thread.name)

    def persisted(self) -> bool:
        """The flag file still exists — after a restart the stop would hold again."""
        return self._flag_path is not None and self._flag_path.exists()

    def clear_if_known(self, actor: str, known_local: str) -> bool:
        """Clear only if no stop was triggered here after the one ``known_local`` names (``last_local_stop``,
        as the releasing side last heard it) — atomic with ``trigger``. False = a newer local stop holds."""
        run, _, number = known_local.partition(":")
        with self._lock:
            known = int(number) if run == self._boot and number.isdigit() else 0
            if self._last_local > known:
                return False
            self.clear(actor)
            return True

    def clear(self, actor: str) -> None:
        if actor != "noah":
            raise PermissionError("Nur Noah kann den Not-Aus aufheben.")
        with self._lock:  # never interleaved with a trigger (20.16)
            if self._flag_path is not None and self._flag_path.exists():
                self._flag_path.unlink()  # the file first: a failing delete keeps the stop everywhere
            self._event.clear()
