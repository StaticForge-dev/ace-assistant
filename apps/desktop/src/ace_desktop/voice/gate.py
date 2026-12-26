"""Sleep / conversation mode (PLAN §9 steps 1–2).

Sleeping: microphone audio goes only into the local wake word detector — nothing reaches STT, the
brain or the network. Awake (conversation mode): audio flows on, no "Ace" needed per sentence. Ace
falls asleep again after ``IDLE_SECS`` without anyone speaking, or when the brain calls ``sleep``
("danke, das war's"). The HUD/hotkey (M4) wakes it via ``wake``; so does the spoken phrase
"(Ace,) wach auf", recognised locally by ``wakephrase`` next to the wake word model.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import numpy as np
from loguru import logger
from pipecat.frames.frames import (
    BotSpeakingFrame,
    BotStartedSpeakingFrame,
    Frame,
    InputAudioRawFrame,
    OutputTransportMessageUrgentFrame,
    TranscriptionFrame,
    UserSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from .wakephrase import PhraseSpotter, is_wake_phrase
from .wakeword import SAMPLE_RATE

IDLE_SECS = 30.0
#: Asleep, Ace may still speak (reminders, announcements): his own voice and its echo never wake him
#: (Codex 28.10). The output sends BotSpeakingFrame upstream every 0.2 s while audio goes out.
ECHO_TAIL_SECS = 1.0
_ACTIVITY = (VADUserStartedSpeakingFrame, UserSpeakingFrame, BotSpeakingFrame, TranscriptionFrame)
_BOT_AUDIO = (BotStartedSpeakingFrame, BotSpeakingFrame)


class Detector:  # protocol of wakeword.WakeWordDetector used here
    def detected(self, pcm: bytes | np.ndarray) -> bool: ...
    def reset(self) -> None: ...


class WakeGate(FrameProcessor):
    def __init__(
        self,
        detector: Detector,
        *,
        idle_secs: float = IDLE_SECS,
        clock: Callable[[], float] = time.monotonic,
        on_state: Callable[[str, str], Awaitable[None]] | None = None,
        start_awake: bool = False,
        spotter: PhraseSpotter | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._detector = detector
        self._idle = idle_secs
        self._clock = clock
        self._on_state = on_state
        self.state = "awake" if start_awake else "sleeping"
        self._last_activity = clock()
        self._spotter = spotter
        #: Set once the STT has loaded Whisper (blocking; runs in a thread). None → wake word only.
        self.transcribe: Callable[[np.ndarray], str] | None = None
        self._checking: asyncio.Task[None] | None = None
        self._waiting: np.ndarray | None = None  # the newest utterance heard while one was being checked
        #: Bumped on every wake/sleep: a phrase heard before a state change must not act after it.
        self._generation = 0
        self._bot_audio_at: float | None = None  # last time Ace's own voice went out

    async def wake(self, reason: str, *, confirm: bool = False) -> None:
        """``confirm``: announce even when already awake — the HUD button uses it, so a HUD that shows the
        wrong state is corrected by the next press instead of staying stuck."""
        self._last_activity = self._clock()
        if self.state != "awake":
            self.state = "awake"
            self._generation += 1
            await self._announce(reason)
        elif confirm:
            await self._announce(reason)

    async def sleep(self, reason: str, *, confirm: bool = False) -> None:
        if self.state != "sleeping":
            self.state = "sleeping"
            self._generation += 1
            self._detector.reset()
            self._waiting = None
            if self._spotter is not None:
                self._spotter.reset()
            await self._announce(reason)
        elif confirm:
            await self._announce(reason)

    async def _announce(self, reason: str) -> None:
        await self.push_frame(
            OutputTransportMessageUrgentFrame(
                message={"type": "state", "state": self.state, "reason": reason}
            )
        )
        if self._on_state is not None:
            await self._on_state(self.state, reason)

    def _echo(self) -> bool:
        return self._bot_audio_at is not None and self._clock() - self._bot_audio_at < ECHO_TAIL_SECS

    def _spot(self, pcm: np.ndarray) -> None:
        """Hand a finished utterance to Whisper — one at a time; while one is checked, the NEWEST waiting one
        comes next."""
        if self._spotter is None or self.transcribe is None:
            return
        for segment in self._spotter.feed(pcm):
            if self._checking is None or self._checking.done():
                self._checking = asyncio.create_task(self._check_phrase(segment))
            else:
                self._waiting = segment

    async def _check_phrase(self, segment: np.ndarray) -> None:
        transcribe, generation = self.transcribe, self._generation
        if transcribe is None:
            return
        try:
            text = await asyncio.to_thread(transcribe, segment)
        except Exception as exc:  # noqa: BLE001 — a broken check must not kill the sleeping gate
            logger.warning(f"Weck-Satz nicht prüfbar: {exc}")
            text = ""
        logger.debug(f"Tor schläft, gehört: {len(text.strip())} Zeichen")  # never the words (Codex 28.03)
        if self.state == "sleeping" and generation == self._generation and is_wake_phrase(text):
            self._waiting = None
            await self.wake("wakephrase")
            return
        waiting, self._waiting = self._waiting, None
        if waiting is not None and self.state == "sleeping":
            self._checking = asyncio.create_task(self._check_phrase(waiting))

    async def cleanup(self) -> None:
        if self._checking is not None:
            self._checking.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._checking
        await super().cleanup()

    def _probe(self, frame: InputAudioRawFrame, pcm: np.ndarray) -> None:
        """Every ~2 s while asleep: does audio arrive, in which format, how loud (mic trouble-shooting)."""
        if dump := os.environ.get("ACE_VOICE_DUMP"):  # raw 16 kHz int16 of what the gate hears (debugging)
            with open(dump, "ab") as fh:
                fh.write(pcm.astype(np.int16).tobytes())
        self._probe_frames = getattr(self, "_probe_frames", 0) + 1
        self._probe_peak = max(getattr(self, "_probe_peak", 0), int(np.abs(pcm).max()) if pcm.size else 0)
        if self._clock() - getattr(self, "_probe_at", 0.0) >= 2.0:
            logger.debug(
                f"Tor schläft: {self._probe_frames} Audio-Frames, {frame.sample_rate} Hz, "
                f"{frame.num_channels} Kanal, {len(frame.audio)} Bytes/Frame, Spitze {self._probe_peak}"
            )
            self._probe_at, self._probe_frames, self._probe_peak = self._clock(), 0, 0

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, _ACTIVITY):
            self._last_activity = self._clock()
        if isinstance(frame, _BOT_AUDIO):
            if not self._echo():  # Ace starts talking: half-heard audio before it never joins his echo
                self._generation += 1  # … and a check still running never wakes him during it (Codex r1)
                self._detector.reset()
                self._waiting = None
                if self._spotter is not None:
                    self._spotter.reset()
            self._bot_audio_at = self._clock()
        if isinstance(frame, InputAudioRawFrame) and direction == FrameDirection.DOWNSTREAM:
            if self.state == "sleeping":
                pcm = np.frombuffer(frame.audio, dtype=np.int16)
                if frame.num_channels > 1:
                    pcm = pcm[:: frame.num_channels]
                if frame.sample_rate != SAMPLE_RATE:
                    import soxr

                    pcm = soxr.resample(pcm, frame.sample_rate, SAMPLE_RATE).astype(np.int16)
                self._probe(frame, pcm)
                if self._echo():
                    return  # Ace's own voice (or its echo) is in the room: heard by nobody
                if self._detector.detected(pcm):
                    await self.wake("wakeword")
                else:
                    self._spot(pcm)
                return  # asleep: the audio stops here
            if self._clock() - self._last_activity > self._idle:
                await self.sleep("idle")
                return
        await self.push_frame(frame, direction)
