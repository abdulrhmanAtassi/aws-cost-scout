"""
ai/retrieval.py
---------------
Steps 2 and 3 of the AI layer: the pattern store and retrieval.

  finding_text()      one finding from the report -> one short sentence, e.g.
                      "RDS instance dev-mysql-small: Idle DB instance (R1). Connections (max) 0 (limit 0);
                       CPU p99 3.0% (limit < 5). Action: ... Estimated saving $14.71/month."
  retrieve()          for one finding: the closest best-practice notes and the most
                      similar findings from EARLIER scans (never the same scan)
  save_patterns()     store this scan's findings in the patterns collection, so later
                      scans can match against them
  match_report()      both, for every recommendation in a report; adds a "retrieval"
                      block to each finding in the JSON report

    aws-cost-scout ai match report.json        # from a saved report
"""

from __future__ import annotations

import hashlib

from aws_cost_scout.ai.knowledge import index_knowledge_base, search_best_practices

SERVICE_LABEL = {"rds": "RDS", "aurora": "Aurora", "dynamodb": "DynamoDB", "documentdb": "DocumentDB",
                 "opensearch": "OpenSearch"}
MIN_PATTERN_SIMILARITY = 0.30      # below this a "similar" past finding is not really similar


def finding_text(resource: dict, f: dict, max_evidence: int = 4) -> str:
    """The short text that is embedded and searched for one finding."""
    svc = SERVICE_LABEL.get(resource.get("service"), resource.get("service", ""))
    parts = [f"{svc} {resource.get('resource_type', '')} {resource.get('id', '')}: {f.get('title', '')} "
             f"({f.get('rule_id', '')})."]
    ev = []
    for e in (f.get("evidence") or [])[:max_evidence]:
        lim = str(e.get("limit", "")).strip()
        ev.append(f"{e.get('signal')} {e.get('observed')}" + (f" (limit {lim})" if lim and lim != "—" else ""))
    if ev:
        parts.append("; ".join(ev) + ".")
    if f.get("action"):
        parts.append(f"Action: {f['action']}")
    sav = f.get("estimated_monthly_savings")
    if sav is not None:
        parts.append(f"Estimated saving ${sav:,.2f}/month.")
    return " ".join(p.strip() for p in parts if p.strip())


def _pattern_id(resource: dict, f: dict, scan_id: str) -> str:
    # rule + title: one resource can have two findings of the same rule (A8 Extended Support + A8 commitment)
    raw = f"{f.get('rule_id')}|{f.get('title')}|{resource.get('arn') or resource.get('id')}|{scan_id}"
    return "pat-" + hashlib.sha1(raw.encode()).hexdigest()[:16]


def retrieve(store, resource: dict, f: dict, scan_id: str = "", mode: str = "live",
             k_practices: int = 4, k_patterns: int = 3, min_similarity: float = MIN_PATTERN_SIMILARITY) -> dict:
    """
    Best-practice notes and similar past findings for one finding.
    Past findings come only from other scans in the same mode (mock scans
    never match live ones).
    """
    text = finding_text(resource, f)
    practices = search_best_practices(store, text, service=resource.get("service"),
                                      rule_id=f.get("rule_id"), k=k_practices)
    where = {"$and": [{"mode": mode}, {"scan_id": {"$ne": scan_id}}]}
    past = [p for p in store.search(store.patterns, text, k_patterns, where) if p["similarity"] >= min_similarity]
    return {
        "query": text,
        "best_practices": [{"id": p["id"], "title": p["title"], "similarity": p["similarity"],
                            "source": p["source"], "text": p["document"]} for p in practices],
        "similar_patterns": [{"id": p["id"], "similarity": p["similarity"], "text": p["document"],
                              "rule_id": p["metadata"].get("rule_id"), "resource_id": p["metadata"].get("resource_id"),
                              "scanned_at": p["metadata"].get("scan_id"),
                              "savings": p["metadata"].get("savings")} for p in past],
    }


def save_patterns(store, report: dict) -> int:
    """Store every kept recommendation of this scan as a pattern. Returns how many were saved."""
    scan_id, mode = report.get("scanned_at", ""), report.get("mode", "live")
    ids, docs, metas = [], [], []
    for r in report.get("resources", []):
        for f in r.get("recommendations", []):
            ids.append(_pattern_id(r, f, scan_id))
            docs.append(finding_text(r, f))
            metas.append({
                "rule_id": f.get("rule_id", ""), "service": r.get("service", ""),
                "resource_type": r.get("resource_type", ""), "resource_id": r.get("id", ""),
                "title": f.get("title", ""), "savings": float(f.get("estimated_monthly_savings") or 0.0),
                "severity": f.get("severity", ""), "scan_id": scan_id, "mode": mode,
            })
    store.add(store.patterns, ids, docs, metas)
    return len(ids)


def match_report(store, report: dict, save: bool = True, limit: int | None = None,
                 k_practices: int = 4, k_patterns: int = 3) -> dict:
    """
    Retrieval for every recommendation (largest savings first, `limit` of them),
    written into the report as finding["retrieval"]. Then, if save=True, this
    scan's findings are added to the pattern store. Returns a summary.
    """
    index_knowledge_base(store)                       # no-op when already indexed
    scan_id, mode = report.get("scanned_at", ""), report.get("mode", "live")
    items = [(r, f) for r in report.get("resources", []) for f in r.get("recommendations", [])]
    items.sort(key=lambda rf: rf[1].get("estimated_monthly_savings") or 0, reverse=True)
    matched = with_history = 0
    for r, f in items[:limit] if limit else items:
        f["retrieval"] = retrieve(store, r, f, scan_id, mode, k_practices, k_patterns)
        matched += 1
        with_history += bool(f["retrieval"]["similar_patterns"])
    saved = save_patterns(store, report) if save else 0
    summary = {"matched": matched, "with_similar_past_findings": with_history, "patterns_saved": saved,
               "patterns_total": store.patterns.count(), "store": store.description}
    report["ai_retrieval"] = summary
    return summary
