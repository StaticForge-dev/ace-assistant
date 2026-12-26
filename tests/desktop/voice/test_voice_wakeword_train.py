"""Training Ace's own wake word (PLAN §9, M7): data, network, the .npz model the detector loads, held-out."""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np
import pytest
from ace_desktop.voice import assets
from ace_desktop.voice import wakeword_train as wt
from ace_desktop.voice.wakeword import CHUNK, SAMPLE_RATE, NumpyClassifier, WakeWordDetector, load_scorer

needs_models = pytest.mark.skipif(bool(assets.missing()), reason="run `ace voice models` first")
RNG = np.random.default_rng(1)


def tone(freq: float, seconds: float = 0.5, amp: float = 9000) -> np.ndarray:
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    return (amp * np.sin(2 * np.pi * freq * t * (1 + t))).astype(np.int16)  # a rising chirp


def save_wav(path: Path, pcm: np.ndarray) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.astype(np.int16).tobytes())
    return path


def toy_data(n: int = 600) -> tuple[np.ndarray, np.ndarray]:
    x = RNG.normal(0, 1, (n, 16, 96)).astype(np.float32)
    y = (RNG.random(n) < 0.3).astype(np.float32)
    x[y > 0.5, :, :8] += 2.5  # the „word“: a pattern only positives have
    return x, y


# --- audio + augmentation -----------------------------------------------------------------------------------
def test_trim_cuts_silence_on_both_sides() -> None:
    word = tone(600)
    clip = np.concatenate((np.zeros(8000, np.int16), word, np.zeros(8000, np.int16)))
    cut = wt.trim(clip)
    assert abs(len(cut) - len(word)) <= 480 and len(wt.trim(np.zeros(4000, np.int16))) == 0


def test_augment_places_the_word_end_inside_the_clip() -> None:
    background = wt.Background([RNG.normal(0, 500, 10 * SAMPLE_RATE).astype(np.int16)], RNG)
    for _ in range(20):
        clip, end = wt.augment(tone(500), background, RNG)
        assert clip.dtype == np.int16 and 1.3 * SAMPLE_RATE < end < len(clip)
        assert len(clip) - end >= 0.09 * SAMPLE_RATE  # some tail after the word, like the live detector


# --- network + model file -----------------------------------------------------------------------------------
def test_the_network_learns_and_the_saved_model_scores_identically(tmp_path: Path) -> None:
    x, y = toy_data()
    net, stats = wt.train_net(x, y, np.random.default_rng(0), epochs=30, log=lambda _: None)
    assert stats["val_positive_recall"] >= 0.9 and stats["val_false_positive_rate"] <= 0.02
    path = tmp_path / "ace.npz"
    net.save(path)
    loaded = NumpyClassifier(path)
    z, _ = net.logits(x[:50].reshape(50, -1))
    assert np.allclose(loaded.scores(x[:50]), 1 / (1 + np.exp(-z)), atol=1e-5)


def _arrays(**changes: np.ndarray) -> dict[str, np.ndarray]:
    width = 16 * 96
    arrays = {
        "format": np.array([1]), "mean": np.zeros(width, np.float32), "std": np.ones(width, np.float32),
        "w0": np.zeros((width, 8), np.float32), "b0": np.zeros(8, np.float32),
        "w1": np.zeros((8, 1), np.float32), "b1": np.zeros(1, np.float32),
    }  # fmt: skip
    arrays.update(changes)
    return arrays


@pytest.mark.parametrize(
    "changes",
    [
        {"format": np.array([2])},
        {"w1": np.zeros((9, 1), np.float32)},  # does not chain
        {"w1": np.zeros((8, 2), np.float32), "b1": np.zeros(2, np.float32)},  # more than one output
        {"std": np.zeros(16 * 96, np.float32)},
        {"b0": np.full(8, np.nan, np.float32)},
        {"extra": np.zeros(1)},
        {
            "w0": np.zeros((16 * 96, 4096), np.float32),
            "b0": np.zeros(4096, np.float32),
            "w1": np.zeros((4096, 1), np.float32),
        },  # fmt: skip
    ],
)
def test_a_broken_model_file_is_refused(tmp_path: Path, changes: dict[str, np.ndarray]) -> None:
    path = tmp_path / "ace.npz"
    np.savez(path, **_arrays(**changes))
    with pytest.raises(ValueError):
        NumpyClassifier(path)


def test_a_pickled_model_file_is_never_loaded(tmp_path: Path) -> None:
    path = tmp_path / "ace.npz"
    np.savez(path, **_arrays(mean=np.array([object()], dtype=object)))
    with pytest.raises(ValueError):
        NumpyClassifier(path)


def test_the_scorer_takes_ace_s_own_npz_when_there_is_no_onnx(tmp_path: Path) -> None:
    np.savez(tmp_path / "ace.npz", **_arrays())
    score = load_scorer(tmp_path, "ace")
    assert score(np.zeros((16, 96), np.float32)) == pytest.approx(0.5)


# --- data hygiene -------------------------------------------------------------------------------------------
def test_a_recording_in_training_and_test_is_refused(tmp_path: Path) -> None:
    a = save_wav(tmp_path / "a.wav", tone(400))
    copy = tmp_path / "test" / "kopie.wav"
    copy.parent.mkdir()
    copy.write_bytes(a.read_bytes())  # same bytes, other name
    with pytest.raises(wt.TrainError, match="kopie.wav"):
        wt.check_held_out([a], [copy])
    wt.check_held_out([a], [save_wav(tmp_path / "b.wav", tone(800))])


