"""Ace's voice (PLAN §9 step 5): online voices behind circuit breakers and a sentence cache, with Piper as
the base that always works offline.

Order: **ElevenLabs** →
**Edge** → **Piper**. Every online voice has its own breaker; a voice that fails or runs out of quota is
skipped for a while and the next one speaks — Ace never goes silent.

* Edge (``de-DE-ConradNeural``) streams MP3; it is decoded on the fly so the first audio leaves as soon
  as the first MP3 frames arrive.
* No first audio within ``EDGE_FIRST_AUDIO_S`` or an error before it → this sentence is spoken by Piper,
  and the failure counts towards the breaker. After ``BREAKER_FAILURES`` failures Edge is skipped for
  ``BREAKER_COOLDOWN_S`` (no waiting on a dead service for every sentence).
* Short sentences Edge produced are cached ("Erledigt." costs no network the second time).
* Privat-Modus (and ``sensitive`` speech) never leaves the PC: Piper only.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import inspect
import re
import time
import weakref
from collections import OrderedDict
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger
from pipecat.frames.frames import ErrorFrame, Frame
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TextAggregationMode, TTSService

EDGE_VOICE = "de-DE-ConradNeural"
EDGE_RATE = 24_000
EDGE_FIRST_AUDIO_S = 4.0
BREAKER_FAILURES = 2
BREAKER_COOLDOWN_S = 60.0
RETRY_STATUS = (429, 500, 502, 503, 504)
RETRY_AFTER_S = 0.4
CACHE_SIZE = 64
CACHE_MAX_CHARS = 80

EdgeStream = Callable[[str, str], AsyncIterator[bytes]]
TextStream = Callable[[str], AsyncIterator[bytes]]

ELEVEN_MODEL = "eleven_v3_conversational"
ELEVEN_SETTINGS: dict[str, object] = {
    "stability": 0.7,
    "similarity_boost": 0.8,
    "style": 0.0,
    "use_speaker_boost": True,
    "speed": 1.0,
}
ELEVEN_VOICE = "f64OyGck4gc2zk7QOs55"
ELEVEN_RATE = 24_000
ELEVEN_FIRST_AUDIO_S = 5.0
PREVIOUS_CHARS = 400  # the tail of the answer so far that ElevenLabs gets as context
ELEVEN_COOLDOWN_S = 600.0  # quota empty or key refused: don't ask again for every sentence
ELEVEN_LATENCY = 1
ELEVEN_KEEPALIVE_S = 30.0


#: voices that said no and have not spoken since (``health.voice_refused``): Ace goes on with the next one
REFUSED: set[str] = set()


class VoiceRefused(RuntimeError):
    """The service answered but will not speak (quota, key, voice): skip it for a long while."""


_eleven_sessions: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, object] = weakref.WeakKeyDictionary()


def _eleven_session():  # noqa: ANN202 — aiohttp is imported lazily
    """One kept-alive HTTPS connection to ElevenLabs per event loop: a new TLS handshake per sentence cost
    ~100 ms of first audio (measured 2026-10-12)."""
    import aiohttp

    loop = asyncio.get_running_loop()
    session = _eleven_sessions.get(loop)
    if session is None or session.closed:  # type: ignore[attr-defined]
        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30, sock_connect=5),
            connector=aiohttp.TCPConnector(keepalive_timeout=ELEVEN_KEEPALIVE_S),
        )
        _eleven_sessions[loop] = session
    return session


async def close_elevenlabs() -> None:
    """Close the kept-alive ElevenLabs connection of the running loop (server shutdown)."""
    session = _eleven_sessions.pop(asyncio.get_running_loop(), None)
    if session is not None:
        await session.close()  # type: ignore[attr-defined]


async def elevenlabs_stream(
    text: str,
    *,
    api_key: str,
    voice_id: str = ELEVEN_VOICE,
    model: str = ELEVEN_MODEL,
    latency: int = ELEVEN_LATENCY,
    previous: str = "",
) -> AsyncIterator[bytes]:
    """ElevenLabs streaming TTS as 24 kHz mono int16 PCM chunks (whole samples only). ``previous``: what Ace
    said just before in the same answer (``previous_text``, not spoken again) — the voice continues it."""
    import aiohttp

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream?output_format=pcm_24000"
    if latency > 0 and not model.startswith("eleven_v3"):  # v3 refuses the flag (HTTP 400)
        url += f"&optimize_streaming_latency={latency}"
    body: dict[str, object] = {"text": text, "model_id": model, "voice_settings": ELEVEN_SETTINGS}
    if previous and not model.startswith("eleven_v3"):
        body["previous_text"] = previous[-PREVIOUS_CHARS:]
    if "flash" in model or "turbo" in model:  # only these models accept a forced language
        body["language_code"] = "de"
    for attempt in (1, 2):
        session = _eleven_session()
        started = False
        try:
            async with session.post(url, json=body, headers={"xi-api-key": api_key}) as response:
                if response.status in (401, 402, 403, 404, 422, 429):
                    detail = (await response.text())[:200]
                    raise VoiceRefused(f"ElevenLabs {response.status}: {detail}")
                response.raise_for_status()
                rest = b""
                async for chunk in response.content.iter_chunked(4096):
                    data = rest + chunk
                    cut = len(data) - (len(data) % 2)
                    rest = data[cut:]
                    if cut:
                        started = True
                        yield data[:cut]
            return
        except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError):
            if started or attempt == 2:
                raise


async def edge_stream(text: str, voice: str) -> AsyncIterator[bytes]:
    """Edge TTS as 24 kHz mono int16 PCM chunks, decoded while the MP3 arrives."""
    import av
    import edge_tts

    codec = av.CodecContext.create("mp3", "r")
    resampler = av.AudioResampler(format="s16", layout="mono", rate=EDGE_RATE)

    def decode(data: bytes | None) -> list[bytes]:
        out: list[bytes] = []
        for packet in codec.parse(data) if data is not None else [None]:
            for frame in codec.decode(packet):
                out.extend(resampled.to_ndarray().tobytes() for resampled in resampler.resample(frame))
        return out

    async for chunk in edge_tts.Communicate(text, voice).stream():
        if chunk["type"] == "audio" and chunk["data"]:
            for pcm in decode(chunk["data"]):
                yield pcm
    for pcm in decode(None):  # flush the decoder
        yield pcm


class Breaker:
    def __init__(
        self, failures: int = BREAKER_FAILURES, cooldown_s: float = BREAKER_COOLDOWN_S, clock=time.monotonic
    ) -> None:
        self._limit, self._cooldown, self._clock = failures, cooldown_s, clock
        self._failures = 0
        self._open_until = 0.0

    @property
    def open(self) -> bool:
        return self._clock() < self._open_until

    def success(self) -> None:
        self._failures = 0

    def failure(self) -> None:
        self._failures += 1
        if self._failures >= self._limit:
            self._open_until = self._clock() + self._cooldown
            self._failures = 0
            logger.warning(f"Online-Stimme aus für {self._cooldown:.0f} s — die nächste spricht")

    def trip(self) -> None:
        """Open at once (quota empty, key refused) — no point in a second try."""
        self._open_until = self._clock() + self._cooldown
        self._failures = 0


@dataclass
class OnlineVoice:
    """One online voice in the chain: how to stream it, at which rate, how long to wait for first audio."""

    name: str
    stream: TextStream
    rate: int
    first_audio_s: float
    breaker: Breaker = field(default_factory=Breaker)
    continued: Callable[[str, str], AsyncIterator[bytes]] | None = None
    #: its ``providers.yaml`` entry — asked before it may speak a ``sensitive`` answer (Codex 15.08)
    provider: str = ""


_ONES = (
    "null", "eins", "zwei", "drei", "vier", "fünf", "sechs", "sieben", "acht", "neun",
    "zehn", "elf", "zwölf", "dreizehn", "vierzehn",
    "fünfzehn", "sechzehn", "siebzehn", "achtzehn", "neunzehn",
)  # fmt: skip
_TENS = {
    2: "zwanzig", 3: "dreißig", 4: "vierzig", 5: "fünfzig",
    6: "sechzig", 7: "siebzig", 8: "achtzig", 9: "neunzig",
}  # fmt: skip
_MONTHS = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
           "November", "Dezember")  # fmt: skip


def german_words(n: int) -> str:
    """0–99 as German words ("vierunddreißig"); "eins" is "ein" before "und"."""
    if not 0 <= n <= 99:
        raise ValueError(f"german_words covers 0–99, not {n}")
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return _TENS[tens] if ones == 0 else f"{'ein' if ones == 1 else _ONES[ones]}und{_TENS[tens]}"


def year_words(year: int) -> str:
    """1900–2099 the way a year is said: 2026 → "zweitausendsechsundzwanzig", 1998 →
    "neunzehnhundertachtundneunzig"."""
    if 2000 <= year <= 2099:
        rest = year - 2000
        return "zweitausend" + (german_words(rest) if rest else "")
    if 1900 <= year <= 1999:
        rest = year - 1900
        return "neunzehnhundert" + (german_words(rest) if rest else "")
    raise ValueError(f"year_words covers 1900–2099, not {year}")


def number_words(n: int) -> str:
    """0–999 999 999 as German words: 58500 → "achtundfünfzigtausendfünfhundert", 1200000 → "eine Million
    zweihunderttausend"."""
    if not 0 <= n < 1_000_000_000:
        raise ValueError(f"number_words covers 0–999 999 999, not {n}")
    if n < 100:
        return german_words(n)
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        return f"{'' if hundreds == 1 else _ONES[hundreds]}hundert" + (german_words(rest) if rest else "")
    if n < 1_000_000:
        thousands, rest = divmod(n, 1000)
        head = number_words(thousands)
        head = head[:-1] if head.endswith("eins") else head  # "einundzwanzigtausend", "hunderteintausend"
        return f"{head}tausend" + (number_words(rest) if rest else "")
    millions, rest = divmod(n, 1_000_000)
    head = "eine Million" if millions == 1 else f"{number_words(millions)} Millionen"
    return head + (f" {number_words(rest)}" if rest else "")


