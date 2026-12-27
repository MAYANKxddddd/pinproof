"""Can search find the right API from a plain-language question?

The questions were written before any ranking weight was tuned. Even-numbered questions are for
tuning and odd-numbered ones are held out. A hit on any accepted answer counts.

usage: python evals/retrieval.py [--dense]
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

from pinproof.search import FastEmbedder, Searcher
from pinproof.store import Library, PackageStore

HERE = Path(__file__).parent
Ranker = Callable[[PackageStore, str], list[str]]


def docstring_only(store: PackageStore, query: str) -> list[str]:
    """Baseline: standard full-text search on docstrings, with nothing specific to code."""
    words = [w for w in "".join(c if c.isalnum() else " " for c in query).split()]
    rows = store.db.execute(
        "SELECT rowid FROM docs WHERE docs MATCH ? ORDER BY bm25(docs, 0, 0, 0, 0, 1) LIMIT 10",
        (f"doc : ({' OR '.join(words)})",),
    )
    return [store.by_rowid(r[0]).id for r in rows]


def canonical(store: PackageStore, paths: list[str]) -> set[str]:
    found = {obj.id for p in paths if (obj := store.lookup(p).obj)}
    if not found:
        raise SystemExit(f"no accepted answer exists in {store.name}=={store.version}: {paths}")
    return found


def score(ranks: list[int | None]) -> dict[str, float]:
    n = len(ranks)
    return {
        "recall@1": sum(r == 1 for r in ranks) / n,
        "recall@5": sum(r is not None and r <= 5 for r in ranks) / n,
        "recall@10": sum(r is not None for r in ranks) / n,
        "mrr@10": sum(1 / r for r in ranks if r) / n,
    }


def main() -> None:
    library, plain = Library(), Searcher()

    def through(searcher: Searcher) -> Ranker:
        def rank(store: PackageStore, query: str) -> list[str]:
            hits = searcher.search(store, query, 10)
            return [obj.id for h in hits if (obj := store.lookup(h.path).obj)]

        return rank

    rankers: dict[str, Ranker] = {
        "Docstring full-text search": docstring_only,
        "Pinproof lexical": through(plain),
    }
    if "--dense" in sys.argv:
        rankers["Pinproof lexical + embeddings"] = through(Searcher(FastEmbedder()))
    questions = json.loads((HERE / "questions.json").read_text())
    ranks: dict[tuple[str, str], list[int | None]] = {}
    misses = []
    for pin, rows in questions.items():
        store = library.open(*pin.split("=="))
        for number, (query, accepted) in enumerate(rows):
            half = "held out" if number % 2 else "tuning"
            wanted = canonical(store, accepted)
            for name, ranker in rankers.items():
                found = ranker(store, query)
                rank = next((i for i, oid in enumerate(found, 1) if oid in wanted), None)
                ranks.setdefault((name, half), []).append(rank)
                if half == "tuning" and (rank or 99) > 5 and name != "Docstring full-text search":
                    misses.append(f"{name} | {pin} | {query} -> {rank} {found[:4]}")
    lines = ["| Ranking | Questions | Recall@1 | Recall@5 | Recall@10 | MRR@10 |",
             "|---|---|---|---|---|---|"]  # fmt: skip
    for (name, half), values in sorted(ranks.items(), key=lambda i: i[0][1]):
        s = score(values)
        cells = " | ".join(f"{100 * s[k]:.0f}%" for k in ("recall@1", "recall@5", "recall@10"))
        lines.append(f"| {name} | {len(values)} {half} | {cells} | {s['mrr@10']:.2f} |")
    print("\n".join(lines))
    if "-v" in sys.argv:
        print("\n".join(misses))
    (HERE / "results" / "retrieval.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
