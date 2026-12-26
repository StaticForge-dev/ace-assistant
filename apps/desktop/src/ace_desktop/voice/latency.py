"""Per-stage latency of every voice turn (PLAN §9): VAD end → transcript → decision → first audio out of
the TTS on the server → **hörbar** in Ace-OS (the HUD reports when the first sample was audible there, its own
line ``{"audible_ms": …}`` per answer). The loudspeaker/headset buffer after the PC is not in it.

Sits between the TTS and the output transport; the first audio frame after a finished user turn closes
the measurement. One JSON line per turn in ``data/voice_latency.jsonl`` and a status message to the page.
``summary`` gives P50/P95 for ``ace voice latency``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from pipecat.frames.frames import Frame, OutputTransportMessageUrgentFrame, TTSAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..latency_view import percentiles
from . import claude_voice
from .brain import AceBrain

AUDIBLE_WAIT_S = 10.0  # the HUD gives up after 5 s (audible.ts); later answers belong to another turn
MAX_AUDIBLE_MS = 10_000


def _ms(start: float | None, end: float | None) -> float | None:
    return None if start is None or end is None else round((end - start) * 1000)


class LatencyTracker(FrameProcessor):
    def __init__(
        self,
        brain: AceBrain,
        log_path: Path,
        engine: Callable[[], str],
        clock: Callable[[], float],
        stt: Callable[[], str] = lambda: "",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._brain, self._path, self._engine, self._clock = brain, log_path, engine, clock
        self._stt = stt
        self._closed: object | None = None
        #: the last measured answer, until the HUD says when it became audible (or AUDIBLE_WAIT_S passed)
        self._open: tuple[str, float, dict[str, Any]] | None = None

    def _write(self, record: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    def audible(self, message: Any) -> None:
        """The HUD's ``{"type": "audible", "id", "delay_ms"}`` (hud voice/audible.ts): first audible sample
        after the ``latency`` message with that id. Only for the answer still open, only a plausible number.

        No shared clock: the server knows when it sent (first frame) and when the report came back; that span
        minus the HUD's own delay is the round trip, half of it is counted as the way there (``rtt_ms`` is
        logged as the uncertainty — on one PC a few ms; Codex r1)."""
        if not isinstance(message, dict) or message.get("type") != "audible" or self._open is None:
            return
        delay = message.get("delay_ms")
        if not isinstance(delay, int | float) or isinstance(delay, bool) or not 0 <= delay <= MAX_AUDIBLE_MS:
            return
        measurement, sent, record = self._open
        if message.get("id") != measurement:  # an older answer's late report: never booked onto this one
            return
        self._open = None
        span_ms = (self._clock() - sent) * 1000
        rtt = span_ms - delay
        if span_ms > AUDIBLE_WAIT_S * 1000 or rtt < 0 or record.get("total_ms") is None:
            return
        self._write(
            {
                "ts": record["ts"],
                "path": record["path"],
                "audible_ms": record["total_ms"] + round(delay + rtt / 2),
                "rtt_ms": round(rtt),
            }
        )

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        turn = self._brain.turn
        if (
            isinstance(frame, TTSAudioRawFrame)
            and turn.vad_stop is not None
            and turn.transcript is not None
            and not getattr(self._brain, "backchannel_live", False)  # a „mhm“ is playing, not the answer
            and self._closed is not turn
        ):
            self._closed = turn
            now = self._clock()
            record = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "path": turn.path,
                "stt_ms": _ms(turn.vad_stop, turn.transcript),
                "brain_ms": _ms(turn.transcript, turn.decided),
                "tts_first_audio_ms": _ms(turn.decided or turn.transcript, now),
                "total_ms": _ms(turn.vad_stop, now),
                "engine": self._engine(),
                "stt": self._stt(),
                "text_ms": _ms(turn.decided, turn.marks.get("text")),
            }
            if turn.path.startswith("llm"):
                record.update(claude_voice.TURN_STATS)
            self._write(record)
            measurement = uuid.uuid4().hex[:12]
            self._open = (measurement, now, record)
            await self.push_frame(
                OutputTransportMessageUrgentFrame(message={"type": "latency", "id": measurement, **record})
            )
        await self.push_frame(frame, direction)


def summary(log_path: Path) -> str:
    if not log_path.exists():
        return "Noch keine Messungen — erst mit Ace sprechen (ace voice serve)."
    rows = [json.loads(line) for line in log_path.read_text("utf-8").splitlines() if line.strip()]
    answers = sum(1 for r in rows if r.get("total_ms") is not None)
    lines = [
        f"{answers} Antworten gemessen (Ende deines Satzes → erstes Audio am Server; audible_ms = hörbar in "
        "Ace-OS, ohne Lautsprecher-Puffer):"
    ]
    for key in ("stt_ms", "brain_ms", "tts_first_audio_ms", "total_ms", "audible_ms"):
        pair = percentiles(sorted(r[key] for r in rows if r.get(key) is not None))
        if pair is None:
            continue
        lines.append(f"  {key:<20} P50 {pair[0]:6.0f} ms   P95 {pair[1]:6.0f} ms")
    return "\n".join(lines)