_NUMBER = re.compile(r"(?<![\w.,])(?<!\d-)(\d{1,3}(?:\.\d{3})+|\d+)(?:,(\d+))?(?!\w|[.,-]\d)")


def _hundreds(n: int) -> str:
    """0–999 for the voice: „dreihundert dreiundneunzig“ — a space after „hundert“."""
    if n < 100:
        return german_words(n)
    hundreds, rest = divmod(n, 100)
    head = f"{'' if hundreds == 1 else _ONES[hundreds]}hundert"
    return head + (f" {german_words(rest)}" if rest else "")


def spoken_number(n: int) -> str:
    """Like ``number_words``, but in pieces the voice says clearly (Noah 28.11.: amounts in the trading answer
    came out mumbled — „siebenundsechzigtausendfünfhundertachtundfünfzig“ is one 48-letter word):
    67558 → „siebenundsechzigtausend fünfhundert achtundfünfzig“."""
    if not 0 <= n < 1_000_000_000:
        raise ValueError(f"spoken_number covers 0–999 999 999, not {n}")
    if n >= 1_000_000:
        millions, rest = divmod(n, 1_000_000)
        head = "eine Million" if millions == 1 else f"{spoken_number(millions)} Millionen"
        return head + (f" {spoken_number(rest)}" if rest else "")
    if n >= 1000:
        thousands, rest = divmod(n, 1000)
        head = number_words(thousands)  # „hundertsiebentausend“ stays one unit, as it is said
        head = head[:-1] if head.endswith("eins") else head
        return f"{head}tausend" + (f" {_hundreds(rest)}" if rest else "")
    return _hundreds(n)


