"""M5c end to end: the PC uploads a clip to the core's artifact store — resumable, verified, gated."""

from __future__ import annotations

import asyncio
from pathlib import Path

import aiohttp
import pytest
from ace_core.artifact_api import artifact_routes
from ace_core.artifacts import ArtifactStore
from ace_desktop.artifact_upload import UploadError, upload
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.killswitch import KillSwitch
from aiohttp import web
from aiohttp.test_utils import TestServer

PC = "node-pc"
DEVICE = "desktop-noah"
CLIP = bytes(range(256)) * 40  # 10 240 bytes


class Core:
    def __init__(self, tmp_path: Path, quota: int = 10**9) -> None:
        db = Database()
        self.registry = DeviceRegistry(db)
        self.token = self.registry.enroll(self.registry.issue_enrollment(DEVICE, PC), PC).token
        self.store = ArtifactStore(db, tmp_path / "store", quota=quota, min_footprint=0)
        self.puts = 0

        async def whois(ip: str | None) -> str | None:
            return PC

        @web.middleware
        async def count(request: web.Request, handler):  # noqa: ANN001, ANN202
            if request.method == "PUT":
                self.puts += 1
            return await handler(request)

        self.app = web.Application(middlewares=[count])
        self.kill = KillSwitch()
        self.app.add_routes(
            artifact_routes(self.store, self.registry, whois, killswitch=self.kill, min_chunk=1000)
        )


def _clip(tmp_path: Path) -> Path:
    path = tmp_path / "clip.mp4"
    path.write_bytes(CLIP)
    return path


async def _serve(core: Core) -> TestServer:
    server = TestServer(core.app)
    await server.start_server()
    return server


def test_a_clip_arrives_verified_in_chunks(tmp_path: Path) -> None:
    core = Core(tmp_path)

    async def scenario() -> None:
        server = await _serve(core)
        try:
            async with aiohttp.ClientSession() as http:
                final = await upload(
                    http,
                    str(server.make_url("")),
                    DEVICE,
                    core.token,
                    _clip(tmp_path),
                    "clip-1",
                    source="clipcutter",
                    chunk=3000,
                )
        finally:
            await server.close()
        assert final["upload_state"] == "verified" and final["mime"] == "video/mp4"
        assert b"".join(core.store.chunks("clip-1")) == CLIP
        assert core.puts == 4  # 3000 + 3000 + 3000 + 1240

    asyncio.run(scenario())


def test_an_interrupted_upload_continues_where_the_core_stopped(tmp_path: Path) -> None:
    core = Core(tmp_path)

    def pull_the_cable(done: int, total: int) -> None:
        raise ConnectionError("WLAN weg")

    async def scenario() -> None:
        server = await _serve(core)
        try:
            async with aiohttp.ClientSession() as http:
                base = str(server.make_url(""))
                with pytest.raises(ConnectionError):
                    await upload(
                        http,
                        base,
                        DEVICE,
                        core.token,
                        _clip(tmp_path),
                        "clip-1",
                        source="clipcutter",
                        chunk=3000,
                        on_progress=pull_the_cable,
                    )
                assert core.store.status("clip-1")["received"] == 3000
                final = await upload(
                    http, base, DEVICE, core.token, _clip(tmp_path), "clip-1", source="clipcutter", chunk=3000
                )
        finally:
            await server.close()
        assert final["upload_state"] == "verified"
        assert core.puts == 4  # the first 3000 bytes were not sent twice

    asyncio.run(scenario())


def test_without_a_valid_device_token_nothing_is_reserved(tmp_path: Path) -> None:
    core = Core(tmp_path)

    async def scenario() -> None:
        server = await _serve(core)
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError, match="nicht erlaubt"):
                    await upload(
                        http,
                        str(server.make_url("")),
                        DEVICE,
                        "falsch",
                        _clip(tmp_path),
                        "clip-1",
                        source="clipcutter",
                    )
        finally:
            await server.close()
        assert core.store.usage().used == 0

    asyncio.run(scenario())


