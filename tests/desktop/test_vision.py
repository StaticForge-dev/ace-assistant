"""M2b vision: a screenshot is `sensitive`, so only the Claude subscription may ever see it (PLAN §7)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from ace_desktop.vision import Vision, VisionError, message, parse_json, result_text


class Route:
    def __init__(self, provider: str) -> None:
        self.provider = provider


class Router:
    def __init__(self, provider: str = "claude_cli") -> None:
        self.provider = provider
        self.asked: list[tuple[str, str]] = []

    def route(self, stage: str, data_class: str) -> Route:
        self.asked.append((stage, data_class))
        if self.provider == "boom":
            raise RuntimeError("kein Anbieter frei")
        return Route(self.provider)


def stream(*events: dict[str, Any]) -> str:
    return "\n".join(json.dumps(e) for e in events)


def vision(router: Any = None, answer: str = '{"aktion": "fertig"}') -> Vision:
    return Vision(
        router=router,
        runner=lambda _payload, _timeout: stream(
            {"type": "assistant", "message": {"content": []}},
            {"type": "result", "is_error": False, "result": answer},
        ),
    )


# --- the picture goes nowhere else ----------------------------------------------------------------


def test_only_the_claude_subscription_may_see_the_screen() -> None:
    router = Router("groq_free")
    with pytest.raises(VisionError, match="nur an das Claude-Abo"):
        vision(router).ask(b"png", "was ist das?")
    assert router.asked == [("subscription_worker", "sensitive")]  # asked AS sensitive, never as public


def test_no_provider_at_all_means_no_picture() -> None:
    with pytest.raises(VisionError, match="Kein erlaubtes Modell"):
        vision(Router("boom")).ask(b"png", "was ist das?")


def test_with_the_subscription_the_answer_comes_back_parsed() -> None:
    answer = vision(Router("claude_cli"), '{"aktion": "klick", "was": "Speichern"}').ask(b"png", "frage")
    assert answer.data == {"aktion": "klick", "was": "Speichern"} and answer.duration_s >= 0


# --- what the CLI gets and gives back ---------------------------------------------------------------


def test_the_picture_is_sent_before_the_question() -> None:
    payload = json.loads(message(b"\x89PNG-bytes", "Worauf soll ich klicken?"))
    content = payload["message"]["content"]
    assert [c["type"] for c in content] == ["image", "text"]
    assert content[0]["source"]["media_type"] == "image/png"
    assert content[1]["text"] == "Worauf soll ich klicken?"


def test_the_result_event_is_what_counts() -> None:
    out = stream(
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "denke …"}]}},
        {"type": "result", "is_error": False, "result": '{"x": 1}'},
    )
    assert result_text(out) == '{"x": 1}'


def test_an_error_from_the_cli_is_raised_not_returned() -> None:
    with pytest.raises(VisionError, match="Claude meldet einen Fehler"):
        result_text(stream({"type": "result", "is_error": True, "result": "usage limit reached"}))
    with pytest.raises(VisionError, match="kein Ergebnis"):
        result_text("kaputte Ausgabe ohne JSON")


def test_json_is_read_out_of_prose_but_nothing_is_guessed() -> None:
    assert parse_json('Klar! {"index": 2} — das passt.') == {"index": 2}
    for bad in ("gar kein JSON", '{"index": ', "[1, 2, 3]"):
        with pytest.raises(VisionError):
            parse_json(bad)


from types import SimpleNamespace  # noqa: E402

from ace_desktop import vision as vision_mod  # noqa: E402
from ace_desktop.vision import ApiVision, at_usage_limit  # noqa: E402

LIMIT_TEXT = "You've hit your 5-hour limit · resets 8:10pm (Europe/Berlin)"


def png(width: int = 1400, height: int = 788) -> bytes:
    """Just the PNG signature + IHDR — all the fallback reads before it sends."""
    ihdr = width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes([8, 2, 0, 0, 0])
    return b"\x89PNG\r\n\x1a\n" + len(ihdr).to_bytes(4, "big") + b"IHDR" + ihdr + b"\0\0\0\0"


class Spend:
    def __init__(self, room: bool = True) -> None:
        self.room = room
        self.booked: list[tuple[float, float]] = []
        self.bounds: list[int] = []
        self.ledger_ok = True
        self.price = 0.05
        self.on_reserve: Any = None

    def worst(self, provider: str, tokens_in: int, tokens_out: int) -> float:
        assert provider == "anthropic_api_desktop"
        self.bounds.append(tokens_in)
        return self.price

    def reserve(self, provider: str, usd: float) -> str | None:
        if self.on_reserve is not None:
            self.on_reserve()
        return "2026-11" if self.room else None

    def cost(self, provider: str, model: str, tokens_in: int, tokens_out: int) -> float:
        return 0.004

    def settle(self, provider: str, worst: float, actual: float, month: str) -> bool:
        self.booked.append((worst, actual))
        return self.ledger_ok


class Api:
    def __init__(self, text: str = '{"aktion": "fertig", "antwort": "Eine Sonnenbrille."}') -> None:
        self.calls: list[dict[str, Any]] = []
        self.text = text
        self.messages = self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=self.text)],
            usage=SimpleNamespace(input_tokens=2600, output_tokens=40),
            model="claude-sonnet-5-5",
            stop_reason="end_turn",
        )


class Allow:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    def allowed(self, provider: str, data_class: str) -> bool:
        return self.ok and (provider, data_class) == ("anthropic_api_desktop", "sensitive")


def _limited() -> Vision:
    return Vision(
        router=Router(),
        runner=lambda _p, _t: stream({"type": "result", "is_error": True, "result": LIMIT_TEXT}),
    )


@pytest.fixture
def fallback(monkeypatch: pytest.MonkeyPatch) -> Any:
    api, spend = Api(), Spend()
    made = ApiVision(
        key={"ACE_SERVER_ANTHROPIC_KEY": "k"}.get, spend=spend, router=Allow(), private=lambda: False,
        client=lambda _key: api,
    )  # fmt: skip
    monkeypatch.setattr(vision_mod, "API_FALLBACK", made)
    monkeypatch.setattr(vision_mod, "_abo_paused", lambda: False)
    return SimpleNamespace(api=api, spend=spend, made=made)


def test_the_limit_texts_are_recognised_and_nothing_else() -> None:
    for text in (
        LIMIT_TEXT,
        "Claude meldet: Nutzungslimit.",
        "Claude-Limit — weiter um 20:10",
        "weekly limit",
    ):
        assert at_usage_limit(text), text
    for text in ("Claude hat das Bild nicht in 90 s beurteilt.", "Die claude-CLI brach ab (Code 1).", ""):
        assert not at_usage_limit(text), text


def test_a_used_up_subscription_lets_the_api_see_the_picture_under_the_cap(fallback: Any) -> None:
    """Live 23.11.: „Siehst du meinen Bildschirm?“ → „Ich sehe gerade nichts: … 5-hour limit“."""
    answer = _limited().ask(png(), "Was siehst du?")
    assert answer.data["antwort"] == "Eine Sonnenbrille."
    (call,) = fallback.api.calls
    assert call["model"] == "claude-sonnet-5-5"
    assert call["messages"][0]["content"][0]["type"] == "image"  # the picture, then the question
    assert fallback.spend.booked == [(0.05, 0.004)]  # reserved first, settled to the real cost


def test_without_a_limit_the_api_is_never_asked(fallback: Any) -> None:
    assert vision(Router()).ask(png(), "?").data == {"aktion": "fertig"}
    broken = Vision(router=Router(), runner=lambda _p, _t: stream({"type": "result", "is_error": True,
                                                                     "result": "Timeout"}))  # fmt: skip
    with pytest.raises(VisionError, match="Timeout"):
        broken.ask(png(), "?")
    assert fallback.api.calls == []


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"private": lambda: True}, "Privat-Modus"),
        ({"router": Allow(False)}, "nicht freigegeben"),
        ({"key": lambda _n: None}, "Schlüssel fehlt"),
        ({"spend": Spend(room=False)}, "Budget"),
    ],
)
def test_privat_modus_permission_key_and_cap_stop_the_fallback(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], says: str
) -> None:
    api = Api()
    args: dict[str, Any] = {
        "key": {"ACE_SERVER_ANTHROPIC_KEY": "k"}.get, "spend": Spend(), "router": Allow(),
        "private": lambda: False, "client": lambda _k: api,
    }  # fmt: skip
    monkeypatch.setattr(vision_mod, "API_FALLBACK", ApiVision(**(args | change)))
    monkeypatch.setattr(vision_mod, "_abo_paused", lambda: False)
    with pytest.raises(VisionError, match=says):
        _limited().ask(png(), "?")
    assert api.calls == []


def test_a_known_limit_skips_the_cli_entirely(fallback: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vision_mod, "_abo_paused", lambda: True)

    def no_cli(_p: str, _t: float) -> str:
        raise AssertionError("the CLI must not start during a known limit")

    assert Vision(router=Router(), runner=no_cli).ask(png(), "?").data["aktion"] == "fertig"


def test_without_the_voice_server_there_is_no_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vision_mod, "API_FALLBACK", None)
    with pytest.raises(VisionError, match="5-hour limit"):
        _limited().ask(png(), "?")


def test_the_reservation_is_a_bound_not_a_guess(fallback: Any) -> None:
    """Codex r1: the picture is bounded by its own size, the prompt by its bytes — too big is refused."""
    prompt = "Was siehst du?"
    _limited().ask(png(1400, 788), prompt)
    assert fallback.spend.bounds == [-(-(1400 * 788) // 750) + len(prompt.encode()) + 500]
    for bad, says in ((png(3000, 2000), "zu groß"), (b"GIF89a....", "Kein PNG")):
        with pytest.raises(VisionError, match=says):
            fallback.made.ask_text(bad, prompt)
    with pytest.raises(VisionError, match="zu lang"):
        fallback.made.ask_text(png(), "x" * 20_001)
    assert len(fallback.api.calls) == 1


def test_an_incomplete_bill_keeps_the_reservation_and_latches(fallback: Any) -> None:
    """Codex r1: a usage without the output count is no bill — nothing is settled, the fallback stops,
    and the health check says so."""
    from ace_desktop import health

    def partial(**kwargs: Any) -> Any:
        fallback.api.calls.append(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text='{"aktion": "fertig"}')],
            usage=SimpleNamespace(input_tokens=2600, output_tokens=None),
            model="claude-sonnet-5-5",
            stop_reason="end_turn",
        )

    fallback.api.create = partial
    assert _limited().ask(png(), "?").data == {"aktion": "fertig"}
    assert fallback.spend.booked == [] and fallback.made.unbilled
    assert "Neustart" in (health.vision_unbilled() or "")
    with pytest.raises(VisionError, match="ohne Rechnung"):
        _limited().ask(png(), "?")
    assert len(fallback.api.calls) == 1


def test_privat_modus_switched_on_while_waiting_stops_the_picture(fallback: Any) -> None:
    """Codex r1: the permissions are read inside the lock, right before the call."""
    import threading
    import time

    switched = {"on": False}
    fallback.made._private = lambda: switched["on"]
    errors: list[str] = []

    def waiting() -> None:
        try:
            _limited().ask(png(), "?")
        except VisionError as exc:
            errors.append(str(exc))

    fallback.made._one.acquire()  # another picture is on its way …
    worker = threading.Thread(target=waiting)
    worker.start()
    time.sleep(0.2)  # … this one already waits for the lock …
    switched["on"] = True
    fallback.made._one.release()
    worker.join(5)
    assert errors and "Privat-Modus" in errors[0]
    assert fallback.api.calls == []


def test_a_zero_price_a_failed_booking_and_privat_modus_during_the_reservation(fallback: Any) -> None:
    """Codex r2: 0 $ reserves nothing → refused; Privat-Modus switched on while the reservation is booked →
    the picture stays here and the reservation is released; a booking the ledger refused → latch."""
    fallback.spend.price = 0.0
    with pytest.raises(VisionError, match="Preis"):
        _limited().ask(png(), "?")
    fallback.spend.price = 0.05
    private = {"on": False}
    fallback.made._private = lambda: private["on"]
    fallback.spend.on_reserve = lambda: private.update(on=True)
    with pytest.raises(VisionError, match="Privat-Modus"):
        _limited().ask(png(), "?")
    assert fallback.api.calls == [] and fallback.spend.booked == [(0.05, 0.0)]
    private["on"], fallback.spend.on_reserve, fallback.spend.ledger_ok = False, None, False
    assert _limited().ask(png(), "?").data["aktion"] == "fertig"
    assert fallback.made.unbilled  # the ledger did not take the bill: no further picture


def test_a_revoked_permission_during_the_reservation_and_a_refused_release(fallback: Any) -> None:
    """Codex r3: providers.yaml permission read again right before the call; a release the ledger refused
    keeps the latch (the health check tells Noah)."""
    router = Allow()
    fallback.made._router = router
    fallback.spend.on_reserve = lambda: setattr(router, "ok", False)
    fallback.spend.ledger_ok = False
    with pytest.raises(VisionError, match="nicht freigegeben"):
        _limited().ask(png(), "?")
    assert fallback.api.calls == [] and fallback.spend.booked == [(0.05, 0.0)]
    assert fallback.made.unbilled


def test_a_ledger_that_crashes_on_the_release_keeps_the_latch(fallback: Any) -> None:
    """Codex r4: latched from the reservation on; a settle that raises never clears it."""

    def boom(*_a: Any) -> bool:
        raise OSError("Platte voll")

    fallback.spend.settle = boom
    fallback.made._private = lambda: True
    fallback.spend.on_reserve = None
    fallback.made._refusal = lambda: None  # passes inside the lock …
    calls = {"n": 0}

    def later() -> str | None:  # … and refuses right before the send
        calls["n"] += 1
        return None if calls["n"] == 1 else "Claude-Abo im Limit, und im Privat-Modus schicke ich kein Bild."

    fallback.made._refusal = later
    with pytest.raises(VisionError, match="Privat-Modus"):
        _limited().ask(png(), "?")
    assert fallback.api.calls == [] and fallback.made.unbilled


def test_codex_15_03_with_noah_s_real_config_a_used_up_subscription_never_reaches_the_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Noah 24.11. „nur mein Abo“: with the REAL config/providers.yaml (``anthropic_api_desktop`` hosts: [])
    the picture never goes to the paid API, even at the subscription's limit — Ace says so instead."""
    from datetime import UTC, datetime
    from pathlib import Path

    from ace_kernel.config import load_models, load_providers
    from ace_kernel.router import Router as RealRouter

    config = Path(__file__).resolve().parents[2] / "config"
    real = RealRouter(
        load_providers(config / "providers.yaml"),
        load_models(config / "models.yaml"),
        host="desktop",
        clock=lambda: datetime(2026, 11, 27, 12, tzinfo=UTC),
    )
    api, spend = Api(), Spend()
    made = ApiVision(
        key={"ACE_SERVER_ANTHROPIC_KEY": "k"}.get, spend=spend, router=real, private=lambda: False,
        client=lambda _key: api,
    )  # fmt: skip
    monkeypatch.setattr(vision_mod, "API_FALLBACK", made)
    monkeypatch.setattr(vision_mod, "_abo_paused", lambda: False)
    with pytest.raises(VisionError):
        _limited().ask(png(), "Was siehst du?")
    assert api.calls == [] and spend.booked == []
