"""
report/json_out.py
------------------
Turns a RunResult (engine/runner.py) into one JSON document.

The same document feeds the terminal output, the future PDF report and the
AI layer, so they can never disagree (Data Foundations doc, section 6 step 8).
Per-finding fields mirror what AWS Cost Optimization Hub reports
(estimated monthly savings, lookback period, action type) so the output can
be compared with AWS's own recommendations.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from aws_cost_scout import __version__
from aws_cost_scout.engine.dedupe import COMPONENT, DELETE_RULES
from aws_cost_scout.models import Finding, InsufficientData

SCHEMA_VERSION = "1.0"


def action_type(f: Finding) -> str:
    """Cost Optimization Hub-style action type."""
    if f.rule_id == "D7" and f.savings_monthly is None:
        return "Disable stream"                # D7 stream: no saving (streams are billed only on reads)
    if f.rule_id == "O7":
        return "Delete" if f.component == "collection" else "Modify capacity"   # collection / OCU floor
    if f.rule_id in DELETE_RULES:
        return "Stop" if f.rule_id in ("R1", "C1") and "stop" in f.action.lower()[:40] else "Delete"
    comp = f.component or COMPONENT.get(f.rule_id)
    if comp == "support":
        return "Upgrade"                       # R9 / A8 Extended Support: major-version upgrade
    if comp == "snapshot":
        return "Delete"                        # R11 / A7 old manual snapshot
    if comp == "commitment":
        return "Purchase commitment"           # R12 / A8 Reserved Instance or Database Savings Plan
    if comp == "backup":
        return "Modify backup"
    if comp == "ttl":
        return "Enable TTL"                    # D8 hint: no saving estimate
    if comp == "capacity":
        return "Change capacity mode" if f.rule_id == "D4" else "Rightsize"
    if comp == "table_class":
        return "Change table class"
    if comp == "master":
        return "Modify master nodes"           # O4 remove / downsize dedicated masters
    if comp == "tiering":
        return "Enable tiering"                # O6 UltraWarm / cold + ISM
    if f.savings_monthly is None:
        return "Upsize"
    if comp == "storage":
        return "Modify storage"
    if f.rule_id == "R7":
        return "Modify deployment"
    return "Rightsize" if f.rule_id in ("R2", "C2", "O2") else "Change class"


def finding_dict(f: Finding) -> dict:
    return {
        "rule_id": f.rule_id,
        "title": f.title,
        "severity": f.severity,
        "confidence": f.confidence,
        "action_type": action_type(f),
        "kind": ("warning" if action_type(f) in ("Upgrade", "Modify backup", "Enable TTL", "Disable stream")
                 else "performance")
                if f.savings_monthly is None else "saving",
        "estimated_monthly_savings": f.savings_monthly,
        "lookback_days": f.window_days,
        "evidence": [{"signal": k, "observed": _plain(v), "limit": _plain(lim)}
                     for k, (v, lim) in f.evidence.items()],
        "action": f.action,
        "constraints": list(f.constraints),
        "provenance": f.provenance,
        "pricing_basis": f.pricing_basis,
    }


def build_report(run, region: str, services: list[str], mode: str) -> dict:
    resources = []
    raw_total = 0.0
    counts = {"findings": 0, "kept": 0, "alternatives": 0, "performance": 0, "not_evaluated": 0}
    for rr in run.results:
        r = rr.resource
        raw_total += sum(f.savings_monthly or 0 for f in rr.kept)
        raw_total += sum(f.savings_monthly or 0 for f, _ in rr.alternatives)
        counts["kept"] += len(rr.kept)
        counts["alternatives"] += len(rr.alternatives)
        counts["performance"] += len(rr.performance)
        counts["not_evaluated"] += len(rr.insufficient)
        resources.append({
            "arn": r.arn,
            "id": r.id,
            "service": r.service,
            "resource_type": r.resource_type,
            "region": r.region,
            "status": r.status,
            "config": {k: _plain(v) for k, v in r.config.items()},
            "tags": r.tags,
            "estimated_monthly_savings": rr.savings_monthly,
            "recommendations": [finding_dict(f) for f in rr.kept],
            "alternatives": [{**finding_dict(f), "not_counted_because": why} for f, why in rr.alternatives],
            "performance_findings": [finding_dict(f) for f in rr.performance],
            "not_evaluated": [{"rule_id": x.rule_id, "reason": x.reason} for x in rr.insufficient],
        })
    counts["findings"] = counts["kept"] + counts["alternatives"] + counts["performance"]
    resources.sort(key=lambda x: x["estimated_monthly_savings"], reverse=True)

    total = run.total_savings
    return {
        "schema_version": SCHEMA_VERSION,
        "tool": {"name": "aws-cost-scout", "version": __version__},
        "scanned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": mode,
        "region": region,
        "services": services,
        "pricing_basis": run.pricing_basis,
        "summary": {
            "resources_scanned": len(run.results),
            "metric_series": run.series_count,
            **counts,
            "sum_of_all_findings_monthly": round(raw_total, 2),
            "estimated_monthly_savings": total,
            "estimated_yearly_savings": round(total * 12, 2),
        },
        "commitments": _commitments(getattr(run, "commitments", None)),
        "resources": resources,
    }


def _commitments(c: dict | None) -> dict | None:
    """Account-level R12 / A8 summary, JSON-safe (tuple keys -> 'engine/family')."""
    if c is None:
        return None
    key = lambda k: "/".join(k) if isinstance(k, tuple) else str(k)
    return {
        "candidates": c["candidates"],
        "findings": c["findings"],
        "suggested_commitment_per_hour": c["suggested_commitment_per_hour"],
        "active_database_savings_plans_per_hour": c["active_database_savings_plans_per_hour"],
        "ri_units_owned": {key(k): v for k, v in c["ri_units_owned"].items()},
        "ri_units_unused": {key(k): v for k, v in c["ri_units_unused"].items()},
        "skipped_for_open_changes": c["skipped_for_open_changes"],
        **({"dynamodb_documentdb": _plain(c["dynamodb_documentdb"])} if "dynamodb_documentdb" in c else {}),
        **({"opensearch": _plain(c["opensearch"])} if "opensearch" in c else {}),
    }


def write_json(report: dict, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return path


def _plain(v):
    """JSON-friendly value (tuples -> lists, everything else as is or str)."""
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    return str(v)
