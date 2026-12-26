"""Local voice models (M3, PLAN §9): where they live and how they get there.

Everything sits under ``<repo>/models`` (gitignored). Downloads happen only through ``ace voice models``
 — never implicitly in the middle of a conversation.

* Whisper "base" (faster-whisper / CTranslate2, int8 on CPU) — speech → text, fully local. Measured on
  Noah's i5-12400F (2026-09-16): base ~480 ms, small ~1420 ms per utterance (fixed 30 s encoder window),
  same result on the test sentences → base is the default, small stays available as the accurate option.
* Piper voice ``de_DE-thorsten-medium`` — the offline voice that always works (§9 step 5).
* openWakeWord ONNX files — melspectrogram + embedding front end and the interim "hey jarvis" model;
  run directly with onnxruntime (the ``openwakeword`` package needs tflite-runtime, which has no
  Python 3.13 wheels).

Silero VAD and Smart-Turn v3 ship inside the ``pipecat-ai`` package and need no download.
"""

from __future__ import annotations

import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ..paths import repo_root

WHISPER_MODEL = "small"
WHISPER_ACCURATE = "small"
STT_HOTWORDS = (
    "Ace, TradingView, YouTube, Twitch, Shopify, ClipCutter, Bitcoin, Ethereum, Funding,"
    " Wirtschaftsdaten, Forex Factory. Freigabe erteilt. Ja, reparier das. Schlaf ein. Gibt es was Neues?"
    " Aufträge, Dev-Aufträge, Paper-Trade, Setups, Selbstreparatur."
    " Zarbex, Stream."
    " Über Amazon."
    " Backtest."
    " Claude-Arena."
    " Ace 2.0, Ordner, Explorer."
)
# pipecat drops every segment whose no-speech probability reaches this. Its default 0.4 cut quiet halves of
# sentences; 0.6 is faster-whisper's own threshold and what the wake phrase uses.
STT_NO_SPEECH_PROB = 0.6
_OWW = "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1"
_PIPER = "https://huggingface.co/rhasspy/piper-voices/resolve/main/de/de_DE/thorsten/medium"
# memory search (memory_search.py): pinned to one commit, so the vectors never change under the index
_SENTENCES = (
    "https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2/resolve/"
    "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
)


def models_dir() -> Path:
    return repo_root() / "models"


def nltk_dir() -> Path:
    """Pipecat's sentence splitter needs NLTK ``punkt_tab``. Keep it in the repo: when Ace is started from
    a packaged app (e.g. the Claude desktop app), %APPDATA% is virtualised and NLTK's path guard refuses
    the redirected location — every sentence then failed and the voice waited for the fallback."""
    return models_dir() / "nltk_data"


def configure_nltk() -> None:
    """Point NLTK at the repo copy; call before Pipecat tokenises the first sentence."""
    import os

    os.environ["NLTK_DATA"] = str(nltk_dir())


@dataclass(frozen=True)
class Asset:
    url: str
    relpath: str  # below models/

    @property
    def path(self) -> Path:
        return models_dir() / self.relpath


FILES: tuple[Asset, ...] = (
    Asset(f"{_PIPER}/de_DE-thorsten-medium.onnx", "piper/de_DE-thorsten-medium.onnx"),
    Asset(f"{_PIPER}/de_DE-thorsten-medium.onnx.json", "piper/de_DE-thorsten-medium.onnx.json"),
    Asset(f"{_OWW}/melspectrogram.onnx", "wakeword/melspectrogram.onnx"),
    Asset(f"{_OWW}/embedding_model.onnx", "wakeword/embedding_model.onnx"),
    Asset(f"{_OWW}/hey_jarvis_v0.1.onnx", "wakeword/hey_jarvis_v0.1.onnx"),
    # i5-12400F has AVX2, not AVX-512 → the avx2 int8 build (118 MB)
    Asset(f"{_SENTENCES}/onnx/model_quint8_avx2.onnx", "sentences/model.onnx"),
    Asset(f"{_SENTENCES}/tokenizer.json", "sentences/tokenizer.json"),
)


def whisper_dir() -> Path:
    return models_dir() / f"whisper-{WHISPER_MODEL}"


def missing() -> list[str]:
    """Human-readable names of models that are not on disk yet (for ``ace doctor``)."""
    names = [asset.relpath for asset in FILES if not asset.path.exists()]
    if not (whisper_dir() / "model.bin").exists():
        names.append(f"whisper-{WHISPER_MODEL}")
    if not (nltk_dir() / "tokenizers" / "punkt_tab").is_dir():
        names.append("nltk_data/punkt_tab")
    return names


def _fetch(asset: Asset) -> int:
    target = asset.path
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    with urllib.request.urlopen(asset.url, timeout=60) as response, tmp.open("wb") as out:  # noqa: S310 — fixed https URLs
        size = 0
        while chunk := response.read(1 << 20):
            out.write(chunk)
            size += len(chunk)
    tmp.replace(target)  # only complete files get the real name
    return size


def download_all() -> int:
    """Fetch every missing model; returns 0 if all are present afterwards."""
    for asset in FILES:
        if asset.path.exists():
            print(f"vorhanden  {asset.relpath}")
            continue
        size = _fetch(asset)
        print(f"geladen    {asset.relpath} ({size / 1e6:.1f} MB)")
    if (whisper_dir() / "model.bin").exists():
        print(f"vorhanden  whisper-{WHISPER_MODEL}")
    else:
        from faster_whisper import download_model

        download_model(WHISPER_MODEL, output_dir=str(whisper_dir()))
        print(f"geladen    whisper-{WHISPER_MODEL}")
    if (nltk_dir() / "tokenizers" / "punkt_tab").is_dir():
        print("vorhanden  nltk_data/punkt_tab")
    else:
        import nltk

        nltk.download("punkt_tab", download_dir=str(nltk_dir()), quiet=True)
        print("geladen    nltk_data/punkt_tab")
    still = missing()
    if still:
        print(f"Fehlt noch: {', '.join(still)}")
    return 1 if still else 0
