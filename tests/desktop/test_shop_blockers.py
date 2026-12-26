"""PLAN §14: Noah's shop blockers (payments, downloads app, Gewerbe, legal texts) — Ace reminds, Noah acts."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

import pytest
from ace_core.briefing import Slot, compose
from ace_desktop.reflex.fastpath import match
from ace_desktop.shop_blockers import BlockerError, BlockerStore, load_blockers
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import shop as shop_tools
from ace_desktop.tools.news import _shop_line
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"
MONDAY = datetime(2026, 10, 19, 8, 0, tzinfo=UTC)


def store(tmp_path: Path, yaml_text: str | None = None) -> BlockerStore:
    path = CONFIG / "shopify.yaml"
    if yaml_text is not None:
        path = tmp_path / "shopify.yaml"
        path.write_text(yaml_text, "utf-8")
    return BlockerStore(Database(tmp_path / "b.db"), path)


def test_the_repo_lists_noah_s_four_blockers() -> None:
    blockers, problem = load_blockers(CONFIG / "shopify.yaml")
    assert problem == "" and [b.id for b in blockers] == ["payments", "downloads", "gewerbe", "rechtstexte"]


@pytest.mark.parametrize(
    "yaml_text",
    [
        "blockers: gewerbe\n",
        "blockers:\n  - {id: Gewerbe!, text: Gewerbe anmelden}\n",
        "blockers:\n  - {id: a1, text: x}\n",  # text too short
        "blockers:\n  - {id: a1, text: abcd}\n  - {id: a1, text: efgh}\n",  # twice
        "blockers:\n  - {id: a1}\n",
        "blockers:\n",  # null (Codex round 1)
        "- nur eine liste\n",
        "blockers:\n  - {id: a1, text: abcd}\n",  # 2-char id: the voice command needs 3+
    ],
)
def test_a_broken_list_is_said_never_guessed(tmp_path: Path, yaml_text: str) -> None:
    s = store(tmp_path, yaml_text)
    blockers, problem = s.blockers()
    assert blockers == [] and problem
    assert "kaputt" in s.summary() and s.window_items()[0]["chip"]["label"] == "Fehler"


def test_noah_ticks_one_off_by_word_and_it_stays_off(tmp_path: Path) -> None:
    s = store(tmp_path)
    assert "Gewerbe anmelden" in s.summary()
    assert "erledigt" in s.mark_done("Gewerbe") and "Noch offen: 3" in s.mark_done("gewerbe")
    assert [b.id for b in s.open()] == ["payments", "downloads", "rechtstexte"]  # before „app“
    assert all("gewerbe" not in str(i) for i in s.window_items())
    assert "digitale Downloads" in s.mark_done("app")  # one word that fits exactly one blocker
    with pytest.raises(BlockerError, match="Welchen"):
        s.mark_done("an")  # fits several: asked, never guessed
    assert "wieder offen" in s.reopen("gewerbe") and len(s.open()) == 3  # downloads stays done


def test_monday_morning_names_them_other_days_do_not(tmp_path: Path) -> None:
    class Desk:
        blockers = store(tmp_path)

    env = ToolEnv(policy=None, killswitch=None, data_dir=tmp_path, shop=Desk())
    line = _shop_line(env, MONDAY)
    assert line and "Rechtstexte" in line
    assert _shop_line(env, datetime(2026, 10, 20, 8, tzinfo=UTC)) is None
    morning = compose(
        slot=Slot("morgen", time(10)), now=MONDAY, today=[], tomorrow=[], digest=None, shop=line
    )
    evening = compose(
        slot=Slot("abend", time(18, 30)), now=MONDAY, today=[], tomorrow=[], digest=None, shop=line
    )
    assert (
        line in morning.spoken and "## Shop — noch zu tun" in morning.markdown and line not in evening.spoken
    )


def test_the_tools_run_through_the_kernel(tmp_path: Path) -> None:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="blk",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip

    shop_tools.register_blockers(kernel.registry, store(tmp_path))
    ctx = ExecContext(actor="noah", correlation_id=uuid.uuid4().hex, live=True)
    ctx.add_provenance("noah")
    assert kernel.executor.execute("shopify.blocker_done", {"blocker": "rechtstexte"}, ctx).ok
    out = kernel.executor.execute("shopify.blockers", {}, ctx)
    assert out.ok and "Rechtstexte" not in str(out.result) and "Gewerbe" in str(out.result)


@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        ("Shop-Blocker erledigt: Gewerbe", "shopify.blocker_done", {"blocker": "gewerbe"}),
        ("Blocker erledigt payments", "shopify.blocker_done", {"blocker": "payments"}),
        ("Shop-Blocker wieder offen: rechtstexte", "shopify.blocker_reopen", {"blocker": "rechtstexte"}),
        ("Was fehlt noch im Shop?", "shopify.blockers", {}),
    ],
)
def test_reflex(sentence: str, tool: str, args: dict[str, Any]) -> None:
    hit = match(sentence, {})  # the whole reflex chain, as voice and Telegram use it
    assert isinstance(hit, tuple) and hit[0].tool == tool and hit[0].args == args


def test_a_broken_list_is_said_on_monday(tmp_path: Path) -> None:
    """Codex round 1: a broken list never silences the reminder."""

    class Desk:
        blockers = store(tmp_path, "blockers: kaputt\n")

    line = _shop_line(ToolEnv(policy=None, killswitch=None, data_dir=tmp_path, shop=Desk()), MONDAY)
    assert line and "kaputt" in line