#: a number right after one of these words is an identifier — its digits are read one by one by the voice
_ID_WORD = re.compile(
    r"(?i)\b(?:pin|code|nr\.?|nummer|telefon|tel\.?|handy|id|plz|postleitzahl|kennung|tan)\W*$"
)


def _is_identifier(match: re.Match[str]) -> bool:
    """Codex 28.11.: „+49 30 12 34 56“, „PIN 12 34“ — a phone number or code is never read as amounts."""
    text, start, end = match.string, match.start(), match.end()
    return (
        text[start - 1 : start] == "+"
        # another digit group follows or came right before, across any whitespace (Codex r2–r5)
        or bool(re.match(r"\s*\d", text[end:]))
        or bool(re.search(r"\d\s*$", text[:start]))
        or bool(_ID_WORD.search(text[:start]))  # any spaces after the label (Codex r4)
    )


def _number(match: re.Match[str]) -> str:
    whole, decimals = match[1], match[2]
    value = int(whole.replace(".", ""))
    dot_after = match.string[match.end() : match.end() + 1] == "."
    # Codex r2: „Mein 16. Geburtstag“, „2. Platz“ — a number before a full stop stays digits (maybe an
    # ordinal) unless the stop really ends the text: „Es sind 16.“ is a count
    ordinal = (
        dot_after
        and (
            not re.match(r"\.\s*$", match.string[match.end() :])
            # „Er belegte den 2.“ (Codex r3): an article right before keeps it an ordinal, also at the end
            or bool(
                re.search(
                    r"(?i)\b(?:der|die|das|den|dem|des|am|im|zum|zur|vom|beim)\s+$",
                    match.string[: match.start()],
                )
            )
        )
    )
    if (
        _is_identifier(match)
        or value >= 1_000_000_000
        or ("." not in whole and decimals is None and value == 1)
        or (len(whole) > 1 and whole.startswith("0"))  # a code/PIN: its leading zeros matter (Codex)
        or (decimals is not None and len(decimals) == 3 and "." not in whole)  # "$1,234" may be US thousands
        or ordinal
    ):
        return match[0]  # never a guessed amount: digits stay digits
    said = spoken_number(value)
    if decimals is not None:
        said += " Komma " + " ".join(german_words(int(d)) for d in decimals)
    return said


