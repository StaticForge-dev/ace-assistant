"""Wake word detection with openWakeWord ONNX models via onnxruntime (PLAN §9 step 1, sleep mode).

The ``openwakeword`` package cannot be installed on Python 3.13 (it pulls tflite-runtime), but its
models are plain ONNX files, so the streaming front end is re-implemented here with the same maths:

    16 kHz int16, 80 ms chunks (1280 samples)
    → melspectrogram.onnx over the chunk plus 30 ms context   → mel frames (32 bins), scaled x/10 + 2
    → embedding_model.onnx over the last 76 mel frames          → one 96-dim embedding per chunk
    → <wakeword>.onnx over the last 16 embeddings               → score 0..1

Everything is local; nothing leaves the PC while Ace sleeps. Until Ace's own "Ace"/"Hey Ace" model
is trained (M7), the interim model is openWakeWord's "hey jarvis" (PLAN §9).
"""

from __future__ import annotations

from collections import deque
from pathlib import Path

import numpy as np
import onnxruntime as ort

SAMPLE_RATE = 16_000
CHUNK = 1280  # 80 ms
_CONTEXT = 160 * 3  # three mel hops of history, like openWakeWord's streaming features
_MEL_WINDOW = 76
_EMBEDDINGS = 16
#: Scores right after start-up come from the zero-filled buffers, not from real audio.
_WARMUP_CHUNKS = 5
#: After a detection the rest of the phrase still scores high — ignore the next second.
REFRACTORY_SAMPLES = SAMPLE_RATE
THRESHOLD = 0.7
CONFIRM_CHUNKS = 2


#: Ace's own trained classifier (``wakeword_train``): plain arrays, no pickle — see ``NumpyClassifier``
NPZ_FORMAT = 1
MAX_HIDDEN = 512


def _session(path: Path) -> ort.InferenceSession:
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1  # tiny models; keep the CPU free for STT
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])


class EmbeddingStream:
    """The shared front end: 80 ms chunks in, the last 16 embeddings out — the SAME code for live listening
    and for training (``wakeword_train``), so the model learns exactly what it will hear."""

    def __init__(self, models_dir: Path) -> None:
        self._mel = _session(models_dir / "melspectrogram.onnx")
        self._embed = _session(models_dir / "embedding_model.onnx")
        self.reset()

    def reset(self) -> None:
        self._raw: deque[int] = deque(maxlen=CHUNK + _CONTEXT)
        self._mels = np.ones((_MEL_WINDOW, 32), dtype=np.float32)
        self._embeddings = np.zeros((_EMBEDDINGS, 96), dtype=np.float32)
        self._chunks = 0

    def push(self, chunk: np.ndarray) -> np.ndarray | None:
        """One chunk of ``CHUNK`` samples → the (16, 96) window, or None while still warming up."""
        self._raw.extend(chunk.tolist())
        audio = np.asarray(self._raw, dtype=np.float32)[None, :]
        mel = np.squeeze(self._mel.run(None, {"input": audio})[0]) / 10 + 2
        mel = mel.reshape(-1, 32).astype(np.float32)
        self._mels = np.vstack((self._mels, mel))[-_MEL_WINDOW:]
        window = self._mels[None, :, :, None]
        embedding = self._embed.run(None, {"input_1": window})[0].reshape(1, 96)
        self._embeddings = np.vstack((self._embeddings, embedding))[-_EMBEDDINGS:]
        self._chunks += 1
        return None if self._chunks <= _WARMUP_CHUNKS else self._embeddings


