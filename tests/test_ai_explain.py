"""ai/explain.py: prompt, JSON checking, attaching to the report, patterns (offline, no Bedrock)."""

import json
from pathlib import Path

import pytest

from aws_cost_scout.ai.explain import build_prompt, check_answer, explain_report
from aws_cost_scout.ai.knowledge import open_store
from aws_cost_scout.ai.llm import LLMError, MockLLM
from aws_cost_scout.ai.retrieval import retrieve

SAMPLE = Path(__file__).parent / "mock_data" / "report_sample.json"


def _report():
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def _store(tmp_path):
    return open_store(embedder="hash", backend="memory", directory=tmp_path / "vectors")


def _find(report, rule_id):
    return next((r, f) for r in report["resources"] for f in r["recommendations"] if f["rule_id"] == rule_id)


class FixedLLM:
    """Returns one canned answer, to test the checking."""
    name, model = "fixed", "fixed-test-model"

    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def complete(self, system, user, max_tokens=700):
        self.calls += 1
        return self.answer


class DownLLM:
    name, model = "bedrock", "down"

    def complete(self, system, user, max_tokens=700):
        raise LLMError("no model access")


def _retrieval(tmp_path, rule="R1"):
    store, rep = _store(tmp_path), _report()
    from aws_cost_scout.ai.knowledge import index_knowledge_base
    index_knowledge_base(store)
    r, f = _find(rep, rule)
    return r, f, retrieve(store, r, f, rep["scanned_at"], rep["mode"])


def test_prompt_has_finding_notes_and_json_instruction(tmp_path):
    r, f, rt = _retrieval(tmp_path)
    p = build_prompt(r, f, rt)
    assert "### FINDING" in p and "### BEST PRACTICES" in p and f["title"] in p
    assert f"[{rt['best_practices'][0]['id']}]" in p and p.endswith("Reply with the JSON object only.")


def test_good_answer_passes(tmp_path):
    r, f, rt = _retrieval(tmp_path)
    note = rt["best_practices"][0]["id"]
    raw = "```json\n" + json.dumps({"explanation": "Idle for 30 days.", "priority": "High",
                                    "steps": ["Snapshot", "Delete"], "sources": [note, "made-up-99"]}) + "\n```"
    a = check_answer(raw, r, f, rt)
    assert a["priority"] == "high" and a["steps"] == ["Snapshot", "Delete"]
    assert a["sources"] == [note] and a["numbers_checked"]


def test_invented_dollar_amount_is_flagged(tmp_path):
    r, f, rt = _retrieval(tmp_path)
    a = check_answer(json.dumps({"explanation": "This saves $999.99 a month.", "priority": "low",
                                 "steps": ["x"]}), r, f, rt)
    assert a["numbers_checked"] is False and any("999.99" in n for n in a["notes"])


def test_real_saving_is_allowed(tmp_path):
    r, f, rt = _retrieval(tmp_path)
    sav = f["estimated_monthly_savings"]
    a = check_answer(json.dumps({"explanation": f"Deleting it saves ${sav:,.2f} per month.",
                                 "priority": "medium", "steps": ["x"]}), r, f, rt)
    assert a["numbers_checked"] is True


def test_bad_priority_falls_back_to_severity(tmp_path):
    r, f, rt = _retrieval(tmp_path)
    a = check_answer(json.dumps({"explanation": "x", "priority": "urgent!!", "steps": ["y"]}), r, f, rt)
    assert a["priority"] in ("high", "medium", "low") and a["notes"]


def test_not_json_raises(tmp_path):
    r, f, rt = _retrieval(tmp_path)
    with pytest.raises(ValueError):
        check_answer("Sorry, I cannot help with that.", r, f, rt)


def test_explain_report_attaches_ai_and_saves_patterns(tmp_path):
    rep, store = _report(), _store(tmp_path)
    s = explain_report(rep, MockLLM(), store, limit=10, cache_path=tmp_path / "cache.json")
    recs = sorted((f for r in rep["resources"] for f in r["recommendations"]),
                  key=lambda f: f["estimated_monthly_savings"] or 0, reverse=True)
    assert all(f["ai"]["priority"] in ("high", "medium", "low") and f["ai"]["steps"] for f in recs[:10])
    assert all("ai" not in f for f in recs[10:])                # outside the limit
    warns = [f for r in rep["resources"] for f in r["performance_findings"]]
    assert all("ai" in f for f in warns)                         # warnings are always explained
    assert s["explained"] == 10 + len(warns) and s["failed"] == 0
    assert s["patterns_saved"] == len(recs) and rep["ai"]["model"] == "mock (no model call)"


def test_unreadable_answer_does_not_break_the_scan(tmp_path):
    rep = _report()
    s = explain_report(rep, FixedLLM("not json"), _store(tmp_path), limit=3, cache_path=None)
    assert s["failed"] == s["explained"] + s["failed"] and s["explained"] == 0
    assert all("error" in f["ai"] for r in rep["resources"] for f in r["recommendations"] if "ai" in f)


def test_no_model_access_stops_with_a_clear_error(tmp_path):
    with pytest.raises(LLMError):
        explain_report(_report(), DownLLM(), _store(tmp_path), limit=3, cache_path=None)


def test_answers_are_cached(tmp_path):
    good = json.dumps({"explanation": "x", "priority": "low", "steps": ["y"], "sources": []})
    llm = FixedLLM(good)
    explain_report(_report(), llm, _store(tmp_path), limit=2, cache_path=tmp_path / "c.json", save=False)
    first = llm.calls
    explain_report(_report(), llm, _store(tmp_path), limit=2, cache_path=tmp_path / "c.json", save=False)
    assert llm.calls == first                                     # second run: all from the cache
