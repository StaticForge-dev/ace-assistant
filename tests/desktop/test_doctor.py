"""`ace doctor` names missing keys, enforces the subscription rule and never leaks secrets (M0)."""

from __future__ import annotations

import io
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_desktop import doctor, keys
from ace_desktop.connectors import probe

ALL_KEY_NAMES = {name for service in keys.SERVICES if not service.off for name in service.keys}


@pytest.fixture
def no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ALL_KEY_NAMES | set(doctor._BILLING_KEYS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(keys, "_dotenv", dict)
    monkeypatch.setattr(keys, "_keyring_get", lambda name: None)


@pytest.fixture(autouse=True)
def fresh_secret_cache() -> None:
    keys.invalidate_cache()  # every test sets its own secrets; never see a previous test's values


def test_only_credential_manager_answers_are_cached(
    no_secrets: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups: list[str] = []

    def ring(name: str) -> str | None:
        lookups.append(name)
        return "ring-secret-value-1" if name == "SHOPIFY_ADMIN_TOKEN" else None

    monkeypatch.setattr(keys, "_keyring_get", ring)
    assert "ring-secret-value-1" in keys.secret_values()
    count = len(lookups)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-env-value-123")  # env is read fresh — no invalidation needed
    assert "gsk-env-value-123" in keys.secret_values() and len(lookups) == count


def test_a_key_stored_by_ace_is_masked_at_once(no_secrets: None, monkeypatch: pytest.MonkeyPatch) -> None:
    ring: dict[str, str] = {}
    monkeypatch.setattr(keys, "_keyring_get", ring.get)
    monkeypatch.setattr(keys, "_keyring_set", ring.__setitem__)
    keys.secret_values()  # cache filled while the key did not exist yet
    keys.store("TELEGRAM_BOT_TOKEN", "stored-right-now-777")
    assert "stored-right-now-777" not in keys.redact("leak stored-right-now-777 here")


def test_every_missing_key_is_named(no_secrets: None) -> None:
    found = doctor.check_services()
    hints = " ".join(f.hint for f in found)
    assert all(f.status == doctor.WARN for f in found)
    for name in ALL_KEY_NAMES:
        assert name in hints
    assert all("nicht verbunden" in f.text for f in found)


def test_missing_keys_do_not_fail_the_doctor(no_secrets: None) -> None:
    assert doctor.exit_code(doctor.check_services()) == 0


def test_present_key_is_reported_without_its_value(no_secrets: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk-super-secret-value")
    found = doctor.check_services()
    rendered = doctor.render(found)
    assert any(f.status == doctor.OK and "Groq" in f.text for f in found)
    assert "gsk-super-secret-value" not in rendered


def test_keyring_is_consulted(no_secrets: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keys, "_keyring_get", lambda name: "x" if name == "TELEGRAM_BOT_TOKEN" else None)
    telegram = next(s for s in keys.SERVICES if s.id == "telegram")
    assert keys.missing(telegram) == []


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_billing_key_breaks_the_subscription_rule(
    no_secrets: None, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "sk-should-not-be-here")
    found = doctor.check_subscription_rule()
    assert [f.status for f in found] == [doctor.BAD]
    assert "sk-should-not-be-here" not in doctor.render(found)


def test_subscription_rule_ok_without_billing_keys(no_secrets: None) -> None:
    assert [f.status for f in doctor.check_subscription_rule()] == [doctor.OK]


@pytest.mark.parametrize(("problem", "status"), [("Claude ist abgemeldet …", doctor.BAD), (None, doctor.OK)])
def test_logged_out_claude_cli_is_a_red_line(
    monkeypatch: pytest.MonkeyPatch, problem: str | None, status: str
) -> None:
    from ace_desktop import health

    monkeypatch.setattr(health, "claude_login", lambda **k: problem)
    monkeypatch.setattr(doctor, "claude_path", lambda: "claude")
    found = doctor.check_claude_login()
    assert [f.status for f in found] == [status]
    assert doctor.exit_code(found) == (1 if problem else 0)


def test_missing_claude_cli_is_named_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "claude_path", lambda: None)
    assert doctor.check_claude_login() == []


def test_env_example_lists_every_key(repo_root: Path) -> None:
    text = (repo_root / "env.example.txt").read_text("utf-8")
    assigned = {
        line.split("=", 1)[0] for line in text.splitlines() if "=" in line and not line.startswith("#")
    }
    assert ALL_KEY_NAMES <= assigned
    assert not assigned & set(doctor._BILLING_KEYS)


def _manifest(tmp_path: Path, generated_at: datetime, entries: list[dict]) -> Path:
    path = tmp_path / "connector_manifest.json"
    stamp = generated_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    path.write_text(json.dumps({"generated_at": stamp, "entries": entries, "not_probed": []}), "utf-8")
    return path


def test_connectors_without_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "load_manifest", lambda path=None: None)
    assert [f.status for f in doctor.check_connectors()] == [doctor.WARN]


def test_connectors_failed_and_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 9, 13, 12, tzinfo=UTC)
    entries = [
        {"connector": "Shopify", "ok": True, "error": None},
        {"connector": "Google Drive", "ok": False, "error": "insufficient_scope"},
    ]
    path = _manifest(tmp_path, now - timedelta(hours=30), entries)
    monkeypatch.setattr(probe, "load_manifest", lambda p=None: json.loads(path.read_text("utf-8")))
    texts = [(f.status, f.text) for f in doctor.check_connectors(now)]
    assert (doctor.WARN, "Prüfung ist 30 h alt") in texts
    assert (doctor.OK, "aktiv: Shopify") in texts
    assert (doctor.WARN, "Google Drive: deaktiviert (insufficient_scope)") in texts


