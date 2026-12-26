"""``budget.confirm`` — Noah's „Kosten stimmen“ in the „Einrichtung“ window (PLAN §15 Onboarding-Frage).

Only a note in Ace's own database, bound to the exact ``budget.yaml`` version Noah saw; the file itself is
protected and never written. Reached only from the HUD button the desktop issued (``hud/apps.py``) — not
offered to the voice brain.
"""

from __future__ import annotations

from ace_kernel.db import Database
from ace_kernel.tools import ToolRegistry

from ..budget_review import BudgetReview
from . import Spoken, ToolEnv


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    if env.config_dir is None:
        return

    @registry.tool(domain="budget", operation="confirm", mutating=True, name="budget.confirm")
    def confirm(shown: str) -> str:
        """Bestätigt die Ace-Kosten aus budget.yaml — genau die gezeigte Fassung (Prüfsumme ``shown``)."""
        env.killswitch.ensure_allowed()
        review = BudgetReview(Database(env.data_dir / "desktop.db"), env.config_dir / "budget.yaml")
        return Spoken(review.confirm(shown))
