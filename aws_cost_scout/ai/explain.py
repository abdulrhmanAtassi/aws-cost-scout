"""
ai/explain.py
-------------
Step 4 of the AI layer: the LLM writes an explanation, a priority and steps for
each finding, using ONLY the finding and the text retrieved for it, and replies
in JSON. The answer is checked and attached to the finding as finding["ai"],
so the JSON report and the PDF include it. Then the scan's findings are saved
as patterns for later scans.

    explain_report(report, llm, store)            # what `scan --ai` and `ai explain` call

finding["ai"] = {
    "explanation": "...", "priority": "high|medium|low", "steps": ["...", ...],
    "sources": ["rds-01", ...],                    # best-practice notes the model used
    "similar_patterns": [...],                     # past findings shown to the model
    "model": "amazon.nova-lite-v1:0", "numbers_checked": true, "notes": [...]
}

Guard rails:
  - the prompt says to use only the given context and not to invent numbers;
  - every dollar amount in the answer must appear in the finding, otherwise
    numbers_checked is false and a note says so;
  - sources are limited to the notes actually retrieved;
  - a failed or unreadable answer never stops the scan: the finding gets
    {"error": ...} and keeps its rule-based result.
Answers are cached in ~/.cache/aws-cost-scout/ai_cache.json (same prompt, same
model -> same answer, no new cost).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from aws_cost_scout.ai.retrieval import finding_text, retrieve, save_patterns
from aws_cost_scout.ai.knowledge import index_knowledge_base
from aws_cost_scout.ai.llm import LLMError

CACHE_FILE = Path.home() / ".cache" / "aws-cost-scout" / "ai_cache.json"
PRIORITIES = ("high", "medium", "low")

SYSTEM = (
    "You are a FinOps assistant inside aws-cost-scout, a tool that finds cost waste in AWS databases. "
    "A rule engine has already measured the resource and calculated the saving; you explain its finding "
    "to an engineer. Use ONLY the FINDING and the CONTEXT you are given. Do not invent numbers, prices, "
    "dates or AWS features: every number you write must appear in the FINDING. If the context does not "
    "cover something, leave it out. Reply with one JSON object and nothing else, with exactly these keys:\n"
    '  "explanation": 2 to 4 plain sentences: what was found, why it costs money, what to do,\n'
    '  "priority": "high", "medium" or "low" (consider the saving, the risk of the change and the severity),\n'
    '  "steps": 3 to 6 short imperative steps to apply the change safely,\n'
    '  "sources": the ids of the CONTEXT notes you used, e.g. ["rds-01"].'
)


def build_prompt(resource: dict, f: dict, retrieval: dict) -> str:
    ev = "\n".join(f"- {e.get('signal')}: {e.get('observed')} (limit: {e.get('limit')})"
                   for e in f.get("evidence") or [])
    sav = f.get("estimated_monthly_savings")
    lines = [
        "### FINDING",
        f"Resource: {resource.get('service')} {resource.get('resource_type')} {resource.get('id')}",
        f"Rule: {f.get('rule_id')}",
        f"Title: {f.get('title')}",
        f"Severity: {f.get('severity')}",
        f"Confidence: {f.get('confidence')}",
        f"Estimated saving: {'$%s/month' % format(sav, ',.2f') if sav is not None else 'none (warning)'}",
        "Evidence:", ev or "- none",
        f"Action: {f.get('action')}",
    ]
    if f.get("constraints"):
        lines += ["Constraints:"] + [f"- {c}" for c in f["constraints"]]
    lines += ["", "### BEST PRACTICES"]
    for b in retrieval.get("best_practices", []):
        lines += [f"[{b['id']}] {b['title']}", b["text"].split(". ", 1)[-1] if b["text"].startswith(b["title"]) else b["text"]]
    if retrieval.get("similar_patterns"):
        lines += ["", "### SIMILAR PAST FINDINGS"]
        for p in retrieval["similar_patterns"]:
            lines.append(f"- ({p.get('scanned_at', '')[:10]}) {p['text']}")
    lines += ["", "Reply with the JSON object only."]
    return "\n".join(lines)


# ----------------------------------------------------------------------
# answer checking
# ----------------------------------------------------------------------

def _json_object(raw: str) -> dict:
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the model's answer")
    return json.loads(s[start:end + 1])


def _amounts(text: str) -> set[float]:
    return {round(float(m.replace(",", "")), 2) for m in re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)", text or "")}


def check_answer(raw: str, resource: dict, f: dict, retrieval: dict) -> dict:
    """Parse and validate the model's JSON. Raises ValueError when it is unusable."""
    obj = _json_object(raw)
    notes = []
    explanation = str(obj.get("explanation", "")).strip()
    if not explanation:
        raise ValueError("the answer has no explanation")
    priority = str(obj.get("priority", "")).strip().lower()
    if priority not in PRIORITIES:
        priority = {"HIGH": "high", "LOW": "low"}.get(f.get("severity", ""), "medium")
        notes.append("priority missing or invalid in the model's answer; taken from the rule's severity")
    steps = [str(s).strip() for s in (obj.get("steps") or []) if str(s).strip()][:8]
    if not steps:
        notes.append("the model gave no steps")
    retrieved = {b["id"] for b in retrieval.get("best_practices", [])}
    sources = [s for s in (obj.get("sources") or []) if s in retrieved]
    if len(sources) < len(obj.get("sources") or []):
        notes.append("sources not in the retrieved notes were dropped")

    allowed = _amounts(json.dumps(f)) | _amounts(finding_text(resource, f))
    if f.get("estimated_monthly_savings") is not None:
        allowed.add(round(float(f["estimated_monthly_savings"]), 2))
    invented = _amounts(explanation + " " + " ".join(steps)) - allowed
    if invented:
        notes.append("the answer contains dollar amounts that are not in the finding: "
                     + ", ".join(f"${a:,.2f}" for a in sorted(invented)) + "; trust the rule's numbers")
    return {"explanation": explanation, "priority": priority, "steps": steps, "sources": sources,
            "numbers_checked": not invented, "notes": notes}


