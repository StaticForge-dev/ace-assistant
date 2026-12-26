"""Search Ace's memory by meaning (PLAN §14: „Langzeit … in SQLite + sqlite-vec“).

Noah's live tests showed the brain only ever saw the 20 newest facts — an older „ich trinke keinen Kaffee“
was gone once 20 newer ones existed. Now the facts closest in meaning to what Noah just said ride along first.

* The kernel's ``memory`` table stays the source of truth. This is a derived index in ``data/memory_vec.db``
  (sqlite-vec, cosine distance), brought up to date before every search and rebuilt from scratch if lost —
  so it is never backed up.
* Vectors come from ``paraphrase-multilingual-MiniLM-L12-v2`` (int8 ONNX, 384 dims, German included), run
  locally with onnxruntime: Noah's facts never leave the PC, Privat-Modus included.
* Without the model on disk (``ace voice models``) or before it has loaded, search is off and the brain gets
  the newest facts as before — the model never loads on the answer path.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
from loguru import logger

MODEL_ID = (
    "paraphrase-multilingual-MiniLM-L12-v2@e8f8c21-quint8"  # in every digest: a new model re-embeds all
)
DIM = 384
MAX_DISTANCE = 0.75
TOP_K = 5
# shortcut: the whole memory is re-checked before each search (one SELECT), fine for thousands of facts;
# a change counter in the kernel store would avoid it if memory ever grows past that.
MAX_ITEMS = 5000
_BATCH = 32

Embed = Callable[[list[str]], np.ndarray]


def load_embedder(model_dir: Path) -> Embed:
    """Text → unit vectors (mean pooling over the tokens, like sentence-transformers)."""
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))  # truncates at 128, pads with <pad>
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2  # the voice pipeline runs next to it
    session = ort.InferenceSession(str(model_dir / "model.onnx"), options, providers=["CPUExecutionProvider"])

    def embed(texts: list[str]) -> np.ndarray:
        encoded = tokenizer.encode_batch(texts)
        ids = np.array([e.ids for e in encoded], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        hidden = session.run(None, feed)[0]
        weights = mask[..., None].astype(np.float32)
        vectors = (hidden * weights).sum(axis=1) / np.maximum(weights.sum(axis=1), 1e-9)
        return (vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)).astype(
            np.float32
        )

    return embed


def _digest(value: str) -> str:
    return hashlib.sha256(f"{MODEL_ID}\n{value}".encode()).hexdigest()


class MemorySearch:
    def __init__(self, memory: Any, path: Path, embed: Embed | None = None) -> None:
        import sqlite_vec

        self._memory = memory
        self._embed = embed
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.enable_load_extension(True)
        sqlite_vec.load(self._conn)
        self._conn.enable_load_extension(False)
        # a forgotten fact must not linger in free pages of the index file
        self._conn.execute("PRAGMA secure_delete=ON")
        self._conn.executescript(
            "CREATE TABLE IF NOT EXISTS indexed (id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL,"
            " digest TEXT NOT NULL);"
            "CREATE VIRTUAL TABLE IF NOT EXISTS vectors USING"
            f" vec0(embedding float[{DIM}] distance_metric=cosine);"
        )

    @property
    def ready(self) -> bool:
        return self._embed is not None

    def load(self, model_dir: Path) -> bool:
        """Load the model (≈1 s) — at start, off the answer path. False if it is not downloaded."""
        if not (model_dir / "model.onnx").is_file() or not (model_dir / "tokenizer.json").is_file():
            logger.info("Gedächtnis-Suche aus: Modell fehlt (ace voice models)")
            return False
        embed = load_embedder(model_dir)
        with self._lock:
            self._sync(embed)  # the first full pass; answers meanwhile get the newest facts (Codex r1)
            self._embed = embed  # ready only after it worked — a failed pass leaves search off
        return True

    def _sync(self, embed: Embed) -> None:
        """Make the index match the memory table: drop changed/forgotten entries, embed new ones. Only Noah's
        own facts are indexed — foreign ones never reach the brain, so must not crowd his out (Codex r1)."""
        items = {
            item["key"]: item for item in self._memory.items(limit=MAX_ITEMS) if item.get("source") == "noah"
        }
        wanted = {key: _digest(str(item.get("value") or "")) for key, item in items.items()}
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            for row_id, key, digest in conn.execute("SELECT id, key, digest FROM indexed").fetchall():
                if wanted.get(key) != digest:
                    conn.execute("DELETE FROM vectors WHERE rowid = ?", (row_id,))
                    conn.execute("DELETE FROM indexed WHERE id = ?", (row_id,))
            have = {key for (key,) in conn.execute("SELECT key FROM indexed")}
            new = [key for key in wanted if key not in have]
            for start in range(0, len(new), _BATCH):
                batch = new[start : start + _BATCH]
                vectors = embed([str(items[key].get("value") or "") for key in batch])
                for key, vector in zip(batch, vectors, strict=True):
                    row_id = conn.execute(
                        "INSERT INTO indexed (key, digest) VALUES (?, ?)", (key, wanted[key])
                    ).lastrowid
                    conn.execute(
                        "INSERT INTO vectors (rowid, embedding) VALUES (?, ?)", (row_id, vector.tobytes())
                    )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def relevant(self, text: str, k: int = TOP_K) -> list[dict[str, Any]]:
        """Noah's memory entries closest in meaning to ``text``, closest first; [] while search is off or
        busy (the first pass at start) — the answer never waits for it."""
        text = " ".join((text or "").split())[:1000]
        embed = self._embed
        if not text or embed is None or not self._lock.acquire(blocking=False):
            return []
        try:
            self._sync(embed)
            query = embed([text])[0]
            rows = self._conn.execute(
                "SELECT indexed.key, hit.distance FROM"
                " (SELECT rowid, distance FROM vectors WHERE embedding MATCH ? AND k = ?) AS hit"
                " JOIN indexed ON indexed.id = hit.rowid ORDER BY hit.distance",
                (query.tobytes(), k),
            ).fetchall()
        finally:
            self._lock.release()
        found = []
        for key, distance in rows:
            item = self._memory.get(key)
            if distance <= MAX_DISTANCE and item is not None and item.get("source") == "noah":
                found.append(item)
        return found
