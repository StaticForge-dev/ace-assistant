"""Codex 18.18: a broken HUD message or a failing handler never ends the HUD connection."""

from __future__ import annotations

import asyncio
from typing import Any

from ace_desktop.hud import inbox


class _Approvals:
    async def handle_message(self, raw: str) -> None:
        raise RuntimeError("kaputt")


class _Apps:
    def __init__(self) -> None:
        self.opened: list[str] = []

    async def open(self, app: str) -> bool:
        self.opened.append(app)
        return True


def test_deep_json_and_failing_handlers_are_swallowed() -> None:
    apps: Any = _Apps()
    deep = '{"kind": "app.open", "payload": ' + "[" * 5000 + "]" * 5000 + "}"
    asyncio.run(inbox.dispatch(deep, approvals=_Approvals(), apps=apps))  # type: ignore[arg-type]
    asyncio.run(inbox.dispatch('{"kind": "approval.decide"}', approvals=_Approvals(), apps=apps))  # type: ignore[arg-type]
    asyncio.run(
        inbox.dispatch('{"kind": "app.open", "payload": {"app": "news"}}', approvals=_Approvals(), apps=apps)
    )  # type: ignore[arg-type]
    assert apps.opened == ["news"]  # the connection goes on; normal messages still work


def test_brackets_inside_strings_do_not_count() -> None:
    assert not inbox._too_deep('{"text": "' + "[" * 100 + '"}')
    assert inbox._too_deep("[" * (inbox.MAX_DEPTH + 1))
