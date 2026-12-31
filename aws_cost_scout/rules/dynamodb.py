"""
rules/dynamodb.py
-----------------
Amazon DynamoDB rules from the Data Foundations and Rule Catalog, section 9.

Tables, GSIs and replicas are separate Resources (doc 4.4), but several rules need
the whole table family (D1 checks GSI reads and replica traffic; D4/D5 price the table
together with its GSIs), so evaluate() gets the same context as Aurora:
    ctx = {"by_arn": {arn: Resource}, "aggs": {arn: {key: MetricAggregate}},
           "members": {table_arn: [gsi / replica Resources]}, "series": {arn: [MetricSeries]}}

Each rule: rule(resource, agg, prices, ctx) -> None | InsufficientData | Finding
  - prices : pricing/dynamodb_prices.DynamoDBPrices (the runner passes DynamoDB prices)

Implemented: D1–D8. D9 (reserved capacity) is account-wide and runs after
de-duplication in engine/commitments_dynamodb_documentdb.py (doc 12: commitments last).
"""

from __future__ import annotations

import math
from datetime import timedelta

from aws_cost_scout.models import Resource, MetricAggregate, Finding, InsufficientData
from aws_cost_scout.rules.common import classify_env, confidence_by_days, is_ignored
from aws_cost_scout.rules.windows import (
    Window, coverage, downgrade, hourly, last_nonzero, percentile, points, scan_end, total, window, windowed,
)

Agg = dict[str, MetricAggregate]
GiB = 1024 ** 3
H = 730

CR, CW = "ConsumedReadCapacityUnits:Sum", "ConsumedWriteCapacityUnits:Sum"
RT, WT = "ReadThrottleEvents:Sum", "WriteThrottleEvents:Sum"
PR, PW = "ProvisionedReadCapacityUnits:Average", "ProvisionedWriteCapacityUnits:Average"
STREAM = "SuccessfulRequestLatency:SampleCount"
SIDES = (("Read", CR, PR, "RCU"), ("Write", CW, PW, "WCU"))
PROV = "PROVISIONED"

LOW_SAVINGS = 10.0             # $/month below which a rightsizing finding is LOW severity [Convention]
TARGET_UTIL = 0.70             # D3/D4/D6 new capacity = ceil(p99 rate / 0.7), inside AWS's 20-90% range [Convention]


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def _cls(res: Resource) -> str:
    return res.config.get("table_class") or "STANDARD"


def _prov_mean(a: Agg, res: Resource, k: str) -> float:
    """Mean provisioned units in the window (reflects auto scaling), else the configured value."""
    x = a.get(k)
    if x and x.has_data:
        return x.mean
    return float(res.config.get("rcu" if k == PR else "wcu", 0))


def _changed_at(res: Resource):
    """Last manual capacity change; ignored when auto scaling owns the capacity (doc 4.1)."""
    c = res.config
    if c.get("autoscaling"):
        return None
    stamps = [s for s in (c.get("last_increase"), c.get("last_decrease")) if s]
    return max(stamps) if stamps else None


def _rates(ctx, arn: str, k: str, w: Window):
    """Consumed units per second for each 5-minute interval (a missing interval counts as 0)."""
    return [(t, v / 300.0) for t, v in points(ctx, arn, k, w)]


def _sim_units(ctx, arn: str, k: str, w: Window) -> float:
    """Mean provisioned units if auto scaling tracked 70% hour by hour (doc D4: simulate)."""
    hmax = hourly(_rates(ctx, arn, k, w), "max")
    start = w.start.replace(minute=0, second=0, microsecond=0)
    hours = max(1, int(w.hours))
    caps = [max(1, math.ceil(hmax.get(start + timedelta(hours=i), 0.0) / TARGET_UTIL)) for i in range(hours)]
    return sum(caps) / len(caps)


def _std_storage_gb(ctx) -> float:
    return sum((r.config["size_bytes"] + r.config.get("gsi_size_bytes", 0)) / GiB
               for r in ctx["by_arn"].values() if r.resource_type == "table" and _cls(r) == "STANDARD")


def _storage_saving(gb: float, cls: str, prices, ctx) -> float:
    """Storage removed; Standard-class storage only counts above the 25 GB/Region free tier."""
    if cls != "STANDARD":
        return gb * prices.storage(cls)
    billable = max(0.0, _std_storage_gb(ctx) - prices.free_storage_gb)
    return min(gb, billable) * prices.storage(cls)


def _children(ctx, res: Resource, rtype: str) -> list[Resource]:
    return [m for m in ctx["members"].get(res.arn, []) if m.resource_type == rtype]


def _sentence(text: str) -> str:
    """Capitalize the first letter only (str.capitalize would turn 'RCU' into 'rcu')."""
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")


def _sev(savings: float | None, default: str = "MEDIUM") -> str:
    return default if (savings or 0) >= LOW_SAVINGS else "LOW"


# ----------------------------------------------------------------------
# D1 — Unused table  (doc section 9, D1)
# ----------------------------------------------------------------------

D1_DAYS, D1_MIN_DAYS = 30, 14          # [AWS] 30 days; [Convention] 14 days minimum, LOW confidence


