"""Ace 2.0 safety kernel (ADR 0003): deterministic code shared by core and desktop.

Nothing in here trusts a model. Every tool call goes through ``Executor.execute``:
policy → kill switch → bound approval → audit (before execution) → run → audit result.
"""

from .kernel import Kernel, build_kernel

__all__ = ["Kernel", "build_kernel"]
