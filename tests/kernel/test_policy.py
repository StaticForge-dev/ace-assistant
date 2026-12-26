"""Policy kernel: most specific rule wins, checks only ever tighten, taint is sticky (PLAN §12)."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_kernel.config import load_policy
from ace_kernel.policy import Policy
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

from .conftest import CONFIG, REPO


@pytest.fixture
def policy(tmp_path: Path) -> Policy:
    return Policy(load_policy(CONFIG / "policy.yaml"), home=tmp_path, repo_root=REPO)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("desktop.anything", ("auto", "desktop.*")),
        ("payment.payout", ("blocked", "payment.payout")),
        ("payment.purchase", ("ask", "payment.purchase")),
        ("mail.send_binding_offer", ("ask", "mail.send_binding_offer")),
        ("trading.live", ("ask", "trading.live")),
        ("connector.purchase", ("blocked", "connector.purchase")),
        ("unknown.operation", ("ask", "default")),
    ],
)
def test_most_specific_rule_wins(policy: Policy, key: str, expected: tuple[str, str]) -> None:
    assert policy.rule_for(key) == expected


def _tool(risk: object) -> ToolRegistry:
    registry = ToolRegistry()

    def check(args: dict) -> str | None:
        if risk == "raise":
            raise RuntimeError("kaputt")
        return risk  # type: ignore[return-value]

    @registry.tool(domain="credentials", operation="enter_password", mutating=True, risk_for=check)
    def enter(value: str) -> str:
        return value

    @registry.tool(domain="files", operation="write", mutating=True, risk_for=check)
    def write(value: str) -> str:
        return value

    return registry


@pytest.mark.parametrize(
    ("risk", "blocked_tool", "auto_tool"),
    [
        ("auto", "blocked", "auto"),
        ("ask", "blocked", "ask"),
        ("raise", "blocked", "blocked"),  # Codex 20.01: a broken check blocks, never only asks
        ("yolo", "blocked", "ask"),
    ],
)
def test_tool_checks_can_only_tighten(
    policy: Policy, risk: object, blocked_tool: str, auto_tool: str
) -> None:
    registry = _tool(risk)
    ctx = ExecContext()
    assert policy.decide(registry.get("credentials.enter"), {"value": "x"}, ctx).decision == blocked_tool
    assert policy.decide(registry.get("files.write"), {"value": "x"}, ctx).decision == auto_tool


def test_unknown_tool_is_blocked(policy: Policy) -> None:
    assert policy.decide(None, {}, ExecContext()).decision == "blocked"


def test_taint_is_sticky_and_only_noah_clears_it(policy: Policy) -> None:
    sources = policy.config.taint_sources
    ctx = ExecContext()
    ctx.add_provenance("noah")
    assert not ctx.is_tainted(sources)
    ctx.add_provenance("mail", ref="imap://inbox/42")
    ctx.add_provenance("noah")
    assert ctx.is_tainted(sources)
    with pytest.raises(PermissionError):
        ctx.clear_taint("mail-agent")
    ctx.clear_taint("noah")
    assert not ctx.is_tainted(sources)
    ctx.add_provenance("web")
    assert ctx.is_tainted(sources)


def test_all_protected_config_files_are_listed(policy: Policy) -> None:
    for name in ("policy.yaml", "budget.yaml", "connectors.yaml", "connector_prices.yaml", "providers.yaml"):
        assert policy.is_protected(str(CONFIG / name))
    # since plan-audit 3.23 the whole checkout: apps.yaml/paths.yaml steer guards and folders, data/link.json
    # holds the core's signing key — Ace's file tools write none of it
    for inside in ("config/paths.yaml", "config/apps.yaml", "apps/desktop/src/x.py", "data/link.json"):
        assert policy.is_protected(str(CONFIG.parent / inside)), inside
    assert not policy.is_protected(str(Path.home() / "Documents" / "notiz.txt"))


def test_home_relative_protected_paths(policy: Policy, tmp_path: Path) -> None:
    assert policy.is_protected(str(tmp_path / ".ssh" / "id_ed25519"))
    assert not policy.is_protected(str(tmp_path / ".sshx"))


def _bound_tools(binding: object) -> ToolRegistry:
    registry = ToolRegistry()

    def bound(args: dict, ctx: ExecContext) -> bool:
        if binding == "raise":
            raise RuntimeError("kaputt")
        return binding  # type: ignore[return-value]

    @registry.tool(domain="mail", operation="reply", mutating=True, taint_binding=bound)
    def reply(inbound_id: str, body: str) -> str:
        return body

    @registry.tool(domain="files", operation="write", mutating=True, taint_binding=bound)
    def write(value: str) -> str:
        return value

    return registry


@pytest.mark.parametrize(
    ("binding", "expected"), [(True, "auto"), (False, "ask"), ("raise", "ask"), (1, "ask")]
)
def test_taint_binding_needs_both_policy_opt_in_and_tool_check(
    policy: Policy, binding: object, expected: str
) -> None:
    """PLAN §17 "Ace antwortet selbst": only mail.reply is opted in (policy.yaml), and only when its own check
    says the call answers exactly the tainting mail. Any other tool keeps the taint rule even with a check."""
    registry = _bound_tools(binding)
    ctx = ExecContext(actor="system", live=False)
    ctx.add_provenance("mail", ref="m1")
    assert "mail.reply" in policy.config.taint_bound_tools
    assert (
        policy.decide(registry.get("mail.reply"), {"inbound_id": "m1", "body": "x"}, ctx).decision == expected
    )
    assert policy.decide(registry.get("files.write"), {"value": "x"}, ctx).decision == "ask"


def test_named_rule_from_tool_check(policy: Policy) -> None:
    """``rule:<key>`` = that rule's decision and reason; a key without an exact rule falls back to default
    (ask), never to a wildcard."""
    registry = ToolRegistry()
    answers = iter(["rule:mail.send_binding_offer", "rule:mail.nonexistent", "rule:payment.payout"])

    @registry.tool(domain="mail", operation="reply", mutating=True, risk_for=lambda args: next(answers))
    def reply(body: str) -> str:
        return body

    spec = registry.get("mail.reply")
    first = policy.decide(spec, {"body": "x"}, ExecContext())
    assert (first.decision, first.reason) == ("ask", "Mail mit verbindlichem Preis oder Angebot")
    assert policy.decide(spec, {"body": "x"}, ExecContext()).decision == "ask"
    assert policy.decide(spec, {"body": "x"}, ExecContext()).decision == "blocked"


def test_ask_with_the_tool_s_own_reason_never_loosens(policy: Policy) -> None:
    """M9c price question: ``ask:<reason>`` always asks with that reason on the card — an ``auto`` rule cannot
    make it free, and a blocked rule stays blocked."""
    registry = ToolRegistry()

    @registry.tool(
        domain="studio", operation="priced", mutating=True, risk_for=lambda a: "ask:kostet 30 Credits"
    )
    def priced() -> str:
        return "x"

    spec = registry.get("studio.priced")
    assert spec is not None
    policy.config.rules["studio.priced"] = "auto"
    verdict = policy.decide(spec, {}, ExecContext())
    assert (verdict.decision, verdict.reason) == ("ask", "kostet 30 Credits")
    policy.config.rules["studio.priced"] = "blocked"
    assert policy.decide(spec, {}, ExecContext()).decision == "blocked"


def test_mail_config_is_protected(policy: Policy) -> None:
    assert policy.is_protected(str(CONFIG / "mail.yaml"))
