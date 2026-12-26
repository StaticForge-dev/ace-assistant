"""Speech → text for the voice pipeline (PLAN §9 step 4): Groq first, local Whisper as the fallback.

Measured on Noah's PC 2026-09-22: Groq ``whisper-large-v3-turbo`` 0.45 s per sentence against 1.8 s for local
Whisper small (and the large model understands clearly more). Each utterance goes to Groq only when

* Privat-Modus is off (it treats everything as ``sensitive`` → local only),
* ``providers.yaml`` allows ``groq_stt`` for Noah's own sentences (``personal``) — the router decides,
* a ``GROQ_API_KEY`` exists and Groq has not refused the account / used up its day.

Anything else — no key, refused, rate limit, network trouble, no answer within ``CLOUD_TIMEOUT_S`` — falls
back to the local Whisper model for THIS utterance, so a sentence is never lost.
"""

from __future__ import annotations

import io
import time
import wave
from collections import deque
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp
import numpy as np
from loguru import logger
from pipecat.frames.frames import Frame, TranscriptionFrame
from pipecat.services.whisper.stt import WhisperSTTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from . import assets
from .brain import next_quota_reset
from .spelling import join_spelled

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3-turbo"
CLOUD_TIMEOUT_S = 3.0
SAMPLE_RATE = 16_000
CLOUD_TRIES: deque[bool] = deque(maxlen=10)
#: "groq" once Groq refused the key (401/402/403) — until it understands again. Module-wide is enough: the
#: server runs ONE voice session at a time (``close_session`` ends the old pipeline first — Codex r1 rejected)
REFUSED: set[str] = set()


def pcm_to_wav(pcm: bytes, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


KEEP_UTTERANCES = 10


def keep_utterance(folder: Path, pcm: bytes, *, now: float | None = None) -> Path:
    """Save ``pcm`` as ``<time>_<peak>_<rms>_<holes>.wav`` (holes = runs of ≥ 10 ms digital silence inside the
    sentence: lost frames or a noise gate) and drop all but the newest ``KEEP_UTTERANCES``."""
    a = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
    peak = int(np.abs(a.astype(np.int32)).max()) if a.size else 0
    rms = int(np.sqrt(np.mean(a.astype(np.float64) ** 2))) if a.size else 0
    zero = np.concatenate(([0], (a == 0).astype(np.int8), [0]))
    edges = np.flatnonzero(np.diff(zero))
    holes = int(
        np.sum((edges[1::2] - edges[::2] >= SAMPLE_RATE // 100) & (edges[::2] > 0) & (edges[1::2] < a.size))
    )
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{int((now if now is not None else time.time()) * 1000)}_p{peak}_r{rms}_h{holes}.wav"
    path.write_bytes(pcm_to_wav(pcm))
    for old in sorted(folder.glob("*.wav"))[:-KEEP_UTTERANCES]:
        old.unlink(missing_ok=True)
    return path


class CloudRefused(RuntimeError):
    pass


class CloudExhausted(RuntimeError):
    pass


async def groq_transcribe(key: str, pcm: bytes, *, timeout_s: float = CLOUD_TIMEOUT_S) -> str:
    form = aiohttp.FormData()
    form.add_field("file", pcm_to_wav(pcm), filename="speech.wav", content_type="audio/wav")
    form.add_field("model", GROQ_MODEL)
    form.add_field("language", "de")
    form.add_field("prompt", assets.STT_HOTWORDS)  # same vocabulary hints as the local model
    form.add_field("response_format", "json")
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(GROQ_URL, data=form, headers={"Authorization": f"Bearer {key}"}) as response:
            if response.status in (401, 402, 403):
                raise CloudRefused(f"Groq antwortet {response.status}")
            if response.status == 429:
                body = await response.text()
                if "per day" in body.lower() or "rpd" in body.lower():
                    raise CloudExhausted("Groq-Tageskontingent leer")
                raise RuntimeError("Groq antwortet 429")
            if response.status != 200:
                raise RuntimeError(f"Groq antwortet {response.status}")
            body = await response.json()
    return str(body.get("text", "")).strip()


#: after a refusal Groq is asked again this much later
REFUSED_RETRY = timedelta(minutes=30)


class AceSTTService(WhisperSTTService):
    """Local Whisper (pipecat) with Groq in front of it.

    Every transcript is ``finalized``: a segment is transcribed once, whole, after Noah's pause. Without the
    flag pipecat's turn-stop waited until speech end + its default 1.0 s TTFS budget although the text had
    arrived after ~0.4 s (20.11., ``TurnAnalyzerUserTurnStopStrategy``) — ~0.4 s on every sentence."""

    _keep_dir: Path | None = None  # class default: some tests build the service without ``__init__``

    def __init__(
        self,
        *,
        key: Callable[[str], str | None],
        cloud_allowed: Callable[[], bool],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        transcribe: Callable[..., Any] = groq_transcribe,
        keep_dir: Path | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._keep_dir = keep_dir
        self._key = key
        # Privat-Modus off AND providers.yaml allows groq_stt for personal
        self._cloud_allowed = cloud_allowed
        self._now = now
        self._transcribe = transcribe
        #: refused (401/402/403) → local until then; a fixed key or account works again (Codex 28.06)
        self._refused_until: datetime | None = None
        self._paused_until: datetime | None = None
        #: "groq" or "local" — which engine understood the last sentence (latency log)
        self.last_engine = "local"

    def _cloud_usable(self) -> str | None:
        if not self._cloud_allowed():
            return None
        if self._refused_until is not None and self._now() < self._refused_until:
            return None
        if self._paused_until is not None:
            if self._now() < self._paused_until:
                return None
            self._paused_until = None
        return self._key("GROQ_API_KEY") or None

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame]:
        if self._keep_dir is not None and self._cloud_allowed():  # cloud_allowed is False in Privat-Modus
            try:
                keep_utterance(self._keep_dir, audio)
            except Exception as exc:
                logger.warning(f"Satz nicht abgelegt ({type(exc).__name__})")
        key = self._cloud_usable()
        if key is not None:
            try:
                text = await self._transcribe(key, audio)
            except CloudRefused as exc:
                logger.warning(f"{exc} — Verstehen ab jetzt lokal")
                self._refused_until = self._now() + REFUSED_RETRY
                REFUSED.add("groq")
            except CloudExhausted as exc:
                self._paused_until = next_quota_reset(self._now())
                logger.warning(f"{exc} — lokal bis {self._paused_until:%H:%M} UTC")
            except Exception as exc:  # noqa: BLE001 — timeout/network: this sentence goes local, never lost
                logger.warning(f"Groq-Verstehen fehlgeschlagen ({type(exc).__name__}: {exc}) — lokal")
                CLOUD_TRIES.append(False)
            else:
                CLOUD_TRIES.append(bool(text))
                text = join_spelled(text)
                if text:
                    REFUSED.discard("groq")
                    self.last_engine = "groq"
                    await self._handle_transcription(text, True, Language.DE)
                    logger.debug(f"Transcription (Groq): {len(text)} Zeichen")  # never the words
                    yield TranscriptionFrame(
                        text, self._user_id, time_now_iso8601(), Language.DE, finalized=True
                    )
                    return
                logger.info("Groq hat nichts verstanden — lokal nachgehört")
        self.last_engine = "local"
        async for frame in super().run_stt(audio):
            if isinstance(frame, TranscriptionFrame):
                frame.finalized = True
                frame.text = join_spelled(frame.text)
            yield frame
