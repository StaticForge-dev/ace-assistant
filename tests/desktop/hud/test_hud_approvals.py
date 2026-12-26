"""M4 overlay approval cards: offer → HUD, decision from the HUD socket → bound execution, readable toasts."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ace_desktop.hud.approvals import HudApprovals
from ace_desktop.hud.hub import HudHub
from ace_kernel import Kernel, build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[3] / "config"


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_str(self, data: str) -> None:
        self.sent.append(json.loads(data))

    def kinds(self) -> list[str]:
        return [m["kind"] for m in self.sent]


def _setup(tmp_path: Path) -> tuple[Kernel, HudHub, FakeSocket, HudApprovals, list[dict[str, Any]]]:
    registry = ToolRegistry()
    kernel = build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="hud-approvals",
        registry=registry,
        home=tmp_path,
    )
    bought: list[dict[str, Any]] = []

    @registry.tool(domain="payment", operation="purchase", mutating=True, name="payment.purchase")
    def purchase(item: str, euro: int) -> str:
        """Test tool that policy.yaml marks as ask."""
        bought.append({"item": item, "euro": euro})
        return "gekauft"

    hub, socket = HudHub(), FakeSocket()
    hub.add(socket)
    return kernel, hub, socket, HudApprovals(kernel, hub), bought


def _offer(kernel: Kernel, approvals: HudApprovals) -> dict[str, Any]:
    ctx = ExecContext(actor="noah", host="desktop")
    ctx.add_provenance("noah")
    outcome = kernel.executor.execute("payment.purchase", {"item": "Mikro", "euro": 30}, ctx)
    assert outcome.status == "needs_approval"
    assert asyncio.run(approvals.offer(outcome, ctx)) is True
    return outcome.approval


def _decide(approvals: HudApprovals, **payload: Any) -> None:
    asyncio.run(approvals.handle_message(json.dumps({"kind": "approval.decide", "payload": payload})))


def test_card_carries_the_full_bound_request(tmp_path: Path) -> None:
    kernel, _hub, socket, approvals, bought = _setup(tmp_path)
    request = _offer(kernel, approvals)
    card = socket.sent[0]
    assert card["kind"] == "approval"
    assert card["payload"]["id"] == request["id"] and card["payload"]["nonce"] == request["nonce"]
    assert json.loads(card["payload"]["args_preview"]) == {
        "item": "Mikro",
        "euro": 30,
    }  # everything, readable
    assert bought == []


def test_approved_runs_exactly_the_stored_call_once(tmp_path: Path) -> None:
    kernel, _hub, socket, approvals, bought = _setup(tmp_path)
    request = _offer(kernel, approvals)
    _decide(approvals, id=request["id"], nonce=request["nonce"], decision="approved")
    assert bought == [{"item": "Mikro", "euro": 30}]
    assert socket.kinds()[-2:] == ["approval.closed", "toast"]
    assert socket.sent[-1]["payload"]["tone"] == "live"
    _decide(approvals, id=request["id"], nonce=request["nonce"], decision="approved")  # replay
    assert bought == [{"item": "Mikro", "euro": 30}]
    assert socket.sent[-1]["payload"]["tone"] == "alarm"


def test_denied_runs_nothing(tmp_path: Path) -> None:
    kernel, _hub, socket, approvals, bought = _setup(tmp_path)
    request = _offer(kernel, approvals)
    _decide(approvals, id=request["id"], nonce=request["nonce"], decision="denied")
    assert bought == [] and "Abgelehnt" in socket.sent[-1]["payload"]["text"]


def test_wrong_nonce_is_refused_and_nothing_runs(tmp_path: Path) -> None:
    kernel, _hub, socket, approvals, bought = _setup(tmp_path)
    request = _offer(kernel, approvals)
    _decide(approvals, id=request["id"], nonce="0" * 32, decision="approved")
    assert bought == [] and socket.sent[-1]["payload"]["tone"] == "alarm"


def test_malformed_messages_are_ignored(tmp_path: Path) -> None:
    kernel, _hub, socket, approvals, bought = _setup(tmp_path)
    request = _offer(kernel, approvals)
    before = len(socket.sent)
    for raw in (
        "kein json",
        json.dumps([1, 2]),
        json.dumps({"kind": "window", "payload": {}}),
        json.dumps({"kind": "approval.decide", "payload": {"id": request["id"], "decision": "approved"}}),
        json.dumps({"kind": "approval.decide", "payload": {**request, "decision": "yes"}}),
    ):
        asyncio.run(approvals.handle_message(raw))
    assert len(socket.sent) == before and bought == []


def test_offer_without_a_hud_reports_false(tmp_path: Path) -> None:
    kernel, hub, socket, approvals, _ = _setup(tmp_path)
    hub.remove(socket)
    ctx = ExecContext(actor="noah", host="desktop")
    ctx.add_provenance("noah")
    outcome = kernel.executor.execute("payment.purchase", {"item": "X", "euro": 1}, ctx)
    assert asyncio.run(approvals.offer(outcome, ctx)) is False


def test_a_restarted_hud_gets_the_open_cards_again(tmp_path: Path) -> None:
    kernel, hub, socket, approvals, bought = _setup(tmp_path)
    request = _offer(kernel, approvals)
    fresh = FakeSocket()  # the HUD restarted: a new connection that has never seen the card
    hub.add(fresh)
    assert asyncio.run(approvals.replay()) == 1
    assert fresh.sent == [socket.sent[0]]  # the same card: same id, nonce and expiry — nothing new
    _decide(approvals, id=request["id"], nonce=request["nonce"], decision="approved")
    assert bought == [{"item": "Mikro", "euro": 30}]
    newest = FakeSocket()
    hub.add(newest)
    assert asyncio.run(approvals.replay()) == 0 and newest.sent == []  # decided cards are never replayed


def test_a_card_decided_during_the_replay_is_not_sent_again(tmp_path: Path) -> None:
    kernel, hub, _socket, approvals, _bought = _setup(tmp_path)
    first, second = _offer(kernel, approvals), _offer(kernel, approvals)

    class Slow(FakeSocket):
        async def send_str(self, data: str) -> None:
            await super().send_str(data)
            if len(self.sent) == 1:
                await approvals.decide(second["id"], second["nonce"], "denied", channel="voice")

    slow = Slow()
    hub.add(slow)
    asyncio.run(approvals.replay())
    shown = [m["payload"]["id"] for m in slow.sent if m["kind"] == "approval"]
    assert shown == [first["id"]]
