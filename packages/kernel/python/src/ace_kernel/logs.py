"""Logging without secrets in tracebacks.

loguru's default sink renders the local variables of every frame in ``logger.exception`` (``diagnose=True``):
a traceback from code that holds a token, a key or decrypted data would print it to the console. Both CLIs
call ``safe_logging()`` before anything else; then a traceback names files, lines and the exception — never
the values (Codex review 2026-10-18). Only loguru's own default sink is replaced; sinks added elsewhere stay.
"""

from __future__ import annotations

import contextlib
import sys
from typing import Any

from loguru import logger

_installed = False


def _stderr(message: str) -> None:
    sys.stderr.write(message)  # looked up per message: survives a replaced (or captured) stderr


def safe_logging(sink: Any = None) -> int | None:
    """Returns the new handler id (None when the console sink was already set up)."""
    global _installed
    if _installed and sink is None:
        return None
    with contextlib.suppress(ValueError):  # already gone
        logger.remove(0)  # loguru's default sink — the one with diagnose=True
    handler = logger.add(sink if sink is not None else _stderr, diagnose=False, backtrace=False)
    _installed = _installed or sink is None
    return handler
