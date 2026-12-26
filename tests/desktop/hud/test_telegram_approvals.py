"""Approvals by Telegram button (PLAN §12): when, what the phone may show, one press = one bound decision."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.hud.approvals import GENERIC, HudApprovals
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


class Phone:
    """Noah's Telegram chat: questions with buttons and plain messages."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.told: list[str] = []

    async def ask(self, text: str, ref: str) -> bool:
        self.asked.append((text, ref))
        return True

    async def tell(self, text: str) -> bool:
        self.told.append(text)
        return True


class World:
    def __init__(self, tmp_path: Path, *, hud: bool = True) -> None:
        registry = ToolRegistry()
        self.kernel: Kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="tg",
                                           registry=registry, home=tmp_path)  # fmt: skip
        self.bought: list[dict[str, Any]] = []
        self.sent_mail: list[str] = []

        @registry.tool(domain="payment", operation="purchase", mutating=True, name="payment.purchase")
        def purchase(item: str, euro: int) -> str:
            """Kauft etwas (Test)."""
            self.bought.append({"item": item, "euro": euro})
            return "gekauft"

        @registry.tool(domain="payment", operation="purchase", mutating=True, name="payment.broken")
        def broken(item: str) -> str:
            """Kauft und scheitert (Test)."""
            raise RuntimeError("geheim-token-123 in der Fehlermeldung")

        @registry.tool(domain="mail", operation="purchase", mutating=True, name="mail.test_send")
        def send(text: str) -> str:
            """Schickt eine Mail (Test)."""
            self.sent_mail.append(text)
            return "gesendet"

        self.hub = HudHub()
        self.socket = FakeSocket()
        if hud:
            self.hub.add(self.socket)
        self.approvals = HudApprovals(self.kernel, self.hub)
        self.phone = Phone()
        self.approvals.use_telegram(self.phone.ask, self.phone.tell)

    def offer(self, tool: str, args: dict[str, Any], *, remote: bool = False, source: str = "noah") -> Any:
        ctx = ExecContext(actor="noah", host="desktop")
        ctx.add_provenance(source)
        outcome = self.kernel.executor.execute(tool, args, ctx)
        assert outcome.status == "needs_approval"
        asyncio.run(self.approvals.offer(outcome, ctx, remote=remote))
        return outcome.approval

    def press(self, ref: str, decision: str = "approved") -> str:
        return asyncio.run(self.approvals.decide_remote(ref, decision))


def test_a_telegram_command_gets_its_question_with_everything_it_approves(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True)
    [(text, ref)] = world.phone.asked
    assert '"item":"Mikro"' in text.replace(" ", "") and "30" in text and "payment.purchase" in text
    assert len(ref) == 32 and ref not in json.dumps(world.socket.sent)  # never the card's nonce
    assert world.press(ref) == "Erledigt."
    assert world.bought == [{"item": "Mikro", "euro": 30}]
    assert "abgelaufen oder schon entschieden" in world.press(ref)  # one press, one decision
    assert world.bought == [{"item": "Mikro", "euro": 30}]


def test_noah_at_the_pc_gets_no_telegram_question(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30})
    assert world.phone.asked == [] and world.phone.told == []


def test_without_any_ace_os_the_question_goes_to_telegram(tmp_path: Path) -> None:
    world = World(tmp_path, hud=False)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30})
    assert len(world.phone.asked) == 1


def test_no_runs_nothing(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True)
    assert "nichts ausgeführt" in world.press(world.phone.asked[0][1], "denied")
    assert world.bought == []
    assert "abgelaufen oder schon entschieden" in world.press(world.phone.asked[0][1])
    assert world.bought == []


def test_a_click_in_ace_os_first_makes_the_button_stale(tmp_path: Path) -> None:
    world = World(tmp_path)
    request = world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True)
    asyncio.run(world.approvals.decide(request["id"], request["nonce"], "approved"))
    assert "nicht angenommen" in world.press(world.phone.asked[0][1])
    assert len(world.bought) == 1


def test_mail_and_other_sensitive_matters_are_only_announced(tmp_path: Path) -> None:
    """PLAN §14: mail/shop/trading contents never leave the HUD — and nothing sensitive is decided from the
    phone."""
    world = World(tmp_path)
    world.offer("mail.test_send", {"text": "Hallo Klaus, der Preis ist 500 €"}, remote=True)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True, source="mail")
    assert world.phone.asked == [] and world.phone.told == [GENERIC, GENERIC]
    assert "Klaus" not in json.dumps(world.phone.told)


