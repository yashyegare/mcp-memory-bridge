"""Benchmark semantic search scoring: the old per-row scan vs the cached index.

Builds a store with N facts and random normalized 384-dim vectors (the
embedding model is not needed: only the search core is timed), then times

  scan   the previous implementation: read every row and BLOB with SQL,
         score each with np.dot in a Python loop, sort in Python
  cold   _VectorIndex after a change: rebuild the matrix, then score
  warm   _VectorIndex when nothing changed: score only

Usage: python tools/bench_search.py --sizes 1000 5000 20000 --queries 50
"""

import argparse
import os
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ.setdefault("MCP_EMBEDDINGS", "off")
from mcp_memory_bridge import server, storage

DIM = 384


def build(path: Path, n: int, rng) -> sqlite3.Connection:
    db = sqlite3.connect(path, check_same_thread=False)
    storage.initialize(db)
    vectors = rng.standard_normal((n, DIM)).astype("float32")
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    with db:
        db.executemany("INSERT INTO facts VALUES (?, ?, 'bench', 't')",
                       ((f"k{i:06d}", f"value {i}") for i in range(n)))
        db.executemany("INSERT INTO fact_embeddings VALUES (?, ?)",
                       ((f"k{i:06d}", vectors[i].tobytes()) for i in range(n)))
    db.row_factory = sqlite3.Row
    return db


def scan(db, query, top_k=3):
    rows = db.execute("SELECT f.key, f.value, e.embedding FROM facts f "
                      "JOIN fact_embeddings e ON e.key = f.key").fetchall()
    scored = [(float(np.dot(query, np.frombuffer(r["embedding"], dtype="float32"))), r) for r in rows]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[:top_k]


def timed(fn, repeat) -> float:
    samples = []
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return statistics.median(samples)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 5000, 20000])
    parser.add_argument("--queries", type=int, default=30)
    args = parser.parse_args()
    rng = np.random.default_rng(7)
    print(f"{'facts':>7} {'scan ms':>9} {'cold ms':>9} {'warm ms':>9} {'warm speed-up':>14}")
    for n in args.sizes:
        with tempfile.TemporaryDirectory() as temp:
            db = build(Path(temp) / "bench.db", n, rng)
            query = rng.standard_normal(DIM).astype("float32")
            query /= np.linalg.norm(query)
            index = server._VectorIndex()
            now = server._now()

            # Same answer from both implementations.
            expected = [r["key"] for _, r in scan(db, query)]
            index.refresh(db)
            assert [index.keys[i] for _, i in index.search(query, "", now, 3)] == expected

            scan_ms = timed(lambda: scan(db, query), args.queries)

            def cold():
                index.stamp = None
                index.refresh(db)
                index.search(query, "", now, 3)

            cold_ms = timed(cold, max(3, args.queries // 3))
            index.refresh(db)
            warm_ms = timed(lambda: (index.refresh(db), index.search(query, "", now, 3)), args.queries)
            print(f"{n:>7} {scan_ms:>9.2f} {cold_ms:>9.2f} {warm_ms:>9.3f} {scan_ms / warm_ms:>13.0f}x")
            db.close()


if __name__ == "__main__":
    main()
