"""Vision worker (M2b, PLAN §7 "Abo-Worker: … Vision", §10): what is on this picture?

A screenshot of Noah's screen is ``sensitive`` data — it can show mail, shop or trading content. So
it only ever goes to the subscription worker (``claude`` CLI on the PC, ADR 0002/G2), never to a free
model and never to the VPS. The router decides that; this module refuses if it says no.

The CLI is called one-shot (no session, no tools, no MCP servers) with the image as a base64 block in
stream-json input — measured on Noah's PC 2026-09-22: ~5 s for a small picture, ~1.7 s to the first
token. The answer must be JSON; anything else is a failure, never a guess.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Any

from loguru import logger

from .limits import claude_path

MODEL = "sonnet"  # haiku misplaces UI elements; vision is the fallback path anyway
TIMEOUT_S = 90.0
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


class VisionError(RuntimeError):
    """Message is German and goes to Noah as is."""


@dataclass(frozen=True)
class Answer:
    data: dict[str, Any]
    raw: str
    duration_s: float


def _argv(executable: str, model: str) -> list[str]:
    return [
        executable, "-p",
        "--model", model,
        "--setting-sources", "",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--tools", "",
        "--no-session-persistence",
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    ]  # fmt: skip


def message(image_png: bytes, prompt: str) -> str:
    """One stream-json user turn: the picture first, then the question (that order reads better for
    the model, and it is what the API examples do)."""
    return json.dumps(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": base64.b64encode(image_png).decode("ascii"),
                        },
                    },
                    {"type": "text", "text": prompt},
                ],
            },
        },
        ensure_ascii=False,
    )


def result_text(stdout: str) -> str:
    """The final ``result`` event of a stream-json run — errors are raised, not returned."""
    text = ""
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "result":
            if event.get("is_error"):
                raise VisionError(f"Claude meldet einen Fehler: {str(event.get('result'))[:200]}")
            text = str(event.get("result") or "")
    if not text:
        raise VisionError("Die claude-CLI hat kein Ergebnis geliefert.")
    return text


def parse_json(text: str) -> dict[str, Any]:
    """Strict-ish: the answer must contain one JSON object. Prose around it is tolerated (models like
    to add a sentence), anything else is a failure — Ace never guesses what the model meant."""
    match = _JSON_BLOCK.search(text)
    if match is None:
        raise VisionError(f"Antwort ohne JSON: {text[:160]}")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise VisionError(f"Antwort ist kein gültiges JSON ({exc.msg}).") from None
    if not isinstance(data, dict):
        raise VisionError("Antwort ist kein JSON-Objekt.")
    return data


class Vision:
    """Calls the subscription worker with a picture. ``runner`` is injectable for tests."""

    def __init__(
        self,
        *,
        router: Any = None,
        model: str = MODEL,
        timeout_s: float = TIMEOUT_S,
        runner: Any = None,
    ) -> None:
        self._router = router
        self._model = model
        self._timeout_s = timeout_s
        self._runner = runner  # (argv, stdin_text, timeout) -> stdout

    def _check_route(self) -> None:
        """Fail-closed: a screenshot is sensitive, so only a provider allowed for ``sensitive`` on this
        host may see it. No router means nobody decided — then no picture leaves the PC (Codex review
        2026-09-24: the locator built its Vision without one and skipped this check)."""
        if self._router is None:
            raise VisionError("Kein Router — ohne Freigabe in providers.yaml verlässt kein Bild den PC.")
        try:
            route = self._router.route("subscription_worker", "sensitive")
        except Exception as exc:  # noqa: BLE001 — NoProviderError, DeferToDesktop, config errors
            raise VisionError(f"Kein erlaubtes Modell für Bildschirmbilder: {exc}") from None
        if route.provider != "claude_cli":
            raise VisionError(
                f"Bildschirmbilder dürfen nur an das Claude-Abo — der Router wollte {route.provider}."
            )

    def _run(self, payload: str) -> str:
        if self._runner is not None:
            return str(self._runner(payload, self._timeout_s))
        executable = claude_path()
        if executable is None:
            raise VisionError("Die claude-CLI ist nicht installiert — ohne sie sieht Ace nichts.")
        from .limits import WATCH, note_cli

        generation = WATCH.generation("claude")
        try:
            done = subprocess.run(
                _argv(executable, self._model),
                input=payload + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self._timeout_s,
                creationflags=_CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            raise VisionError(f"Claude hat das Bild nicht in {self._timeout_s:.0f} s beurteilt.") from None
        except OSError as exc:
            raise VisionError(f"Die claude-CLI ließ sich nicht starten: {exc}") from None
        note_cli("claude", done.returncode, done.stdout, done.stderr, generation=generation)  # Abo-Wächter
        if done.returncode != 0 and not done.stdout.strip():
            raise VisionError(f"Die claude-CLI brach ab (Code {done.returncode}).")
        return done.stdout

    def ask(self, image_png: bytes, prompt: str) -> Answer:
        """Ask about the picture; the answer must be JSON. The subscription first; only when IT is at its
        usage limit, the paid API (``ApiVision``, if the voice server switched it on — 23.11.)."""
        import time

        self._check_route()
        started = time.perf_counter()
        fallback = API_FALLBACK
        if fallback is not None and _abo_paused():
            text = fallback.ask_text(image_png, prompt)  # known limit: no CLI start that would only fail
        else:
            try:
                text = result_text(self._run(message(image_png, prompt)))
            except VisionError as exc:
                if fallback is None or not at_usage_limit(str(exc)):
                    raise
                logger.info("Vision: Claude-Abo im Limit — Bild über die Claude-API")
                text = fallback.ask_text(image_png, prompt)
        took = time.perf_counter() - started
        logger.debug(f"Vision: {took:.1f}s, {len(image_png) // 1024} KB Bild")
        return Answer(data=parse_json(text), raw=text, duration_s=took)


API_PROVIDER = "anthropic_api_desktop"
API_KEY = "ACE_SERVER_ANTHROPIC_KEY"
API_MODEL = "claude-sonnet-5-5"  # like MODEL: haiku misplaces UI elements
API_TIMEOUT_S = 60.0
API_MAX_OUTPUT = 1024
API_MAX_PX = 1568  # the operator sends ≤ 1400 px (``screen.VISION_MAX_PX``); anything bigger is refused
API_MAX_PROMPT = 20_000  # characters — the operator's prompts are a few thousand
API_OVERHEAD_TOKENS = 500  # message framing, generously
_PNG = b"\x89PNG\r\n\x1a\n"

_LIMIT = re.compile(r"(hit your|usage|weekly|5-hour|nutzungs|claude-)\S*[ -]?limit", re.IGNORECASE)

#: set by the voice server (key, cap, Privat-Modus switch); None = subscription only (CLI, tests)
API_FALLBACK: ApiVision | None = None


def at_usage_limit(text: str) -> bool:
    """The subscription's own „used up“ answer — never a timeout, a crash or a bad picture."""
    return _LIMIT.search(text) is not None


