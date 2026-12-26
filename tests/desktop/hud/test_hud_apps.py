"""M4 standard apps: real data → protocol Window, fixed ids, no placeholders; HUD inbox routing."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from ace_desktop import doctor
from ace_desktop.hud import inbox
from ace_desktop.hud.approvals import HudApprovals
from ace_desktop.hud.apps import HudApps, audit_window, jobs_window, setup_window
from ace_desktop.hud.hub import HudHub
from ace_kernel import build_kernel
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[3] / "config"


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_str(self, data: str) -> None:
        self.sent.append(json.loads(data))


def _kernel(tmp_path: Path):  # noqa: ANN202
    return build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="hud-apps",
        registry=ToolRegistry(),
        home=tmp_path,
    )


def test_setup_window_is_an_honest_checklist() -> None:
    window = setup_window(
        [
            doctor.Finding("Werkzeuge", doctor.OK, "git 2.55"),
            doctor.Finding("Dienste", doctor.WARN, "Groq: nicht verbunden", "GROQ_API_KEY in .env"),
            doctor.Finding("Ordner", doctor.BAD, "Vault fehlt"),
        ]
    )
    Window.model_validate(window)
    items = window["data"]["items"]
    assert [i["chip"]["label"] for i in items] == ["da", "fehlt", "Fehler"]
    assert items[1]["detail"] == "GROQ_API_KEY in .env"
    assert window["id"] == "app-setup" and window["workspace"] == "system"


def test_audit_window_shows_real_events_with_levels(tmp_path: Path) -> None:
    kernel = _kernel(tmp_path)
    kernel.audit.append(kind="tool.finished", domain="apps", actor="noah", payload={"tool": "apps.open"})
    kernel.audit.append(kind="tool.denied", domain="shell", actor="noah", payload={"reason": "gesperrt"})
    kernel.audit.append(
        kind="approval.requested", domain="payment", actor="noah", payload={"tool": "payment.x"}
    )
    window = audit_window(kernel.audit.recent(200))
    Window.model_validate(window)
    lines = window["data"]["lines"]
    assert [line["level"] for line in lines[-3:]] == ["info", "error", "warn"]
    assert "apps.open" in lines[-3]["text"] and "gesperrt" in lines[-2]["text"]


def test_recent_audit_is_bounded_and_ordered(tmp_path: Path) -> None:
    kernel = _kernel(tmp_path)
    for i in range(5):
        kernel.audit.append(kind="tool.finished", domain="apps", actor="noah", payload={"tool": f"t{i}"})
    assert [e["payload_redacted"]["tool"] for e in kernel.audit.recent(2)] == ["t3", "t4"]


def test_jobs_window_with_and_without_jobs(tmp_path: Path) -> None:
    kernel = _kernel(tmp_path)
    empty = jobs_window(kernel.queue.recent())
    Window.model_validate(empty)
    assert empty["data"]["rows"] == [] and "Keine Jobs" in empty["data"]["empty_text"]
    kernel.queue.enqueue(
        agent="operator", goal="Clip schneiden", target="desktop", created_by="noah", idempotency_key="k1"
    )
    rows = jobs_window(kernel.queue.recent())["data"]["rows"]
    assert rows[0][1:] == ["operator", "Clip schneiden", "PC", "wartet"]


def test_open_sends_a_window_and_unknown_apps_are_ignored(tmp_path: Path) -> None:
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [doctor.Finding("Dienste", doctor.OK, "Edge-Stimme")])
    assert asyncio.run(apps.open("setup")) is True
    assert socket.sent[-1]["kind"] == "window" and socket.sent[-1]["payload"]["id"] == "app-setup"
    assert asyncio.run(apps.open("mail")) is False  # not built yet → not offered, nothing sent
    assert len(socket.sent) == 1
    assert set(apps.names) == {
        "setup",
        "audit",
        "jobs",
        "memory",
        "memoryedit",
        "system",
        "latency",
        "activity",
        "review",
    }


def test_a_failing_app_says_so(tmp_path: Path) -> None:
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)

    def broken() -> list[doctor.Finding]:
        raise RuntimeError("kaputt")

    assert asyncio.run(HudApps(kernel, hub, checks=broken).open("setup")) is False
    assert socket.sent[-1]["kind"] == "toast" and "kaputt" in socket.sent[-1]["payload"]["text"]


def test_refresh_action_rebuilds_the_window_and_nothing_else_does(tmp_path: Path) -> None:
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    assert asyncio.run(apps.open("jobs")) is True
    assert asyncio.run(apps.action("app-jobs", "refresh")) is True
    assert [m["payload"]["id"] for m in socket.sent] == ["app-jobs", "app-jobs"]
    # the HUD names window + button only: nothing else is accepted
    assert asyncio.run(apps.action("app-jobs", "delete")) is False
    assert asyncio.run(apps.action("jobs", "refresh")) is False  # not an app window id
    assert asyncio.run(apps.action("app-mail", "refresh")) is False
    assert len(socket.sent) == 2


def test_app_windows_offer_a_refresh_button(tmp_path: Path) -> None:
    kernel = _kernel(tmp_path)
    for window in (setup_window([]), audit_window([]), jobs_window([])):
        assert [a["id"] for a in window["actions"]] == ["refresh"]
        Window.model_validate(window)
    assert kernel is not None


def test_inbox_routes_only_known_kinds(tmp_path: Path) -> None:
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    approvals = HudApprovals(kernel, hub)

    def send(raw: object) -> None:
        asyncio.run(inbox.dispatch(raw, approvals=approvals, apps=apps))

    for raw in (b"bytes", "x" * 5000, "nope", "[]", json.dumps({"kind": "app.open", "payload": {"app": 1}})):
        send(raw)
    assert socket.sent == []
    send(json.dumps({"kind": "app.open", "payload": {"app": "jobs"}}))
    assert socket.sent[-1]["payload"]["id"] == "app-jobs"
    send(json.dumps({"kind": "window.action", "payload": {"window_id": "app-jobs", "action_id": "refresh"}}))
    assert len(socket.sent) == 2 and socket.sent[-1]["payload"]["id"] == "app-jobs"
    send(json.dumps({"kind": "window.action", "payload": {"window_id": 5, "action_id": "refresh"}}))
    assert len(socket.sent) == 2


def test_the_hud_gets_the_brain_galaxy_as_shape_only(tmp_path: Path, monkeypatch) -> None:
    """Noah 2026-11-17: the HUD shows his Brain as a galaxy — ids, groups, positions, never a name."""
    import ace_desktop.paths as paths_mod

    brain = tmp_path / "Vault"
    (brain / "02 Ace").mkdir(parents=True)
    (brain / "02 Ace" / "Geheimer Plan.md").write_text("[[Ziele]]", encoding="utf-8")
    (brain / "Ziele.md").write_text("Ziele", encoding="utf-8")
    monkeypatch.setattr(paths_mod, "local_paths", lambda: {"brain": brain})
    monkeypatch.setattr(paths_mod, "data_dir", lambda: tmp_path / "data")
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    asyncio.run(
        inbox.dispatch(json.dumps({"kind": "brain.graph"}), approvals=HudApprovals(kernel, hub), apps=apps)
    )
    sent = socket.sent[-1]
    assert (
        sent["kind"] == "brain.graph"
        and len(sent["payload"]["nodes"]) == 2
        and sent["payload"]["links"] == [0, 1]
    )
    assert "Geheimer" not in json.dumps(sent) and "Ziele" not in json.dumps(sent)
    count = len(socket.sent)
    monkeypatch.setattr(paths_mod, "local_paths", lambda: {"brain": tmp_path / "fehlt"})
    asyncio.run(
        inbox.dispatch(json.dumps({"kind": "brain.graph"}), approvals=HudApprovals(kernel, hub), apps=apps)
    )
    assert len(socket.sent) == count  # no vault: nothing, no toast


# --- session token on disk (M4 review) ---------------------------------------------------------------


def test_unknown_app_or_action_says_so_instead_of_pretending(tmp_path: Path) -> None:
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    approvals = HudApprovals(kernel, hub)

    def send(raw: str) -> None:
        asyncio.run(inbox.dispatch(raw, approvals=approvals, apps=apps))

    send(json.dumps({"kind": "app.open", "payload": {"app": "mail"}}))
    assert socket.sent[-1]["kind"] == "toast" and "gibt es noch nicht" in socket.sent[-1]["payload"]["text"]
    send(json.dumps({"kind": "window.action", "payload": {"window_id": "app-jobs", "action_id": "boom"}}))
    assert "kennt der Desktop nicht" in socket.sent[-1]["payload"]["text"]


def test_token_file_is_written_atomically_and_only_for_this_account(tmp_path: Path) -> None:
    from ace_desktop.hud.token import clear_token, write_token

    path = tmp_path / "data" / "hud_token"
    write_token(path, "tok-1")
    assert path.read_text("utf-8") == "tok-1"
    assert list(path.parent.glob("*.tmp")) == []  # nothing half-written left behind
    if sys.platform == "win32":
        import subprocess

        rights = subprocess.run(["icacls", str(path)], capture_output=True, text=True, check=False).stdout
        user = os.environ.get("USERNAME", "")
        assert user and user.lower() in rights.lower()
        assert "Jeder" not in rights and "Everyone" not in rights  # no world-readable file
        assert "(I)" not in rights  # nothing inherited: protected from the moment of creation

    write_token(path, "tok-2")  # replacing works, still exactly one file
    assert path.read_text("utf-8") == "tok-2"
    clear_token(path, "tok-1")  # a foreign token must not delete ours
    assert path.read_text("utf-8") == "tok-2"  # moved aside and back unchanged (Codex 18.21)
    assert list(path.parent.glob("*.old")) == []
    clear_token(path, "tok-2")
    assert not path.exists()
    clear_token(path, "tok-2")  # gone already: no crash


def test_mail_app_and_its_approvals_button(tmp_path: Path) -> None:
    """M6b: "Mail" opens the desk's window; "Freigaben anfordern" exists only for the mail window."""
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    asked: list[str] = []

    class Desk:
        def window(self) -> dict[str, Any]:
            return {
                "id": "app-mail", "type": "list", "title": "Mail", "workspace": "business", "monitor": "os",
                "data": {"items": []}, "actions": [{"id": "approvals", "label_de": "Freigaben (1)"}],
            }  # fmt: skip

    async def request() -> None:
        asked.append("cards")

    apps.use_mail(Desk(), request)
    assert asyncio.run(apps.action("app-mail", "approvals")) is False  # window never shown: no button yet
    assert asyncio.run(apps.open("mail")) and asked == []
    assert asyncio.run(apps.action("app-mail", "approvals")) is True
    assert asked == ["cards"] and socket.sent[-1]["payload"]["id"] == "app-mail"
    assert asyncio.run(apps.action("app-jobs", "approvals")) is False  # only where the desktop put it
    assert asyncio.run(apps.action("app-mail", "approvals:x")) is False  # an invented button
    assert asked == ["cards"]


