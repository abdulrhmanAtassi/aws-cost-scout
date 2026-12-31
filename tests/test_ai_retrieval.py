"""ai/retrieval.py: finding -> text, best-practice matches, pattern store across scans (offline)."""

import copy
import json
from pathlib import Path

from aws_cost_scout.ai.knowledge import open_store
from aws_cost_scout.ai.retrieval import finding_text, match_report, retrieve, save_patterns

SAMPLE = Path(__file__).parent / "mock_data" / "report_sample.json"


def _report(scanned_at=None):
    r = json.loads(SAMPLE.read_text(encoding="utf-8"))
    if scanned_at:
        r["scanned_at"] = scanned_at
    return r


def _store(tmp_path):
    return open_store(embedder="hash", backend="memory", directory=tmp_path)


def _find(report, rule_id):
    return next((r, f) for r in report["resources"] for f in r["recommendations"] if f["rule_id"] == rule_id)


def test_finding_text_is_short_and_has_the_numbers():
    r, f = _find(_report(), "R1")
    text = finding_text(r, f)
    assert text.startswith(f"RDS instance {r['id']}: Idle DB instance (R1).")
    assert "Estimated saving $" in text and len(text) < 700


def test_retrieve_returns_the_rule_note(tmp_path):
    store, rep = _store(tmp_path), _report()
    match_report(store, rep, save=False)           # indexes the knowledge base
    r, f = _find(rep, "A5")
    ids = [b["id"] for b in retrieve(store, r, f, rep["scanned_at"], "mock")["best_practices"]]
    assert ids[0] == "aur-05"                       # Aurora Standard vs I/O-Optimized


def test_every_finding_gets_a_retrieval_block(tmp_path):
    rep = _report()
    summary = match_report(_store(tmp_path), rep)
    recs = [f for r in rep["resources"] for f in r["recommendations"]]
    assert summary["matched"] == len(recs) and all("retrieval" in f for f in recs)
    assert all(f["retrieval"]["best_practices"] for f in recs)


def test_patterns_are_saved_once_per_finding(tmp_path):
    store, rep = _store(tmp_path), _report()
    n = save_patterns(store, rep)
    assert n == store.patterns.count() == sum(len(r["recommendations"]) for r in rep["resources"])
    save_patterns(store, rep)                       # same scan again: upsert, no duplicates
    assert store.patterns.count() == n


def test_second_scan_matches_the_first_but_never_itself(tmp_path):
    store = _store(tmp_path)
    first = match_report(store, _report("2026-12-01T00:00:00+00:00"))
    assert first["with_similar_past_findings"] == 0                 # nothing to match yet
    second_report = _report("2026-12-08T00:00:00+00:00")
    second = match_report(store, second_report)
    assert second["with_similar_past_findings"] == second["matched"]
    past = [p for r in second_report["resources"] for f in r["recommendations"]
            for p in f["retrieval"]["similar_patterns"]]
    assert past and all(p["scanned_at"] == "2026-12-01T00:00:00+00:00" for p in past)


def test_mock_patterns_never_match_live_scans(tmp_path):
    store = _store(tmp_path)
    match_report(store, _report("2026-12-01T00:00:00+00:00"))       # mode "mock"
    live = copy.deepcopy(_report("2026-12-08T00:00:00+00:00"))
    live["mode"] = "live"
    assert match_report(store, live)["with_similar_past_findings"] == 0
