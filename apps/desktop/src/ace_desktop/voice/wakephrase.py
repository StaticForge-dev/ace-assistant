"""Wake phrase "(Ace,) wach auf" while Ace sleeps.

Until Ace's own "Ace" wake word model is trained (M7), Noah wakes him with a whole sentence: Whisper
often mishears the single word "Ace", a full "wach auf" it gets right. Everything stays on the PC:

    sleeping audio → Silero VAD cuts out one short utterance → local Whisper → text check → wake

Short utterances are transcribed whole. Longer sound (music, a stream, TV) used to be dropped whole — and
Noah's "Ace, wach auf" spoken over it with it (Noah 2026-09-25: "wenn ich sage Ace wach auf, wacht er
nicht auf"). Now the last ``TAIL_SECS`` of long sound are checked when it ends, and every ``ROLL_SECS``
while it goes on. Measured 2026-09-25 (Piper over 14 s of stream talk): 3 s windows missed the phrase,
2 s every 1 s caught it twice, no false wake. One check at a time bounds the CPU.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable

import numpy as np

from .wakeword import SAMPLE_RATE

FRAME = 512  # Silero VAD needs exactly 512 samples at 16 kHz (32 ms)
MIN_SECS = 0.35  # shorter blips (clicks, "mhm") are no phrase
MAX_SECS = 4.0
END_SILENCE_SECS = 0.45
PRE_ROLL_SECS = 0.25  # keep the onset the VAD notices a little late
TAIL_SECS = 2.0  # of long sound, only the newest part can hold a wake phrase (3 s: Whisper wrote the stream)
ROLL_SECS = 1.0  # during endless sound: look this often (one check at a time — Whisper paces itself)

# "wach auf", "wache auf", "wachauf", "Ace, wach auf!" — never the bare name, never "aufwachen" in a story.
_PHRASE = re.compile(r"(?:^|\s)wach(?:e|t)?\s?auf(?:$|\s)")


def is_wake_phrase(text: str) -> bool:
    normal = re.sub(r"[^\wäöüß]+", " ", text.lower()).strip()
    return bool(_PHRASE.search(normal))


class PhraseSpotter:
    """Feed 16 kHz mono int16 audio; ``feed`` returns the finished short utterances in it."""

    def __init__(self, speech_prob: Callable[[np.ndarray], float], *, threshold: float = 0.5) -> None:
        self._prob = speech_prob
        self._threshold = threshold
        self._pre = int(PRE_ROLL_SECS * SAMPLE_RATE / FRAME) + 1
        self._end = int(END_SILENCE_SECS * SAMPLE_RATE / FRAME) + 1
        self._max = int(MAX_SECS * SAMPLE_RATE)
        self._min = int(MIN_SECS * SAMPLE_RATE)
        self._tail = int(TAIL_SECS * SAMPLE_RATE / FRAME) + 1
        self._roll = int(ROLL_SECS * SAMPLE_RATE)
        self.reset()

    def reset(self) -> None:
        self._pending = np.zeros(0, dtype=np.int16)
        self._before: deque[np.ndarray] = deque(maxlen=self._pre)
        self._segment: list[np.ndarray] = []
        self._speech = 0  # samples of actual speech in the current segment
        self._silence = 0  # frames of silence since the last speech
        self._too_long = False
        self._since_roll = 0  # samples since the last rolling look into long sound

    def feed(self, pcm: np.ndarray) -> list[np.ndarray]:
        self._pending = np.concatenate((self._pending, pcm.astype(np.int16)))
        done: list[np.ndarray] = []
        while len(self._pending) >= FRAME:
            frame, self._pending = self._pending[:FRAME], self._pending[FRAME:]
            if (segment := self._step(frame)) is not None:
                done.append(segment)
        return done

    def _step(self, frame: np.ndarray) -> np.ndarray | None:
        speaking = self._prob(frame) >= self._threshold
        if not self._segment:
            if speaking:
                self._segment = [*self._before, frame]
                self._speech, self._silence = FRAME, 0
            else:
                self._before.append(frame)
            return None
        self._segment.append(frame)
        if speaking:
            self._speech += FRAME
            self._silence = 0
        else:
            self._silence += 1
        if not self._too_long and len(self._segment) * FRAME > self._max:
            self._too_long, self._since_roll = True, 0
        if self._too_long:
            self._segment = self._segment[-self._tail :]  # only the newest seconds of long sound matter
            self._since_roll += FRAME
            if self._silence == 0 and self._since_roll >= self._roll:  # only while there IS sound
                self._since_roll = 0
                return np.concatenate(self._segment)  # still going on: look at the newest part now
        if self._silence < self._end:
            return None
        segment, speech = np.concatenate(self._segment), self._speech
        self._segment, self._too_long, self._speech, self._silence = [], False, 0, 0
        self._before.clear()
        if speech < self._min:
            return None
        return segment


def silero_speech_prob() -> Callable[[np.ndarray], float]:
    """Silero VAD from the pipecat package (no download) as a per-frame speech probability."""
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    vad = SileroVADAnalyzer(sample_rate=SAMPLE_RATE)
    vad.set_sample_rate(SAMPLE_RATE)

    def prob(frame: np.ndarray) -> float:
        return float(np.asarray(vad.voice_confidence(frame.astype(np.int16).tobytes())).reshape(-1)[0])

    return prob


def whisper_transcriber(model: object) -> Callable[[np.ndarray], str]:
    """Use the Whisper model the STT already loaded (no second copy in RAM). Blocking — run in a thread."""

    def transcribe(pcm: np.ndarray) -> str:
        audio = pcm.astype(np.float32) / 32768.0
        segments, _ = model.transcribe(  # type: ignore[attr-defined]
            audio,
            language="de",
            beam_size=1,
            hotwords="Ace, wach auf",
            vad_filter=False,
            condition_on_previous_text=False,
        )
        return " ".join(s.text for s in segments if s.no_speech_prob < 0.6)

    return transcribe
