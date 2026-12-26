"""Demo websites for leads (PLAN §8 Business, §17 „Ace, bau eine Demo-Website für Friseur Müller“)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ace_core.crm import CrmStore
from ace_desktop.demo_desk import CSP, DemoDesk, DemoError, parse_draft, seal
from ace_desktop.reflex.crm import parse
from ace_desktop.reflex.fastpath import match
from ace_kernel.db import Database

PAGE = (
    "<html><head><title>Friseur Müller</title><style>body{color:#333}</style></head><body>"
    + "<p>Hallo</p>" * 40
)


class Router:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.asked: list[tuple[str, str]] = []

    def allowed(self, provider: str, data_class: str) -> bool:
        self.asked.append((provider, data_class))
        return self.ok


class Kill:
    def __init__(self) -> None:
        self.set = False

    def is_set(self) -> bool:
        return self.set

    def ensure_allowed(self) -> None:
        if self.set:
            raise RuntimeError("Not-Aus")


def answer(**override: Any) -> str:
    data = {"title": "Schnitt mit Stil", "pitch": "Neue Kunden finden Sie online.", "html": PAGE,
            "offer": "- Startseite\n- Leistungen\n- Kontakt", "lovable_prompt": "Build a salon site",
            "gamma_prompt": "Pitch-Deck für Friseur Müller"}  # fmt: skip
    data.update(override)
    return json.dumps({"type": "result", "is_error": False, "result": json.dumps(data)})


def desk(tmp_path: Path, reply: str | None = None, **kw: Any) -> tuple[DemoDesk, CrmStore, list[Any]]:
    crm = CrmStore(Database(tmp_path / "d.db"))
    seen: list[Any] = []

    def runner(argv: list[str], stdin: str, timeout: float) -> str:
        seen.append((argv, stdin))
        return reply if reply is not None else answer()

    opened: list[Path] = []
    made = DemoDesk(crm=crm, root=tmp_path / "demos", router=kw.get("router", Router()),
                    killswitch=kw.get("kill", Kill()),
                    runner=runner, opener=opened.append)  # fmt: skip
    seen.append(opened)
    return made, crm, seen


def test_a_demo_for_a_known_lead_lands_sealed_in_its_folder(tmp_path: Path) -> None:
    made, crm, seen = desk(tmp_path)
    crm.add("Friseur Müller", contact="0170 1234567", note="will online Termine")
    window, said = made.build("Müller")
    argv, stdin = seen[1]
    assert "--tools" in argv and argv[argv.index("--tools") + 1] == ""  # the CLI gets NO tools
    assert "will online Termine" in stdin and "0170" not in stdin  # never the contact details
    folder = next((tmp_path / "demos").iterdir())
    page = (folder / "index.html").read_text("utf-8")
    assert page.startswith("<!doctype html>") and CSP in page and "<script" not in page
    assert "Preise legt Noah fest" in (folder / "angebot.md").read_text("utf-8")
    assert (folder / "lovable-prompt.txt").is_file() and (folder / "gamma-prompt.txt").is_file()
    assert window["id"] == "app-demo" and "VPS-Core" in window["data"]["text"]
    assert "Friseur" not in said
    assert made.latest_window() == window
    demo_id = window["actions"][0]["id"].split(":", 1)[1]
    made.open(demo_id)
    assert seen[0] == [folder / "index.html"]


def test_an_unknown_name_becomes_a_lead(tmp_path: Path) -> None:
    made, crm, _ = desk(tmp_path)
    window, _ = made.build("Bäckerei Schmidt")
    assert crm.find("Bäckerei Schmidt")["stage"] == "neu" and "(neu im CRM)" in window["title"]


def test_only_the_subscription_may_see_lead_data(tmp_path: Path) -> None:
    router = Router(ok=False)
    made, _, seen = desk(tmp_path, router=router)
    with pytest.raises(DemoError, match="nicht freigegeben"):
        made.build("Friseur Müller")
    assert router.asked == [("claude_cli", "sensitive")] and len(seen) == 1  # no CLI run


def test_a_broken_answer_saves_nothing(tmp_path: Path) -> None:
    for reply in ("kaputt", json.dumps({"is_error": True, "result": ""}), answer(html="<p>zu kurz</p>")):
        made, _, _ = desk(tmp_path / str(abs(hash(reply))), reply=reply)
        with pytest.raises(DemoError):
            made.build("Friseur Müller")
        assert not (tmp_path / str(abs(hash(reply))) / "demos").exists()


def test_stopped_meanwhile_saves_nothing(tmp_path: Path) -> None:
    kill = Kill()
    made, _, _ = desk(tmp_path, kill=kill)
    kill.set = True
    with pytest.raises(DemoError):
        made.build("Friseur Müller", go=lambda: False)
    assert not (tmp_path / "demos").exists()


def test_only_ace_s_own_demo_ids_open(tmp_path: Path) -> None:
    made, _, seen = desk(tmp_path)
    for bad in ("../../Windows", "abc", "0123456789ab", ""):
        with pytest.raises(DemoError):
            made.open(bad)
    assert seen[0] == []


@pytest.mark.parametrize(
    "evil",
    [
        "<script>fetch('https://x')</script>",
        "<scr<script>x</script>ipt>alert(1)</script>",
        '<img src="https://x/p.png" onerror="alert(1)">',
        '<a href="javascript:alert(1)">x</a>',
        '<a href="https://evil.example">x</a>',
        '<meta http-equiv="refresh" content="0;url=https://x">',
        "<style>@import url(https://x/a.css); body{background:url(https://x)}</style>",
        "<iframe src=https://x></iframe><object data=https://x></object>",
        "<form action=https://x><input name=a></form>",
        "<svg><script>1</script></svg><base href=https://x>",
        '<div style="background-image:url(//x)">x</div>',
        "<link rel=stylesheet href=//x>",
        # Codex round 1: slash-separated attributes + a CSP hidden in a comment
        "<!-- <head> --><img/src=x /onerror=alert(1)>",
        '<a/href="https://attacker.example/?lead=x">x</a>',
        r"<p style='background:u\72l(https://x)'>escaped url</p>",
        r"<style>body{background:\75rl(//x)}</style>",
        "<p><![CDATA[<script>1</script>]]></p>",
        "<math><mi xlink:href='javascript:1'>x</mi></math>",
        "<details open ontoggle=alert(1)>x</details>",
        "<video><source onerror=alert(1)></video><audio src=//x></audio>",
        "<input autofocus onfocus=alert(1)><button formaction=//x>b</button>",
        "<a href='#x' onclick=alert(1)>x</a><a href=' #x'>y</a>",
        "<object data='data:text/html,<script>1</script>'></object>",
    ],
)
def test_the_page_can_never_run_or_load_anything(evil: str) -> None:
    page = seal(f"<html><head></head><body>{evil}<a href='#kontakt'>K</a></body></html>")
    lower = page.lower()
    for bad in ("<script", "onerror", "javascript:", "https://", "//x", "<iframe", "<object", "<form", "<svg",
                "<base", "<link", "url(", "@import", "refresh"):  # fmt: skip
        assert bad not in lower.replace(CSP.lower(), ""), (bad, page)
    assert 'href="#kontakt"' in page and page.count(CSP) == 1
    assert page.index(CSP) < page.index("<body>")  # Ace's own head, never inside a comment
    for gone in ("onerror", "onclick", "ontoggle", "onfocus", "<img", "<video", "<audio", "<source", "<input",
                 "<button", "<details", "<math", "xlink", "cdata", "data:"):  # fmt: skip
        assert gone not in lower.replace(CSP.lower(), ""), (gone, page)


def test_the_page_keeps_its_look() -> None:
    page = seal(
        "<html><head><title>Friseur Müller</title><style>.hero{color:#a855f7;padding:2rem}</style></head>"
        '<body><section class="hero" id="start"><h1>Schnitt &amp; Stil</h1><p>Termine <b>online</b></p>'
        '<a href="#kontakt" class="btn">Kontakt</a></section><footer id="kontakt">Telefon folgt</footer>'
        "</body></html>"
    )
    assert "<title>Friseur Müller</title>" in page and ".hero{color:#a855f7;padding:2rem}" in page
    assert '<section class="hero" id="start"><h1>Schnitt &amp; Stil</h1>' in page
    assert '<a href="#kontakt" class="btn">Kontakt</a>' in page


def test_prices_never_reach_the_offer() -> None:
    offer_text = "- Startseite\n- Festpreis: 1.500 €\n- Pflege 49 Euro monatlich\n- Kontakt"
    offer_text += "\n- Umsetzung: 1.500 GBP\n- Festpreis: 1500\n- 3 Seiten, 2 Korrekturrunden"
    event = json.loads(answer(offer=offer_text))
    offer = parse_draft(event["result"]).offer
    assert "1.500" not in offer and "49" not in offer and "1500" not in offer and "GBP" not in offer
    assert "3 Seiten, 2 Korrekturrunden" in offer
    assert "Startseite" in offer and "Kontakt" in offer


def test_links_in_texts_are_dropped() -> None:
    event = json.loads(answer(offer="Siehe https://evil.example", lovable_prompt="go to http://x now"))
    draft = parse_draft(event["result"])
    assert "http" not in draft.offer and "http" not in draft.lovable_prompt


@pytest.mark.parametrize(
    ("sentence", "lead"),
    [
        ("Bau eine Demo-Website für Friseur Müller", "Friseur Müller"),
        ("Ace, mach mir eine Demoseite für den Lead Bäckerei Schmidt", "Bäckerei Schmidt"),
        ("Erstell eine Demo-Webseite fuer Autohaus Weber.", "Autohaus Weber"),
    ],
)
def test_sentences(sentence: str, lead: str) -> None:
    call = parse(sentence)
    assert call is not None and (call.tool, call.args) == ("crm.build_demo", {"lead": lead})
    assert match(sentence, {})[0].tool == "crm.build_demo"


class Hub:
    """Records what was sent; which buttons were issued is decided by the real HudHub logic."""

    connected = True

    def __init__(self) -> None:
        from ace_desktop.hud.hub import HudHub

        self.sent: list[dict[str, Any]] = []
        self._real = HudHub()

    def publish(self, message: dict[str, Any]) -> None:
        self.sent.append(message)
        self._real._remember_buttons(message)

    async def broadcast(self, message: dict[str, Any]) -> None:
        self.publish(message)

    def issued(self, window_id: str, action_id: str) -> bool:
        return self._real.issued(window_id, action_id)


def test_through_the_kernel_and_the_hud_button(tmp_path: Path) -> None:
    import asyncio
    import time

    from ace_desktop.hud.apps import HudApps
    from ace_desktop.tools import ToolEnv
    from ace_desktop.tools import crm as crm_tools
    from ace_kernel import build_kernel
    from ace_kernel.taint import ExecContext
    from ace_kernel.tools import ToolRegistry

    config = Path(__file__).resolve().parents[2] / "config"
    kernel = build_kernel(config_dir=config, data_dir=None, host="desktop", chain="demo",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    made, crm, seen = desk(tmp_path, kill=kernel.killswitch)
    hub = Hub()
    tools_env = ToolEnv(
        policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, hud=hub, crm=crm, demo=made
    )
    crm_tools.register(kernel.registry, tools_env)
    ctx = ExecContext(actor="noah", host="desktop", live=True)
    ctx.add_provenance("noah")
    assert kernel.executor.execute("crm.build_demo", {"lead": "Friseur Müller"}, ctx).ok
    end = time.monotonic() + 10
    while not any(m["payload"].get("id") == "app-demo" for m in hub.sent):
        assert time.monotonic() < end
        time.sleep(0.02)
    window = next(m["payload"] for m in hub.sent if m["payload"].get("id") == "app-demo")
    apps = HudApps(kernel, hub, checks=lambda: [])
    apps.use_demo(made)
    assert asyncio.run(apps.action("app-demo", window["actions"][0]["id"]))
    assert len(seen[0]) == 1  # opened exactly Ace's page
    assert not asyncio.run(apps.action("app-demo", "demo_open:0123456789ab"))  # never issued