def test_broken_check_is_reported_not_raised() -> None:
    def check_boom() -> list[doctor.Finding]:
        raise RuntimeError("kaputt")

    found = doctor.collect([check_boom])
    assert found[0].status == doctor.BAD and found[0].area == "boom"


def test_json_output_is_machine_readable(no_secrets: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "FAST_CHECKS", (doctor.check_services,))
    out = io.StringIO()
    assert doctor.run(as_json=True, out=out) == 0
    assert {item["area"] for item in json.loads(out.getvalue())} == {"Dienste"}


def test_parse_mcp_list() -> None:
    sample = (
        "Checking MCP server health…\n\n"
        "claude.ai Shopify: https://setup.shopify.com/mcp - √ Connected\n"
        "claude.ai Adobe for creativity: https://adobe-creativity.adobe.io/mcp - ! Needs authentication\n"
        "claude.ai gemini: https://gemini.google.com - × Failed to connect — HTTP 404: Error POSTing\n"
        "omniroute: cmd /c omniroute --mcp - √ Connected\n"
    )
    assert doctor.parse_mcp_list(sample) == [
        ("claude.ai Shopify", "ok"),
        ("claude.ai Adobe for creativity", "login"),
        ("claude.ai gemini", "broken"),
        ("omniroute", "ok"),
    ]


def test_core_only_key_is_only_staged_on_the_pc(no_secrets: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:" + "x" * 35)
    telegram = next(f for f in doctor.check_services() if f.text.startswith("Telegram"))
    assert telegram.status == doctor.OK
    assert "vorgemerkt" in telegram.text and "M5" in telegram.hint


def test_unreadable_mcp_list_is_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda exe: "claude")
    monkeypatch.setattr(doctor, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "boom"))
    assert [f.status for f in doctor.check_mcp_list()] == [doctor.WARN]


def test_dev_setup_detects_inactive_git_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "\n", ""))
    assert [f.status for f in doctor.check_dev_setup()] == [doctor.WARN]


def test_redact_masks_known_values_and_token_shapes(
    no_secrets: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "plain-looking-secret-42")
    text = keys.redact(
        "a plain-looking-secret-42 b gsk_abcdefghijklmnopqrstu c Bearer abc.def.ghi123 "
        "d 123456789:AAH" + "x" * 32
    )
    for leaked in ("plain-looking", "gsk_", "abc.def", "AAH"):
        assert leaked not in text


def test_a_switched_off_service_is_not_listed(no_secrets: None) -> None:
    """Noah 6.12.: Gemini and the paid Claude API are off — no „fehlt“, no „in .env eintragen“."""
    text = doctor.render(doctor.check_services())
    assert "GEMINI_API_KEY" not in text and "ACE_SERVER_ANTHROPIC_KEY" not in text