# ----------------------------------------------------------------------
# cache
# ----------------------------------------------------------------------

class _Cache:
    def __init__(self, path: Path | None):
        self.path = path
        self.data = {}
        if path and path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                self.data = {}

    @staticmethod
    def key(model: str, prompt: str) -> str:
        return hashlib.sha256(f"{model}\n{prompt}".encode()).hexdigest()

    def get(self, k):
        return self.data.get(k)

    def put(self, k, v):
        self.data[k] = v

    def save(self):
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data), encoding="utf-8")


# ----------------------------------------------------------------------
# main entry
# ----------------------------------------------------------------------

def explain_report(report: dict, llm, store, limit: int | None = 20, save: bool = True,
                   cache_path: Path | None = CACHE_FILE, progress=None) -> dict:
    """
    Explain the `limit` largest recommendations plus every warning, in place.
    Returns a summary that is also stored as report["ai"].
    """
    index_knowledge_base(store)
    scan_id, mode = report.get("scanned_at", ""), report.get("mode", "live")
    recs = [(r, f) for r in report.get("resources", []) for f in r.get("recommendations", [])]
    recs.sort(key=lambda rf: rf[1].get("estimated_monthly_savings") or 0, reverse=True)
    warnings = [(r, f) for r in report.get("resources", []) for f in r.get("performance_findings", [])]
    todo = (recs[:limit] if limit else recs) + warnings

    cache = _Cache(cache_path)
    model = getattr(llm, "model", llm.name)
    done = failed = cached = 0
    for i, (r, f) in enumerate(todo, 1):
        if progress:
            progress(i, len(todo), r, f)
        retrieval = retrieve(store, r, f, scan_id, mode)
        prompt = build_prompt(r, f, retrieval)
        k = _Cache.key(model, SYSTEM + prompt)
        raw = cache.get(k)
        try:
            if raw is None:
                raw = llm.complete(SYSTEM, prompt)
            else:
                cached += 1
            answer = check_answer(raw, r, f, retrieval)
            if llm.name != "mock":
                cache.put(k, raw)
            done += 1
        except LLMError:
            if done == 0:                           # the model cannot be reached at all: stop with a clear error
                raise
            answer = {"error": "model call failed"}
            failed += 1
        except Exception as exc:                    # an unreadable answer never breaks the scan
            answer = {"error": str(exc)[:300]}
            failed += 1
        answer["similar_patterns"] = [{k2: p[k2] for k2 in ("resource_id", "rule_id", "scanned_at", "savings",
                                                             "similarity")} for p in retrieval["similar_patterns"]]
        answer["retrieved_notes"] = [{"id": b["id"], "title": b["title"], "similarity": b["similarity"],
                                      "source": b["source"]} for b in retrieval["best_practices"]]
        answer["model"] = model
        f["ai"] = answer
    cache.save()

    saved = save_patterns(store, report) if save else 0
    summary = {"provider": llm.name, "model": model, "store": store.description,
               "explained": done, "failed": failed, "from_cache": cached,
               "not_explained": max(0, len(recs) - (limit or len(recs))),
               "patterns_saved": saved, "patterns_total": store.patterns.count()}
    report["ai"] = summary
    return summary
