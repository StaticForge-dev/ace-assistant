"""M4 desktop → HUD bridge: hub delivery (also from tool threads), ui.open_window, socket authorization."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.hud.hub import HudHub
from ace_desktop.tools import ToolEnv, load_apps_config
from ace_desktop.tools import ui as ui_mod
from ace_kernel import Kernel, build_kernel
from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[3] / "config"


class FakeSocket:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.fail = fail

    async def send_str(self, data: str) -> None:
        if self.fail:
            raise ConnectionError("gone")
        self.sent.append(json.loads(data))


def test_broadcast_reaches_the_one_hud_and_drops_it_when_it_breaks() -> None:
    hub, broken = HudHub(), FakeSocket(fail=True)
    hub.add(broken)
    assert asyncio.run(hub.broadcast({"kind": "x", "payload": 1})) == 0
    assert not hub.connected  # the broken socket was removed


def test_a_second_hud_replaces_the_first_one() -> None:
    """Approvals carry the nonce that decides them — only ever ONE HUD may receive them (M4 review)."""
    hub, first, second = HudHub(), FakeSocket(), FakeSocket()
    assert hub.add(first) is None
    assert hub.add(second) is first  # the caller closes the replaced socket
    assert asyncio.run(hub.broadcast({"kind": "approval", "payload": {}})) == 1
    assert first.sent == [] and len(second.sent) == 1


def test_publish_from_a_worker_thread() -> None:
    hub, client = HudHub(), FakeSocket()

    async def scenario() -> int:
        hub.bind_loop(asyncio.get_running_loop())
        hub.add(client)
        return await asyncio.to_thread(hub.publish, {"kind": "window", "payload": {}})

    assert asyncio.run(scenario()) == 1 and client.sent[0]["kind"] == "window"


def test_publish_without_loop_delivers_nothing() -> None:
    assert HudHub().publish({"kind": "x"}) == 0


def test_post_never_waits_from_any_thread() -> None:
    """The brain galaxy's focus rides on the answer path: post() returns at once, from a worker thread AND
    from the event loop's own thread (where publish() refuses) — Codex 17.11."""
    hub, client = HudHub(), FakeSocket()

    async def scenario() -> list[bool]:
        hub.bind_loop(asyncio.get_running_loop())
        hub.add(client)
        sent = [hub.post({"kind": "brain.focus", "payload": {"ids": ["a1"]}})]  # on the loop thread
        sent.append(await asyncio.to_thread(hub.post, {"kind": "brain.focus", "payload": {"ids": ["b2"]}}))
        for _ in range(5):
            await asyncio.sleep(0)
        return sent

    assert asyncio.run(scenario()) == [True, True]
    assert [m["payload"]["ids"] for m in client.sent] == [["a1"], ["b2"]]
    assert HudHub().post({"kind": "x"}) is False  # no loop: nothing, no error


# --- ui.open_window through the kernel -----------------------------------------------------------------


@pytest.fixture
def kernel_with_ui(tmp_path: Path) -> Callable[[HudHub | None], tuple[Kernel, Callable[..., Outcome]]]:
    def make(hub: HudHub | None) -> tuple[Kernel, Callable[..., Outcome]]:
        registry = ToolRegistry()
        kernel = build_kernel(
            config_dir=CONFIG,
            data_dir=None,
            host="desktop",
            chain="hud-test",
            registry=registry,
            home=tmp_path,
        )
        env = ToolEnv(
            policy=kernel.policy,
            killswitch=kernel.killswitch,
            data_dir=tmp_path,
            apps_config=load_apps_config(CONFIG / "apps.yaml"),
            hud=hub,
        )
        ui_mod.register(registry, env)
        ctx = ExecContext(actor="noah", host="desktop")
        ctx.add_provenance("noah")
        return kernel, lambda **args: kernel.executor.execute("ui.open_window", args, ctx)

    return make


def test_open_window_is_autonomous_and_delivered(kernel_with_ui: Any) -> None:
    hub, client = HudHub(), FakeSocket()

    async def scenario() -> Outcome:
        hub.bind_loop(asyncio.get_running_loop())
        hub.add(client)
        _, call = kernel_with_ui(hub)
        data = {"items": [{"label": "Offene Jobs", "value": 3}]}
        return await asyncio.to_thread(call, type="stats", title="System", data=data)

    outcome = asyncio.run(scenario())
    assert outcome.ok, outcome.error
    window = client.sent[0]["payload"]
    assert client.sent[0]["kind"] == "window"
    assert window["type"] == "stats" and window["monitor"] == "os" and window["id"].startswith("win-")


