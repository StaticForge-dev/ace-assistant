"""Codex round 39 — the shop reflex: an undo only on a plain order (docs/plan-audit-gaps-39.md)."""

from __future__ import annotations

import pytest
from ace_desktop.reflex.shop import parse


@pytest.mark.parametrize(
    "text",
    [
        "Mach die letzte Shop-Änderung nicht rückgängig",
        "Kann man die letzte Shop-Änderung rückgängig machen?",
        "Falls nötig, mach die Shop-Änderung rückgängig",
        "Die letzte Shop-Änderung wurde rückgängig gemacht",
        "Mach eine Notiz zur Shop-Änderung: Sie wurde rückgängig gemacht.",
        "Machte die letzte Shop-Änderung rückgängig.",
    ],
)
def test_39_11_negated_or_asked_undo_is_no_order(text: str) -> None:
    assert parse(text) is None


def test_39_11_a_plain_undo_still_runs() -> None:
    call = parse("Mach die letzte Shop-Änderung rückgängig")
    assert call is not None and call.tool == "shopify.undo"
