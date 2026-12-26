"""Router: providers.yaml is fail-closed and `sensitive` never reaches a free model (PLAN §7, ADR 0002)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from ace_kernel.config import load_models, load_providers
from ace_kernel.router import DeferToDesktop, NoProviderError, Router
from api_on_config import api_on_config

from .conftest import CONFIG

PROVIDERS = load_providers(CONFIG / "providers.yaml")
STAGES = load_models(CONFIG / "models.yaml")
API_ON = api_on_config()
SAFE_FOR_SENSITIVE = {"subscription_cli", "local"}


def _router(host: str, when: datetime | None = None) -> Router:
    moment = when or datetime(2026, 9, 14, 12, tzinfo=UTC)
    return Router(PROVIDERS, STAGES, host=host, clock=lambda: moment)


def test_config_is_clean() -> None:
    assert PROVIDERS.problems == ()


def test_noah_24_11_the_pc_brain_uses_only_the_subscription() -> None:
    """„er soll einfach nur mein Abo nutzen“ — the paid API is cleared nowhere on the PC any more."""
    router = _router("desktop")
    assert router.route("voice_brain", "personal").provider == "claude_cli"
    assert router.route("voice_brain_complex", "personal").provider == "claude_cli"
    assert router.route("voice_brain", "sensitive").provider == "claude_cli"
    assert not router.allowed("anthropic_api_desktop", "personal")


def _api_router(host: str) -> Router:
    moment = datetime(2026, 9, 14, 12, tzinfo=UTC)
    return Router(load_providers(API_ON / "providers.yaml"), load_models(API_ON / "models.yaml"), host=host,
                  clock=lambda: moment)  # fmt: skip


def test_personal_voice_uses_claude_api_then_groq() -> None:
    router = _api_router("desktop")
    assert router.route("voice_brain", "personal").provider == "anthropic_api_desktop"
    no_claude = router.route("voice_brain", "personal", available=lambda p: p != "anthropic_api_desktop")
    assert no_claude.provider == "groq"
    complex_route = router.route("voice_brain_complex", "personal")
    assert (complex_route.provider, complex_route.model) == ("anthropic_api_desktop", "claude-opus-5-5")


def test_the_pc_claude_api_may_read_business_windows_but_never_runs_on_the_core() -> None:
    assert _api_router("desktop").route("voice_brain", "sensitive").provider == "anthropic_api_desktop"
    assert _api_router("core").route("voice_brain", "personal").provider != "anthropic_api_desktop"


def test_sensitive_on_desktop_never_reaches_a_free_model_and_workers_keep_the_subscription() -> None:
    assert _router("desktop").route("subscription_worker", "sensitive").provider == "claude_cli"
    assert _router("desktop").route("voice_brain", "sensitive", available=lambda p: p.startswith(
        ("groq", "gemini", "cerebras", "claude_cli"))).provider == "claude_cli"  # fmt: skip


def test_private_mode_uses_local_stt_and_subscription_brain() -> None:
    router = _router("desktop")
    assert router.route("voice_brain", "personal", private_mode=True).provider == "claude_cli"
    assert router.route("stt", "personal", private_mode=True).provider == "local_whisper"


def test_the_public_worker_is_free_and_never_sensitive() -> None:
    assert _router("desktop").route("public_worker", "personal").provider == "groq"
    assert _router("core").route("public_worker", "public").provider == "groq"
    with pytest.raises(NoProviderError):  # the public worker has no provider for sensitive content
        _router("desktop").route("public_worker", "sensitive")


@pytest.mark.parametrize("host", ["desktop", "core"])
@pytest.mark.parametrize("stage", sorted(STAGES))
def test_sensitive_never_reaches_a_free_model(host: str, stage: str) -> None:
    try:
        route = _router(host).route(stage, "sensitive")
    except (DeferToDesktop, NoProviderError):
        return
    assert (
        PROVIDERS.entries[route.provider].kind in SAFE_FOR_SENSITIVE
        or route.provider == "anthropic_api_desktop"
        or (route.provider, host, stage) == ("elevenlabs_tts", "desktop", "tts")  # only the PC's voice
    )


def test_sensitive_on_the_core_is_deferred_to_the_desktop() -> None:
    with pytest.raises(DeferToDesktop):
        _router("core").route("subscription_worker", "sensitive")
    with pytest.raises(DeferToDesktop):
        _router("core").route("voice_brain", "personal", private_mode=True)


def test_expired_review_blocks_the_provider() -> None:
    with pytest.raises(NoProviderError):
        _router("desktop", datetime(2028, 1, 1, tzinfo=UTC)).route("voice_brain", "personal")


def test_missing_providers_file_blocks_everything(tmp_path: Path) -> None:
    empty = load_providers(tmp_path / "missing.yaml")
    assert empty.entries == {} and empty.problems
    with pytest.raises(NoProviderError):
        Router(empty, STAGES, host="desktop").route("stt", "public")


def test_malformed_entry_is_dropped(tmp_path: Path) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(
        "providers:\n  groq:\n    kind: free_api\n    hosts: [desktop]\n    allowed_data_classes: [public]\n",
        "utf-8",
    )
    config = load_providers(path)
    assert "groq" not in config.entries and config.problems


def test_a_claude_limit_falls_over_to_codex_and_never_to_a_free_model() -> None:
    """PLAN §17 failure mode "Claude-Limit (→ Codex)": with Claude marked unavailable (usage limit), the
    subscription worker routes to Codex; with both out, it fails closed instead of reaching a free model.
    (Mail, Brain-Keeper and studio deliberately do NOT fall over — see ENTSCHEIDUNGEN.)"""
    router = _router("desktop")
    limited = router.route("subscription_worker", "sensitive", available=lambda p: p != "claude_cli")
    assert limited.provider == "codex_cli"
    with pytest.raises(NoProviderError):
        router.route(
            "subscription_worker", "sensitive", available=lambda p: p not in ("claude_cli", "codex_cli")
        )
