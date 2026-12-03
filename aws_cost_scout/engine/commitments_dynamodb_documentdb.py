"""
engine/commitments_dynamodb_documentdb.py
-----------------------------------------
D9 (DynamoDB reserved capacity) and the commitments part of C6 (DocumentDB
Database Savings Plans), run ONCE after every service is scanned and
de-duplicated — the same place engine/commitments.py runs R12 / A8 (doc 12:
commitments come last, after deletes and rightsizing are resolved).

D9  Reserved capacity is bought per Region, not per table. The candidate units are
    the regional p10 of hourly provisioned RCU / WCU over 60 days, summed over
    provisioned Standard-class tables and GSIs that have no open delete or capacity
    change, rounded down to 100-unit lots. In live mode the Cost Explorer
    recommendation is used first (it already nets out existing reservations).
    The finding is attached to a pseudo resource "reserved-capacity (<region>)".

C6  DocumentDB has no Reserved Instances; Database Savings Plans cover its
    provisioned instances. A candidate is available, production or unknown
    environment, running >= 80% of the window, with no open delete / class /
    storage-type change on it or its cluster. The discount is the catalog's
    Database Savings Plans figure (35%).
"""

from __future__ import annotations

from aws_cost_scout.engine.dedupe import COMPONENT, DELETE_RULES, ResourceResult
from aws_cost_scout.models import Finding, InsufficientData, Resource
from aws_cost_scout.rules.common import DAYS_TOLERANCE, classify_env, is_ignored
from aws_cost_scout.rules.windows import percentile

H = 730

# ---- D9 ----
D9_DAYS, D9_MIN_DAYS = 60, 30          # [AWS] Cost Explorer 60-day lookback; [Convention] 30-day minimum
D9_PERCENTILE = 10                     # [Convention] units held in 90% of hours
D9_LOT = 100                           # [AWS] reserved capacity is sold in 100-unit blocks
D9_MIN_COVERAGE = 0.8
D9_BLOCKING = {"D1", "D2", "D3", "D4", "D6"}
PR_MIN, PW_MIN = "ProvisionedReadCapacityUnits:Minimum", "ProvisionedWriteCapacityUnits:Minimum"

# ---- C6 ----
C6_MIN_RUNNING_SHARE = 0.80            # [Convention] as R12: running >= 80% of hours
DB_SP_DISCOUNT = 0.35                  # Data Foundations doc C6: Database Savings Plans figure
CPU = "CPUUtilization:Maximum"


def _blocker(rr: ResourceResult | None, rules: set[str] | None = None, comps: set[str] = frozenset()) -> str | None:
    if rr is None:
        return None
    for f in rr.kept:
        comp = f.component or COMPONENT.get(f.rule_id, f.rule_id)
        if f.rule_id in DELETE_RULES or (rules and f.rule_id in rules) or comp in comps:
            return f.rule_id
    return None


# ----------------------------------------------------------------------
# D9 — DynamoDB reserved capacity
# ----------------------------------------------------------------------

def _ce_dynamodb(session, region: str) -> dict | None:
    """Cost Explorer reserved-capacity recommendation for the account (live mode only)."""
    if session is None:
        return None
    try:
        rec = session.client("ce", region_name="us-east-1").get_reservation_purchase_recommendation(
            Service="Amazon DynamoDB Service", LookbackPeriodInDays="SIXTY_DAYS",
            TermInYears="ONE_YEAR", PaymentOption="PARTIAL_UPFRONT")
    except Exception:                          # no ce:* permission or service not offered
        return None
    total = 0.0
    for r in rec.get("Recommendations", []):
        for d in r.get("RecommendationDetails", []):
            if region in str(d.get("InstanceDetails", {})) or not d.get("InstanceDetails"):
                total += float(d.get("EstimatedMonthlySavingsAmount", 0) or 0)
    return {"monthly_savings": round(total, 2)}