_TIME = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)(\s*Uhr)?\b")
_DATE = re.compile(r"(?<![\w.,])(0?[1-9]|[12]\d|3[01])\.(0?[1-9]|1[0-2])\.((?:19|20)\d\d)(?!\w|[.,]\d)")
_ISO_DATE = re.compile(r"(?<![\w.,-])((?:19|20)\d\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\w|[.,]\d)")
#: A year on its own word, never part of a decimal ("2026,5"), a longer number, a thousands group ("1.2026")
#: or a token like "0x2026"; a comma or full stop that ends the sentence is fine ("Oktober 2026, 14 Uhr").
_YEAR = re.compile(r"(?<![\w.,])((?:19|20)\d\d)(?!\w|[.,]\d|-\d\d(?!\d))")


#: paired formatting only (Codex r1: „*.md“ and „2**3“ keep their signs)
_MARK = re.compile(
    r"(?<![\w*])\*\*(\S(?:.*?\S)?)\*\*(?![\w*])|(?<![\w_])__(\S(?:.*?\S)?)__(?![\w_])|`([^`\n]+)`"
    r"|(?<![\w*])\*(\S(?:[^*\n]*?\S)?)\*(?![\w*])"
)
#: a list or heading marker at a line start — never „3. Dezember“, never „- 5 °C“ (a minus before a number)
_BULLET = re.compile(r"(?m)^\s*(?:[-*•](?=\s+(?:\*\*|__|`)?[^\W\d_])|#{1,6}(?=\s))\s+")  # a word follows


def _takes_text(check: Callable[..., Any]) -> bool:
    """Does the sensitivity check take the sentence (the brain's ``speaking_sensitive``) or nothing?"""
    try:
        return bool(inspect.signature(check).parameters)
    except (TypeError, ValueError):
        return False


def plain(text: str) -> str:
    """22.11. live check: after reading a Markdown Brain page Haiku answered „- **Retention-Ziel:** …“ —
    every voice reads plain words: no asterisks, backticks, bullets or headings (the persona asks the
    same)."""
    return _MARK.sub(lambda m: next(g for g in m.groups() if g is not None), _BULLET.sub("", text))