def d1_unused_table(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A table with no reads and no writes (and no GSI reads, replica traffic or stream readers)."""
    if res.resource_type != "table" or res.status != "ACTIVE":
        return None
    c = res.config
    w = window(res, ctx, D1_DAYS, D1_MIN_DAYS, "D1")
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    gsis, replicas = _children(ctx, res, "gsi"), _children(ctx, res, "replica")
    reads, writes = total(a, CR), total(a, CW)
    gsi_reads = sum(total(windowed(ctx, g.arn, w), CR) for g in gsis)
    rep_activity = sum(total(windowed(ctx, r.arn, w), CR) + total(windowed(ctx, r.arn, w), CW) for r in replicas)
    if reads or writes or gsi_reads or rep_activity:
        return None
    if total(a, STREAM) > 0:
        return None                            # guard: a stream consumer is reading the table's changes

    conf = confidence_by_days(w.days, D1_MIN_DAYS, D1_DAYS, D1_DAYS)
    cov = max(coverage(a, CR), coverage(a, CW))
    if cov < 0.9:
        conf = downgrade(conf)                 # doc 5.1: missing counters count as 0, but say so

    cls = c["table_class"]
    capacity = 0.0
    if c["billing_mode"] == PROV:
        for m in [res, *gsis]:
            am = a if m is res else windowed(ctx, m.arn, w)
            capacity += (_prov_mean(am, m, PR) * prices.rcu(cls) + _prov_mean(am, m, PW) * prices.wcu(cls)) * H
    size_gb = (c["size_bytes"] + c["gsi_size_bytes"]) / GiB
    storage = _storage_saving(size_gb, cls, prices, ctx)
    pitr = c["size_bytes"] / GiB * prices.pitr_gb_month if c["pitr_status"] == "ENABLED" else 0.0
    rep_cost = 0.0
    for r in replicas:
        if c["billing_mode"] == PROV:
            rep_cost += (r.config["rcu"] * prices.rcu(cls) + r.config["wcu"] * prices.replicated_wcu_hour) * H
        rep_cost += r.config["size_bytes"] / GiB * prices.storage(r.config["table_class"])
    delete = round(capacity + storage + pitr + rep_cost, 2)
    keep = round(capacity + pitr, 2)

    last = last_nonzero(ctx, res.arn, [CR, CW])
    last_text = f"none in the last {w.days:.0f} days" if last is None else f"{(w.end - last) / timedelta(days=1):.1f} days ago"
    protected = bool(c.get("deletion_protection")) or is_ignored(res)
    constraints = [
        "Take an on-demand backup or export to S3 first: a restore creates a new table",
        f"If the table must be kept: switch to on-demand and disable PITR (saves ~${keep:.2f}/month)" if keep else
        "On-demand tables only cost storage while idle",
    ]
    if cov < 0.9:
        constraints.append("Consumed-capacity metrics were missing for part of the window: counted as 0 (doc 5.1)")
    if replicas:
        constraints.append(f"Deleting the table also removes {len(replicas)} global-table replica(s)")
    if protected:
        constraints.append("Deletion protection or cost-scout:ignore is set: informational only")
    return Finding(
        rule_id="D1", arn=res.arn, resource_id=res.id, title="Unused DynamoDB table",
        severity="LOW" if protected else "HIGH", confidence=conf,
        evidence={
            "Reads (consumed RCU, total)":  (reads, 0),
            "Writes (consumed WCU, total)": (writes, 0),
            "GSI reads":                    (gsi_reads, 0),
            **({"Replica traffic": (rep_activity, 0)} if replicas else {}),
            **({"Stream GetRecords calls": (total(a, STREAM), 0)} if c.get("stream_enabled") else {}),
            "Last activity":                (last_text, "—"),
            "Items / size":                 (f"{c['item_count']:,} items, {size_gb:,.2f} GiB, {c['billing_mode'].lower()}", "—"),
            "Days of data":                 (round(w.days, 1), f">= {D1_MIN_DAYS} (HIGH >= {D1_DAYS})"),
        },
        window_days=round(w.days),
        provenance="[AWS] DynamoDB cost optimization: consumed read and write units both 0 over 30 days; "
                   "[Convention] 14-day minimum with LOW confidence",
        action=(f"Back up {res.id} (on-demand backup or export to S3), then delete it"
                + (f" and its {len(replicas)} replica(s)." if replicas else ".")),
        savings_monthly=delete, pricing_basis=prices.basis, constraints=constraints,
    )


# ----------------------------------------------------------------------
# D2 — Unused global secondary index
# ----------------------------------------------------------------------

D2_DAYS = 30                           # [AWS] 30 days


def d2_unused_gsi(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A GSI nobody queries: writes are not evidence of use, every base-table write is copied to it."""
    if res.resource_type != "gsi":
        return None
    c = res.config
    if res.status != "ACTIVE" or c.get("backfilling"):
        return None
    w = window(res, ctx, D2_DAYS, D2_DAYS, "D2")
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    probe = max(coverage(a, CW), coverage(a, PR))
    if probe < 0.9:
        return InsufficientData("D2", res.arn, res.id,
                                f"GSI metrics cover {probe:.0%} of the window: the index may be newer than {D2_DAYS} days")
    reads = total(a, CR)
    if reads > 0:
        return None

    cls = _cls(res)
    writes = total(a, CW)
    if c["billing_mode"] == PROV:
        capacity = (_prov_mean(a, res, PR) * prices.rcu(cls) + _prov_mean(a, res, PW) * prices.wcu(cls)) * H
    else:
        capacity = writes / w.hours * H / 1e6 * prices.wru(cls)
    size_gb = c["size_bytes"] / GiB
    savings = round(capacity + _storage_saving(size_gb, cls, prices, ctx), 2)
    return Finding(
        rule_id="D2", arn=res.arn, resource_id=res.id, title="Unused global secondary index",
        severity="MEDIUM", confidence=confidence_by_days(w.days, D2_DAYS, D2_DAYS, D2_DAYS) or "LOW",
        evidence={
            "GSI reads (consumed RCU, total)": (reads, 0),
            "Write units copied to the GSI":   (round(writes), "not evidence of use"),
            "Index size":                      (f"{size_gb:,.2f} GiB ({c.get('projection')} projection)", "—"),
            "Days of data":                    (round(w.days, 1), f">= {D2_DAYS}"),
        },
        window_days=round(w.days),
        provenance="[AWS] DynamoDB cost optimization: GSI read consumption 0 over 30 days (writes are propagated)",
        action=f"Delete index {c['index_name']} from table {c['table_name']} after confirming no query uses it.",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Re-creating the index later needs a full backfill (write cost and time)",
                     "Check rarely run jobs and reports: 30 days may miss a quarterly query"],
    )


