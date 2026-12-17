"""ai/knowledge.py + ai/store.py: the best-practice notes load, index and search (offline)."""

from aws_cost_scout.ai.knowledge import index_knowledge_base, load_knowledge_base, open_store, search_best_practices


def _store(tmp_path):
    # offline: word-hashing embedder + the JSON-file backend (same interface as Chroma)
    return open_store(embedder="hash", backend="memory", directory=tmp_path)


def test_knowledge_base_is_valid():
    kb = load_knowledge_base()
    assert len(kb["chunks"]) >= 30
    assert {c["service"] for c in kb["chunks"]} == {"rds", "aurora", "dynamodb", "documentdb", "opensearch", "general"}


def test_index_once_then_skip(tmp_path):
    store = _store(tmp_path)
    first = index_knowledge_base(store)
    assert first["added"] == first["total"] == len(load_knowledge_base()["chunks"])
    assert index_knowledge_base(store)["skipped"] is True          # same version: nothing re-embedded
    assert index_knowledge_base(store, rebuild=True)["added"] == first["total"]


def test_index_persists_on_disk(tmp_path):
    index_knowledge_base(_store(tmp_path))
    assert _store(tmp_path).best_practices.count() > 0                 # a new process sees the notes


def test_search_finds_the_matching_note(tmp_path):
    store = _store(tmp_path)
    index_knowledge_base(store)
    hits = search_best_practices(store, "RDS instance idle, 0 connections for 14 days, stop or delete",
                                 service="rds", rule_id="R1", k=3)
    assert hits[0]["id"] in ("rds-01", "rds-02")
    assert all(h["service"] in ("rds", "general") for h in hits)


def test_service_filter(tmp_path):
    store = _store(tmp_path)
    index_knowledge_base(store)
    hits = search_best_practices(store, "switch capacity mode on demand provisioned", service="dynamodb", k=4)
    assert hits and all(h["service"] in ("dynamodb", "general") for h in hits)
    assert hits[0]["id"] == "ddb-01"