def test_a_full_store_says_so(tmp_path: Path) -> None:
    core = Core(tmp_path, quota=5000)

    async def scenario() -> None:
        server = await _serve(core)
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError, match="Speicher fast voll"):
                    await upload(
                        http,
                        str(server.make_url("")),
                        DEVICE,
                        core.token,
                        _clip(tmp_path),
                        "clip-1",
                        source="clipcutter",
                    )
        finally:
            await server.close()

    asyncio.run(scenario())


def test_real_sized_chunks_arrive_whole(tmp_path: Path) -> None:
    """4 MB chunks are read to the end on the core (a partial read cut them before)."""
    core = Core(tmp_path)
    big = tmp_path / "big.mp4"
    big.write_bytes(bytes(range(256)) * (9 * 4096))  # 9 MiB

    async def scenario() -> None:
        server = await _serve(core)
        try:
            async with aiohttp.ClientSession() as http:
                final = await upload(
                    http, str(server.make_url("")), DEVICE, core.token, big, "clip-big", source="clipcutter"
                )
        finally:
            await server.close()
        assert final["upload_state"] == "verified" and final["size"] == 9 * 1024 * 1024
        assert core.puts == 3

    asyncio.run(scenario())


def test_tiny_chunks_are_refused_except_the_last(tmp_path: Path) -> None:
    """Review 2026-09-22 (high): one fsync per byte would stall the core."""
    core = Core(tmp_path)

    async def scenario() -> None:
        server = await _serve(core)
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError, match="zu klein"):
                    await upload(
                        http,
                        str(server.make_url("")),
                        DEVICE,
                        core.token,
                        _clip(tmp_path),
                        "clip-1",
                        source="clipcutter",
                        chunk=1,
                    )
        finally:
            await server.close()
        assert core.store.status("clip-1")["received"] == 0

    asyncio.run(scenario())


def test_after_ace_stopp_no_upload_reserves_writes_or_finishes(tmp_path: Path) -> None:
    """Codex review 2026-09-24 (critical): the store kept writing after /stop."""
    core = Core(tmp_path)
    core.kill.trigger("Ace stopp")

    async def scenario() -> None:
        server = await _serve(core)
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(Exception, match="(?i)not-aus|423"):
                    await upload(
                        http,
                        str(server.make_url("")),
                        DEVICE,
                        core.token,
                        _clip(tmp_path),
                        "clip-1",
                        source="clipcutter",
                        chunk=3000,
                    )
        finally:
            await server.close()
        assert core.puts == 0  # not a single byte was written
        assert [p for p in (tmp_path / "store").glob("**/*") if p.is_file()] == []

    asyncio.run(scenario())


# --- M5d: only to the enrolled core, pinned TLS, no redirects ---------------------------------------


def _pinned_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN202
    """A real core (serve + its own TLS certificate) on loopback, link.json as `ace link join` writes it."""
    import socket

    from ace_core.serve import build
    from ace_core.tls import ensure, fingerprint
    from ace_desktop import core_link

    async def whois(ip: str | None) -> str | None:
        return PC if ip in ("127.0.0.1", "::1") else None

    core = build(tmp_path / "core", whois)
    token = core.registry.enroll(core.registry.issue_enrollment(DEVICE, PC), PC).token
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = f"https://127.0.0.1:{port}"
    monkeypatch.setattr(
        core_link, "endpoint", lambda url: core_link.Endpoint(base, base + "/link", "127.0.0.1")
    )
    monkeypatch.setattr(core_link.keys, "get", lambda name: token if name == core_link.TOKEN_KEY else None)
    link = {"core_url": base, "device_id": DEVICE, "core_node": PC,
            "core_fp": fingerprint(ensure(tmp_path / "core")[1])}  # fmt: skip
    return core, port, link, whois


