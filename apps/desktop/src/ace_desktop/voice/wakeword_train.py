"""Train Ace's own wake word „Ace“ / „Hey Ace“ (PLAN §9 step 1, M7) — on this PC's CPU, no new dependencies.

openWakeWord's own trainer needs PyTorch + an English-only data pipeline (plugin check 2026-10-17); here the
classifier is small enough to train with numpy, and the features come from the SAME front end the live
detector uses (``wakeword.EmbeddingStream``), so training and listening cannot drift apart.

1. **Positives (synthetic):** „Ace“, „Hey Ace“ … spoken by many Edge neural voices (English + German
   multilingual, so „Ace“ is said the English way) at several speeds/pitches, plus — optional — Noah's own
   TRAINING recordings. Only the wake word itself goes to Edge (``--offline`` = Piper only).
2. **Negatives:** confusable German words and everyday sentences (Piper, local + Edge German voices) and real
   long recordings without the wake word (TV, podcasts, gaming streams — ``--negatives``).
3. **Augmentation (numpy):** speed ±8 %, gain, room echo, background from the real negatives at 3–20 dB SNR.
4. **Training:** standardise → 2 ReLU layers → sigmoid, Adam, negatives weighted higher (false wake-ups are
   worse than a repeat), early stop on a validation split. Result: ``ace.npz`` (``wakeword.NumpyClassifier``).
5. **Held-out acceptance:** the model is measured with ``wakeword_eval`` on recordings it NEVER saw — Noah's
   20 test clips and ≥ 1 h of other audio. The script refuses any file that is in both sets (same bytes).
   ``report.txt`` says „ABNAHME ERFÜLLT“ or not; switching Ace to the new model stays a separate step.

    uv run python -m ace_desktop.voice.wakeword_train --negatives D:\\tv_train ^
        --test-positives D:\\ace_clips --test-negatives D:\\tv_1h.mp3

Everything except the Edge synthesis of the short phrases runs locally; nothing of Noah's audio leaves the PC.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import sys
import time
import wave
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np

from .wakeword import (
    _EMBEDDINGS,
    CHUNK,
    NPZ_FORMAT,
    SAMPLE_RATE,
    EmbeddingStream,
    NumpyClassifier,
    WakeWordDetector,
)
from .wakeword_eval import AUDIO, Report, decode, evaluate

POSITIVES = ("Ace", "Ace.", "Ace!", "Ace?", "Hey Ace", "Hey, Ace!", "Hey Ace.", "Okay Ace")
#: sound-alikes and everyday German — what Ace must NOT wake on („Eis halt“ once stopped him, M2)
CONFUSABLES = (
    "Eis", "Eis halt", "Ass", "Es", "Ess", "Eins", "Reis", "Preis", "weiß", "heiß", "Gleis", "leise",
    "Hase", "Base", "Vase", "Case", "Face", "Race", "Basis", "Hey", "Hey du", "Hey Jakob", "hey Alexa",
    "Ach so", "Achso", "aha", "Ehe", "Asien", "Acer", "Essen", "eh", "ey", "Hey Mann", "Mais",
    "Mach das Fenster auf", "Was gibt es heute zu essen?", "Ich bin gleich wieder da.",
    "Das ist echt nice.", "Na, bist du wach?", "Eiscreme", "Ehrlich gesagt keine Ahnung.",
    "Wie spät ist es?", "Spiel mal Musik", "Lass uns gehen.", "Eisbär", "Weißt du was?",
)  # fmt: skip
EDGE_VOICES = (
    "en-US-GuyNeural", "en-US-JennyNeural", "en-US-AriaNeural", "en-US-DavisNeural", "en-US-AndrewNeural",
    "en-US-EmmaNeural", "en-GB-RyanNeural", "en-GB-SoniaNeural", "en-GB-ThomasNeural", "en-AU-WilliamNeural",
    "en-AU-NatashaNeural", "en-CA-LiamNeural", "en-IE-ConnorNeural", "en-IN-PrabhatNeural",
    "de-DE-FlorianMultilingualNeural", "de-DE-SeraphinaMultilingualNeural",
)  # fmt: skip
EDGE_DE = ("de-DE-ConradNeural", "de-DE-KatjaNeural", "de-DE-KillianNeural", "de-DE-AmalaNeural")
PROSODY = (("+0%", "+0Hz"), ("-15%", "-4Hz"), ("+15%", "+4Hz"), ("-5%", "+8Hz"), ("+8%", "-8Hz"))
#: windows labelled positive: the chunk in which the phrase ends and the next ones (the live detector fires
#: there and needs two in a row, ``CONFIRM_CHUNKS``)
POSITIVE_OFFSETS = (0, 1, 2)
NEGATIVE_STRIDE = 3  # every 3rd window of the long recordings (neighbours are nearly identical)
#: decoded negatives kept in memory (int16: ~115 MB per hour) — more is read no further, and said so
MAX_NEGATIVE_HOURS = 6.0
MAX_NEGATIVE_WINDOWS = 120_000  # ~0.7 GB as float32 — Ace keeps running meanwhile
HIDDEN = (64, 32)
NEGATIVE_WEIGHT = 4.0


class TrainError(RuntimeError):
    """German, for Noah."""


# --- audio --------------------------------------------------------------------------------------------------
def resample(pcm: np.ndarray, rate: int) -> np.ndarray:
    if rate == SAMPLE_RATE:
        return pcm.astype(np.int16)
    import soxr

    return np.clip(soxr.resample(pcm.astype(np.float32), rate, SAMPLE_RATE), -32768, 32767).astype(np.int16)


def trim(pcm: np.ndarray, floor: float = 0.06) -> np.ndarray:
    """Cut leading/trailing silence (10 ms frames below ``floor`` × the loudest frame)."""
    frames = len(pcm) // 160
    if frames == 0:
        return pcm
    rms = np.sqrt(np.mean(pcm[: frames * 160].astype(np.float32).reshape(frames, 160) ** 2, axis=1))
    loud = np.flatnonzero(rms >= floor * max(float(rms.max()), 1.0))
    return pcm[loud[0] * 160 : (loud[-1] + 1) * 160] if len(loud) else pcm[:0]


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def audio_files(paths: Iterable[Path]) -> list[Path]:
    """Files as given, folders → their audio files (sorted, not recursive)."""
    out: list[Path] = []
    for path in paths:
        if path.is_dir():
            out += sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in AUDIO)
        elif path.is_file():
            out.append(path)
        else:
            raise TrainError(f"{path} gibt es nicht.")
    return out


def check_held_out(train: list[Path], test: list[Path]) -> None:
    """Held-out means held out: the same recording (same bytes) never in training AND test."""
    seen = {file_hash(p): p for p in train}
    for path in test:
        twin = seen.get(file_hash(path))
        if twin is not None:
            raise TrainError(f"{path.name} steckt auch im Training ({twin}) — Test wäre nicht ehrlich.")


# --- synthesis ----------------------------------------------------------------------------------------------
Synth = Callable[[str], np.ndarray]  # text → 16 kHz int16


def edge_synth(voice: str, rate: str, pitch: str) -> Synth:
    def run(text: str) -> np.ndarray:
        import edge_tts

        async def fetch() -> bytes:
            data = bytearray()
            async for chunk in edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).stream():
                if chunk["type"] == "audio" and chunk["data"]:
                    data += chunk["data"]
            return bytes(data)

        mp3 = asyncio.run(asyncio.wait_for(fetch(), 30))
        import av

        out = []
        with av.open(io.BytesIO(mp3)) as container:
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            for frame in container.decode(audio=0):
                out += [r.to_ndarray().reshape(-1) for r in resampler.resample(frame)]
            out += [r.to_ndarray().reshape(-1) for r in resampler.resample(None)]  # flush
        return np.concatenate(out).astype(np.int16) if out else np.zeros(0, np.int16)

    return run


def piper_synth(model: Path, length_scale: float, noise_scale: float) -> Synth:
    from piper import PiperVoice, SynthesisConfig

    voice = PiperVoice.load(str(model))
    config = SynthesisConfig(length_scale=length_scale, noise_scale=noise_scale, noise_w_scale=0.8)

    def run(text: str) -> np.ndarray:
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as out:
            voice.synthesize_wav(text, out, syn_config=config)
        buffer.seek(0)
        with wave.open(buffer) as audio:
            rate, pcm = audio.getframerate(), np.frombuffer(audio.readframes(audio.getnframes()), np.int16)
        return resample(pcm, rate)

    return run


@dataclass
class Voices:
    """Which synthesisers make which phrases. ``cache`` keeps every clip, so a second run fetches nothing."""

    positive: list[tuple[str, Synth]] = field(default_factory=list)
    negative: list[tuple[str, Synth]] = field(default_factory=list)

    @classmethod
    def default(cls, models_dir: Path, *, offline: bool) -> Voices:
        voices = cls()
        for model in sorted((models_dir / "piper").glob("*.onnx")):
            for scale in (0.8, 1.0, 1.25):
                voices.negative.append((f"piper:{model.stem}:{scale}", piper_synth(model, scale, 0.667)))
        if not offline:
            for voice in EDGE_VOICES:
                for rate, pitch in PROSODY:
                    voices.positive.append((f"edge:{voice}:{rate}:{pitch}", edge_synth(voice, rate, pitch)))
            for voice in EDGE_DE:
                for rate, pitch in PROSODY[:3]:
                    voices.negative.append((f"edge:{voice}:{rate}:{pitch}", edge_synth(voice, rate, pitch)))
        return voices


def synthesize(
    jobs: list[tuple[str, Synth]], texts: Iterable[str], cache: Path, log: Callable[[str], None]
) -> list[np.ndarray]:
    """Every text in every voice — from the cache or freshly made; a failing voice is skipped and named."""
    cache.mkdir(parents=True, exist_ok=True)
    clips, failed = [], set()
    texts = list(texts)
    for name, synth in jobs:
        for text in texts:
            if name in failed:
                break
            key = hashlib.sha256(f"{name}\n{text}".encode()).hexdigest()[:24]
            path = cache / f"{key}.npy"
            if path.exists():
                pcm = np.load(path, allow_pickle=False)
            else:
                try:
                    pcm = trim(synth(text))
                except Exception as exc:  # noqa: BLE001 — one voice down never stops the training
                    log(f"Stimme {name} übersprungen: {type(exc).__name__}")
                    failed.add(name)
                    continue
                np.save(path, pcm.astype(np.int16), allow_pickle=False)
            if len(pcm) >= SAMPLE_RATE // 10:  # < 100 ms of speech = nothing usable
                clips.append(pcm.astype(np.int16))
    return clips


# --- augmentation -------------------------------------------------------------------------------------------
class Background:
    """Random pieces of the real negative recordings (or quiet noise if there are none)."""

    def __init__(self, recordings: list[np.ndarray], rng: np.random.Generator) -> None:
        self._rec = [r for r in recordings if len(r) > 4 * SAMPLE_RATE]
        self._rng = rng

    def piece(self, n: int) -> np.ndarray:
        if not self._rec or self._rng.random() < 0.2:
            return (self._rng.normal(0, self._rng.uniform(5, 120), n)).astype(np.float32)
        rec = self._rec[self._rng.integers(len(self._rec))]
        start = self._rng.integers(0, max(1, len(rec) - n))
        piece = rec[start : start + n].astype(np.float32)
        return np.pad(piece, (0, n - len(piece)))


def augment(word: np.ndarray, background: Background, rng: np.random.Generator) -> tuple[np.ndarray, int]:
    """word → (clip, sample index where the word ends): speed, echo, gain, background at 3–20 dB SNR."""
    w = word.astype(np.float32)
    speed = rng.uniform(0.92, 1.08)
    w = np.interp(np.arange(0, len(w), speed), np.arange(len(w)), w).astype(np.float32)
    if rng.random() < 0.4:  # a small room: decaying noise as impulse response
        n = int(rng.uniform(0.05, 0.3) * SAMPLE_RATE)
        ir = rng.normal(0, 1, n) * np.exp(-np.linspace(0, rng.uniform(4, 9), n))
        ir[0] = 1.0
        w = np.convolve(w, ir / np.abs(ir).sum() * 2.5)[: len(w) + n // 2].astype(np.float32)
    peak = np.abs(w).max() or 1.0
    w *= rng.uniform(1500, 22000) / peak
    pre = int(rng.uniform(1.4, 2.4) * SAMPLE_RATE)
    post = int(rng.uniform(0.1, 0.5) * SAMPLE_RATE)
    clip = np.concatenate((np.zeros(pre, np.float32), w, np.zeros(post, np.float32)))
    noise = background.piece(len(clip))
    p_word = float(np.mean(w**2)) or 1.0
    p_noise = float(np.mean(noise**2)) or 1.0
    snr = rng.uniform(3, 20) if rng.random() < 0.85 else 40.0
    clip += noise * np.sqrt(p_word / (p_noise * 10 ** (snr / 10)))
    return np.clip(clip, -32768, 32767).astype(np.int16), pre + len(w)


# --- features -----------------------------------------------------------------------------------------------
def windows(stream: EmbeddingStream, audio: np.ndarray) -> Iterator[tuple[int, np.ndarray]]:
    """(chunk index, (16, 96) window) for every complete chunk, exactly as the live detector sees them."""
    stream.reset()
    for i in range(len(audio) // CHUNK):
        window = stream.push(audio[i * CHUNK : (i + 1) * CHUNK])
        if window is not None:
            yield i, window.copy()


def positive_windows(stream: EmbeddingStream, clip: np.ndarray, end: int) -> list[np.ndarray]:
    last = (end - 1) // CHUNK
    wanted = {last + k for k in POSITIVE_OFFSETS}
    return [w for i, w in windows(stream, clip) if i in wanted]


def negative_windows(stream: EmbeddingStream, audio: np.ndarray, stride: int) -> list[np.ndarray]:
    return [w for i, w in windows(stream, audio) if i % stride == 0]


# --- the network --------------------------------------------------------------------------------------------
@dataclass
class Net:
    mean: np.ndarray
    std: np.ndarray
    layers: list[list[np.ndarray]]  # [w, b] each

    def logits(self, x: np.ndarray) -> tuple[np.ndarray, list[np.ndarray]]:
        h = (x - self.mean) / self.std
        acts = [h]
        for i, (w, b) in enumerate(self.layers):
            h = h @ w + b
            if i < len(self.layers) - 1:
                h = np.maximum(h, 0.0)
            acts.append(h)
        return h[:, 0], acts

    def save(self, path: Path) -> None:
        arrays = {"format": np.array([NPZ_FORMAT]), "mean": self.mean, "std": self.std}
        for i, (w, b) in enumerate(self.layers):
            arrays[f"w{i}"], arrays[f"b{i}"] = w.astype(np.float32), b.astype(np.float32)
        tmp = path.with_suffix(".tmp.npz")
        np.savez(tmp, **arrays)
        tmp.replace(path)


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -60, 60)))


def train_net(
    x: np.ndarray,
    y: np.ndarray,
    rng: np.random.Generator,
    *,
    hidden: tuple[int, ...] = HIDDEN,
    epochs: int = 60,
    batch: int = 512,
    lr: float = 1e-3,
    l2: float = 1e-4,
    negative_weight: float = NEGATIVE_WEIGHT,
    patience: int = 8,
    log: Callable[[str], None] = print,
) -> tuple[Net, dict[str, float]]:
    """Weighted binary cross-entropy + Adam; the epoch with the best validation loss is kept."""
    x = x.reshape(len(x), -1).astype(np.float32)
    order = rng.permutation(len(x))
    n_val = max(1, len(x) // 10)
    val, tr = order[:n_val], order[n_val:]
    mean = x[tr].mean(axis=0)
    std = x[tr].std(axis=0) + 1e-3
    sizes = [x.shape[1], *hidden, 1]
    layers = [
        [(rng.normal(0, np.sqrt(2 / a), (a, b))).astype(np.float32), np.zeros(b, np.float32)]
        for a, b in zip(sizes, sizes[1:], strict=False)
    ]
    net = Net(mean.astype(np.float32), std.astype(np.float32), layers)
    m = [[np.zeros_like(p) for p in layer] for layer in layers]
    v = [[np.zeros_like(p) for p in layer] for layer in layers]
    weight = np.where(y > 0.5, 1.0, negative_weight).astype(np.float32)
    best, best_loss, bad, step = None, float("inf"), 0, 0

    def loss_of(idx: np.ndarray) -> float:
        z, _ = net.logits(x[idx])
        p = np.clip(_sigmoid(z), 1e-7, 1 - 1e-7)
        return float(np.mean(-weight[idx] * (y[idx] * np.log(p) + (1 - y[idx]) * np.log(1 - p))))

    for epoch in range(epochs):
        rng.shuffle(tr)
        for start in range(0, len(tr), batch):
            idx = tr[start : start + batch]
            z, acts = net.logits(x[idx])
            grad = ((_sigmoid(z) - y[idx]) * weight[idx] / len(idx))[:, None].astype(np.float32)
            step += 1
            for i in range(len(layers) - 1, -1, -1):
                w, b = layers[i]
                gw = acts[i].T @ grad + l2 * w
                gb = grad.sum(axis=0)
                if i > 0:
                    grad = (grad @ w.T) * (acts[i] > 0)
                for j, g in enumerate((gw, gb)):
                    m[i][j] = 0.9 * m[i][j] + 0.1 * g
                    v[i][j] = 0.999 * v[i][j] + 0.001 * g * g
                    m_hat = m[i][j] / (1 - 0.9**step)
                    v_hat = v[i][j] / (1 - 0.999**step)
                    layers[i][j] -= lr * m_hat / (np.sqrt(v_hat) + 1e-8)
        current = loss_of(val)
        if current < best_loss - 1e-5:
            best_loss, bad = current, 0
            best = [[p.copy() for p in layer] for layer in layers]
        else:
            bad += 1
        if epoch % 5 == 0 or bad == 0:
            log(f"Epoche {epoch + 1}: Validierung {current:.4f}")
        if bad >= patience:
            break
    net.layers = best or layers
    z, _ = net.logits(x[val])
    p = _sigmoid(z)
    pos, neg = y[val] > 0.5, y[val] < 0.5
    stats = {
        "val_loss": best_loss,
        "val_positive_recall": float(np.mean(p[pos] >= 0.7)) if pos.any() else float("nan"),
        "val_false_positive_rate": float(np.mean(p[neg] >= 0.7)) if neg.any() else float("nan"),
    }
    return net, stats


# --- the whole run ------------------------------------------------------------------------------------------
@dataclass
class Plan:
    out: Path
    models_dir: Path
    negatives: list[Path]
    noah_train: list[Path]
    test_positives: list[Path]
    test_negatives: list[Path]
    offline: bool = False
    copies: int = 3  # augmented copies per synthetic clip
    noah_copies: int = 40
    seed: int = 7


def run(
    plan: Plan,
    voices: Voices | None = None,
    decoder: Callable[[Path], np.ndarray] = decode,
    log: Callable[[str], None] = print,
) -> tuple[Path, Report | None]:
    """Train, save ``ace.npz`` + ``train.json`` + ``report.txt`` in ``plan.out``; the report is None when no
    held-out test data were given (then the model is NOT accepted, only trained)."""
    check_held_out(plan.negatives + plan.noah_train, plan.test_positives + plan.test_negatives)
    plan.out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(plan.seed)
    started = time.monotonic()
    voices = voices or Voices.default(plan.models_dir.parent, offline=plan.offline)
    log("Lese die Negativ-Aufnahmen …")
    recordings: list[np.ndarray] = []
    hours = 0.0
    for path in plan.negatives:
        if hours >= MAX_NEGATIVE_HOURS:
            log(f"Mehr als {MAX_NEGATIVE_HOURS:.0f} h Negativ-Audio — ab {path.name} nicht gelesen.")
            break
        audio = decoder(path)[: int((MAX_NEGATIVE_HOURS - hours) * 3600 * SAMPLE_RATE)]
        recordings.append(audio)
        hours += len(audio) / SAMPLE_RATE / 3600
    background = Background(recordings, rng)
    log("Erzeuge Stimmen (Cache in train-cache/) …")
    cache = plan.out.parent / "train-cache"
    words = synthesize(voices.positive, POSITIVES, cache, log)
    others = synthesize(voices.negative + voices.positive[::4], CONFUSABLES, cache, log)
    noah = []
    for path in plan.noah_train:
        clip = trim(decoder(path))
        if len(clip) < SAMPLE_RATE // 10:  # silent or a click: nothing to learn (Codex round 1)
            log(f"{path.name} übersprungen: keine Sprache gefunden.")
            continue
        noah.append(clip)
    if not words and not noah:
        raise TrainError("Keine positiven Beispiele — ohne Internet (Edge) bitte eigene Aufnahmen angeben.")
    stream = EmbeddingStream(plan.models_dir)
    pos: list[np.ndarray] = []
    for clip, copies in [(w, plan.copies) for w in words] + [(c, plan.noah_copies) for c in noah]:
        for _ in range(copies):
            audio, end = augment(clip, background, rng)
            pos += positive_windows(stream, audio, end)
    log(f"{len(pos)} positive Fenster")
    neg: list[np.ndarray] = []
    for clip in others:  # a confusable is negative right where it ends — the windows that matter
        for _ in range(2):
            audio, end = augment(clip, background, rng)
            first = (end - 1) // CHUNK - 8
            neg += [w for i, w in windows(stream, audio) if i >= first]
    # the stride grows with the amount of audio, so the windows never exceed the cap (Codex round 1)
    chunks = sum(len(a) // CHUNK for a in recordings)
    stride = max(NEGATIVE_STRIDE, -(-chunks // max(1, MAX_NEGATIVE_WINDOWS - len(neg))))
    for audio in recordings:
        neg += negative_windows(stream, audio, stride)
    for _ in range(min(max(1, len(pos) // 40), 200)):  # some pure noise/silence
        neg += negative_windows(stream, background.piece(3 * SAMPLE_RATE).astype(np.int16), 4)
    if len(neg) > MAX_NEGATIVE_WINDOWS:  # even sample of ALL negatives (Codex r1–2)
        keep = np.sort(rng.choice(len(neg), MAX_NEGATIVE_WINDOWS, replace=False))
        neg = [neg[i] for i in keep]
    log(f"{len(neg)} negative Fenster")
    if not pos or not neg:
        raise TrainError("Zu wenig Trainingsdaten.")
    x = np.stack(pos + neg).astype(np.float32)
    y = np.concatenate((np.ones(len(pos)), np.zeros(len(neg)))).astype(np.float32)
    net, stats = train_net(x, y, rng, log=log)
    model = plan.out / "ace.npz"
    net.save(model)
    NumpyClassifier(model)  # what we wrote must load exactly like the detector will load it
    report: Report | None = None
    if plan.test_positives and plan.test_negatives:
        log("Abnahme auf ungesehenen Aufnahmen …")
        report = evaluate(
            lambda: WakeWordDetector(plan.models_dir, model_path=model),
            [(p.name, decoder(p)) for p in plan.test_positives],
            [(p.name, decoder(p)) for p in plan.test_negatives],
        )
        text = report.text()
    else:
        text = "Keine Test-Aufnahmen angegeben — Modell trainiert, Abnahme NICHT gemessen."
    (plan.out / "report.txt").write_text(text + "\n", "utf-8")
    meta = {
        "date": date.today().isoformat(),
        "seed": plan.seed,
        "positive_windows": len(pos),
        "negative_windows": len(neg),
        "synthetic_phrases": len(words),
        "noah_train_clips": len(noah),
        "negative_hours": round(sum(len(r) for r in recordings) / SAMPLE_RATE / 3600, 2),
        "window": [_EMBEDDINGS, 96],
        "hidden": list(HIDDEN),
        "minutes": round((time.monotonic() - started) / 60, 1),
        "passed": bool(report and report.passed),
        **{k: round(v, 4) for k, v in stats.items()},
    }
    (plan.out / "train.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", "utf-8")
    log(text)
    return model, report


def main(argv: list[str] | None = None) -> int:
    from . import assets

    if hasattr(sys.stdout, "reconfigure"):  # ✓/✗ on a cp1252 console; redirected stdout stays as is
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Eigenes Weckwort „Ace“ trainieren (PLAN §9)")
    parser.add_argument("--negatives", type=Path, nargs="*", default=[], help="lange Aufnahmen OHNE Weckwort")
    parser.add_argument("--noah-train", type=Path, nargs="*", default=[], help="eigene Trainings-Aufnahmen")
    parser.add_argument("--test-positives", type=Path, nargs="*", default=[], help="Noahs 20 Test-Aufnahmen")
    parser.add_argument("--test-negatives", type=Path, nargs="*", default=[], help="≥ 1 h andere Aufnahmen")
    parser.add_argument("--out", type=Path, default=None, help="Ergebnis-Ordner")
    parser.add_argument("--offline", action="store_true", help="keine Edge-Stimmen (nur Piper)")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    models = assets.models_dir() / "wakeword"
    out = args.out or models / "training" / date.today().isoformat()
    try:
        plan = Plan(
            out, models, audio_files(args.negatives), audio_files(args.noah_train),
            audio_files(args.test_positives), audio_files(args.test_negatives), args.offline, seed=args.seed,
        )  # fmt: skip
        _, report = run(plan)
    except TrainError as exc:
        print(f"Abgebrochen: {exc}")
        return 2
    print(f"Modell: {out / 'ace.npz'}")
    return 0 if report is not None and report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
