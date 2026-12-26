"""Reflex layer (M2): frequent commands → tool calls in well under 5 ms, without the LLM.

``match(text, targets)`` returns ``STOP``, a tuple of ``ToolCall`` (executed by the assistant through
the kernel executor, in order) or ``None`` (the brain decides, M3). Known apps/sites come from
``config/apps.yaml`` via ``Targets.from_config`` — nothing is hard-coded here.
"""

from __future__ import annotations

from .correct import normalize, repair
from .fastpath import HUSH, RELEASE, STOP, Result, Signal, ToolCall, match
from .targets import Targets

__all__ = [
    "HUSH",
    "RELEASE",
    "STOP",
    "Result",
    "Signal",
    "Targets",
    "ToolCall",
    "match",
    "normalize",
    "repair",
]
