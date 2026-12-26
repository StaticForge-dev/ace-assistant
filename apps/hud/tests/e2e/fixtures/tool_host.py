"""E2E fixture for the M4 acceptance tests: the REAL desktop pieces — kernel executor + policy,
``ui.open_window``, HudHub, HUD approval cards and the voice server's authorized ``/api/hud`` socket —
without models or audio.

Run with ``ACE_ROOT=<temp dir>`` (the token file goes to ``<temp>/data/hud_token``, never the real one).
stdin, one JSON object per line → stdout, one JSON line each. Prints ``ready`` first.
  {"tool": "ui.open_window", "args": {...}} → {"status", "error", "approval_id"} (needs_approval → card)
  {"broadcast": {"kind": ..., "payload": ...}} → {"sent": n}   (e.g. voice subtitles, toasts)
  {"bought": true}                              → {"bought": [...]}  (calls of the test purchase tool)
  {"enqueue": {"agent": ..., "goal": ...}}      → {"job": "<id>"}    (a real job in the queue)
  {"hotkeys": true}                             → {"stopped": bool, "wakes": n}  (plan-audit 1.21/1.57:
      the REAL /api/stop of the voice server; /api/wake only counted — no voice session here)
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
from pathlib import Path
from typing import Any

from ace_desktop.hud.approvals import HudApprovals
from ace_desktop.hud.apps import HudApps
from ace_desktop.hud.hub import HudHub
from ace_desktop.tools import ToolEnv, load_apps_config
from ace_desktop.tools import ui as ui_mod
from ace_desktop.voice.server import HOST, PORT, VoiceServer
from ace_kernel import build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from aiohttp import web

CONFIG = Path(__file__).resolve().parents[5] / "config"


async def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")  # Windows pipes default to the ANSI code page
    sys.stdout.reconfigure(encoding="utf-8")
    server = VoiceServer.__new__(VoiceServer)  # only the HUD bridge part: no models/audio
    server.host, server.port = HOST, PORT
    server.origin, server.token = f"http://{HOST}:{PORT}", secrets.token_urlsafe(32)
    server.hud = HudHub()
    server._hud_jobs = set()  # what __init__ sets for the HUD bridge's background replies

    registry = ToolRegistry()
    work = Path.cwd()
    kernel = build_kernel(
        config_dir=CONFIG, data_dir=None, host="desktop", chain="hud-e2e", registry=registry, home=work
    )
    tool_env = ToolEnv(
        policy=kernel.policy,
        killswitch=kernel.killswitch,
        data_dir=work,
        apps_config=load_apps_config(CONFIG / "apps.yaml"),
        hud=server.hud,
    )
    ui_mod.register(registry, tool_env)
    bought: list[dict[str, Any]] = []

    @registry.tool(domain="payment", operation="purchase", mutating=True, name="payment.purchase")
    def purchase(item: str, euro: int) -> str:
        """E2E stand-in: policy.yaml says purchases need Noah's approval. Buys nothing."""
        bought.append({"item": item, "euro": euro})
        return "gekauft (Test)"

    server.kernel, server._brain = kernel, None  # /api/stop: the real handler, nobody to silence
    wakes: list[str] = []

    async def wake(request: web.Request) -> web.Response:  # same check as the real one, no voice session here
        if not server._authorized(request):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        wakes.append("hotkey")
        return web.json_response({"state": "awake"})

    server.approvals = HudApprovals(kernel, server.hud)
    server.apps = HudApps(kernel, server.hud)
    app = web.Application()
    app.router.add_get("/api/hud", server.hud_socket)
    app.router.add_post("/api/stop", server.stop)
    app.router.add_post("/api/wake", wake)
    app.on_startup.append(server._start_hud_bridge)
    app.on_shutdown.append(server._stop_hud_bridge)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, HOST, PORT).start()
    print("ready", flush=True)

    loop = asyncio.get_running_loop()
    while line := await loop.run_in_executor(None, sys.stdin.readline):
        request = json.loads(line)
        if "broadcast" in request:
            reply: dict[str, Any] = {"sent": await server.hud.broadcast(request["broadcast"])}
        elif "enqueue" in request:
            job = kernel.queue.enqueue(
                agent=request["enqueue"]["agent"],
                goal=request["enqueue"]["goal"],
                target="desktop",
                created_by="noah",
                idempotency_key=f"e2e-{abs(hash(json.dumps(request['enqueue'], sort_keys=True))):x}",
            )
            reply = {"job": job["id"]}
        elif "hotkeys" in request:
            reply = {"stopped": kernel.killswitch.is_set(), "wakes": len(wakes)}
        elif "bought" in request:
            reply = {"bought": bought}
        else:
            ctx = ExecContext(actor="noah", host="desktop")
            ctx.add_provenance("noah")
            tool = request.get("tool", "ui.open_window")
            outcome = await asyncio.to_thread(kernel.executor.execute, tool, request["args"], ctx)
            if outcome.status == "needs_approval":
                await server.approvals.offer(outcome, ctx)
            reply = {
                "status": outcome.status,
                "error": outcome.error,
                "approval_id": (outcome.approval or {}).get("id"),
            }
        print(json.dumps(reply), flush=True)
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