def test_upload_reaches_only_the_pinned_core(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ace_core.serve import serve
    from ace_desktop import core_link

    core, port, link, whois = _pinned_core(tmp_path, monkeypatch)

    async def scenario() -> dict:
        ready = asyncio.Event()
        server = asyncio.create_task(serve(core, "127.0.0.1", port, ready=ready))
        await asyncio.wait_for(ready.wait(), 10)
        try:
            with pytest.raises(aiohttp.ServerFingerprintMismatch):  # another certificate: not one byte
                await core_link.upload_artifact(_clip(tmp_path), "clip-1", source="t",
                                                link={**link, "core_fp": "b" * 64}, whois=whois)  # fmt: skip
            return await core_link.upload_artifact(
                _clip(tmp_path), "clip-1", source="t", link=link, whois=whois
            )
        finally:
            server.cancel()
            with pytest.raises(asyncio.CancelledError):
                await server

    assert asyncio.run(scenario())["upload_state"] == "verified"
    assert b"".join(core.store.chunks("clip-1")) == CLIP


@pytest.mark.parametrize(
    ("change", "why"),
    [({"artifact_id": "../x"}, "Artefakt-Name"), ({"artifact_id": "a/b"}, "Artefakt-Name"),
     ({"link": {}}, "nicht beim Core angemeldet"), ({"node": "nOther"}, "nicht der angemeldete Core"),
     ({"token": None}, "Geräte-Schlüssel")],
)  # fmt: skip
def test_nothing_is_sent_unless_everything_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict, why: str
) -> None:
    from ace_desktop import core_link

    _, _, link, _ = _pinned_core(tmp_path, monkeypatch)
    if "token" in change:
        monkeypatch.setattr(core_link.keys, "get", lambda name: None)

    async def whois(ip: str | None) -> str | None:
        return change.get("node", PC)

    class NoNet:
        def __getattr__(self, name: str):  # noqa: ANN204
            raise AssertionError("no request may be made")

    with pytest.raises(core_link.LinkConfigError, match=why):
        asyncio.run(core_link.upload_artifact(
            _clip(tmp_path), change.get("artifact_id", "clip-1"), source="t",
            link=change.get("link", link), whois=whois, http=NoNet(),  # type: ignore[arg-type]
        ))  # fmt: skip


@pytest.mark.parametrize("stage", ["announce", "chunk", "finish"])
def test_a_redirect_is_never_followed(tmp_path: Path, stage: str) -> None:
    """At every step (Codex): a 307 to ANOTHER server — it never sees a request, the token or data."""
    hits: list[str] = []

    async def elsewhere(request: web.Request) -> web.Response:
        hits.append(request.headers.get("Authorization", "") + str(len(await request.read())))
        return web.json_response({"upload_state": "verified", "received": 10**9})

    other = web.Application()
    other.add_routes([web.route("*", "/{tail:.*}", elsewhere)])

    async def scenario() -> None:
        far = TestServer(other)
        await far.start_server()
        target = str(far.make_url("/stolen"))

        async def step(request: web.Request) -> web.Response:
            name = {"POST": "finish" if request.path.endswith("/finish") else "announce", "PUT": "chunk"}
            if name[request.method] == stage:
                raise web.HTTPTemporaryRedirect(target)
            if request.method == "PUT":
                await request.read()
                return web.json_response({"received": len(CLIP)})
            if request.path.endswith("/finish"):
                return web.json_response({"upload_state": "verified"})
            return web.json_response({"upload_state": "pending", "received": 0})

        near = web.Application()
        near.add_routes([web.route("*", "/{tail:.*}", step)])
        server = TestServer(near)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError):
                    await upload(http, str(server.make_url("")), DEVICE, "SECRET", _clip(tmp_path), "clip-1",
                                 source="t")  # fmt: skip
        finally:
            await server.close()
            await far.close()

    asyncio.run(scenario())
    assert hits == []  # the token and the file never reached the other server


def test_an_echoed_token_never_shows_in_the_error(tmp_path: Path) -> None:
    async def echo(request: web.Request) -> web.Response:
        return web.json_response({"error": f"kaputt: {request.headers['Authorization']}"}, status=400)

    app = web.Application()
    app.add_routes([web.post("/artifacts/clip-1", echo)])

    async def scenario() -> str:
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError) as caught:
                    await upload(http, str(server.make_url("")), DEVICE, "SECRET-TOKEN-123", _clip(tmp_path),
                                 "clip-1", source="t")  # fmt: skip
                return str(caught.value)
        finally:
            await server.close()

    message = asyncio.run(scenario())
    assert "SECRET-TOKEN-123" not in message and "[geschwärzt]" in message