def test_an_unprotectable_token_is_never_published(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex M8 part 2: rights first, secret second — failing rights leave nothing behind."""
    from ace_desktop.hud import token as token_file

    def refuse(_path: Path) -> int:
        raise token_file.TokenFileError("Rechte kaputt")

    monkeypatch.setattr(token_file, "_create_private", refuse)
    path = tmp_path / "hud_token"
    try:
        token_file.write_token(path, "tok-geheim")
    except token_file.TokenFileError:
        pass
    else:
        raise AssertionError("must raise")
    assert not path.exists() and list(tmp_path.iterdir()) == []


def test_only_the_exact_local_host_is_answered() -> None:
    """DNS rebinding (Codex M8 part 2): a page whose name points to 127.0.0.1 sends its own Host."""
    from ace_desktop.voice.server import VoiceServer

    server = VoiceServer.__new__(VoiceServer)
    server.host, server.port = "127.0.0.1", 8766
    assert server.local_host("127.0.0.1:8766")
    for host in ("evil.example:8766", "localhost:8766", "127.0.0.1", "127.0.0.1:8767", None, ""):
        assert not server.local_host(host), host


def test_the_hud_cannot_invent_a_button(tmp_path: Path) -> None:
    """Codex M8 part 2: „post_ok:<id>“ only when the desktop put exactly that button there."""
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    approved: list[str] = []

    class Desk:
        def window(self) -> dict[str, Any]:
            return {
                "id": "app-content", "type": "list", "title": "Content", "workspace": "content",
                "monitor": "os",
                "data": {"items": []}, "actions": [{"id": "post_ok:p1", "label_de": "Freigeben"}],
            }  # fmt: skip

        def register_clips(self) -> None:
            pass

        def approve_held(self, post_id: str) -> None:
            approved.append(post_id)

    apps.use_content(Desk())
    assert asyncio.run(apps.action("app-content", "post_ok:p1")) is False  # not shown yet
    assert asyncio.run(apps.open("content"))
    assert asyncio.run(apps.action("app-content", "post_ok:p2")) is False  # invented
    assert asyncio.run(apps.action("app-content", "post_ok:p1")) is True
    assert approved == ["p1"]
    assert asyncio.run(apps.action("app-content", "clip_post:c1")) is False  # no such button here
