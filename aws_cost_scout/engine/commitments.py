"""
engine/commitments.py
---------------------
R12 (RDS) and the commitments part of A8 (Aurora), run ONCE for the whole
account after every service is scanned and de-duplicated (doc R12: resolve
R1/R2/R8 first; commitments are bought per account, not per instance).

An instance is a commitment candidate when it is:
  - provisioned (not Serverless v2) and available,
  - production or unknown environment (dev/test may be stopped or deleted),
  - running >= 80% of the window (doc R12),
  - not about to change: no kept finding that deletes it or changes its class
    (R1/R2/R3/R6/R7/R8/R10, A1/A2/A3/A6/A8-generation) or its price (A5).

Existing Reserved Instances are matched first, size-flexibly: same engine and
instance family, in normalized units (micro 0.5 ... large 4, xlarge 8, Nxlarge 8N;
Multi-AZ counts twice). What is left uncovered gets a finding.

Saving: the Price List 1-year No Upfront RI price when the fixture has it,
otherwise the Database Savings Plans figure for provisioned instances
("up to 20%", AWS) — labelled as an upper-bound estimate.
"""

from __future__ import annotations

import re

from aws_cost_scout.engine.dedupe import COMPONENT, DELETE_RULES
from aws_cost_scout.models import Finding
from aws_cost_scout.rules.common import classify_env

HOURS = 730
MIN_RUNNING_SHARE = 0.80          # doc R12: running >= 80% of hours
DB_SP_INSTANCE_DISCOUNT = 0.20    # [AWS] Database Savings Plans: up to 20% on provisioned instances
CPU = "CPUUtilization:Maximum"

_SIZE_UNITS = {"micro": 0.5, "small": 1, "medium": 2, "large": 4, "xlarge": 8}


def normalized_units(instance_class: str, multi_az: bool = False) -> float | None:
    """AWS RI normalization: db.r6g.xlarge -> 8; Multi-AZ doubles."""
    size = (instance_class or "").rsplit(".", 1)[-1]
    u = _SIZE_UNITS.get(size)
    if u is None:
        m = re.fullmatch(r"(\d+)xlarge", size)
        u = 8 * int(m.group(1)) if m else None
    return None if u is None else u * (2 if multi_az else 1)


def family(instance_class: str) -> str:
    """db.r6g.xlarge -> r6g"""
    parts = (instance_class or "").split(".")
    return parts[1] if len(parts) >= 3 else ""


def _blocks(rr) -> str | None:
    """Rule id of a kept finding that removes the resource or changes the instance price, or None."""
    for f in rr.kept:
        comp = f.component or COMPONENT.get(f.rule_id, f.rule_id)
        if f.rule_id in DELETE_RULES or comp == "instance" or f.rule_id == "A5":
            return f.rule_id                   # A5: I/O-Optimized changes the Aurora instance price (+30%)
    return None