def d9_reserved_capacity(results: list[ResourceResult], series_by_arn: dict, prices, region: str,
                         session=None, use_mock: bool = True) -> tuple[ResourceResult | None, dict]:
    tables, skipped = [], {}
    series_end = next((s.end for lst in series_by_arn.values() for s in lst), None)
    for rr in results:
        t = rr.resource
        c = t.config
        if (t.service != "dynamodb" or t.resource_type != "table" or c.get("billing_mode") != "PROVISIONED"
                or c.get("table_class") != "STANDARD" or t.status != "ACTIVE" or is_ignored(t)):
            continue
        if t.created_at and series_end and (series_end - t.created_at).days < D9_MIN_DAYS:
            skipped[t.id] = "too new"
            continue
        b = _blocker(rr, D9_BLOCKING, {"capacity"})
        if b:
            skipped[t.id] = b
            continue
        tables.append(t)
    members = list(tables)
    for rr in results:
        g = rr.resource
        if g.resource_type == "gsi" and any(g.parent_arn == t.arn for t in tables):
            b = _blocker(rr, D9_BLOCKING, {"capacity"})
            if b:
                skipped[g.id] = b
            else:
                members.append(g)

    summary = {"tables": [t.id for t in tables], "skipped_for_open_changes": skipped}
    if not members:
        return None, summary

    hours = {"Read": {}, "Write": {}}
    span = 0.0
    for m in members:
        for s in series_by_arn.get(m.arn, []):
            k = f"{s.spec.metric}:{s.spec.statistic}"
            if k not in (PR_MIN, PW_MIN) or s.spec.period_s != 3600:
                continue
            span = max(span, s.spec.window_days)
            side = "Read" if k == PR_MIN else "Write"
            for t, v in s.points:
                hours[side][t] = hours[side].get(t, 0.0) + v
    pseudo = Resource(arn=f"arn:aws:dynamodb:{region}::reserved-capacity", id=f"reserved-capacity ({region})",
                      service="dynamodb", region=region, status="n/a", resource_type="commitment",
                      created_at=None, config={"tables": len(tables), "capacity_series": len(members)})
    out = ResourceResult(resource=pseudo)
    expected = (span or D9_DAYS) * 24
    cov = len(hours["Read"]) / expected if expected else 0.0
    days = cov * (span or D9_DAYS)
    if days < D9_MIN_DAYS * DAYS_TOLERANCE or cov < D9_MIN_COVERAGE * D9_MIN_DAYS / D9_DAYS:
        out.insufficient.append(InsufficientData("D9", pseudo.arn, pseudo.id,
                                                 f"{days:.0f} days of hourly provisioned capacity (needs {D9_MIN_DAYS})"))
        return out, summary

    p10 = {s: percentile(list(v.values()), D9_PERCENTILE) or 0.0 for s, v in hours.items()}
    units = {s: int(p10[s] // D9_LOT) * D9_LOT for s in p10}
    est = round((units["Read"] * (prices.rcu_hour - prices.reserved_rcu_hour)
                 + units["Write"] * (prices.wcu_hour - prices.reserved_wcu_hour)) * H, 2)
    ce = None if use_mock else _ce_dynamodb(session, region)
    constraints = ["Reserved capacity is billed for the whole 1-year term whether used or not",
                   "Applies to Standard-class provisioned capacity only (not on-demand, not Standard-IA)",
                   "Reserved capacity and a Database Savings Plan cannot both discount the same usage"]
    if ce and ce["monthly_savings"] > 0:
        savings, source, conf = ce["monthly_savings"], "Cost Explorer recommendation (60-day lookback)", "HIGH"
    elif units["Read"] + units["Write"] >= D9_LOT:
        savings, source = est, f"regional p{D9_PERCENTILE} of hourly provisioned units"
        conf = "MEDIUM" if days >= D9_DAYS * DAYS_TOLERANCE else "LOW"
        constraints.insert(0, "Existing reserved capacity has no describe API: net it out in the Billing console "
                              "(Reservations) before buying")
    else:
        summary["p10_units"] = p10
        return None, summary
    summary.update({"p10_units": p10, "reserve_units": units, "estimate_monthly": est})
    out.kept.append(Finding(
        rule_id="D9", arn=pseudo.arn, resource_id=pseudo.id, title="Steady provisioned capacity: buy reserved capacity",
        severity="MEDIUM" if savings >= 50 else "LOW", confidence=conf,
        evidence={
            "Tables / capacity series":   (f"{len(tables)} / {len(members)}", "Standard class, provisioned, no open change"),
            f"Hourly RCU p{D9_PERCENTILE}": (round(p10["Read"]), f">= {D9_LOT}"),
            f"Hourly WCU p{D9_PERCENTILE}": (round(p10["Write"]), f">= {D9_LOT}"),
            "Reserve (100-unit lots)":    (f"{units['Read']} RCU / {units['Write']} WCU", "—"),
            "Estimate from the catalog":  (f"${est:,.2f}/month", "—"),
            "Saving source":              (source, "CE recommendation first"),
            "Days of hourly data":        (round(days, 1), f">= {D9_MIN_DAYS} (HIGH >= {D9_DAYS})"),
            "Excluded (open changes)":    (", ".join(f"{k} ({v})" for k, v in skipped.items()) or "none",
                                           "resolve D1/D3/D4/D6 first"),
        },
        window_days=round(days),
        provenance="[AWS] reserved capacity in 100-unit blocks, Cost Explorer 60-day recommendation; "
                   f"[Convention] regional p{D9_PERCENTILE} of hourly provisioned units",
        action=(f"Buy 1-year DynamoDB reserved capacity in {region}: {units['Read']} RCU and {units['Write']} WCU, "
                "after acting on the open capacity findings."),
        savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints, component="commitment",
    ))
    return out, summary


# ----------------------------------------------------------------------
# C6 — DocumentDB Database Savings Plans
# ----------------------------------------------------------------------

def c6_savings_plans(results: list[ResourceResult], aggs: dict, prices, owned: dict, by_arn: dict) -> dict:
    rr_by_arn = {rr.resource.arn: rr for rr in results}
    plans = (owned or {}).get("savings_plans")
    sp_hourly = sum(p["commitment_per_hour"] for p in plans) if plans else 0.0
    skipped, added, hourly_total = {}, 0, 0.0
    for rr in results:
        res, c = rr.resource, rr.resource.config
        if res.service != "documentdb" or res.resource_type != "instance":
            continue
        if c.get("serverless") or res.status != "available" or is_ignored(res):
            continue
        cluster = by_arn.get(res.parent_arn)
        if classify_env(cluster or res) == "nonprod":
            continue
        cpu = aggs.get(res.arn, {}).get(CPU)
        running = cpu.coverage if cpu else 0.0
        if running < C6_MIN_RUNNING_SHARE:
            continue
        b = _blocker(rr, comps={"instance"}) or _blocker(rr_by_arn.get(res.parent_arn), comps={"instance", "storage"})
        if b:
            skipped[res.id] = b
            continue
        iopt = (cluster.config.get("storage_type") == "iopt1") if cluster else False
        hourly = prices.instance(c.get("instance_class"), iopt)
        if hourly is None:
            continue
        od = hourly * H
        savings = round(od * DB_SP_DISCOUNT, 2)
        commit = round(hourly * (1 - DB_SP_DISCOUNT), 4)
        hourly_total += commit
        conf = "LOW"
        constraints = [
            "1-year term: commit only for instances you will keep running for the whole year",
            f"Estimate uses the catalog's {DB_SP_DISCOUNT:.0%} Database Savings Plans figure; the real rate "
            "depends on the instance and term: check the Savings Plans purchase page",
            "DocumentDB has no Reserved Instances: Database Savings Plans are the only commitment",
            "Commit after rightsizing: re-run the scan once open class changes are done",
        ]
        if plans is None:
            constraints.append("Savings Plans could not be read (no savingsplans:DescribeSavingsPlans permission)")
        elif sp_hourly:
            constraints.append(f"An active Database Savings Plan (${sp_hourly:,.2f}/hour) may already cover part "
                               "of this usage: check Cost Explorer coverage before buying")
        rr.kept.append(Finding(
            rule_id="C6", arn=res.arn, resource_id=res.id,
            title="Steady On-Demand instance: Database Savings Plan",
            severity="MEDIUM" if savings >= 50 else "LOW", confidence=conf,
            evidence={
                "Running share":  (f"{running:.0%} of {int(cpu.window_days)} days", f">= {C6_MIN_RUNNING_SHARE:.0%}"),
                "On-Demand cost": (f"${od:,.2f}/month ({c.get('instance_class')}{', I/O-Optimized' if iopt else ''})", "—"),
                "Discount used":  (f"{DB_SP_DISCOUNT:.0%} (Database Savings Plans, catalog figure)", "—"),
                "Open changes":   ("none (no delete / class / storage change kept)", "resolve C1-C4 and C6 class first"),
            },
            window_days=int(cpu.window_days),
            provenance="[AWS] Database Savings Plans cover DocumentDB instances (1-year); "
                       "[Convention] running >= 80% of hours (as R12)",
            action=f"Include ~${commit:.3f}/hour for {res.id} in a 1-year Database Savings Plan.",
            savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints, component="commitment",
        ))
        added += 1
    return {"findings": added, "skipped_for_open_changes": skipped,
            "suggested_commitment_per_hour": round(hourly_total, 3),
            "active_database_savings_plans_per_hour": sp_hourly if plans is not None else None}


def apply_dynamodb_documentdb_commitments(results: list[ResourceResult], aggs: dict, series_by_arn: dict,
                                          prices_by_service: dict, owned: dict, by_arn: dict, region: str,
                                          session=None, use_mock: bool = True) -> dict:
    """Adds D9 / C6 commitment findings (in place; D9 appends a pseudo resource). Returns a summary."""
    summary = {}
    if "dynamodb" in prices_by_service:
        rr, summary["dynamodb_reserved_capacity"] = d9_reserved_capacity(
            results, series_by_arn, prices_by_service["dynamodb"], region, session, use_mock)
        if rr is not None:
            results.append(rr)
    if "documentdb" in prices_by_service:
        summary["documentdb_savings_plans"] = c6_savings_plans(
            results, aggs, prices_by_service["documentdb"], owned, by_arn)
    return summary