@pytest.mark.parametrize(
    "item",
    ["Mikro\u202eotkiM", "Mi\u200bkro", "Mikro\u2066x\u2069",
     "Mi\u061ckro", "Mi\u2060kro", "Mi\u0085kro"],
)  # fmt: skip
def test_text_that_could_look_different_on_the_phone_gets_no_button(tmp_path: Path, item: str) -> None:
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": item, "euro": 30}, remote=True)
    assert world.phone.asked == [] and world.phone.told == [GENERIC]


def test_an_unknown_or_guessed_reference_decides_nothing(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True)
    assert "abgelaufen" in world.press("0" * 32)
    assert world.bought == []


def test_telegram_down_never_breaks_the_card(tmp_path: Path) -> None:
    world = World(tmp_path)

    async def broken(text: str, ref: str) -> bool:
        raise ConnectionError("Telegram nicht erreichbar")

    world.approvals.use_telegram(broken, world.phone.tell)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True)
    assert world.socket.sent[0]["kind"] == "approval"


def test_a_telegram_command_that_needs_approval_is_offered_remotely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop import assistant, services

    world = World(tmp_path)

    def handle(kernel: Any, text: str, ctx: ExecContext, **_: Any) -> list[Any]:
        ctx.add_provenance("noah")
        return [kernel.executor.execute("payment.purchase", {"item": "Mikro", "euro": 30}, ctx)]

    monkeypatch.setattr(assistant, "handle_text", handle)
    monkeypatch.setattr(services.reflex, "match", lambda text, targets: ("hit",))
    asyncio.run(services.telegram_answer(world.kernel, None, "Kauf das Mikro", offer=world.approvals.offer))
    assert len(world.phone.asked) == 1 and world.bought == []


def test_the_phone_shows_the_target_and_never_a_cut_question(tmp_path: Path) -> None:
    """Codex: the bound target is shown; a question too long to show whole gets no buttons."""
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True)
    assert "Ziel:" in world.phone.asked[0][0]
    world.offer("payment.purchase", {"item": "x" * 1900, "euro": 30}, remote=True)
    world.offer("payment.purchase", {"item": "y" * 1900, "euro": 31}, remote=True)
    assert len(world.phone.asked) == 3 or world.phone.told  # long ones: whole (< 3500) or only generic
    for text, _ in world.phone.asked:
        assert len(text) <= 3500


def test_a_failed_run_never_sends_its_error_text_to_the_phone(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.offer("payment.broken", {"item": "Mikro"}, remote=True)
    answer = world.press(world.phone.asked[0][1])
    assert "geheim" not in answer and "Ace-OS" in answer


def test_a_no_that_loses_to_a_hud_yes_is_not_reported_as_nothing_ran(tmp_path: Path) -> None:
    world = World(tmp_path)
    request = world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True)
    asyncio.run(world.approvals.decide(request["id"], request["nonce"], "approved"))
    answer = world.press(world.phone.asked[0][1], "denied")
    assert "nichts ausgeführt" not in answer and "nicht angenommen" in answer


def test_a_hud_hiccup_never_stops_a_stored_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30}, remote=True)

    async def down(message: dict[str, Any]) -> int:
        raise RuntimeError("HUD weg")

    monkeypatch.setattr(world.hub, "broadcast", down)
    assert world.press(world.phone.asked[0][1]) == "Erledigt."
    assert world.bought == [{"item": "Mikro", "euro": 30}]


def test_a_combining_grapheme_joiner_gets_no_button(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": "Mi" + chr(0x034F) + "kro", "euro": 30}, remote=True)
    assert world.phone.asked == [] and world.phone.told == [GENERIC]


def test_a_broken_hud_still_lets_the_telegram_question_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path)

    async def down(message: dict[str, Any]) -> int:
        raise RuntimeError("HUD weg")

    monkeypatch.setattr(world.hub, "broadcast", down)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30})
    assert len(world.phone.asked) == 1


def test_a_reserved_ignorable_code_point_gets_no_button(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.offer("payment.purchase", {"item": "Mi" + chr(0x2065) + "kro", "euro": 30}, remote=True)
    assert world.phone.asked == [] and world.phone.told == [GENERIC]


def test_a_stalled_hud_never_holds_up_the_telegram_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ace_desktop.hud.approvals as module

    world = World(tmp_path)
    monkeypatch.setattr(module, "HUD_SEND_TIMEOUT_S", 0.05)

    async def stuck(message: dict[str, Any]) -> int:
        await asyncio.sleep(30)
        return 1

    monkeypatch.setattr(world.hub, "broadcast", stuck)
    world.offer("payment.purchase", {"item": "Mikro", "euro": 30})
    assert len(world.phone.asked) == 1
    assert world.press(world.phone.asked[0][1]) == "Erledigt."
