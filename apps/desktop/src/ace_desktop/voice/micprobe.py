"""Why did barge-in not work?.

Barge-in needs the VAD to hear Noah WHILE Ace speaks. With a headset that works; over speakers the
browser's echo canceller can suppress everything that arrives while Ace's own voice plays — then no
``VADUserStartedSpeakingFrame`` is ever produced and the brain has nothing to react to.

This processor sits right behind the transport input and writes one line per second of Ace speaking:
how much microphone audio arrived, how loud it was, and whether the VAD called it speech. That says
which of the two it is — silence from the echo canceller, or a problem further down the pipeline.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import numpy as np
from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

REPORT_SECS = 1.0
QUIET_PEAK = 300


class MicProbe(FrameProcessor):
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        report: Callable[[str], None] = logger.info,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._clock, self._report = clock, report
        self._speaking = False
        self._frames = 0
        self._peak = 0
        self._vad_hits = 0
        self._since = 0.0

    def _reset(self, now: float) -> None:
        self._frames, self._peak, self._vad_hits, self._since = 0, 0, 0, now

    def _line(self) -> str:
        if not self._frames:
            return "Ace spricht: das Mikrofon liefert NICHTS — Barge-in unmöglich (Browser-Mikro prüfen)"
        quiet = " (zu leise für die Spracherkennung — Echo-Unterdrückung? Headset probieren)"
        return (
            f"Ace spricht: {self._frames} Mikro-Frames, Spitze {self._peak}, "
            f"VAD-Start {self._vad_hits}×" + ("" if self._peak >= QUIET_PEAK or self._vad_hits else quiet)
        )

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        now = self._clock()
        if isinstance(frame, BotStartedSpeakingFrame):
            self._speaking = True
            self._reset(now)
        elif isinstance(frame, BotStoppedSpeakingFrame):
            if self._speaking:
                self._report(self._line())
            self._speaking = False
        elif self._speaking:
            if isinstance(frame, VADUserStartedSpeakingFrame):
                self._vad_hits += 1
            elif isinstance(frame, InputAudioRawFrame):
                pcm = np.frombuffer(frame.audio, dtype=np.int16)
                self._frames += 1
                self._peak = max(self._peak, int(np.abs(pcm).max()) if pcm.size else 0)
            if now - self._since >= REPORT_SECS:
                self._report(self._line())
                self._reset(now)
        await self.push_frame(frame, direction)