class NumpyClassifier:
    """A small dense network stored as ``.npz`` (``allow_pickle=False``): standardise → ReLU layers → sigmoid.
    Every array is checked (format, dtype, shapes chained from 16×96 to 1, finite) before it is used."""

    def __init__(self, path: Path) -> None:
        with np.load(path, allow_pickle=False) as data:
            arrays = {key: np.asarray(data[key]) for key in data.files}
        if arrays.get("format", np.zeros(0)).tolist() != [NPZ_FORMAT]:
            raise ValueError(f"{path.name}: unbekanntes Format")
        layers = sum(1 for key in arrays if key.startswith("w"))
        if not 1 <= layers <= 4 or set(arrays) != {"format", "mean", "std"} | {
            f"{p}{i}" for p in "wb" for i in range(layers)
        }:
            raise ValueError(f"{path.name}: unerwartete Felder")
        width = _EMBEDDINGS * 96
        self.mean, self.std = (arrays[k].astype(np.float32) for k in ("mean", "std"))
        if self.mean.shape != (width,) or self.std.shape != (width,) or not np.all(self.std > 0):
            raise ValueError(f"{path.name}: Normierung passt nicht")
        self.layers: list[tuple[np.ndarray, np.ndarray]] = []
        for i in range(layers):
            w, b = arrays[f"w{i}"].astype(np.float32), arrays[f"b{i}"].astype(np.float32)
            out = 1 if i == layers - 1 else w.shape[1] if w.ndim == 2 else -1
            if w.ndim != 2 or w.shape[0] != width or b.shape != (w.shape[1],) or w.shape[1] != out:
                raise ValueError(f"{path.name}: Schicht {i} passt nicht")
            if out > MAX_HIDDEN:
                raise ValueError(f"{path.name}: Schicht {i} zu groß")
            self.layers.append((w, b))
            width = w.shape[1]
        if not all(
            np.all(np.isfinite(a))
            for a in (self.mean, self.std, *(x for layer in self.layers for x in layer))
        ):
            raise ValueError(f"{path.name}: ungültige Zahlen")

    def scores(self, windows: np.ndarray) -> np.ndarray:
        """(n, 16, 96) → (n,) scores 0..1."""
        h = (windows.reshape(len(windows), -1).astype(np.float32) - self.mean) / self.std
        for i, (w, b) in enumerate(self.layers):
            h = h @ w + b
            if i < len(self.layers) - 1:
                h = np.maximum(h, 0.0)
        return (1.0 / (1.0 + np.exp(-np.clip(h[:, 0], -60, 60)))).astype(np.float32)


def load_scorer(models_dir: Path, model_name: str, model_path: Path | None = None):  # noqa: ANN201
    """``(16, 96) window → score``: an openWakeWord ``.onnx`` or Ace's own ``.npz`` (``model_path`` wins)."""
    path = model_path or (models_dir / f"{model_name}.onnx")
    if not path.exists() and model_path is None and (models_dir / f"{model_name}.npz").exists():
        path = models_dir / f"{model_name}.npz"
    if path.suffix.lower() == ".npz":
        net = NumpyClassifier(path)
        return lambda window: float(net.scores(window[None, :, :])[0])
    session = _session(path)
    name = session.get_inputs()[0].name
    return lambda window: float(session.run(None, {name: window[None, :, :]})[0].reshape(-1)[0])


class WakeWordDetector:
    """Feed 16 kHz mono int16 audio of any chunk size; ``process`` returns the best score seen."""

    def __init__(
        self,
        models_dir: Path,
        model_name: str = "hey_jarvis_v0.1",
        threshold: float = THRESHOLD,
        confirm_chunks: int = CONFIRM_CHUNKS,
        model_path: Path | None = None,
    ) -> None:
        self.threshold = threshold
        self.confirm_chunks = confirm_chunks
        self._features = EmbeddingStream(models_dir)
        self._score = load_scorer(models_dir, model_name, model_path)
        self.reset()

    def reset(self) -> None:
        """Forget everything heard so far (after a detection, so one "hey jarvis" fires once)."""
        self._features.reset()
        self._pending = np.zeros(0, dtype=np.int16)
        self._refractory = 0
        self._streak = 0  # chunks in a row at or above the threshold
        self._confirmed = False

    def _score_chunk(self, chunk: np.ndarray) -> float:
        window = self._features.push(chunk)
        return 0.0 if window is None else self._score(window)

    def process(self, pcm: bytes | np.ndarray) -> float:
        """Add audio; returns the highest score of the complete 80 ms chunks it contained (0 if none)."""
        samples = np.frombuffer(pcm, dtype=np.int16) if isinstance(pcm, bytes | bytearray) else pcm
        self._pending = np.concatenate((self._pending, samples.astype(np.int16)))
        best = 0.0
        while len(self._pending) >= CHUNK:
            chunk, self._pending = self._pending[:CHUNK], self._pending[CHUNK:]
            score = self._score_chunk(chunk)
            best = max(best, score)
            self._streak = self._streak + 1 if score >= self.threshold else 0
            self._confirmed = self._confirmed or self._streak >= self.confirm_chunks
        return best

    def detected(self, pcm: bytes | np.ndarray) -> bool:
        if self._refractory > 0:  # the tail of the same phrase must not fire a second time
            self._refractory -= len(
                np.frombuffer(pcm, dtype=np.int16) if isinstance(pcm, bytes | bytearray) else pcm
            )
            self.process(pcm)
            return False
        self._confirmed = False
        self.process(pcm)
        if self._confirmed:
            self.reset()
            self._refractory = REFRACTORY_SAMPLES
            return True
        return False