def test_open_window_without_hud_says_so(kernel_with_ui: Any) -> None:
    _, call = kernel_with_ui(None)
    outcome = call(type="list", title="Jobs", data={})
    assert outcome.status == "error" and "nicht verbunden" in outcome.error["message_de"]


def test_invalid_window_type_is_refused_before_sending(kernel_with_ui: Any) -> None:
    hub, client = HudHub(), FakeSocket()
    hub.add(client)
    _, call = kernel_with_ui(hub)
    outcome = call(type="popup", title="X", data={})
    assert outcome.status == "error" and "ungültig" in outcome.error["message_de"]
    assert client.sent == []


# --- socket authorization -------------------------------------------------------------------------------


def test_hud_socket_requires_token_subprotocol_and_no_foreign_origin() -> None:
    from ace_desktop.voice.server import VoiceServer

    server = VoiceServer.__new__(VoiceServer)
    server.origin, server.token = "http://127.0.0.1:8766", "abcDEF123_-token-value"
    good = "ace.abcDEF123_-token-value"
    assert server.hud_authorized({"Sec-WebSocket-Protocol": good}) == good  # Electron main: no Origin
    assert server.hud_authorized({"Sec-WebSocket-Protocol": f"other, {good}"}) == good
    assert server.hud_authorized({"Sec-WebSocket-Protocol": "ace.wrong"}) is None
    assert server.hud_authorized({}) is None
    assert server.hud_authorized({"Origin": "https://evil.example", "Sec-WebSocket-Protocol": good}) is None


def test_a_second_voice_server_refuses_to_start_instead_of_clobbering_the_token() -> None:
    import socket

    from ace_desktop.voice.server import port_in_use

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        assert port_in_use("127.0.0.1", port)
    assert not port_in_use("127.0.0.1", port)


def test_two_offers_at_once_leave_exactly_one_pipeline(monkeypatch: Any) -> None:
    """Codex M8 part 2: both offers passed close_session() and initialised together → an orphan pipeline."""
    import sys
    import types

    from ace_desktop.voice.server import VoiceServer

    running: list[str] = []

    class Connection:
        count = 0

        def __init__(self) -> None:
            Connection.count += 1
            self.name = f"c{Connection.count}"

        async def initialize(self, **_: Any) -> None:
            await asyncio.sleep(0.05)  # both requests are inside here at the same time without the lock

        def get_answer(self) -> dict[str, str]:
            return {"sdp": self.name, "type": "answer"}

        async def disconnect(self) -> None:
            pass

    module = types.ModuleType("pipecat.transports.smallwebrtc.connection")
    module.SmallWebRTCConnection = Connection  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pipecat.transports.smallwebrtc.connection", module)

    server = VoiceServer.__new__(VoiceServer)
    server._session = None
    server._session_lock = asyncio.Lock()
    server._crashes = []
    server._authorized = lambda _request: True  # type: ignore[method-assign]
    server._gate = lambda: object()  # type: ignore[method-assign]

    async def pipeline(connection: Any, _gate: Any) -> None:
        running.append(connection.name)
        try:
            await asyncio.Event().wait()
        finally:
            running.remove(connection.name)

    server._run_pipeline = pipeline  # type: ignore[method-assign]

    class Request:
        async def json(self) -> dict[str, str]:
            return {"sdp": "x", "type": "offer"}

    async def main() -> None:
        await asyncio.gather(server.offer(Request()), server.offer(Request()))  # type: ignore[arg-type]
        await asyncio.sleep(0.01)
        assert len(running) == 1 and server._session is not None
        assert running == [server._session[0].name]
        await server.close_session()
        assert running == []

    asyncio.run(main())


def test_the_port_is_claimed_exclusively_before_anything_starts() -> None:
    """Codex M8 part 2: of two launches exactly one gets the port — the other never writes a token."""
    from ace_desktop.voice.server import claim_port

    first = claim_port("127.0.0.1", 0)
    assert first is not None
    try:
        port = first.getsockname()[1]
        assert claim_port("127.0.0.1", port) is None
    finally:
        first.close()
