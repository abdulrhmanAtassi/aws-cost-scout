"""
ai/store.py
-----------
The vector database. Two collections per embedding model:

    best_practices__<model>   AWS cost best-practice chunks (ai/knowledge/best_practices.json)
    patterns__<model>         past findings from earlier scans ("optimization patterns")

Backend: Chroma (persistent, cosine distance) in ~/.cache/aws-cost-scout/vectors.
We pass our own embeddings to Chroma, so the embedding model is chosen by
ai/embeddings.py and Chroma only stores the vectors and does the similarity search.

`MemoryBackend` has the same small interface without Chroma (a JSON file and a
plain cosine search). It is used by the tests, and as a fallback when chromadb
is not installed; the CLI says so when that happens.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

DEFAULT_DIR = Path.home() / ".cache" / "aws-cost-scout" / "vectors"


class StoreError(RuntimeError):
    pass


# ----------------------------------------------------------------------
# where-filter (the subset of Chroma's syntax we use), for the memory backend
# ----------------------------------------------------------------------

def _match(meta: dict, where: dict | None) -> bool:
    if not where:
        return True
    for key, cond in where.items():
        if key == "$and":
            if not all(_match(meta, c) for c in cond):
                return False
        elif key == "$or":
            if not any(_match(meta, c) for c in cond):
                return False
        elif isinstance(cond, dict):
            (op, val), = cond.items()
            have = meta.get(key)
            ok = {"$eq": have == val, "$ne": have != val,
                  "$in": have in val, "$nin": have not in val}.get(op)
            if ok is None:
                raise StoreError(f"Unsupported filter operator {op}")
            if not ok:
                return False
        elif meta.get(key) != cond:
            return False
    return True


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


class MemoryCollection:
    def __init__(self, path: Path | None):
        self.path = path
        self.rows: dict[str, dict] = {}
        if path and path.exists():
            self.rows = json.loads(path.read_text(encoding="utf-8"))

    def count(self) -> int:
        return len(self.rows)

    def upsert(self, ids, documents, embeddings, metadatas) -> None:
        for i, d, e, m in zip(ids, documents, embeddings, metadatas):
            self.rows[i] = {"document": d, "embedding": list(e), "metadata": dict(m)}
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.rows), encoding="utf-8")

    def query(self, embedding, k: int, where=None) -> list[dict]:
        hits = [(i, r, _cosine(embedding, r["embedding"])) for i, r in self.rows.items()
                if _match(r["metadata"], where)]
        hits.sort(key=lambda h: h[2], reverse=True)
        return [{"id": i, "document": r["document"], "metadata": r["metadata"], "similarity": round(s, 4)}
                for i, r, s in hits[:k]]

    def delete_all(self) -> None:
        self.rows = {}
        if self.path and self.path.exists():
            self.path.unlink()


class MemoryBackend:
    name = "memory"

    def __init__(self, directory: Path | None = None):
        self.directory = Path(directory) if directory else None

    def collection(self, name: str) -> MemoryCollection:
        return MemoryCollection(self.directory / f"{name}.json" if self.directory else None)


class ChromaCollection:
    def __init__(self, col):
        self.col = col

    def count(self) -> int:
        return self.col.count()

    def upsert(self, ids, documents, embeddings, metadatas) -> None:
        if ids:
            self.col.upsert(ids=list(ids), documents=list(documents),
                            embeddings=[list(map(float, e)) for e in embeddings], metadatas=list(metadatas))

    def query(self, embedding, k: int, where=None) -> list[dict]:
        n = min(k, self.col.count())
        if n <= 0:
            return []
        args = {"query_embeddings": [list(map(float, embedding))], "n_results": n,
                "include": ["documents", "metadatas", "distances"]}
        if where:
            args["where"] = where
        r = self.col.query(**args)
        # cosine space: distance = 1 - cosine similarity
        return [{"id": i, "document": d, "metadata": m or {}, "similarity": round(1 - float(dist), 4)}
                for i, d, m, dist in zip(r["ids"][0], r["documents"][0], r["metadatas"][0], r["distances"][0])]

    def delete_all(self) -> None:
        ids = self.col.get(include=[])["ids"]
        if ids:
            self.col.delete(ids=ids)


class ChromaBackend:
    name = "chroma"

    def __init__(self, directory: Path = DEFAULT_DIR):
        import chromadb
        from chromadb.config import Settings
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.client = chromadb.PersistentClient(path=str(directory),
                                                settings=Settings(anonymized_telemetry=False))
        self.directory = directory

    def collection(self, name: str) -> ChromaCollection:
        return ChromaCollection(self.client.get_or_create_collection(
            name=name, metadata={"hnsw:space": "cosine"}, embedding_function=None))


def open_backend(kind: str = "chroma", directory: Path | None = None):
    """'chroma' (default) or 'memory'. Falls back to memory when chromadb is missing."""
    if kind == "memory":
        return MemoryBackend(directory)
    try:
        return ChromaBackend(directory or DEFAULT_DIR)
    except ImportError:
        return MemoryBackend((directory or DEFAULT_DIR) / "memory")


class VectorStore:
    """The two collections for one embedding model."""

    def __init__(self, embedder, backend):
        self.embedder = embedder
        self.backend = backend
        self.best_practices = backend.collection(f"best_practices__{embedder.name}")
        self.patterns = backend.collection(f"patterns__{embedder.name}")

    @property
    def description(self) -> str:
        return f"{self.backend.name} store, {self.embedder.description}"

    def search(self, collection, text: str, k: int, where=None) -> list[dict]:
        if collection.count() == 0:
            return []
        return collection.query(self.embedder.embed([text])[0], k, where)

    def add(self, collection, ids, documents, metadatas) -> None:
        if ids:
            collection.upsert(ids, documents, self.embedder.embed(list(documents)), metadatas)