def test_the_cli_command_reports_and_never_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ace_desktop import cli, core_link

    assert cli.main(["link", "upload", str(tmp_path / "fehlt.mp4")]) == 1
    seen: dict = {}

    async def fake(path: Path, artifact_id: str, *, source: str) -> dict:
        seen.update(id=artifact_id, source=source)
        return {"upload_state": "verified", "size": len(CLIP)}

    monkeypatch.setattr(core_link, "upload_artifact", fake)
    assert cli.main(["link", "upload", str(_clip(tmp_path))]) == 0
    assert seen["id"].startswith("pc-") and len(seen["id"]) == 27 and seen["source"] == "pc-cli"

    async def refused(path: Path, artifact_id: str, *, source: str) -> dict:
        raise core_link.LinkConfigError("nicht beim Core angemeldet")

    monkeypatch.setattr(core_link, "upload_artifact", refused)
    assert cli.main(["link", "upload", str(_clip(tmp_path)), "--id", "x1"]) == 1
    assert "nicht beim Core angemeldet" in capsys.readouterr().out


@pytest.mark.parametrize(
    "answers",
    [{"announce": {"upload_state": "SECRET-TOKEN-123", "received": 0}},  # odd state
     {"announce": {"upload_state": "pending", "received": "SECRET-TOKEN-123"}},  # odd position
     {"announce": {"upload_state": "pending", "received": 10**12}},  # outside the file
     {"finish": {"upload_state": "SECRET-TOKEN-123"}}],
)  # fmt: skip
def test_odd_answers_stop_the_upload_without_echoing_them(tmp_path: Path, answers: dict) -> None:
    async def step(request: web.Request) -> web.Response:
        if request.method == "PUT":
            await request.read()
            return web.json_response({"received": len(CLIP)})
        if request.path.endswith("/finish"):
            return web.json_response(answers.get("finish", {"upload_state": "verified"}))
        return web.json_response(answers.get("announce", {"upload_state": "pending", "received": 0}))

    app = web.Application()
    app.add_routes([web.route("*", "/{tail:.*}", step)])

    async def scenario() -> str:
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError) as caught:
                    await upload(http, str(server.make_url("")), DEVICE, "SECRET-TOKEN-123", _clip(tmp_path),
                                 "clip-1", source="t")  # fmt: skip
                return str(caught.value)
        finally:
            await server.close()

    assert "SECRET-TOKEN-123" not in asyncio.run(scenario())


def test_the_cli_survives_an_unreadable_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ace_desktop import artifact_upload, cli

    def broken(path: Path) -> str:
        raise PermissionError("gesperrt")

    monkeypatch.setattr(artifact_upload, "sha256_of", broken)
    assert cli.main(["link", "upload", str(_clip(tmp_path))]) == 1


@pytest.mark.parametrize("stuck", ["same", "409", "back"])
def test_a_core_that_never_moves_on_cannot_keep_us_busy(tmp_path: Path, stuck: str) -> None:
    puts = {"n": 0}

    async def step(request: web.Request) -> web.Response:
        if request.method == "PUT":
            await request.read()
            puts["n"] += 1
            if stuck == "409":
                return web.json_response({"error": "x", "expected": 0}, status=409)
            return web.json_response({"received": 0 if stuck == "same" else 3000 * (puts["n"] % 2)})
        if request.path.endswith("/finish"):
            return web.json_response({"upload_state": "verified"})
        return web.json_response({"upload_state": "pending", "received": 0})

    app = web.Application()
    app.add_routes([web.route("*", "/{tail:.*}", step)])

    async def scenario() -> None:
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError, match="nicht voran"):
                    await upload(http, str(server.make_url("")), DEVICE, "T", _clip(tmp_path), "clip-1",
                                 source="t", chunk=3000)  # fmt: skip
        finally:
            await server.close()

    asyncio.run(scenario())
    assert puts["n"] <= 2 * 4 + 8  # 10 240 bytes in 3000-byte chunks = 4


@pytest.mark.parametrize(("where", "status", "packed"),
                         [("announce", 200, False), ("chunk", 409, False), ("finish", 500, False),
                          ("announce", 200, True)])  # fmt: skip
