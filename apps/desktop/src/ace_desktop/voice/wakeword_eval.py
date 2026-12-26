"""Wake word acceptance (M7, PLAN §9): does a model reach ≥ 19/20 hits and < 1 false trigger per hour?

* **Hits:** a folder of short recordings of Noah saying the wake word (any audio format ffmpeg reads). Each
  clip is fed alone (fresh detector, one second of silence after it) — a hit is a detection.
* **False triggers:** one or more long recordings WITHOUT the wake word (German TV, podcasts, ≥ 1 hour in
  total), streamed through the detector exactly like the live sleep mode (80 ms chunks, the refractory
  second included). Every detection is a false trigger; the times are listed so they can be listened to.

Everything runs locally (ffmpeg decodes to 16 kHz mono). Nothing is uploaded.

    uv run python -m ace_desktop.voice.wakeword_eval --model hey_jarvis_v0.1 --positives D:\\ace_clips ^
        --negatives D:\\tv_1h.mp3
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .wakeword import CHUNK, SAMPLE_RATE, WakeWordDetector

HITS_NEEDED = (19, 20)  # PLAN §9: ≥ 19 of 20
MAX_FALSE_PER_HOUR = 1.0
MIN_NEGATIVE_HOURS = 1.0
AUDIO = (".wav", ".mp3", ".m4a", ".ogg", ".flac", ".opus", ".webm", ".mp4")


def decode(path: Path) -> np.ndarray:
    """Any audio file → 16 kHz mono int16 via ffmpeg (local)."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError("ffmpeg fehlt.")
    done = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
        capture_output=True,
        timeout=3600,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"{path.name} ließ sich nicht lesen.")
    return np.frombuffer(done.stdout, dtype=np.int16)


@dataclass
class Report:
    hits: int = 0
    clips: int = 0
    missed: list[str] = field(default_factory=list)
    negative_hours: float = 0.0
    false_triggers: list[tuple[str, float]] = field(default_factory=list)  # (file, second)

    @property
    def false_per_hour(self) -> float:
        return len(self.false_triggers) / self.negative_hours if self.negative_hours else float("inf")

    @property
    def hits_ok(self) -> bool:
        needed, of = HITS_NEEDED
        return self.clips >= of and self.hits / self.clips >= needed / of

    @property
    def false_ok(self) -> bool:
        return self.negative_hours >= MIN_NEGATIVE_HOURS and self.false_per_hour < MAX_FALSE_PER_HOUR

    @property
    def passed(self) -> bool:
        return self.hits_ok and self.false_ok

    def text(self) -> str:
        lines = [
            f"Treffer: {self.hits}/{self.clips} (nötig: {HITS_NEEDED[0]}/{HITS_NEEDED[1]}) "
            f"{'✓' if self.hits_ok else '✗'}",
            f"Fehlauslöser: {len(self.false_triggers)} in {self.negative_hours:.2f} h = "
            f"{self.false_per_hour:.2f}/h "
            f"(nötig: < {MAX_FALSE_PER_HOUR}/h bei ≥ {MIN_NEGATIVE_HOURS} h) {'✓' if self.false_ok else '✗'}",
        ]
        lines += [f"  verpasst: {name}" for name in self.missed]
        lines += [f"  ausgelöst: {name} bei {second:.0f} s" for name, second in self.false_triggers[:50]]
        lines.append("ABNAHME ERFÜLLT" if self.passed else "Abnahme NICHT erfüllt")
        return "\n".join(lines)


def evaluate(
    detector: Callable[[], WakeWordDetector],
    positives: list[tuple[str, np.ndarray]],
    negatives: list[tuple[str, np.ndarray]],
) -> Report:
    report = Report()
    silence = np.zeros(SAMPLE_RATE, dtype=np.int16)
    for name, audio in positives:
        report.clips += 1
        found = detector()
        clip = np.concatenate((silence, audio, silence))
        if any(found.detected(clip[i : i + CHUNK]) for i in range(0, len(clip), CHUNK)):
            report.hits += 1
        else:
            report.missed.append(name)
    for name, audio in negatives:
        listen = detector()  # one stream per recording, like the live sleep mode
        report.negative_hours += len(audio) / SAMPLE_RATE / 3600
        for i in range(0, len(audio), CHUNK):
            if listen.detected(audio[i : i + CHUNK]):
                report.false_triggers.append((name, i / SAMPLE_RATE))
    return report


def _files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for path in paths:
        out += sorted(p for p in path.iterdir() if p.suffix.lower() in AUDIO) if path.is_dir() else [path]
    return out


def main(argv: list[str] | None = None) -> int:
    from . import assets

    if hasattr(sys.stdout, "reconfigure"):  # ✓/✗ on a cp1252 console; redirected stdout stays as is
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Weckwort-Abnahme (PLAN §9)")
    parser.add_argument(
        "--model", default="hey_jarvis_v0.1", help="Modellname in models/wakeword (ohne .onnx)"
    )
    parser.add_argument("--model-path", type=Path, default=None, help="Datei (.onnx/.npz) statt --model")
    parser.add_argument("--positives", type=Path, required=True, help="Ordner mit Aufnahmen des Weckworts")
    parser.add_argument(
        "--negatives", type=Path, nargs="+", required=True, help="lange Aufnahmen ohne Weckwort"
    )
    args = parser.parse_args(argv)
    models = assets.models_dir() / "wakeword"
    clips = sorted(p for p in args.positives.iterdir() if p.suffix.lower() in AUDIO)
    report = evaluate(
        lambda: WakeWordDetector(models, args.model, model_path=args.model_path),
        [(p.name, decode(p)) for p in clips],
        [(p.name, decode(p)) for p in _files(args.negatives)],  # folders too (Codex round 1)
    )
    print(report.text())
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