def apply_commitments(results, aggs: dict, prices, commitments: dict, by_arn: dict) -> dict:
    """
    Add R12 / A8 commitment findings to the ResourceResults (in place).
    Returns an account summary: candidate count, covered units, suggested $/hour.
    """
    candidates = []
    skipped = {}
    rr_by_arn = {rr.resource.arn: rr for rr in results}
    for rr in results:
        res = rr.resource
        c = res.config
        if res.resource_type != "instance" or c.get("serverless") or res.status != "available":
            continue

        if res.service not in ("rds", "aurora"):
            continue                           # DocumentDB: C6 in engine/commitments_dynamodb_documentdb.py

        env_src = by_arn.get(res.parent_arn, res) if res.parent_arn else res
        if classify_env(env_src) == "nonprod":
            continue
        cpu = aggs.get(res.arn, {}).get(CPU)
        running = cpu.coverage if cpu else 0.0
        if running < MIN_RUNNING_SHARE:
            continue
        parent_rr = rr_by_arn.get(res.parent_arn) if res.parent_arn else None
        blocker = _blocks(rr) or (_blocks(parent_rr) if parent_rr else None)   # cluster-level A1/A5/A6
        if blocker:
            skipped[res.id] = blocker
            continue
        aurora = res.service == "aurora"
        multi = False if aurora else bool(c.get("multi_az"))
        iopt = aurora and (by_arn.get(res.parent_arn).config.get("storage_type") == "aurora-iopt1"
                           if by_arn.get(res.parent_arn) else False)
        od = prices.instance_monthly(c.get("instance_class"), c.get("engine"), multi, io_optimized=iopt)
        units = normalized_units(c.get("instance_class"), multi)
        if od is None or units is None:
            continue
        candidates.append({"rr": rr, "res": res, "od": od, "units": units, "multi": multi, "iopt": iopt,
                           "running": running, "key": (c.get("engine"), family(c.get("instance_class")))})

    # ---- match existing RIs (size-flexible within engine + family) ----
    pool: dict[tuple, float] = {}
    for ri in commitments.get("reserved") or []:
        u = normalized_units(ri["instance_class"], ri["multi_az"])
        if u:
            k = (ri["engine"], family(ri["instance_class"]))
            pool[k] = pool.get(k, 0) + u * ri["count"]
    ri_total = dict(pool)
    for cand in sorted(candidates, key=lambda x: -x["units"]):
        avail = pool.get(cand["key"], 0)
        covered = min(avail, cand["units"])
        pool[cand["key"]] = avail - covered
        cand["covered"] = covered / cand["units"]

    plans = commitments.get("savings_plans")
    sp_hourly = sum(p["commitment_per_hour"] for p in plans) if plans else 0.0
    suggested_hourly, added = 0.0, 0
    for cand in candidates:
        res, rr, c = cand["res"], cand["rr"], cand["res"].config
        uncovered = 1 - cand["covered"]
        if uncovered <= 0.01:
            continue
        ri_h = prices.reserved_hourly(c.get("instance_class"), c.get("engine"), cand["multi"], cand["iopt"]) \
            if hasattr(prices, "reserved_hourly") else None
        od_h = cand["od"] / HOURS
        if ri_h:
            discount, basis = 1 - ri_h / od_h, "1-year No Upfront Reserved Instance (Price List)"
        else:
            discount, basis = DB_SP_INSTANCE_DISCOUNT, "Database Savings Plan, up to 20% on instances (AWS maximum)"
        if discount <= 0:
            continue
        savings = round(cand["od"] * uncovered * discount, 2)
        hourly = round(od_h * uncovered * (1 - discount), 4)
        suggested_hourly += hourly
        aurora = res.service == "aurora"
        units_left = cand["units"] * uncovered
        constraints = [
            "1-year term: buy only for workloads you will keep running for the whole year",
            "A Database Savings Plan and a Reserved Instance cannot both discount the same usage",
            "Commit after rightsizing: re-run the scan once open class changes are done",
        ]
        if not ri_h:
            constraints.insert(0, "Estimate: AWS publishes 'up to 20%' for provisioned instances; the 1-year RI price "
                                  "is not in the price fixture yet (refresh it), so the real saving may differ")
        conf = "MEDIUM" if ri_h else "LOW"
        if plans is None:
            constraints.append("Savings Plans could not be read (no savingsplans:DescribeSavingsPlans permission)")
            conf = "LOW"
        elif sp_hourly:
            constraints.append(f"An active Database Savings Plan (${sp_hourly:,.2f}/hour) may already cover part "
                               "of this usage: check Cost Explorer coverage before buying")
            conf = "LOW"
        rr.kept.append(Finding(
            rule_id="A8" if aurora else "R12", arn=res.arn, resource_id=res.id,
            title="Steady On-Demand instance: buy a commitment", severity="MEDIUM" if savings >= 50 else "LOW",
            confidence=conf,
            evidence={
                "Running share":      (f"{cand['running']:.0%} of {int(aggs[res.arn][CPU].window_days)} days",
                                       f">= {MIN_RUNNING_SHARE:.0%}"),
                "On-Demand cost":     (f"${cand['od']:,.2f}/month ({c.get('instance_class')}"
                                       f"{', Multi-AZ' if cand['multi'] else ''})", "—"),
                "Covered by RIs":     (f"{cand['covered']:.0%} ({ri_total.get(cand['key'], 0):g} units of "
                                       f"{cand['key'][1]} / {cand['key'][0]} owned)", "100%"),
                "Uncovered":          (f"{units_left:g} normalized units", "0"),
                "Discount used":      (f"{discount:.0%} — {basis}", "—"),
                "Open changes":       ("none (no delete / class change kept)", "resolve R1/R2/R8 first"),
            },
            window_days=int(aggs[res.arn][CPU].window_days),
            provenance="[AWS] RI size flexibility (normalized units, Single/Multi-AZ); Database Savings Plans "
                       "1-year no upfront; [Convention] running >= 80% (doc R12)",
            action=(f"Buy reserved instances for {units_left:g} normalized units of {cand['key'][1]} "
                    f"({c.get('engine')}), or include ~${hourly:.3f}/hour in a 1-year Database Savings Plan."),
            savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints,
            component="commitment",
        ))
        added += 1

    return {"candidates": len(candidates), "findings": added,
            "skipped_for_open_changes": skipped,
            "ri_units_owned": ri_total, "ri_units_unused": {k: v for k, v in pool.items() if v > 0},
            "active_database_savings_plans_per_hour": sp_hourly if plans is not None else None,
            "suggested_commitment_per_hour": round(suggested_hourly, 3)}