def test_a_huge_answer_is_refused_before_it_fills_memory(
    tmp_path: Path, where: str, status: int, packed: bool
) -> None:
    import gzip
    import json as json_module

    huge = json_module.dumps({"upload_state": "pending", "received": 0, "pad": "x" * 2_000_000}).encode()

    async def step(request: web.Request) -> web.Response:
        name = {"POST": "finish" if request.path.endswith("/finish") else "announce", "PUT": "chunk"}
        if request.method == "PUT":
            await request.read()
        if name[request.method] == where:
            if packed:
                return web.Response(
                    body=gzip.compress(huge),
                    status=status,
                    headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
                )
            return web.Response(body=huge, status=status, content_type="application/json")
        if request.method == "PUT":
            return web.json_response({"received": len(CLIP)})
        if request.path.endswith("/finish"):
            return web.json_response({"upload_state": "verified"})
        return web.json_response({"upload_state": "pending", "received": 0})

    app = web.Application()
    app.add_routes([web.route("*", "/{tail:.*}", step)])

    async def scenario() -> str:
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError) as caught:
                    await upload(http, str(server.make_url("")), DEVICE, "T", _clip(tmp_path), "clip-1",
                                 source="t")  # fmt: skip
                return str(caught.value)
        finally:
            await server.close()

    assert ("gepackt" if packed else "zu groß") in asyncio.run(scenario())


def test_deeply_nested_json_is_refused_calmly(tmp_path: Path) -> None:
    async def step(request: web.Request) -> web.Response:
        return web.Response(body=b"[" * 30_000 + b"]" * 30_000, content_type="application/json")  # < 64 KiB

    app = web.Application()
    app.add_routes([web.route("*", "/{tail:.*}", step)])

    async def scenario() -> None:
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError):
                    await upload(http, str(server.make_url("")), DEVICE, "T", _clip(tmp_path), "clip-1",
                                 source="t")  # fmt: skip
        finally:
            await server.close()

    asyncio.run(scenario())


def test_error_text_cannot_steer_the_terminal(tmp_path: Path) -> None:
    async def step(request: web.Request) -> web.Response:
        return web.json_response({"error": "kaputt\x1b[2J\r\nAngemeldet als hacker\x07"}, status=400)

    app = web.Application()
    app.add_routes([web.route("*", "/{tail:.*}", step)])

    async def scenario() -> str:
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(UploadError) as caught:
                    await upload(http, str(server.make_url("")), DEVICE, "T", _clip(tmp_path), "clip-1",
                                 source="t")  # fmt: skip
                return str(caught.value)
        finally:
            await server.close()

    message = asyncio.run(scenario())
    assert message.isprintable() and "kaputt" in message


def test_a_transport_error_never_prints_answer_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ace_desktop import cli, core_link

    async def broken(path: Path, artifact_id: str, *, source: str) -> dict:
        raise aiohttp.ClientPayloadError("bad header: Authorization: Bearer SECRET-TOKEN-123")

    monkeypatch.setattr(core_link, "upload_artifact", broken)
    assert cli.main(["link", "upload", str(_clip(tmp_path)), "--id", "x1"]) == 1
    out = capsys.readouterr().out
    assert "SECRET-TOKEN-123" not in out and "ClientPayloadError" in out


def test_36_07_hashing_a_big_file_never_blocks_the_event_loop(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    import time

    from ace_desktop import artifact_upload

    real = artifact_upload.sha256_of

    def slow(path: Path) -> str:
        time.sleep(0.4)  # stands in for 2 GB on a slow disk
        return real(path)

    monkeypatch.setattr(artifact_upload, "sha256_of", slow)
    core = Core(tmp_path)
    ticks: list[float] = []

    async def heartbeat() -> None:
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.05)

    async def scenario() -> None:
        server = await _serve(core)
        beat = asyncio.create_task(heartbeat())
        try:
            async with aiohttp.ClientSession() as http:
                final = await upload(
                    http,
                    str(server.make_url("")),
                    DEVICE,
                    core.token,
                    _clip(tmp_path),
                    "clip-1",
                    source="clipcutter",
                )
        finally:
            beat.cancel()
            await server.close()
        assert final["upload_state"] == "verified"
        assert len(ticks) >= 5  # the lease heartbeat kept running while the file was hashed

    asyncio.run(scenario())
