"""
engine/commitments_opensearch.py
--------------------------------
O8 — OpenSearch Reserved Instances, run ONCE after every service is scanned and
de-duplicated, like R12 / A8 (engine/commitments.py) and D9 / C6
(engine/commitments_dynamodb_documentdb.py): doc 12, commitments come last.

A candidate domain is active, production or unknown environment, running
>= 80% of the window, and has no open delete, data-node or master change
(O1 / O2 / O4 / O5 kept on it: "resolve O2/O5 first"). Its data and master nodes
are matched against the account's active Reserved Instances (same instance type);
the uncovered nodes are priced at the 1-year No Upfront discount in
pricing/opensearch_prices.py. The figure is an estimate (LOW confidence): Cost
Explorer's recommendation (ESInstanceDetails) is the number to buy from.
"""

from __future__ import annotations

from aws_cost_scout.engine.dedupe import COMPONENT, DELETE_RULES, ResourceResult
from aws_cost_scout.models import Finding
from aws_cost_scout.rules.common import classify_env, is_ignored

H = 730
O8_MIN_RUNNING_SHARE = 0.80            # [Convention] as R12: running >= 80% of hours
CPU = "CPUUtilization:Maximum"
BLOCKING_COMPONENTS = {"instance", "master"}


def _blocker(rr: ResourceResult) -> str | None:
    for f in rr.kept:
        if f.rule_id in DELETE_RULES or (f.component or COMPONENT.get(f.rule_id)) in BLOCKING_COMPONENTS:
            return f.rule_id
    return None


def o8_reserved_instances(results: list[ResourceResult], aggs: dict, prices, reserved: list[dict] | None) -> dict:
    """Adds O8 findings in place. Returns a summary for the report."""
    pool: dict[str, int] = {}
    for r in reserved or []:
        pool[r["instance_type"]] = pool.get(r["instance_type"], 0) + r["count"]
    owned = dict(pool)
    skipped, added, monthly = {}, 0, 0.0
    for rr in sorted(results, key=lambda x: x.resource.id):
        res, c = rr.resource, rr.resource.config
        if res.service != "opensearch" or res.resource_type != "domain" or res.status != "active" or is_ignored(res):
            continue
        if classify_env(res) == "nonprod":
            continue
        cpu = aggs.get(res.arn, {}).get(CPU)
        running = cpu.coverage if cpu else 0.0
        if running < O8_MIN_RUNNING_SHARE:
            continue
        b = _blocker(rr)
        if b:
            skipped[res.id] = b
            continue
        rows, od, uncovered_od = [], 0.0, 0.0
        groups = [("data", c["instance_type"], c["instance_count"])]
        if c.get("dedicated_master"):
            groups.append(("master", c.get("master_type"), c.get("master_count", 0)))
        for role, t, k in groups:
            p = prices.instance(t)
            if p is None or not k:
                continue
            covered = min(k, pool.get(t, 0))
            pool[t] = pool.get(t, 0) - covered
            od += k * p * H
            uncovered_od += (k - covered) * p * H
            rows.append(f"{role}: {k} x {t}, {covered} reserved")
        if uncovered_od <= 0:
            continue
        savings = round(uncovered_od * prices.ri_discount, 2)
        monthly += savings
        constraints = [
            "1-year term: reserve only nodes you will keep for the whole year",
            f"Estimate uses a {prices.ri_discount:.0%} 1-year No Upfront discount; buy from the Cost Explorer "
            "recommendation (it nets out existing reservations by size)",
            "Reserved Instances apply to one instance type in one Region",
        ]
        if reserved is None:
            constraints.append("Reserved Instances could not be read (es:DescribeReservedInstances): "
                               "existing reservations are not netted out")
        rr.kept.append(Finding(
            rule_id="O8", arn=res.arn, resource_id=res.id, title="Steady OpenSearch nodes: Reserved Instances",
            severity="MEDIUM" if savings >= 50 else "LOW", confidence="LOW",
            evidence={
                "Running share":          (f"{running:.0%} of {int(cpu.window_days)} days", f">= {O8_MIN_RUNNING_SHARE:.0%}"),
                "Nodes":                  ("; ".join(rows), "uncovered nodes only"),
                "On-Demand (uncovered)":  (f"${uncovered_od:,.2f}/month of ${od:,.2f}", "—"),
                "Discount used":          (f"{prices.ri_discount:.0%} (1-year No Upfront, approximate)", "—"),
                "Open changes":           ("none (no delete / node / master change kept)", "resolve O1, O2, O4, O5 first"),
            },
            window_days=int(cpu.window_days),
            provenance="[AWS] OpenSearch Reserved Instances (1 or 3 years); [Convention] running >= 80% of hours "
                       "(as R12)",
            action=f"Buy 1-year Reserved Instances for the uncovered nodes of {res.id}.",
            savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints, component="commitment",
        ))
        added += 1
    return {"findings": added, "reserved_owned": owned if reserved is not None else None,
            "reserved_unused": {t: k for t, k in pool.items() if k > 0} if reserved is not None else None,
            "skipped_for_open_changes": skipped, "estimated_monthly_savings": round(monthly, 2)}