def _abo_paused() -> bool:
    from .limits import WATCH

    return WATCH.paused_until("claude") is not None


class ApiVision:
    """One picture to the Claude API: reserve the worst case → ask → settle to the real usage."""

    def __init__(
        self,
        *,
        key: Any,
        spend: Any,
        router: Any,
        private: Any,
        client: Any = None,
    ) -> None:
        self._key = key  # name → secret (the vault)
        self._spend = spend
        self._router = router
        self._private = private  # () -> bool
        self._client = client  # api_key -> anthropic.Anthropic (tests pass a fake)
        self._one = threading.Lock()
        #: a call whose bill never came keeps its reservation; no further picture until Ace restarts
        #: (the web search's rule: an unknown cost is never undercounted twice)
        self._unbilled = False

    @property
    def unbilled(self) -> bool:
        """A picture's bill never came: the fallback is off until Ace restarts (``health`` tells Noah)."""
        return self._unbilled

    def _refusal(self) -> str | None:
        """Why no picture may leave NOW (Privat-Modus, providers.yaml), or None — read inside the lock and
        again right before the call (Codex r1–r3)."""
        if self._private():
            return "Claude-Abo im Limit, und im Privat-Modus schicke ich kein Bild an die API."
        if self._router is None or not self._router.allowed(API_PROVIDER, "sensitive"):
            return "Claude-Abo im Limit — die Claude-API ist für Bildschirmbilder nicht freigegeben."
        return None

    def _book(self, worst: float, actual: float, month: str) -> None:
        """Settle; only a booking the ledger confirmed clears the latch. A refused write leaves the
        reservation booked (over-, never under-counted), keeps the latch and the health check tells Noah."""
        try:
            taken = self._spend.settle(API_PROVIDER, worst, actual, month) is not False
        except Exception:  # noqa: BLE001 — Codex r4: a crash in the ledger is a refused booking too
            taken = False
        if taken:
            self._unbilled = False
        else:
            self._unbilled = True
            logger.warning("Vision-API: Kostenbuch hat die Abrechnung nicht genommen — Rückfall aus")

    def ask_text(self, image_png: bytes, prompt: str) -> str:
        if not self._one.acquire(timeout=API_TIMEOUT_S):
            raise VisionError("Claude-Abo im Limit, und die Claude-API sieht gerade schon ein Bild an.")
        try:
            refused = self._refusal()
            if refused:
                raise VisionError(refused)
            api_key = self._key(API_KEY)
            if not api_key:
                raise VisionError("Claude-Abo im Limit, und der Claude-API-Schlüssel fehlt.")
            if self._unbilled:
                raise VisionError(
                    "Ein Bild an die Claude-API kam ohne Rechnung zurück — erst nach einem Neustart."
                )
            return self._paid(api_key, image_png, prompt)
        finally:
            self._one.release()

    def _paid(self, api_key: str, image_png: bytes, prompt: str) -> str:
        import anthropic

        worst_in = worst_input_tokens(image_png, prompt)  # refuses what it cannot bound (Codex r1)
        api = (
            self._client or (lambda k: anthropic.Anthropic(api_key=k, timeout=API_TIMEOUT_S, max_retries=0))
        )(api_key)  # built before the reservation: a failed import costs nothing
        worst = self._spend.worst(API_PROVIDER, worst_in, API_MAX_OUTPUT)
        if not worst > 0:  # Codex r2: a price of 0 would reserve nothing and never reach the cap
            raise VisionError("Für die Claude-API fehlt ein Preis in budget.yaml — nichts geschickt.")
        month = self._spend.reserve(API_PROVIDER, worst)
        if month is None:
            raise VisionError("Claude-Abo im Limit, und das Claude-API-Budget reicht diesen Monat nicht.")
        # Codex r4: latched from the moment money is reserved — cleared only by a confirmed booking (_book)
        self._unbilled = True
        content = json.loads(message(image_png, prompt))["message"]["content"]
        # Codex r2/r3: every permission once more right before the picture leaves (a switch during the
        # reservation); what remains is the microsecond window the kill switch has too (``epoch.blocks``)
        refused = self._refusal()
        if refused:
            self._book(worst, 0.0, month)
            raise VisionError(refused)
        try:
            reply = api.messages.create(
                model=API_MODEL,
                max_tokens=API_MAX_OUTPUT,
                messages=[{"role": "user", "content": content}],
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
            self._book(worst, 0.0, month)
            raise VisionError("Die Claude-API lehnt den Schlüssel ab.") from None
        except anthropic.APIStatusError as exc:
            if int(getattr(exc, "status_code", 0) or 0) in (400, 402, 404, 413, 429):
                self._book(worst, 0.0, month)  # refused before any work
            raise VisionError("Die Claude-API ist gerade nicht erreichbar.") from None
        except (anthropic.APIConnectionError, anthropic.APITimeoutError):
            raise VisionError("Die Claude-API hat nicht geantwortet.") from None  # bill unknown: kept
        actual = self._bill(reply)
        if actual is None:  # no complete bill: the reservation stays and the fallback latches off (Codex r1)
            logger.warning("Vision-API: Antwort ohne vollständige Abrechnung — Rückfall aus bis zum Neustart")
        else:
            if actual > worst:
                logger.warning(f"Vision-API kostete ${actual:.4f}, reserviert ${worst:.4f}")
            self._book(worst, actual, month)
        if getattr(reply, "stop_reason", None) == "refusal":
            raise VisionError("Die Claude-API wollte das Bild nicht beurteilen.")
        text = " ".join(
            str(getattr(b, "text", "")) for b in (getattr(reply, "content", None) or [])
            if getattr(b, "type", None) == "text"
        )  # fmt: skip
        if not text.strip():
            raise VisionError("Die Claude-API hat kein Ergebnis geliefert.")
        return text

    def _bill(self, reply: Any) -> float | None:
        """The real cost, or None when the usage is incomplete (input or output count missing)."""
        usage = getattr(reply, "usage", None)
        counts = [getattr(usage, name, None) for name in ("input_tokens", "output_tokens")]
        if usage is None or any(type(n) is not int or n < 0 for n in counts):
            return None
        extra = []
        for name in ("cache_creation_input_tokens", "cache_read_input_tokens"):  # optional in the API
            value = getattr(usage, name, None)
            if value is not None and (type(value) is not int or value < 0):
                return None
            extra.append(value or 0)
        written, cached = extra
        model = str(getattr(reply, "model", None) or API_MODEL)
        try:
            return float(
                self._spend.cost(API_PROVIDER, model, counts[0] + round(written * 1.25) + cached, counts[1])
            )
        except Exception:  # noqa: BLE001 — an unknown price is an unknown bill
            return None


def worst_input_tokens(image_png: bytes, prompt: str) -> int:
    """An upper bound for the request's input tokens: the picture by its size (w·h/750, the API's own
    formula) and the prompt by its UTF-8 bytes (a token is never shorter than a byte) — never an estimate."""
    if not image_png.startswith(_PNG) or len(image_png) < 24 or image_png[12:16] != b"IHDR":
        raise VisionError("Kein PNG-Bild — nichts an die Claude-API geschickt.")
    width, height = int.from_bytes(image_png[16:20], "big"), int.from_bytes(image_png[20:24], "big")
    if not (0 < width <= API_MAX_PX and 0 < height <= API_MAX_PX):
        raise VisionError("Bild zu groß für die Claude-API — nichts geschickt.")
    if len(prompt) > API_MAX_PROMPT:
        raise VisionError("Auftrag zu lang für die Claude-API — nichts geschickt.")
    return -(-(width * height) // 750) + len(prompt.encode("utf-8")) + API_OVERHEAD_TOKENS
