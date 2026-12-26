"""Reminders and timers by voice or Telegram (M6a) — the reflex's side of ``ace_kernel.reminders``.

The parser itself lives in the kernel since 2026-10-19 (the core's Telegram uses it too); here it only
becomes the reflex's own ``ToolCall``.
"""

from __future__ import annotations

from ace_kernel.reminders import BERLIN, DEFAULT_HOUR, resolve
from ace_kernel.reminders import parse as _parse

from .fastpath import ToolCall

__all__ = ["BERLIN", "DEFAULT_HOUR", "parse", "resolve"]


def parse(text: str) -> ToolCall | None:
    call = _parse(text)
    return ToolCall(call.tool, dict(call.args)) if call is not None else None