def test_audio_files_lists_folders_and_names_missing_paths(tmp_path: Path) -> None:
    save_wav(tmp_path / "b.wav", tone(400))
    save_wav(tmp_path / "a.wav", tone(400))
    (tmp_path / "notiz.txt").write_text("x", "utf-8")
    assert [p.name for p in wt.audio_files([tmp_path])] == ["a.wav", "b.wav"]
    with pytest.raises(wt.TrainError):
        wt.audio_files([tmp_path / "fehlt.wav"])


def test_synthesis_is_cached_and_a_broken_voice_is_skipped(tmp_path: Path) -> None:
    calls: list[str] = []

    def good(text: str) -> np.ndarray:
        calls.append(text)
        return tone(500)

    def broken(text: str) -> np.ndarray:
        raise ConnectionError("403")

    log: list[str] = []
    jobs = [("gut", good), ("kaputt", broken), ("kurz", lambda t: tone(500, 0.05))]
    first = wt.synthesize(jobs, ["Ace", "Hey Ace"], tmp_path / "cache", log.append)
    again = wt.synthesize(jobs, ["Ace", "Hey Ace"], tmp_path / "cache", log.append)
    assert len(first) == len(again) == 2 and calls == ["Ace", "Hey Ace"]  # 2nd run: all from the cache
    assert any("kaputt" in line for line in log)  # named, never silent


# --- the whole run (real front end) -------------------------------------------------------------------------
@needs_models
def test_a_full_run_trains_saves_and_measures_on_held_out_audio(tmp_path: Path) -> None:
    noise = RNG.normal(0, 600, 60 * SAMPLE_RATE).astype(np.int16)
    train_neg = save_wav(tmp_path / "neg.wav", noise)
    test_neg = save_wav(tmp_path / "neg_test.wav", RNG.normal(0, 600, 30 * SAMPLE_RATE).astype(np.int16))
    pos_dir = tmp_path / "pos"
    pos_dir.mkdir()
    tests = [save_wav(pos_dir / f"p{i}.wav", tone(450 + 10 * i)) for i in range(3)]
    voices = wt.Voices(
        positive=[(f"chirp{f}", lambda t, f=f: tone(f)) for f in (420, 470, 520)],
        negative=[("summen", lambda t: tone(150, 0.6, 4000))],
    )
    plan = wt.Plan(tmp_path / "out", assets.models_dir() / "wakeword", [train_neg], [], tests, [test_neg],
                   copies=2)  # fmt: skip
    model, report = wt.run(plan, voices, log=lambda _: None)
    assert model.exists() and (tmp_path / "out" / "report.txt").exists()
    assert (tmp_path / "out" / "train.json").read_text("utf-8").count('"passed": false') == 1  # < 1 h
    assert report is not None and report.clips == 3 and report.negative_hours > 0
    detector = WakeWordDetector(assets.models_dir() / "wakeword", model_path=model)
    detector.reset()
    detector.process(np.zeros(CHUNK * 3, np.int16))  # the trained model runs in the live detector


def test_no_positive_examples_stop_the_run(tmp_path: Path) -> None:
    plan = wt.Plan(tmp_path / "out", tmp_path, [], [], [], [], offline=True)
    with pytest.raises(wt.TrainError, match="Keine positiven"):
        wt.run(plan, wt.Voices(), log=lambda _: None)


@needs_models
def test_silent_own_clips_are_skipped_and_the_window_cap_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 1: a silent recording crashed the run; the cap must hold while reading, not after."""
    monkeypatch.setattr(wt, "MAX_NEGATIVE_WINDOWS", 150)
    silent = save_wav(tmp_path / "still.wav", np.zeros(SAMPLE_RATE, np.int16))
    mine = save_wav(tmp_path / "ace.wav", tone(480))
    neg = save_wav(tmp_path / "neg.wav", RNG.normal(0, 600, 120 * SAMPLE_RATE).astype(np.int16))
    log: list[str] = []
    plan = wt.Plan(tmp_path / "out", assets.models_dir() / "wakeword", [neg], [silent, mine], [], [],
                   offline=True, noah_copies=3)  # fmt: skip
    model, report = wt.run(plan, wt.Voices(), log=log.append)
    assert model.exists() and report is None
    assert any("still.wav übersprungen" in line for line in log)
    import json

    meta = json.loads((tmp_path / "out" / "train.json").read_text("utf-8"))
    assert meta["noah_train_clips"] == 1 and meta["negative_windows"] <= 150  # noise included (Codex round 2)


def test_the_acceptance_script_takes_folders_of_negatives(tmp_path: Path) -> None:
    from ace_desktop.voice.wakeword_eval import _files

    save_wav(tmp_path / "b.wav", tone(300))
    save_wav(tmp_path / "a.mp3", tone(300))
    one = save_wav(tmp_path.parent / f"{tmp_path.name}-x.wav", tone(300))
    assert [p.name for p in _files([tmp_path, one])] == ["a.mp3", "b.wav", one.name]