# ----------------------------------------------------------------------
# D3 — Over-provisioned capacity (provisioned tables and GSIs)
# ----------------------------------------------------------------------

D3_DAYS, D3_MIN_DAYS = 30, 21          # [AWS] at least one month, three weeks minimum
D3_UTIL_MAX = 0.20                     # [AWS] below 20% utilization = over-provisioned
D3_FLOOR_SHARE = 0.80                  # [Convention] auto scaling minimum binds >= 80% of the time


def d3_overprovisioned(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Provisioned capacity far above consumption (p99 utilization <= 20%)."""
    c = res.config
    if res.resource_type not in ("table", "gsi") or c.get("billing_mode") != PROV or c.get("backfilling"):
        return None
    w = window(res, ctx, D3_DAYS, D3_MIN_DAYS, "D3", changed_at=_changed_at(res))
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    if total(a, RT) + total(a, WT) > 0:
        return None                            # guard: throttling is an under-provisioned signal (doc 12)

    cls = _cls(res)
    sides, covs, worst = {}, [], 0.0
    for side, ck, pk, unit in SIDES:
        prov_pts = dict(points(ctx, res.arn, pk, w))
        if coverage(a, pk) < 0.8 or not prov_pts:
            continue
        covs.append(coverage(a, pk))
        rate_at = dict(_rates(ctx, res.arn, ck, w))
        rates = [rate_at.get(t, 0.0) for t in prov_pts]
        utils = [rate_at.get(t, 0.0) / pv for t, pv in prov_pts.items() if pv > 0]
        util_p99, rate_p99 = percentile(utils, 99) or 0.0, percentile(rates, 99) or 0.0
        prov_mean = sum(prov_pts.values()) / len(prov_pts)
        price = prices.rcu(cls) if side == "Read" else prices.wcu(cls)
        auto = (c.get("autoscaling") or {}).get(side.lower())
        if auto and auto.get("min") is not None:
            floor = float(auto["min"])
            at_floor = [t for t, pv in prov_pts.items() if pv <= floor + 1e-9]
            share = len(at_floor) / len(prov_pts)
            floor_util = percentile([rate_at.get(t, 0.0) / floor for t in at_floor], 99) if floor else None
            if share < D3_FLOOR_SHARE or floor_util is None or floor_util > D3_UTIL_MAX:
                continue                       # auto scaling is doing its job (D6 checks the target)
            new = max(1, math.ceil(rate_p99 / TARGET_UTIL))
            if new >= floor:
                continue
            saving = (floor - new) * share * price * H
            sides[side] = {"mode": "auto scaling minimum", "unit": unit, "current": floor, "new": new,
                           "util_p99": floor_util, "share_at_floor": share, "saving": saving}
            worst = max(worst, floor_util)
        else:
            if util_p99 > D3_UTIL_MAX:
                continue
            new = max(1, math.ceil(rate_p99 / TARGET_UTIL))
            if new >= prov_mean:
                continue
            sides[side] = {"mode": "provisioned", "unit": unit, "current": prov_mean, "new": new,
                           "util_p99": util_p99, "saving": (prov_mean - new) * price * H}
            worst = max(worst, util_p99)
    if not sides:
        if not covs:
            return InsufficientData("D3", res.arn, res.id, "no provisioned-capacity data for the window")
        return None

    savings = round(sum(s["saving"] for s in sides.values()), 2)
    conf = confidence_by_days(w.days, D3_MIN_DAYS, D3_MIN_DAYS, D3_DAYS) or "LOW"
    if D3_UTIL_MAX - worst < 0.25 * D3_UTIL_MAX:
        conf = downgrade(conf)                 # doc 4.3: close to the threshold
    steps = [f"lower the {s['unit']} auto scaling minimum {s['current']:.0f} -> {s['new']}"
             if s["mode"] == "auto scaling minimum" else f"set provisioned {s['unit']} {s['current']:.0f} -> {s['new']}"
             for s in sides.values()]
    if not c.get("autoscaling"):
        steps.append("enable auto scaling (70% target) so peaks stay covered")
    evidence = {}
    for s in sides.values():
        evidence[f"{s['unit']} utilization p99"] = (f"{s['util_p99']:.1%}", f"<= {D3_UTIL_MAX:.0%}")
        evidence[f"{s['unit']} {s['mode']}"] = (f"{s['current']:.0f} -> {s['new']}", "ceil(p99 rate / 0.7)")
        if "share_at_floor" in s:
            evidence[f"{s['unit']} time at the minimum"] = (f"{s['share_at_floor']:.0%}", f">= {D3_FLOOR_SHARE:.0%}")
    evidence["Throttle events"] = (0, 0)
    evidence["Days of data"] = (round(w.days, 1), f">= {D3_MIN_DAYS} (HIGH >= {D3_DAYS})"
                                + (f"; {w.note}" if w.note else ""))
    return Finding(
        rule_id="D3", arn=res.arn, resource_id=res.id,
        title="Over-provisioned " + ("table" if res.resource_type == "table" else "GSI") + " capacity",
        severity=_sev(savings), confidence=conf, evidence=evidence, window_days=round(w.days),
        provenance="[AWS] utilization below 20% is over-provisioned (evaluate >= 3 weeks); "
                   "[Convention] new capacity = ceil(p99 consumed rate / 0.7)",
        action=_sentence("; ".join(steps)),
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=[f"Capacity decreases are limited per table per UTC day (used today: {c.get('decreases_today', 0)})",
                     "Savings are lower if this capacity is covered by reserved capacity"],
        component="capacity",
    )


# ----------------------------------------------------------------------
# D4 — Capacity mode mismatch (table + its GSIs)
# ----------------------------------------------------------------------

D4_DAYS, D4_MIN_DAYS = 30, 21
D4_TO_ON_DEMAND = 0.90                 # [Convention] on-demand < 0.9 x provisioned
D4_TO_PROVISIONED = 0.80               # [Convention] simulated provisioned < 0.8 x on-demand
D4_MAX_PEAK_TO_MEAN = 3.0              # [Convention] hourly peak / mean below 3


def d4_capacity_mode(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Provisioned tables that would be cheaper on-demand, and steady on-demand tables cheaper provisioned."""
    c = res.config
    if res.resource_type != "table" or res.status != "ACTIVE":
        return None
    w = window(res, ctx, D4_DAYS, D4_MIN_DAYS, "D4", changed_at=c.get("last_update_to_ppr"))
    if isinstance(w, InsufficientData):
        return w
    cls, members = c["table_class"], [res, *_children(ctx, res, "gsi")]
    aggs = {m.arn: windowed(ctx, m.arn, w) for m in members}
    reads = sum(total(aggs[m.arn], CR) for m in members)
    writes = sum(total(aggs[m.arn], CW) for m in members)
    if reads + writes == 0:
        return None                            # unused: D1's job
    od = (reads / 1e6 * prices.rru(cls) + writes / 1e6 * prices.wru(cls)) / w.hours * H
    sim = sum((_sim_units(ctx, m.arn, CR, w) * prices.rcu(cls) + _sim_units(ctx, m.arn, CW, w) * prices.wcu(cls)) * H
              for m in members)
    hourly_units: dict = {}
    for m in members:
        for k in (CR, CW):
            for h, v in hourly(points(ctx, m.arn, k, w)).items():
                hourly_units[h] = hourly_units.get(h, 0.0) + v
    hv = list(hourly_units.values())
    peak_to_mean = max(hv) / (sum(hv) / len(hv)) if hv and sum(hv) else 0.0
    conf = confidence_by_days(w.days, D4_MIN_DAYS, D4_MIN_DAYS, D4_DAYS) or "LOW"
    constraints = ["Capacity-mode switches are limited to four per table per 24 hours"]

    if c["billing_mode"] == PROV:
        if min(coverage(aggs[m.arn], k) for m in members for k in (PR, PW)) < 0.8:
            return InsufficientData("D4", res.arn, res.id, "provisioned-capacity data covers < 80% of the window")
        prov = sum((_prov_mean(aggs[m.arn], m, PR) * prices.rcu(cls) + _prov_mean(aggs[m.arn], m, PW) * prices.wcu(cls)) * H
                   for m in members)
        units = sum(_prov_mean(aggs[m.arn], m, k) for m in members for k in (PR, PW))
        util = ((reads + writes) / (w.hours * 3600)) / units if units else 0.0
        best = min(prov, sim)
        if not od < D4_TO_ON_DEMAND * best:
            return None
        savings = round(prov - od, 2)
        return Finding(
            rule_id="D4", arn=res.arn, resource_id=res.id, title="Provisioned table cheaper on-demand",
            severity=_sev(savings), confidence=conf, window_days=round(w.days),
            evidence={
                "Mean utilization":                  (f"{util:.1%}", "on-demand break-even ~35% (AWS)"),
                "Provisioned cost now":              (f"${prov:,.2f}/month", "—"),
                "On-demand cost (same traffic)":     (f"${od:,.2f}/month", f"< {D4_TO_ON_DEMAND:.0%} of provisioned"),
                "Provisioned with ideal auto scaling": (f"${sim:,.2f}/month", "simulated hour by hour at 70%"),
                "Hourly peak / mean":                (round(peak_to_mean, 2), "—"),
                "Days of data":                      (round(w.days, 1), f">= {D4_MIN_DAYS} (HIGH >= {D4_DAYS})"),
            },
            provenance="[AWS] on-demand is cheaper below ~35% average utilization; "
                       "[Convention] switch when on-demand < 0.9 x the cheaper provisioned option",
            action=f"Switch {res.id} to on-demand (PAY_PER_REQUEST) capacity mode.",
            savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints, component="capacity",
        )

    if classify_env(res) == "nonprod":
        return None                            # doc D4: dev/test and unpredictable workloads belong on-demand
    if not (sim < D4_TO_PROVISIONED * od and peak_to_mean < D4_MAX_PEAK_TO_MEAN):
        return None
    savings = round(od - sim, 2)
    p50 = {k: percentile([r for m in members for _, r in _rates(ctx, m.arn, k, w)], 50) or 0.0 for k in (CR, CW)}
    return Finding(
        rule_id="D4", arn=res.arn, resource_id=res.id, title="Steady on-demand table cheaper provisioned",
        severity=_sev(savings), confidence=conf, window_days=round(w.days),
        evidence={
            "On-demand cost now":                (f"${od:,.2f}/month", "—"),
            "Provisioned with auto scaling":     (f"${sim:,.2f}/month", f"< {D4_TO_PROVISIONED:.0%} of on-demand"),
            "Hourly peak / mean":                (round(peak_to_mean, 2), f"< {D4_MAX_PEAK_TO_MEAN}"),
            "Days of data":                      (round(w.days, 1), f">= {D4_MIN_DAYS} (HIGH >= {D4_DAYS})"),
        },
        provenance="[AWS] provisioned capacity is cheaper for steady workloads; [Convention] 20% margin covers "
                   "auto scaling lag and throttling risk",
        action=(f"Switch {res.id} to provisioned mode with auto scaling at a 70% target "
                f"(start near {math.ceil(p50[CR] / TARGET_UTIL)} RCU / {math.ceil(p50[CW] / TARGET_UTIL)} WCU minimum)."),
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=constraints + ["The hourly simulation is optimistic about how fast auto scaling scales in"],
        component="capacity",
    )


# ----------------------------------------------------------------------
# D5 — Table class mismatch (Standard vs Standard-IA)
# ----------------------------------------------------------------------

D5_DAYS, D5_MIN_DAYS = 30, 21
D5_HYSTERESIS = 0.10                   # [Convention] other class cheaper by more than 10%


def d5_table_class(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Storage-heavy tables on Standard, or throughput-heavy tables on Standard-IA."""
    c = res.config
    if res.resource_type != "table" or res.status != "ACTIVE":
        return None
    w = window(res, ctx, D5_DAYS, D5_MIN_DAYS, "D5")
    if isinstance(w, InsufficientData):
        return w
    members = [res, *_children(ctx, res, "gsi")]
    aggs = {m.arn: windowed(ctx, m.arn, w) for m in members}
    size_gb = (c["size_bytes"] + c["gsi_size_bytes"]) / GiB
    reads = sum(total(aggs[m.arn], CR) for m in members)
    writes = sum(total(aggs[m.arn], CW) for m in members)

    def cost(cls):
        storage = size_gb * prices.storage(cls)
        if c["billing_mode"] == PROV:
            thr = sum((_prov_mean(aggs[m.arn], m, PR) * prices.rcu(cls) + _prov_mean(aggs[m.arn], m, PW) * prices.wcu(cls)) * H
                      for m in members)
        else:
            thr = (reads / 1e6 * prices.rru(cls) + writes / 1e6 * prices.wru(cls)) / w.hours * H
        return storage, thr

    cur = c["table_class"]
    other = "STANDARD_INFREQUENT_ACCESS" if cur == "STANDARD" else "STANDARD"
    (s1, t1), (s2, t2) = cost(cur), cost(other)
    now, alt = s1 + t1, s2 + t2
    if now <= 0 or alt >= now * (1 - D5_HYSTERESIS):
        return None
    savings = round(now - alt, 2)
    return Finding(
        rule_id="D5", arn=res.arn, resource_id=res.id,
        title="Table class: switch to " + ("Standard-IA" if other != "STANDARD" else "Standard"),
        severity=_sev(savings), confidence=confidence_by_days(w.days, D5_MIN_DAYS, D5_MIN_DAYS, D5_DAYS) or "LOW",
        window_days=round(w.days),
        evidence={
            "Storage share of table cost": (f"{s1 / now:.0%}", "Standard-IA pays off at ~50% or more (AWS)"),
            "Size (table + GSIs)":         (f"{size_gb:,.1f} GiB", "—"),
            f"{cur} cost":                 (f"${now:,.2f}/month (storage ${s1:,.2f} + throughput ${t1:,.2f})", "—"),
            f"{other} cost":               (f"${alt:,.2f}/month (storage ${s2:,.2f} + throughput ${t2:,.2f})",
                                            f"< {1 - D5_HYSTERESIS:.0%} of current"),
        },
        provenance="[AWS] Standard-IA when storage is roughly 50% or more of the table's cost; "
                   "[Convention] 10% hysteresis",
        action=f"Change the table class of {res.id} to {other} (UpdateTable, no downtime).",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["The table class can be changed at most twice per 30 days",
                     "Standard-class figures ignore the 25 GB/Region free tier",
                     *(["Standard-IA tables cannot use reserved capacity"] if other != "STANDARD" else [])],
        component="table_class",
    )


# ----------------------------------------------------------------------
# D6 — Auto scaling misconfiguration
# ----------------------------------------------------------------------

D6_DAYS, D6_MIN_DAYS = 30, 21
D6_VARIABLE_LOAD = 2.0                 # [Convention] hourly peak / mean above 2 without a policy
D6_MIN_TARGET = 50.0                   # [Convention] target utilization below 50%


def d6_autoscaling(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """No auto scaling on a variable provisioned load, or a target utilization set very low."""
    c = res.config
    if res.resource_type not in ("table", "gsi") or c.get("billing_mode") != PROV:
        return None
    w = window(res, ctx, D6_DAYS, D6_MIN_DAYS, "D6", changed_at=_changed_at(res))
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    if total(a, RT) + total(a, WT) > 0:
        return None                            # guard: throttling — fix peaks before tuning down (doc 12)
    cls, auto = _cls(res), c.get("autoscaling") or {}
    findings, evidence = [], {}
    for side, ck, pk, unit in SIDES:
        if coverage(a, pk) < 0.8:
            continue
        policy = auto.get(side.lower())
        hmean = list(hourly(_rates(ctx, res.arn, ck, w), "mean").values())
        if not policy:
            ratio = max(hmean) / (sum(hmean) / len(hmean)) if hmean and sum(hmean) else 0.0
            if ratio <= D6_VARIABLE_LOAD:
                continue
            case = f"no auto scaling, hourly peak / mean {ratio:.1f}"
        elif policy.get("target") is not None and policy["target"] < D6_MIN_TARGET:
            case = f"auto scaling target {policy['target']:.0f}%"
        else:
            continue
        sim = _sim_units(ctx, res.arn, ck, w)
        price = prices.rcu(cls) if side == "Read" else prices.wcu(cls)
        saving = (_prov_mean(a, res, pk) - sim) * price * H
        if saving <= 0:
            continue
        p50 = percentile([r for _, r in _rates(ctx, res.arn, ck, w)], 50) or 0.0
        new_min = max(1, math.ceil(p50 / TARGET_UTIL))
        findings.append((unit, case, saving, new_min, policy))
        evidence[f"{unit}"] = (case, f"policy with peak / mean <= {D6_VARIABLE_LOAD} or target >= {D6_MIN_TARGET:.0f}%")
        evidence[f"{unit} provisioned (mean -> simulated)"] = (f"{_prov_mean(a, res, pk):.0f} -> {sim:.0f}", "—")
    if not findings:
        return None
    savings = round(sum(f[2] for f in findings), 2)
    steps = [f"register {u} auto scaling (70% target, minimum ~{m})" if not p else f"raise the {u} target to 70%"
             for u, _, _, m, p in findings]
    evidence["Days of data"] = (round(w.days, 1), f">= {D6_MIN_DAYS} (HIGH >= {D6_DAYS})")
    return Finding(
        rule_id="D6", arn=res.arn, resource_id=res.id, title="Auto scaling misconfigured",
        severity=_sev(savings), confidence=confidence_by_days(w.days, D6_MIN_DAYS, D6_MIN_DAYS, D6_DAYS) or "LOW",
        evidence=evidence, window_days=round(w.days),
        provenance="[AWS] auto scaling target 20-90%, scales in after 15 points below target; "
                   "[Convention] no policy on variable load, or target below 50%",
        action=_sentence("; ".join(steps)),
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Savings simulated against the observed consumption; real scale-in is slower"],
        component="capacity",
    )


# ----------------------------------------------------------------------
# D7 — Unused global-table replicas and streams
# ----------------------------------------------------------------------

D7_DAYS = 30


def d7_unused_replica(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A replica Region that is never read (and no DR tag)."""
    if res.resource_type != "replica" or res.status != "ACTIVE":
        return None
    table = ctx["by_arn"].get(res.parent_arn)
    if table is None:
        return None
    if any(str(r.tags.get("purpose", "")).lower() == "dr" for r in (res, table)):
        return None                            # disaster-recovery replica: intentional
    w = window(res, ctx, D7_DAYS, D7_DAYS, "D7")
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    reads = total(a, CR)
    if reads > 0:
        return None
    cls = res.config["table_class"]
    if res.config["billing_mode"] == PROV:
        writes_cost = (res.config["rcu"] * prices.rcu(cls) + res.config["wcu"] * prices.replicated_wcu_hour) * H
    else:
        base_writes = total(windowed(ctx, table.arn, w), CW)
        writes_cost = base_writes / w.hours * H / 1e6 * prices.replicated_wru_million
    storage = res.config["size_bytes"] / GiB * prices.storage(cls)
    savings = round(writes_cost + storage, 2)
    return Finding(
        rule_id="D7", arn=res.arn, resource_id=res.id, title="Unused global-table replica",
        severity="MEDIUM", confidence=confidence_by_days(w.days, D7_DAYS, D7_DAYS, D7_DAYS) or "LOW",
        evidence={
            "Replica Region":            (res.region, "—"),
            "Reads in the replica Region": (reads, 0),
            "Replicated writes + capacity": (f"${writes_cost:,.2f}/month", "—"),
            "Replica storage":           (f"{res.config['size_bytes'] / GiB:,.1f} GiB", "—"),
            "DR tag (purpose=dr)":       ("absent", "absent"),
            "Days of data":              (round(w.days, 1), f">= {D7_DAYS}"),
        },
        window_days=round(w.days),
        provenance="[Convention] replica with zero reads for 30 days and no DR tag; AWS documents the "
                   "replicated-write and storage costs but no idle rule",
        action=f"Remove the {res.region} replica of {table.id} if it is not a DR or write target "
               "(UpdateTable ReplicaUpdates Delete).",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Policy question: confirm the DR / write-locality requirement first",
                     "Confirm no application writes originate in this Region"],
    )


def d7_unused_stream(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A stream nobody reads. Streams are billed only on reads, so this is hygiene with no saving."""
    c = res.config
    if res.resource_type != "table" or not (c.get("stream_enabled") and c.get("stream_label")):
        return None
    w = window(res, ctx, D7_DAYS, D7_DAYS, "D7")
    if isinstance(w, InsufficientData):
        return w
    calls = total(windowed(ctx, res.arn, w), STREAM)
    if calls > 0:
        return None
    return Finding(
        rule_id="D7", arn=res.arn, resource_id=res.id, title="DynamoDB Stream with no readers",
        severity="LOW", confidence="MEDIUM",
        evidence={"GetRecords calls": (calls, 0), "Stream": (c["stream_label"], "—"),
                  "Days of data": (round(w.days, 1), f">= {D7_DAYS}")},
        window_days=round(w.days),
        provenance="[Convention] stream with zero GetRecords for 30 days",
        action=f"Disable the stream on {res.id} after checking for Lambda triggers and KCL consumers.",
        savings_monthly=None, pricing_basis=prices.basis,
        constraints=["No direct saving: DynamoDB Streams are billed only when read"],
    )


# ----------------------------------------------------------------------
# D8 — Backup and TTL hygiene
# ----------------------------------------------------------------------

D8_BACKUP_AGE_DAYS = 90                # [Convention]
_TTL_HINTS = {"session", "sessions", "log", "logs", "event", "events", "audit", "cache",
              "token", "tokens", "tmp", "temp", "history", "otp", "metrics", "telemetry"}


def d8_backup(res: Resource, agg: Agg, prices, ctx) -> Finding | None:
    """PITR on a non-production table, and on-demand backups older than 90 days."""
    if res.resource_type != "table":
        return None
    c = res.config
    env = classify_env(res)
    end = scan_end(ctx)
    savings, parts, evidence = 0.0, [], {"Environment": (env, "—")}
    if c["pitr_status"] == "ENABLED" and env == "nonprod":
        pitr = c["size_bytes"] / GiB * prices.pitr_gb_month
        savings += pitr
        parts.append("disable point-in-time recovery (non-production)")
        evidence["PITR"] = (f"enabled, {c['size_bytes'] / GiB:,.1f} GiB", "off on dev/test")
    old = [b for b in c.get("backups", []) if b["type"] == "USER" and b["created"]
           and (end - b["created"]).days > D8_BACKUP_AGE_DAYS]
    if old:
        gb = sum(b["size_bytes"] for b in old) / GiB
        savings += gb * prices.backup_gb_month
        parts.append(f"delete or archive {len(old)} on-demand backup(s) older than {D8_BACKUP_AGE_DAYS} days")
        evidence["Old on-demand backups"] = (", ".join(f"{b['name']} ({(end - b['created']).days} d, "
                                                       f"{b['size_bytes'] / GiB:.1f} GiB)" for b in old),
                                             f"<= {D8_BACKUP_AGE_DAYS} days")
    if not parts:
        return None
    savings = round(savings, 2)
    return Finding(
        rule_id="D8", arn=res.arn, resource_id=res.id, title="Backup storage waste",
        severity="MEDIUM" if savings >= 20 else "LOW", confidence="HIGH", evidence=evidence, window_days=0,
        provenance="[Convention] PITR on dev/test, on-demand backups older than 90 days; "
                   "[AWS] PITR $0.20 and backups $0.10 per GB-month (us-east-1)",
        action=_sentence("; ".join(parts)),
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Check the backup-retention policy before deleting backups"], component="backup",
    )


def d8_ttl_hint(res: Resource, agg: Agg, prices, ctx) -> Finding | None:
    """Time-bound data (by name) with TTL disabled: informational, no saving estimate."""
    c = res.config
    if res.resource_type != "table" or c.get("ttl_status") not in ("DISABLED", None):
        return None
    tokens = set(res.id.lower().replace("_", "-").split("-"))
    if not (tokens & _TTL_HINTS) or c["size_bytes"] <= GiB:
        return None
    if not total(agg, CW):
        return None                            # no writes: nothing new to expire (D1 covers unused tables)
    return Finding(
        rule_id="D8", arn=res.arn, resource_id=res.id, title="Time-bound data without TTL",
        severity="LOW", confidence="LOW",
        evidence={"TTL": (c.get("ttl_status"), "ENABLED"), "Size": (f"{c['size_bytes'] / GiB:,.1f} GiB", "—"),
                  "Name suggests expiring data": (", ".join(sorted(tokens & _TTL_HINTS)), "—")},
        window_days=0,
        provenance="[Convention] TTL disabled on a table whose name suggests expiring data (informational)",
        action=f"Consider enabling TTL on {res.id} with an expiry attribute (TTL deletes are free).",
        savings_monthly=None, pricing_basis=prices.basis,
        constraints=["Savings depend on how much data has expired; not estimated"], component="ttl",
    )


# ----------------------------------------------------------------------
# evaluate
# ----------------------------------------------------------------------

DYNAMODB_RULES = [d1_unused_table, d2_unused_gsi, d3_overprovisioned, d4_capacity_mode, d5_table_class,
                  d6_autoscaling, d7_unused_replica, d7_unused_stream, d8_backup, d8_ttl_hint]


def evaluate(res: Resource, agg: Agg, prices, ctx) -> list[Finding | InsufficientData]:
    if is_ignored(res) and res.resource_type != "table":
        return []
    return [r for r in (rule(res, agg, prices, ctx) for rule in DYNAMODB_RULES) if r is not None]


# ----------------------------------------------------------------------
# catalog (printed by `aws-cost-scout rules --service dynamodb`)
# ----------------------------------------------------------------------

DYNAMODB_RULE_CATALOG = [
    {"id": "D1", "name": "Unused table",
     "checks": "Consumed reads and writes = 0 (also GSI reads, replica traffic, stream readers)",
     "window": "14 / 30", "basis": "AWS + Conv.", "action": "Back up and delete; or on-demand + no PITR"},
    {"id": "D2", "name": "Unused GSI",
     "checks": "GSI consumed reads = 0 (writes are not evidence of use)",
     "window": "30", "basis": "AWS", "action": "Delete the index"},
    {"id": "D3", "name": "Over-provisioned capacity",
     "checks": "p99 utilization <= 20%, no throttling; or auto scaling minimum binds >= 80% of the time",
     "window": "21 / 30", "basis": "AWS + Conv.", "action": "Capacity (or minimum) = ceil(p99 / 0.7)"},
    {"id": "D4", "name": "Capacity mode",
     "checks": "On-demand < 0.9 x provisioned, or simulated provisioned < 0.8 x on-demand and peak/mean < 3",
     "window": "21 / 30", "basis": "AWS + Conv.", "action": "Switch capacity mode"},
    {"id": "D5", "name": "Table class",
     "checks": "Standard vs Standard-IA total cost; the other class cheaper by > 10%",
     "window": "21 / 30", "basis": "AWS + Conv.", "action": "Change table class"},
    {"id": "D6", "name": "Auto scaling configuration",
     "checks": "No policy on variable load (peak/mean > 2), or target utilization < 50%",
     "window": "21 / 30", "basis": "AWS + Conv.", "action": "Add / adjust auto scaling (70% target)"},
    {"id": "D7", "name": "Unused replicas and streams",
     "checks": "Replica with zero reads and no DR tag; stream with zero GetRecords",
     "window": "30", "basis": "Conv.", "action": "Remove the replica / disable the stream"},
    {"id": "D8", "name": "Backup and TTL hygiene",
     "checks": "PITR on dev/test, on-demand backups > 90 days, TTL off on time-bound data",
     "window": "config", "basis": "Conv.", "action": "Disable PITR, delete backups, enable TTL"},
    {"id": "D9", "name": "Reserved capacity",
     "checks": "Regional p10 of hourly provisioned units (Standard class), after D1/D3/D4/D6; CE recommendation first",
     "window": "60", "basis": "AWS + Conv.", "action": "Buy reserved capacity (100-unit lots)"},
]
_IMPLEMENTED = {f.__name__.split("_")[0].upper() for f in DYNAMODB_RULES} | {"D9"}
for _r in DYNAMODB_RULE_CATALOG:
    _r["implemented"] = _r["id"] in _IMPLEMENTED