def speakable(text: str) -> str:
    """What the ElevenLabs voice reads cleanly (Noah 2026-10-01: "21:34 Uhr" and the year "2026" came out
    mumbled, the same in words was clear): times in words — "21:34 Uhr" → "einundzwanzig Uhr
    vierunddreißig", "14:00" → "vierzehn Uhr" —, years in words ("2026" → "zweitausendsechsundzwanzig"),
    numeric dates as "1. Oktober zweitausendsechsundzwanzig", and "%" as "Prozent"."""

    def time(match: re.Match[str]) -> str:
        hour, minute = int(match[1]), int(match[2])
        hour_words = "ein" if hour == 1 else german_words(hour)
        return f"{hour_words} Uhr" + (f" {german_words(minute)}" if minute else "")

    def date(match: re.Match[str], day: str, month: str, year: str) -> str:
        try:  # "31.02.2026" is no date — left as it is, never read as "31. Februar"
            datetime.date(int(year), int(month), int(day))
        except ValueError:
            return match[0]
        return f"{int(day)}. {_MONTHS[int(month) - 1]} {year_words(int(year))}"

    text = _TIME.sub(time, text)
    text = _DATE.sub(lambda m: date(m, m[1], m[2], m[3]), text)
    text = _ISO_DATE.sub(lambda m: date(m, m[3], m[2], m[1]), text)
    text = _YEAR.sub(lambda m: m[0] if _is_identifier(m) else year_words(int(m[1])), text)  # „PIN 2026“ (r5)
    text = re.sub(r"(\d)\s*€", r"\1 Euro", text)
    text = re.sub(r"\$\s*(\d[\d.,]*\d|\d)", r"\1 Dollar", text)
    text = re.sub(r"(\d)\s*\$", r"\1 Dollar", text)
    text = re.sub(r"(?<!\w)-(?=\d)", "minus ", text)  # "-0,84" — never a range ("3-5") or "0151-123"
    text = _NUMBER.sub(_number, text)
    return re.sub(r"\s*%", " Prozent", text)


WARM_UP_TEXT = "Hallo."
WARM_UP_TIMEOUT_S = 30.0


