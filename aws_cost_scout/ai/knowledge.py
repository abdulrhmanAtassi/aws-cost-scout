"""
ai/knowledge.py
---------------
Loads the AWS best-practice notes (ai/knowledge/best_practices.json) into the
vector database and searches them.

    store = open_store()                      # Chroma in ~/.cache/aws-cost-scout/vectors
    index_knowledge_base(store)               # embed the 36 notes once
    search_best_practices(store, "RDS instance idle, 0 connections for 14 days", service="rds")

    aws-cost-scout ai index                   # same, from the command line
    aws-cost-scout ai search "idle rds instance" --service rds
"""

from __future__ import annotations

import json
from pathlib import Path

from aws_cost_scout.ai.embeddings import get_embedder
from aws_cost_scout.ai.store import VectorStore, open_backend

KB_FILE = Path(__file__).resolve().parent / "knowledge" / "best_practices.json"
SERVICES = ("rds", "aurora", "dynamodb", "documentdb", "opensearch", "general")


def load_knowledge_base(path: Path = KB_FILE) -> dict:
    """The JSON file as a dict: {"version", "description", "chunks": [...]}, checked."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    seen = set()
    for c in data["chunks"]:
        missing = {"id", "service", "topic", "rules", "title", "text", "source"} - set(c)
        if missing:
            raise ValueError(f"Knowledge chunk {c.get('id')} is missing {sorted(missing)}")
        if c["service"] not in SERVICES:
            raise ValueError(f"Knowledge chunk {c['id']} has unknown service {c['service']!r}")
        if c["id"] in seen:
            raise ValueError(f"Duplicate knowledge chunk id {c['id']}")
        seen.add(c["id"])
    return data


def open_store(embedder: str = "local", backend: str = "chroma", directory=None,
               session=None, region: str = "us-east-1") -> VectorStore:
    """The vector store for one embedding model (two collections: best_practices, patterns)."""
    return VectorStore(get_embedder(embedder, session=session, region=region), open_backend(backend, directory))


def index_knowledge_base(store: VectorStore, rebuild: bool = False, path: Path = KB_FILE) -> dict:
    """
    Embed every note and store it in the best_practices collection.
    Skips the work when the collection already holds this version of the file
    (unless rebuild=True). Returns {"added", "total", "version", "skipped"}.
    """
    data = load_knowledge_base(path)
    chunks, version = data["chunks"], data.get("version", "")
    col = store.best_practices
    if rebuild:
        col.delete_all()
    elif col.count() == len(chunks) and _stored_version(store) == version:
        return {"added": 0, "total": col.count(), "version": version, "skipped": True}

    ids = [c["id"] for c in chunks]
    # what gets embedded: title + text (the meaning); the rest is metadata for filters and citations
    documents = [f"{c['title']}. {c['text']}" for c in chunks]
    metadatas = [{"service": c["service"], "topic": c["topic"], "rules": c["rules"], "title": c["title"],
                  "source": c["source"], "kb_version": version} for c in chunks]
    store.add(col, ids, documents, metadatas)
    return {"added": len(ids), "total": col.count(), "version": version, "skipped": False}


def _stored_version(store: VectorStore) -> str | None:
    hits = store.search(store.best_practices, "database cost", 1)
    return hits[0]["metadata"].get("kb_version") if hits else None


def search_best_practices(store: VectorStore, text: str, service: str | None = None,
                          rule_id: str | None = None, k: int = 4) -> list[dict]:
    """
    The k notes closest in meaning to `text`. With `service`, only that service's
    notes and the general ones are considered. With `rule_id`, notes written for
    that rule get a small boost, so the rule's own guidance ranks first.
    Each hit: {"id", "title", "service", "source", "similarity", "document"}.
    """
    where = {"service": {"$in": [service, "general"]}} if service else None
    hits = store.search(store.best_practices, text, max(k * 2, k), where)
    for h in hits:
        rules = h["metadata"].get("rules", "").split(",")
        h["score"] = h["similarity"] + (0.15 if rule_id and rule_id in rules else 0.0)
    hits.sort(key=lambda h: h["score"], reverse=True)
    return [{"id": h["id"], "title": h["metadata"].get("title", ""), "service": h["metadata"].get("service", ""),
             "source": h["metadata"].get("source", ""), "similarity": h["similarity"], "document": h["document"]}
            for h in hits[:k]]
