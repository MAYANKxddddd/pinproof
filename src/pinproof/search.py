"""Find the documentation of a pinned version that answers a question.

Each API object is one document. Lexical search runs on SQLite FTS5 with identifiers split into
words, so "read csv" finds `read_csv`. When the `dense` extra is installed, an embedding ranking is
merged in with reciprocal rank fusion.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from pinproof.model import ApiObject, Kind
from pinproof.store import PackageStore, split_identifier, summary_line

if TYPE_CHECKING:
    import numpy as np

# Weights for the FTS columns: name, path, signature, summary, doc.
WEIGHTS = (8.0, 3.0, 1.0, 4.0, 2.0)
DEPTH_PENALTY = 0.85  # tuned with WEIGHTS on half of evals/questions.json
RRF_K = 60
STOPWORDS = frozenset(
    """a an and are as at be by can do does for from get give how i in into is it make my of on or
    should so that the then this to use using want way what when which with without you""".split()  # noqa: SIM905
)


@dataclass(frozen=True)
class Hit:
    path: str
    kind: str
    signature: str
    summary: str
    deprecated: str
    score: float


class Embedder(Protocol):
    name: str

    def embed(self, texts: list[str]) -> np.ndarray: ...


class FastEmbedder:
    """ONNX embeddings on the CPU. The model is downloaded once by fastembed."""

    def __init__(self, name: str = "BAAI/bge-small-en-v1.5") -> None:
        from fastembed import TextEmbedding

        self.name = name
        self._model = TextEmbedding(name)

    def embed(self, texts: list[str]) -> np.ndarray:
        import numpy as np

        vectors = np.array(list(self._model.embed(texts, batch_size=64)), dtype="float32")
        unit: np.ndarray = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
        return unit


def query_terms(text: str) -> list[str]:
    words = split_identifier(text).lower().split()
    return [w for w in dict.fromkeys(words) if w not in STOPWORDS] or words


class Searcher:
    def __init__(self, embedder: Embedder | None = None) -> None:
        self.embedder = embedder
        self._vectors: dict[Path, tuple[list[int], np.ndarray]] = {}
        self._lock = threading.Lock()

    def search(self, store: PackageStore, query: str, limit: int = 5) -> list[Hit]:
        rankings = [self._lexical(store, query, 50)]
        if self.embedder:
            rankings.append(self._dense(store, query, 50))
        scores: dict[int, float] = {}
        for ranking in rankings:
            for rank, rowid in enumerate(ranking):
                scores[rowid] = scores.get(rowid, 0.0) + 1 / (RRF_K + rank + 1)
        ranked = sorted(scores, key=lambda r: (-scores[r], r))[:limit]
        return [self._hit(store.by_rowid(r), scores[r]) for r in ranked]

    @staticmethod
    def _hit(obj: ApiObject, score: float) -> Hit:
        return Hit(
            obj.public_path or obj.id, obj.kind.value, obj.signature, summary_line(obj),
            obj.deprecated, round(score, 5),
        )  # fmt: skip

    @staticmethod
    def _lexical(store: PackageStore, query: str, limit: int) -> list[int]:
        terms = query_terms(query)
        if not terms:
            return []
        # Terms are reduced to word characters above, so quoting them is enough to be safe.
        match = " OR ".join(f'"{t}"' for t in terms)
        weights = ", ".join(map(str, WEIGHTS))
        sql = f"""SELECT docs.rowid, objects.kind, objects.deprecated, objects.public_path,
            bm25(docs, {weights}) FROM docs JOIN objects ON objects.rowid = docs.rowid
            WHERE docs MATCH ? ORDER BY 5 LIMIT ?"""  # noqa: S608
        rows = store.db.execute(sql, (match, limit * 4)).fetchall()
        # bm25 is negative; closer to zero is worse.
        ranked = sorted(rows, key=lambda r: r[4] * _prior(r[1], r[2], r[3]))
        return [r[0] for r in ranked[:limit]]

    def _dense(self, store: PackageStore, query: str, limit: int) -> list[int]:
        import numpy as np

        assert self.embedder is not None  # noqa: S101 - only called when it is set
        ids, vectors = self._load_vectors(store)
        similarity = vectors @ self.embedder.embed([query])[0]
        return [ids[i] for i in np.argsort(-similarity)[:limit]]

    def _load_vectors(self, store: PackageStore) -> tuple[list[int], np.ndarray]:
        import numpy as np

        assert self.embedder is not None  # noqa: S101
        with self._lock:
            if store.path not in self._vectors:
                rows = store.db.execute(
                    "SELECT rowid, id FROM objects WHERE public_path IS NOT NULL "
                    "AND doc != '' AND kind IN ('class', 'function')"
                ).fetchall()
                ids = [r[0] for r in rows]
                slug = re.sub(r"\W+", "-", self.embedder.name)
                cached = store.path.with_suffix(f".{slug}.npy")
                if cached.exists():
                    vectors = np.load(cached)
                else:
                    objects = [store.get(r[1]) for r in rows]
                    texts = [f"{o.public_path}: {summary_line(o)}" for o in objects if o]
                    vectors = self.embedder.embed(texts)
                    np.save(cached, vectors)
                self._vectors[store.path] = (ids, vectors)
            return self._vectors[store.path]


def _prior(kind: str, deprecated: str, path: str) -> float:
    """Prefer what a user would call: public entry points near the top of the package."""
    weight = 1.0 if kind in (Kind.CLASS, Kind.FUNCTION) else 0.6
    if deprecated:
        weight *= 0.8
    return weight * DEPTH_PENALTY ** max(0, path.count(".") - 1)
