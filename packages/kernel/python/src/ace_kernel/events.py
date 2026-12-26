"""In-process event bus: audit events fan out to the HUD bridge, Telegram, the agents app …"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

log = logging.getLogger("ace.kernel.events")
Subscriber = Callable[[dict[str, Any]], None]


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[tuple[str, Subscriber]] = []
        self._lock = threading.Lock()

    def subscribe(self, prefix: str, callback: Subscriber) -> Callable[[], None]:
        """Receive every event whose kind starts with ``prefix`` ("" = all). Returns an unsubscribe."""
        entry = (prefix, callback)
        with self._lock:
            self._subscribers.append(entry)

        def unsubscribe() -> None:
            with self._lock:
                if entry in self._subscribers:
                    self._subscribers.remove(entry)

        return unsubscribe

    def publish(self, event: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for prefix, callback in subscribers:
            if str(event.get("kind", "")).startswith(prefix):
                try:
                    callback(event)
                except Exception:  # a failing subscriber must never break the publisher
                    log.exception("event subscriber failed for %s", event.get("kind"))