async def warm_voice(voice: OnlineVoice | None, allowed: Callable[[], bool] = lambda: True) -> bool:
    """Ask the premium voice for one short public word at start-up, so it is warm before Noah talks. Never
    counts against the voice's breaker, never raises; True when audio came back. ``allowed`` (not in Privat-
    Modus) is asked right before the request — once sent, a request cannot be called back."""
    if voice is None or not allowed():
        return False

    async def first_audio() -> bool:
        async with contextlib.aclosing(voice.stream(WARM_UP_TEXT)) as stream:  # closed at once, not at GC
            async for _chunk in stream:
                return True
        return False

    try:
        return await asyncio.wait_for(first_audio(), WARM_UP_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 — a cold or refused voice is the normal fallback path's job
        logger.info(f"Stimme vorwärmen ging nicht: {type(exc).__name__}")
        return False


def eleven_latency(value: str | None) -> int:
    """``ELEVENLABS_LATENCY`` from .env: 0–3, anything else → the measured default. 4 is never used (it turns
    off ElevenLabs' own number/date normaliser)."""
    if value is not None and value.strip() in {"0", "1", "2", "3"}:
        return int(value.strip())
    return ELEVEN_LATENCY


def premium_voice(key: Callable[[str], str | None], router=None) -> OnlineVoice | None:  # noqa: ANN001
    """ElevenLabs as the first voice — only with a key AND only while providers.yaml allows it (fail-closed:
    no entry or review date passed → no ElevenLabs). The voice id may be set in .env (ELEVENLABS_VOICE_ID)."""
    api_key = key("ELEVENLABS_API_KEY")
    if not api_key:
        return None
    if router is not None and not router.allowed("elevenlabs_tts", "personal"):
        logger.warning("ElevenLabs hat einen Schlüssel, ist aber in providers.yaml nicht freigegeben")
        return None
    voice_id = key("ELEVENLABS_VOICE_ID") or ELEVEN_VOICE
    model = key("ELEVENLABS_MODEL") or ELEVEN_MODEL
    latency = eleven_latency(key("ELEVENLABS_LATENCY"))

    def stream(text: str) -> AsyncIterator[bytes]:
        return elevenlabs_stream(
            speakable(text), api_key=api_key, voice_id=voice_id, model=model, latency=latency
        )

    def continued(text: str, previous: str) -> AsyncIterator[bytes]:
        return elevenlabs_stream(
            speakable(text), api_key=api_key, voice_id=voice_id, model=model, latency=latency,
            previous=speakable(previous),
        )  # fmt: skip

    logger.info("Stimme: ElevenLabs zuerst, Edge und Piper als Ersatz")
    return OnlineVoice(
        "elevenlabs",
        stream,
        ELEVEN_RATE,
        ELEVEN_FIRST_AUDIO_S,
        Breaker(failures=BREAKER_FAILURES, cooldown_s=ELEVEN_COOLDOWN_S),
        continued,
        provider="elevenlabs_tts",
    )


class AceTTSService(TTSService):
    def __init__(
        self,
        *,
        piper_model: Path,
        edge_voice: str = EDGE_VOICE,
        private_mode: Callable[[], bool] = lambda: False,
        sensitive: Callable[[], bool] = lambda: False,
        may_hear: Callable[[str, str], bool] | None = None,
        edge: EdgeStream = edge_stream,
        breaker: Breaker | None = None,
        premium: OnlineVoice | None = None,
        piper_voice=None,  # noqa: ANN001 — injectable for tests (piper.PiperVoice)
        **kwargs,
    ) -> None:
        super().__init__(
            push_start_frame=True,
            push_stop_frames=True,
            settings=TTSSettings(model=None, voice=edge_voice, language=None),
            text_aggregation_mode=TextAggregationMode.TOKEN,
            **kwargs,
        )
        self._edge_voice = edge_voice
        self._private = private_mode
        #: Codex 15.08: the answer being spoken holds business data (trading/mail/shop) — only a voice whose
        #: provider may hear ``sensitive`` (``may_hear(provider, "sensitive")``, the router) speaks it, else
        #: Piper on the PC. Unknown provider or no router = not allowed (fail-closed).
        self._sensitive = sensitive
        self._may_hear = may_hear
        self._edge = edge
        self.breaker = breaker or Breaker()  # Edge's breaker (kept as attribute for the M3 tests)

        def edge_voice_stream(text: str) -> AsyncIterator[bytes]:
            return edge(text, self._edge_voice)

        #: online voices in order — the premium one (ElevenLabs) first, when configured
        self.voices: list[OnlineVoice] = [
            *([premium] if premium is not None else []),
            OnlineVoice(
                "edge", edge_voice_stream, EDGE_RATE, EDGE_FIRST_AUDIO_S, self.breaker, provider="edge_tts"
            ),
        ]
        self._cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        if piper_voice is None:
            from piper import PiperVoice

            piper_voice = PiperVoice.load(str(piper_model))
        self._piper = piper_voice
        self.last_engine = ""
        self._said: tuple[str, str] = ("", "")  # (context_id, what this answer has said so far)

    def can_generate_metrics(self) -> bool:
        return True

    async def _online_source(
        self, voice: OnlineVoice, text: str, previous: str = "", retry: bool = True
    ) -> AsyncIterator[bytes] | None:
        """An iterator that already holds this voice's first audio, or ``None`` → try the next voice.
        ``previous``: this answer so far — a voice that can continue it does (its audio is never cached:
        the same words sound different after other words)."""
        if self._private() or voice.breaker.open:
            return None
        key = (voice.name, text)
        cacheable = not (previous and voice.continued is not None)
        if cacheable and (cached := self._cache.get(key)) is not None:
            self._cache.move_to_end(key)

            async def replay() -> AsyncIterator[bytes]:
                yield cached

            return replay()
        stream = voice.stream(text) if cacheable else voice.continued(text, previous)  # type: ignore[misc]
        try:
            first = await asyncio.wait_for(anext(stream), voice.first_audio_s)
        except VoiceRefused as exc:
            logger.warning(f"{voice.name} verweigert ({exc}) — nächste Stimme")
            voice.breaker.trip()
            REFUSED.add(voice.name)
            return None
        except Exception as exc:  # noqa: BLE001 — timeout, network, service change: next voice
            status = getattr(exc, "status", "")
            if status in RETRY_STATUS and retry:  # a rate-limit / 5xx blink must not switch the voice
                logger.info(f"{voice.name} {status}: noch einmal versuchen")
                await asyncio.sleep(RETRY_AFTER_S)
                return await self._online_source(voice, text, previous, retry=False)
            logger.warning(f"{voice.name} ohne Audio ({type(exc).__name__} {status}) — nächste Stimme")
            voice.breaker.failure()
            return None
        REFUSED.discard(voice.name)

        async def rest() -> AsyncIterator[bytes]:
            parts = [first]
            yield first
            async for pcm in stream:
                parts.append(pcm)
                yield pcm
            # only a whole sentence counts: first chunk + drop, again and again, must open the breaker (28.07)
            voice.breaker.success()
            if cacheable and len(text) <= CACHE_MAX_CHARS:
                self._cache[key] = b"".join(parts)
                if len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)

        return rest()

    def _sensitive_now(self, text: str = "") -> bool:
        try:  # the brain's check takes the sentence (Codex r4: it may reach the voice after the mark ran out)
            value = self._sensitive(text) if _takes_text(self._sensitive) else self._sensitive()
        except Exception:  # noqa: BLE001 — unknown counts as sensitive (fail-closed)
            return True
        return value is not False  # only a clear „no“ is plain speech; None or junk counts as sensitive

    def _may_hear_now(self, voice: OnlineVoice, data_class: str) -> bool:
        """Asked before EVERY online request (Codex 28.04: once at start missed a revoked/expired provider).
        No router: plain speech as before, business data never (fail-closed)."""
        if self._may_hear is None or not voice.provider:
            return data_class != "sensitive"
        try:
            return bool(self._may_hear(voice.provider, data_class))
        except Exception:  # noqa: BLE001 — a broken config never lets anything out
            return False

    async def _piper_source(self, text: str) -> AsyncIterator[bytes]:
        iterator = iter(self._piper.synthesize(text))
        while (chunk := await asyncio.to_thread(next, iterator, None)) is not None:
            yield chunk.audio_int16_bytes

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame]:
        text = plain(text)
        if not text:
            return
        secret = self._sensitive_now(text)
        previous = self._said[1] if self._said[0] == context_id else ""
        # a sensitive sentence never becomes context for a later one sent to an online voice (Codex 28.01)
        self._said = (context_id, "" if secret else f"{previous} {text}".strip()[-PREVIOUS_CHARS:])
        try:
            for voice in self.voices:
                if not self._may_hear_now(voice, "sensitive" if secret else "personal"):
                    continue  # e.g. ElevenLabs down → never Edge for business data: Piper below
                source = await self._online_source(voice, text, previous)
                if source is None:
                    continue
                self.last_engine = voice.name
                broke = False

                async def guarded(
                    src: AsyncIterator[bytes] = source, name: str = voice.name
                ) -> AsyncIterator[bytes]:
                    nonlocal broke
                    try:
                        async for pcm in src:
                            yield pcm
                    except Exception as exc:  # noqa: BLE001 — dropped mid-sentence
                        logger.warning(f"{name} brach mitten im Satz ab ({type(exc).__name__}) — Piper")
                        broke = True

                async for frame in self._stream_audio_frames_from_iterator(
                    guarded(), in_sample_rate=voice.rate, context_id=context_id
                ):
                    await self.stop_ttfb_metrics()
                    yield frame
                if not broke:
                    return
                voice.breaker.failure()
                break  # half a sentence was heard: Piper says it again, completely (no voice ping-pong)
            self.last_engine = "piper"
            async for frame in self._stream_audio_frames_from_iterator(
                self._piper_source(text), in_sample_rate=self._piper.config.sample_rate, context_id=context_id
            ):
                await self.stop_ttfb_metrics()
                yield frame
        except Exception as exc:  # noqa: BLE001
            logger.error(f"{self}: TTS fehlgeschlagen: {exc}")
            yield ErrorFrame(error=f"Stimme fehlgeschlagen: {exc}")
