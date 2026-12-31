"""
rules/opensearch.py
-------------------
Amazon OpenSearch Service rules from "Data and Rules per Service" (OpenSearch).

AWS publishes no idle or rightsizing check for OpenSearch (no Trusted Advisor or
Compute Optimizer support). The thresholds follow the catalog: [Convention]
defaults anchored to the CloudWatch alarm thresholds AWS recommends
(CPU >= 80%, JVM >= 95%, FreeStorageSpace <= 25%, rejections, red/yellow status).

Resources (collectors/opensearch.py): "domain", "collection" (Serverless) and one
"ocu" pseudo resource per Region (the Serverless OCU pool).

Each rule: rule(resource, agg, prices, ctx) -> None | InsufficientData | Finding
  - prices : pricing/opensearch_prices.OpenSearchPrices
  - ctx    : {"by_arn", "aggs", "members", "series"} (same as Aurora / DocumentDB)

Implemented: O1–O7. O8 (Reserved Instances) runs account-wide after
de-duplication in engine/commitments_opensearch.py (doc 12: commitments last).

Units: FreeStorageSpace and ClusterUsedSpace are MiB; EBS VolumeSize is GiB per data node.
"""

from __future__ import annotations

import math
from datetime import timedelta

from aws_cost_scout.models import Resource, MetricAggregate, Finding, InsufficientData
from aws_cost_scout.pricing.opensearch_prices import (
    INSTANCE_SPECS, WARM_NODE_MIN, engine_supports_graviton, graviton_equivalent, heap_gib, next_smaller,
    split_type,
)
from aws_cost_scout.rules.common import DAYS_TOLERANCE, classify_env, confidence_by_days, is_ignored
from aws_cost_scout.rules.windows import coverage, downgrade, last_nonzero, points, total, window, windowed

Agg = dict[str, MetricAggregate]
H = 730
GP3_BASE_IOPS = 3000            # [AWS] gp3 baseline included in the GB price

SEARCH, INDEX = "SearchRate:Sum", "IndexingRate:Sum"
CPU, JVM = "CPUUtilization:Maximum", "JVMMemoryPressure:Maximum"
FREE, USED = "FreeStorageSpace:Minimum", "ClusterUsedSpace:Maximum"
NODES = "Nodes:Maximum"
S_REJ, W_REJ = "ThreadpoolSearchRejected:Sum", "ThreadpoolWriteRejected:Sum"
BLOCKED, RED, YELLOW = "ClusterIndexWritesBlocked:Maximum", "ClusterStatus.red:Maximum", "ClusterStatus.yellow:Maximum"
M_CPU, M_JVM = "MasterCPUUtilization:Maximum", "MasterJVMMemoryPressure:Maximum"
IOPS = "ReadIOPS+WriteIOPS:Maximum"
C_SEARCH, C_INGEST, C_STORAGE = "SearchRequestRate:Sum", "IngestionRequestRate:Sum", "StorageUsedInS3:Maximum"
IDX_OCU, SRCH_OCU = "IndexingOCU:Maximum", "SearchOCU:Maximum"

LOW_SAVINGS = 10.0              # $/month below which a change is LOW severity [Convention]
LOG_HINTS = ("log", "logs", "logging", "observability", "siem", "audit", "trace", "traces")


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def _domain_costs(c: dict, prices) -> dict:
    """Monthly cost parts of a domain at list price (None-safe: an unknown type counts 0 and is reported)."""
    n, size = c["instance_count"], c["volume_size_gb"] if c.get("ebs_enabled") else 0.0
    p_data, p_master = prices.instance(c["instance_type"]), prices.instance(c.get("master_type"))
    parts = {
        "data":    n * (p_data or 0) * H,
        "masters": c.get("master_count", 0) * (p_master or 0) * H if c.get("dedicated_master") else 0.0,
        "warm":    c.get("warm_count", 0) * prices.ultrawarm_hourly * H if c.get("warm_enabled") else 0.0,
        "ebs":     n * size * prices.ebs(c.get("volume_type")),
    }
    parts["unpriced"] = [t for t, p in ((c["instance_type"], p_data),
                                        (c.get("master_type"), p_master if c.get("dedicated_master") else 0))
                         if p is None]
    return parts


def _used_gb(a: Agg) -> float | None:
    u = a.get(USED)
    return u.max / 1024 if u and u.has_data else None


def _is_logs(res: Resource) -> bool:
    """A log / time-series domain, from its name or a workload-style tag."""
    text = " ".join([res.id] + [str(v) for k, v in res.tags.items()
                                if k.lower() in ("workload", "purpose", "type", "use", "app")])
    tokens = set(text.lower().replace("-", " ").replace("_", " ").split())
    return bool(tokens & set(LOG_HINTS))


def _active_domain(res: Resource) -> bool:
    return res.resource_type == "domain" and res.status == "active"


# ----------------------------------------------------------------------
# O1 — Idle domain
# ----------------------------------------------------------------------

O1_MIN_DAYS, O1_DAYS, O1_HIGH_DAYS = 14, 14, 30    # [Convention] 14 d trigger, 30 d HIGH
O1_CPU_GUARD = 20.0                                # [Convention] background work above this = not idle


def o1_idle_domain(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """No searches and no indexing for 14 days: snapshot to S3 and delete."""
    if not _active_domain(res):
        return None
    w = window(res, ctx, O1_DAYS, O1_MIN_DAYS, "O1")
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    for k in (SEARCH, INDEX):
        if coverage(a, k) < 0.8:
            return InsufficientData("O1", res.arn, res.id, f"{k} coverage {coverage(a, k):.0%} (needs 80%)")
    searches, writes = total(a, SEARCH), total(a, INDEX)
    if searches > 0 or writes > 0:
        return None
    cpu = a.get(CPU)
    if cpu and cpu.has_data and cpu.p99 > O1_CPU_GUARD:
        return None                                    # something is running on it

    fetched = max((s.end - s.start) / timedelta(days=1) for s in ctx["series"].get(res.arn, []))
    last = last_nonzero(ctx, res.arn, [SEARCH, INDEX])
    age = (w.end - res.created_at) / timedelta(days=1) if res.created_at else fetched
    idle_days = (w.end - last) / timedelta(days=1) if last else min(fetched, age)
    conf = confidence_by_days(idle_days, O1_MIN_DAYS, O1_DAYS, O1_HIGH_DAYS) or "LOW"

    c = res.config
    cost = _domain_costs(c, prices)
    used = _used_gb(agg) or 0.0
    snapshot = used * prices.s3_snapshot_gb_month
    savings = round(cost["data"] + cost["masters"] + cost["warm"] + cost["ebs"] - snapshot, 2)
    protected = is_ignored(res)
    constraints = ["The manual snapshot stays in your S3 bucket at S3 prices (netted out of the saving)",
                   "Restoring needs a new domain of a compatible engine version"]
    if cost["unpriced"]:
        constraints.append(f"No price for {', '.join(cost['unpriced'])}: excluded from the saving")
    if protected:
        constraints.append("cost-scout:ignore is set: informational only")
    return Finding(
        rule_id="O1", arn=res.arn, resource_id=res.id, title="Idle OpenSearch domain",
        severity="LOW" if protected else "HIGH", confidence=conf,
        evidence={
            "Searches (total)":           (searches, 0),
            "Indexing requests (total)":  (writes, 0),
            "CPU p99 (%)":                (round(cpu.p99, 1) if cpu and cpu.has_data else "—", f"< {O1_CPU_GUARD:.0f}"),
            "Idle for":                   (f"{idle_days:.1f} days", f">= {O1_DAYS} (HIGH >= {O1_HIGH_DAYS})"),
            "Cluster":                    (f"{c['instance_count']} x {c['instance_type']}"
                                           + (f" + {c['master_count']} x {c['master_type']} masters"
                                              if c.get("dedicated_master") else "")
                                           + (f" + {c['warm_count']} warm" if c.get("warm_enabled") else ""), "—"),
            "EBS":                        (f"{c['instance_count']} x {c['volume_size_gb']:g} GiB {c['volume_type']}"
                                           f" ({used:,.1f} GiB used)", "—"),
        },
        window_days=round(w.days),
        provenance="[Convention] SearchRate = 0 AND IndexingRate = 0 over 14 days (30 for HIGH confidence)",
        action="Take a manual snapshot to S3, then delete the domain; restore from the snapshot if it is needed "
               "again. If it must stay, shrink it to the smallest single-node configuration.",
        savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints,
    )


# ----------------------------------------------------------------------
# O2 — Over-provisioned data nodes
# ----------------------------------------------------------------------

O2_MIN_DAYS, O2_DAYS = 14, 28
O2_CPU, O2_JVM, O2_STORAGE = 40.0, 50.0, 0.50          # [Convention] trigger: p99 CPU, p99 JVM, storage used
O2_CPU_C, O2_JVM_C, O2_STORAGE_C = 70.0, 75.0, 0.75     # [Convention] candidate must stay below
GUARD_JVM, GUARD_FREE_SHARE = 95.0, 0.25                # [AWS] recommended alarm thresholds
GUARD_YELLOW_HOURS = 24.0                               # [AWS] yellow for a day


def _guards(ctx, res: Resource, a: Agg, w) -> str | None:
    """AWS's recommended OpenSearch alarms: any one means the domain is not over-provisioned."""
    c = res.config
    jvm = a.get(JVM)
    if jvm and jvm.has_data and jvm.max >= GUARD_JVM:
        return f"JVM memory pressure reached {jvm.max:.0f}%"
    for k, label in ((S_REJ, "search rejections"), (W_REJ, "write rejections")):
        if total(a, k) > 0:
            return f"{total(a, k):,.0f} {label}"
    for k, label in ((BLOCKED, "index writes blocked"), (RED, "cluster status red")):
        x = a.get(k)
        if x and x.has_data and x.max > 0:
            return label
    yellow = [v for _, v in points(ctx, res.arn, YELLOW, w)]
    if sum(1 for v in yellow if v > 0) * 5 / 60 >= GUARD_YELLOW_HOURS:
        return "cluster status yellow for a day or more"
    free = a.get(FREE)
    if c.get("ebs_enabled") and c["volume_size_gb"] and free and free.has_data \
            and free.min / 1024 <= GUARD_FREE_SHARE * c["volume_size_gb"]:
        return f"a node had only {free.min / 1024:.0f} GiB free"
    return None


def o2_overprovisioned(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Low CPU, JVM and storage: a smaller instance type or fewer data nodes."""
    if not _active_domain(res) or is_ignored(res):
        return None
    c = res.config
    cur_type, n, size = c["instance_type"], c["instance_count"], c["volume_size_gb"] if c["ebs_enabled"] else 0.0
    if cur_type not in INSTANCE_SPECS or prices.instance(cur_type) is None:
        return InsufficientData("O2", res.arn, res.id, f"no specification or price for {cur_type}")
    w = window(res, ctx, O2_DAYS, O2_MIN_DAYS, "O2")
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    for k in (CPU, JVM) + ((USED,) if size else ()):
        if coverage(a, k) < 0.8:
            return InsufficientData("O2", res.arn, res.id, f"{k} coverage {coverage(a, k):.0%} (needs 80%)")
    if total(a, SEARCH) + total(a, INDEX) == 0:
        return None                                    # idle: O1 owns it
    cpu, jvm = a[CPU], a[JVM]
    used_gb = _used_gb(a) or 0.0
    used_frac = used_gb / (n * size) if size else 0.0
    if not (cpu.p99 < O2_CPU and jvm.p99 < O2_JVM and used_frac < O2_STORAGE):
        return None
    if _guards(ctx, res, a, w):
        return None

    vcpu, _ = INSTANCE_SPECS[cur_type]
    heap = heap_gib(cur_type)
    floor = max(c["az_count"], 2 if classify_env(res) != "nonprod" else 1)
    graviton_ok = engine_supports_graviton(c["engine_version"])
    types = {cur_type, next_smaller(cur_type)}
    types |= {graviton_equivalent(t) for t in list(types) if t and graviton_ok}
    counts = sorted({n} | {k for k in range(floor, n) if k % c["az_count"] == 0})
    cost_cur = n * prices.instance(cur_type) * H + n * size * prices.ebs(c["volume_type"])
    best, rejected = None, []
    for t in sorted(x for x in types if x and x in INSTANCE_SPECS):
        if split_type(t)[0].startswith("t"):
            continue                                   # burstable types are not offered as a downsizing target
        p = prices.instance(t)
        for k in counts:
            if (t, k) == (cur_type, n) or p is None:
                continue
            v, hp = INSTANCE_SPECS[t][0], heap_gib(t)
            cpu_c = cpu.p99 * vcpu * n / (v * k)
            jvm_c = jvm.p99 * heap * n / (hp * k)
            stor_c = used_gb / (k * size) if size else 0.0
            why = (f"CPU {cpu_c:.0f}%" if cpu_c > O2_CPU_C else
                   f"JVM {jvm_c:.0f}%" if jvm_c > O2_JVM_C else
                   f"storage {stor_c:.0%}" if stor_c > O2_STORAGE_C else None)
            cost_c = k * p * H + k * size * prices.ebs(c["volume_type"])
            if why:
                rejected.append(f"{k} x {t}: {why}")
            elif cost_c < cost_cur and (best is None or cost_c < best["cost"]):
                best = {"type": t, "count": k, "cost": cost_c, "cpu": cpu_c, "jvm": jvm_c, "storage": stor_c}
    if best is None:
        return None
    savings = round(cost_cur - best["cost"], 2)
    conf = confidence_by_days(w.days, O2_MIN_DAYS, O2_MIN_DAYS, O2_DAYS) or "LOW"
    if O2_CPU - cpu.p99 < 0.25 * O2_CPU or O2_JVM - jvm.p99 < 0.25 * O2_JVM:
        conf = downgrade(conf)
    change = (f"{n} x {cur_type} -> {best['count']} x {best['type']}")
    return Finding(
        rule_id="O2", arn=res.arn, resource_id=res.id, title="Over-provisioned OpenSearch data nodes",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW", confidence=conf,
        evidence={
            "CPU p99 / max (%)":         (f"{cpu.p99:.1f} / {cpu.max:.1f}", f"p99 < {O2_CPU:.0f}"),
            "JVM memory pressure p99 (%)": (round(jvm.p99, 1), f"< {O2_JVM:.0f}"),
            "Storage used":              (f"{used_frac:.0%} ({used_gb:,.0f} of {n * size:,.0f} GiB)" if size else "—",
                                          f"< {O2_STORAGE:.0%}"),
            "Guards (AWS alarms)":       ("none triggered", "JVM >= 95%, rejections, red/yellow, free <= 25%"),
            "Candidate":                 (change, "cheapest that fits"),
            "Projected CPU / JVM / storage": (f"{best['cpu']:.0f}% / {best['jvm']:.0f}% / {best['storage']:.0%}",
                                              f"<= {O2_CPU_C:.0f}% / {O2_JVM_C:.0f}% / {O2_STORAGE_C:.0%}"),
            **({"Rejected candidates": ("; ".join(rejected[:4]), "—")} if rejected else {}),
            "Days of data":              (round(w.days, 1), f">= {O2_MIN_DAYS} (HIGH >= {O2_DAYS})"),
        },
        window_days=round(w.days),
        provenance="[AWS] recommended CloudWatch alarms as guards; [Convention] p99 CPU < 40%, JVM < 50%, "
                   "storage < 50%; candidate <= 70% CPU, 75% JVM, 75% storage",
        action=f"Change the domain's data nodes from {change} (blue/green deployment, no downtime). "
               "Watch JVM memory pressure and search latency for a week afterwards.",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["A blue/green deployment copies all data: run it outside peak hours",
                     "Keep the node count a multiple of the Availability Zone count",
                     "Shard count per node rises with fewer nodes: check shards per GiB of heap"],
        component="instance",
    )


# ----------------------------------------------------------------------
# O3 — Over-allocated EBS
# ----------------------------------------------------------------------

O3_MIN_DAYS, O3_DAYS = 14, 28
O3_USED_MAX, O3_PROJ_MAX, O3_KEEP_FREE = 0.50, 0.60, 0.25   # [Convention]
O3_STEP_GB, O3_MIN_GB = 10, 10


def o3_overallocated_ebs(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """EBS volumes far larger than the data on them, even after a year of growth."""
    if not _active_domain(res) or is_ignored(res):
        return None
    c = res.config
    n, size = c["instance_count"], c["volume_size_gb"]
    if not c["ebs_enabled"] or not size:
        return None
    w = window(res, ctx, O3_DAYS, O3_MIN_DAYS, "O3")
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    if coverage(a, USED) < 0.8:
        return InsufficientData("O3", res.arn, res.id, f"{USED} coverage {coverage(a, USED):.0%} (needs 80%)")
    if total(a, SEARCH) + total(a, INDEX) == 0:
        return None                                    # idle: O1 owns it
    used = a[USED].max / 1024
    slope = max(0.0, (a[USED].slope_per_day or 0.0) / 1024)  # GiB per day
    in_year = used + slope * 365
    alloc = n * size
    if not (used / alloc < O3_USED_MAX and in_year / alloc < O3_PROJ_MAX):
        return None
    target = max(O3_MIN_GB, math.ceil(in_year / n / (1 - O3_KEEP_FREE) / O3_STEP_GB) * O3_STEP_GB)
    if target >= size:
        return None
    savings = round(n * (size - target) * prices.ebs(c["volume_type"]), 2)
    return Finding(
        rule_id="O3", arn=res.arn, resource_id=res.id, title="Over-allocated OpenSearch EBS storage",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW",
        confidence=confidence_by_days(w.days, O3_MIN_DAYS, O3_MIN_DAYS, O3_DAYS) or "LOW",
        evidence={
            "Used (max)":              (f"{used:,.0f} GiB of {alloc:,.0f} GiB ({used / alloc:.0%})", f"< {O3_USED_MAX:.0%}"),
            "Growth":                  (f"{slope:,.2f} GiB/day", "least-squares trend"),
            "Projected in 12 months":  (f"{in_year:,.0f} GiB ({in_year / alloc:.0%})", f"< {O3_PROJ_MAX:.0%}"),
            "Volume per node":         (f"{size:g} GiB -> {target} GiB", f"keeps >= {O3_KEEP_FREE:.0%} free after a year"),
            "Days of data":            (round(w.days, 1), f">= {O3_MIN_DAYS} (HIGH >= {O3_DAYS})"),
        },
        window_days=round(w.days),
        provenance="[AWS] keep >= 25% free storage (recommended alarm); [Convention] used < 50% and "
                   "12-month projection < 60%",
        action=f"Reduce the EBS volume size per data node from {size:g} GiB to {target} GiB "
               "(blue/green deployment).",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["OpenSearch reserves part of each volume for the OS and merges: keep the 25% headroom",
                     "Trend from 30 days of data; re-check before shrinking a fast-growing domain"],
        component="storage",
    )


# ----------------------------------------------------------------------
# O4 — Dedicated master nodes
# ----------------------------------------------------------------------

O4_DAYS = 28
O4_MIN_DATA_NODES = 3                    # [AWS] dedicated masters recommended from 3 data nodes / production
O4_CPU, O4_JVM = 20.0, 40.0              # [Convention] master p99 below these = oversized
# [AWS] master sizing table (simplified): smallest size for the number of data nodes
MASTER_FLOOR = [(10, "large"), (30, "2xlarge"), (10_000, "4xlarge")]
_SIZES = ["small", "medium", "large", "xlarge", "2xlarge", "4xlarge", "8xlarge"]


def o4_dedicated_masters(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Masters on a small dev/test domain (remove), or masters far larger than their load (downsize)."""
    c = res.config
    if not _active_domain(res) or not c.get("dedicated_master") or is_ignored(res):
        return None
    mt, mc, n = c.get("master_type"), c.get("master_count", 0), c["instance_count"]
    p_master = prices.instance(mt)
    if p_master is None:
        return InsufficientData("O4", res.arn, res.id, f"no price for master type {mt}")
    env = classify_env(res)
    if n < O4_MIN_DATA_NODES and env == "nonprod" and not c.get("warm_enabled"):   # UltraWarm needs masters
        savings = round(mc * p_master * H, 2)
        return Finding(
            rule_id="O4", arn=res.arn, resource_id=res.id, title="Dedicated masters on a small dev/test domain",
            severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW", confidence="HIGH",
            evidence={"Data nodes": (n, f"< {O4_MIN_DATA_NODES}"), "Environment": (env, "dev/test"),
                      "Dedicated masters": (f"{mc} x {mt}", "not needed")},
            window_days=0,
            provenance="[AWS] dedicated masters are recommended for production and domains with 3+ data nodes; "
                       "[Convention] remove them on dev/test domains below that",
            action=f"Disable dedicated master nodes on {res.id} (blue/green deployment).",
            savings_monthly=savings, pricing_basis=prices.basis,
            constraints=["Without dedicated masters the data nodes also manage the cluster: fine for dev/test, "
                         "not for production"],
            component="master",
        )

    w = window(res, ctx, O4_DAYS, O4_DAYS, "O4")
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    for k in (M_CPU, M_JVM):
        if coverage(a, k) < 0.8:
            return InsufficientData("O4", res.arn, res.id, f"{k} coverage {coverage(a, k):.0%} (needs 80%)")
    if not (a[M_CPU].p99 < O4_CPU and a[M_JVM].p99 < O4_JVM):
        return None
    floor = next(size for limit, size in MASTER_FLOOR if n <= limit)
    cand = next_smaller(mt)
    if cand is None or _SIZES.index(split_type(cand)[1]) < _SIZES.index(floor):
        return None                                    # already the smallest size AWS recommends
    p_cand = prices.instance(cand)
    if p_cand is None or p_cand >= p_master:
        return None
    savings = round(mc * (p_master - p_cand) * H, 2)
    return Finding(
        rule_id="O4", arn=res.arn, resource_id=res.id, title="Oversized dedicated master nodes",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW",
        confidence=confidence_by_days(w.days, O4_DAYS, O4_DAYS, O4_DAYS) or "LOW",
        evidence={"Master CPU p99 (%)": (round(a[M_CPU].p99, 1), f"< {O4_CPU:.0f}"),
                  "Master JVM p99 (%)": (round(a[M_JVM].p99, 1), f"< {O4_JVM:.0f}"),
                  "Masters": (f"{mc} x {mt} -> {cand}", f"not below {floor} for {n} data nodes")},
        window_days=round(w.days),
        provenance="[AWS] master sizing table as the floor; [Convention] master p99 CPU < 20% and JVM < 40%",
        action=f"Change the dedicated master type from {mt} to {cand} (blue/green deployment).",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Masters also scale with index and shard count: re-check after large index growth"],
        component="master",
    )


# ----------------------------------------------------------------------
# O5 — gp2 volumes and previous-generation instance types (two components)
# ----------------------------------------------------------------------

def o5_gp2_volumes(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """gp2 EBS volumes: gp3 is cheaper per GB and includes 3,000 IOPS."""
    c = res.config
    if not _active_domain(res) or not c["ebs_enabled"] or c["volume_type"] != "gp2" or is_ignored(res):
        return None
    n, size = c["instance_count"], c["volume_size_gb"]
    peak = agg.get(IOPS)
    peak_iops = peak.max if peak and peak.has_data else 0.0
    extra_iops = max(0.0, peak_iops - GP3_BASE_IOPS)
    savings = round(n * (size * (prices.ebs("gp2") - prices.ebs("gp3")) - extra_iops * prices.gp3_iops_month), 2)
    if savings <= 0:
        return None
    return Finding(
        rule_id="O5", arn=res.arn, resource_id=res.id, title="gp2 volumes: move to gp3",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW", confidence="HIGH",
        evidence={"Volume type": ("gp2", "gp3 supported"),
                  "Volumes": (f"{n} x {size:g} GiB", "—"),
                  "Price per GiB-month": (f"${prices.ebs('gp2'):.3f} -> ${prices.ebs('gp3'):.3f}", "—"),
                  "Peak IOPS per node": (round(peak_iops), f"gp3 includes {GP3_BASE_IOPS:,}")},
        window_days=0,
        provenance="[AWS] gp3 costs less per GB than gp2 and includes a 3,000 IOPS / 125 MiB/s baseline",
        action=f"Change the EBS volume type of {res.id} from gp2 to gp3 (blue/green deployment).",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Provision extra IOPS on gp3 if the peak IOPS per node is above 3,000 (netted out)"],
        component="storage",
    )


def o5_previous_generation(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A cheaper same-size Graviton type exists and the engine version supports it."""
    c = res.config
    if not _active_domain(res) or is_ignored(res):
        return None
    if total(agg, SEARCH) + total(agg, INDEX) == 0 and agg.get(SEARCH) and agg[SEARCH].has_data:
        return None                                    # idle: O1 recommends deleting instead
    if not engine_supports_graviton(c["engine_version"]):
        return None
    t, k = c["instance_type"], c["instance_count"]
    g = graviton_equivalent(t)
    p, pg = prices.instance(t), prices.instance(g)
    if not g or p is None or pg is None or pg >= p:
        return None
    savings = round(k * (p - pg) * H, 2)
    mg = graviton_equivalent(c.get("master_type")) if c.get("dedicated_master") else None
    return Finding(
        rule_id="O5", arn=res.arn, resource_id=res.id, title="Previous-generation instance types",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW", confidence="MEDIUM",
        evidence={"Data nodes": (f"{k} x {t} -> {g}", "same size, Graviton"),
                  "Price per node": (f"${p:.3f}/h -> ${pg:.3f}/h", "< current"),
                  **({"Dedicated masters": (f"{c['master_type']} -> {mg}", "not counted (see O4)")} if mg else {}),
                  "Engine version": (c["engine_version"], "OpenSearch or Elasticsearch 7.9+")},
        window_days=0,
        provenance="[AWS] Graviton instance types offer better price-performance; [Convention] fire when the "
                   "same-size Graviton type is cheaper",
        action=f"Change the data nodes of {res.id} from {t} to {g} (blue/green deployment)"
               + (f"; move the masters to {mg} at the same time." if mg else "."),
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Check the type is offered in this Region and for the engine version"]
                    + (["The master-node saving is left out so it is not counted twice with O4"] if mg else []),
        component="instance",
    )


# ----------------------------------------------------------------------
# O6 — Hot-tier tiering (UltraWarm / cold + ISM)
# ----------------------------------------------------------------------

O6_MIN_DAYS, O6_DAYS = 14, 28
O6_MIN_HOT_GB = 1024                         # [Convention] >= 1 TiB on hot nodes
O6_MOVABLE = (0.5, 0.8)                      # [Convention] share of data old enough to move (range)
O6_REPLICAS = 1                              # [Convention] replica count assumed for hot indices
WARM_NODE_GB = 1536                          # [AWS] ultrawarm1.medium addresses up to 1.5 TiB


def o6_hot_tiering(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A growing log domain keeps all its data on hot EBS nodes."""
    c = res.config
    if not _active_domain(res) or c.get("warm_enabled") or is_ignored(res) or not _is_logs(res):
        return None
    w = window(res, ctx, O6_DAYS, O6_MIN_DAYS, "O6")
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    if coverage(a, USED) < 0.8:
        return InsufficientData("O6", res.arn, res.id, f"{USED} coverage {coverage(a, USED):.0%} (needs 80%)")
    used = a[USED].max / 1024
    slope = (a[USED].slope_per_day or 0.0) / 1024
    if used < O6_MIN_HOT_GB or slope <= 0:
        return None
    primary = used / (1 + O6_REPLICAS)
    hot_per_gb = (1 + O6_REPLICAS) * prices.ebs(c["volume_type"])

    def saving(share):
        moved = primary * share
        nodes = max(WARM_NODE_MIN, math.ceil(moved / WARM_NODE_GB))
        return moved * (hot_per_gb - prices.managed_storage_gb_month) - nodes * prices.ultrawarm_hourly * H, nodes

    low, nodes_low = saving(O6_MOVABLE[0])
    high, nodes_high = saving(O6_MOVABLE[1])
    if low <= 0:
        return None
    return Finding(
        rule_id="O6", arn=res.arn, resource_id=res.id, title="Old log data kept on hot nodes",
        severity="MEDIUM", confidence="LOW",
        evidence={
            "Hot data (incl. replicas)": (f"{used:,.0f} GiB", f">= {O6_MIN_HOT_GB:,} GiB"),
            "Growth":                    (f"{slope:,.1f} GiB/day", "> 0"),
            "Warm / cold tier":          ("off" + ("" if not c.get("cold_enabled") else " (cold on)"), "off"),
            "Workload":                  ("logs (name or tag)", "time-series / logs"),
            "Movable data (assumed)":    (f"{O6_MOVABLE[0]:.0%}-{O6_MOVABLE[1]:.0%} of {primary:,.0f} GiB primary",
                                          "older indices"),
            "Saving range":              (f"${low:,.0f}-${high:,.0f}/month after {nodes_low}-{nodes_high} "
                                          "UltraWarm nodes", "counted: low end"),
        },
        window_days=round(w.days),
        provenance="[AWS] UltraWarm keeps data in S3-backed managed storage without replicas; "
                   "[Convention] log domain >= 1 TiB hot, growing, no warm tier; saving shown as a range",
        action="Enable UltraWarm (and cold storage for compliance-only data) and add an Index State Management "
               "policy that moves indices to warm after their hot period and deletes them at end of retention; "
               "then shrink the hot EBS volumes or node count.",
        savings_monthly=round(low, 2), pricing_basis=prices.basis,
        constraints=["UltraWarm needs dedicated master nodes and OpenSearch or Elasticsearch 6.8+",
                     "Index ages are not read (no cluster API access): check _cat/indices for the real share",
                     "The EBS saving only materialises once hot volumes or nodes are reduced",
                     "Check for an existing ISM delete policy before counting this saving"],
        component="tiering",
    )


# ----------------------------------------------------------------------
# O7 — Serverless: unused collection, OCU floor
# ----------------------------------------------------------------------

O7_MIN_DAYS, O7_DAYS = 14, 30
O7_FLOOR_SHARE = 0.50                    # [Convention] >= 50% of hours at the floor
O7_QUIET_REQUESTS = 1.0                  # [Convention] "~0 requests" per 5-minute interval


def _collections(ctx) -> list[Resource]:
    return [r for r in ctx["by_arn"].values() if r.service == "opensearch" and r.resource_type == "collection"]


def _idle_collection(ctx, col: Resource, w) -> bool | None:
    a = windowed(ctx, col.arn, w)
    if coverage(a, C_SEARCH) < 0.8 and coverage(a, C_INGEST) < 0.8:
        return None
    return total(a, C_SEARCH) == 0 and total(a, C_INGEST) == 0


def o7_unused_collection(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A Serverless collection with no search or ingestion requests for 30 days."""
    if res.resource_type != "collection" or res.status != "active" or is_ignored(res):
        return None
    w = window(res, ctx, O7_DAYS, O7_MIN_DAYS, "O7")
    if isinstance(w, InsufficientData):
        return w
    idle = _idle_collection(ctx, res, w)
    if idle is None:
        return InsufficientData("O7", res.arn, res.id, "request metrics cover < 80% of the window")
    if not idle:
        return None
    a = windowed(ctx, res.arn, w)
    gb = a[C_STORAGE].max / 1024 ** 3 if a.get(C_STORAGE) and a[C_STORAGE].has_data else 0.0
    savings = gb * prices.managed_storage_gb_month
    cols = _collections(ctx)
    all_idle = all(_idle_collection(ctx, x, w) for x in cols)
    ocu = next((r for r in ctx["by_arn"].values() if r.resource_type == "ocu"), None)
    floor_share = 0.0
    if all_idle and ocu:
        floor_share = (ocu.config["min_indexing_ocu"] + ocu.config["min_search_ocu"]) * prices.ocu_hour * H / len(cols)
        savings += floor_share
    return Finding(
        rule_id="O7", arn=res.arn, resource_id=res.id, title="Unused OpenSearch Serverless collection",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW",
        confidence=confidence_by_days(w.days, O7_MIN_DAYS, O7_MIN_DAYS, O7_DAYS) or "LOW",
        evidence={"Search requests":     (total(a, C_SEARCH), 0),
                  "Ingestion requests":  (total(a, C_INGEST), 0),
                  "Stored data":         (f"{gb:,.1f} GiB", "—"),
                  "Every collection idle": ("yes: the OCU floor goes too" if all_idle else "no", "—"),
                  "Days of data":        (round(w.days, 1), f">= {O7_MIN_DAYS} (HIGH >= {O7_DAYS})")},
        window_days=round(w.days),
        provenance="[Convention] zero search and ingestion requests for 30 days",
        action=f"Delete the collection {res.id} (export the data first if it is still needed).",
        savings_monthly=round(savings, 2), pricing_basis=prices.basis,
        constraints=(["OCUs are shared by the account's collections: deleting one collection lowers the bill only "
                      "by its storage unless every collection goes"] if not all_idle else
                     [f"Includes this collection's share of the OCU floor (${floor_share:,.2f}/month)"]),
        component="collection",
    )


def o7_ocu_floor(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """The account's OCU minimum is held most of the time with almost no requests."""
    if res.resource_type != "ocu" or is_ignored(res):
        return None
    c = res.config
    w = window(res, ctx, O7_DAYS, O7_MIN_DAYS, "O7")
    if isinstance(w, InsufficientData):
        return w
    cols = _collections(ctx)
    if cols and all(_idle_collection(ctx, x, w) for x in cols):
        return None                                    # every collection is unused: O7 deletes cover the floor
    idx = dict(points(ctx, res.arn, IDX_OCU, w))
    srch = dict(points(ctx, res.arn, SRCH_OCU, w))
    if len(idx) < 0.8 * w.days * 288:
        return InsufficientData("O7", res.arn, res.id, "OCU data covers < 80% of the window")
    reqs: dict = {}
    for col in cols:
        for k in (C_SEARCH, C_INGEST):
            for t, v in points(ctx, col.arn, k, w):
                reqs[t] = reqs.get(t, 0.0) + v
    cur_min = c["min_indexing_ocu"] + c["min_search_ocu"]
    at_floor = [t for t, v in idx.items()
                if v <= c["min_indexing_ocu"] + 1e-6 and srch.get(t, 0) <= c["min_search_ocu"] + 1e-6
                and reqs.get(t, 0.0) <= O7_QUIET_REQUESTS]
    share = len(at_floor) / len(idx)
    if share < O7_FLOOR_SHARE:
        return None
    # new floor: the AWS default; 1 OCU if standby replicas are only on dev/test collections
    standby_nonprod = c["standby_replicas"] and all(classify_env(x) == "nonprod"
                                                    for x in cols if x.config.get("standby_replicas"))
    new_min = 1 if standby_nonprod else c["default_min_ocu"]
    if new_min >= cur_min:
        return None
    savings = round((cur_min - new_min) * share * H * prices.ocu_hour, 2)
    action = []
    if cur_min > c["default_min_ocu"]:
        action.append(f"lower the configured OCU minimum from {cur_min:g} to {c['default_min_ocu']:g}")
    if standby_nonprod:
        action.append("disable standby replicas on the dev/test collections")
    return Finding(
        rule_id="O7", arn=res.arn, resource_id=res.id, title="OpenSearch Serverless OCU floor higher than needed",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW",
        confidence=confidence_by_days(w.days, O7_MIN_DAYS, O7_MIN_DAYS, O7_DAYS) or "LOW",
        evidence={"OCU minimum (indexing + search)": (f"{cur_min:g}", f"AWS default {c['default_min_ocu']}"),
                  "Hours at the floor with ~0 requests": (f"{share:.0%}", f">= {O7_FLOOR_SHARE:.0%}"),
                  "Standby replicas": ("on" if c["standby_replicas"] else "off", "off on dev/test"),
                  "New floor": (f"{new_min:g} OCU", "—")},
        window_days=round(w.days),
        provenance="[AWS] OCUs are billed hourly down to the account minimum; [Convention] >= 50% of hours "
                   "at the floor with ~0 requests",
        action=(action[0][:1].upper() + "; ".join(action)[1:] + ".") if action else "Lower the OCU minimum.",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Saving counts only the hours spent at the floor",
                     "Without standby replicas a collection has no redundancy: keep them on production"],
        component="capacity",
    )


# ----------------------------------------------------------------------
# evaluate
# ----------------------------------------------------------------------

OPENSEARCH_RULES = [o1_idle_domain, o2_overprovisioned, o3_overallocated_ebs, o4_dedicated_masters,
                    o5_gp2_volumes, o5_previous_generation, o6_hot_tiering, o7_unused_collection, o7_ocu_floor]


def evaluate(res: Resource, agg: Agg, prices, ctx) -> list[Finding | InsufficientData]:
    return [r for r in (rule(res, agg, prices, ctx) for rule in OPENSEARCH_RULES) if r is not None]


# ----------------------------------------------------------------------
# catalog (printed by `aws-cost-scout rules --service opensearch`)
# ----------------------------------------------------------------------

OPENSEARCH_RULE_CATALOG = [
    {"id": "O1", "name": "Idle domain", "checks": "SearchRate = 0 and IndexingRate = 0 (CPU guard)",
     "window": "14 / 30", "basis": "Conv.", "action": "Snapshot to S3 and delete"},
    {"id": "O2", "name": "Over-provisioned data nodes",
     "checks": "p99 CPU < 40%, JVM < 50%, storage < 50%; candidate <= 70% / 75% / 75%; AWS alarm guards",
     "window": "14 / 28", "basis": "AWS + Conv.", "action": "Smaller type or fewer nodes (blue/green)"},
    {"id": "O3", "name": "Over-allocated EBS",
     "checks": "Used < 50% and 12-month projection < 60%; keep >= 25% free", "window": "28 + trend",
     "basis": "AWS + Conv.", "action": "Reduce volume size"},
    {"id": "O4", "name": "Dedicated masters",
     "checks": "Remove on dev/test with < 3 data nodes; downsize when master CPU < 20% and JVM < 40%",
     "window": "28", "basis": "AWS + Conv.", "action": "Remove / downsize masters"},
    {"id": "O5", "name": "gp2 / previous generation",
     "checks": "gp2 volumes; cheaper same-size Graviton type", "window": "config", "basis": "AWS",
     "action": "Change volume / instance type"},
    {"id": "O6", "name": "Hot-tier tiering",
     "checks": "Log domain >= 1 TiB hot, growing, no warm tier", "window": "28 + trend",
     "basis": "AWS + Conv.", "action": "UltraWarm / cold + ISM"},
    {"id": "O7", "name": "Serverless OCU floor",
     "checks": "Collection with 0 requests for 30 d; >= 50% of hours at the OCU minimum with ~0 requests",
     "window": "14 / 30", "basis": "AWS + Conv.", "action": "Delete collection / lower minimum / standby off"},
    {"id": "O8", "name": "Commitments",
     "checks": "Steady prod nodes without Reserved Instances, after O1/O2/O4/O5", "window": "30",
     "basis": "AWS", "action": "Reserved Instances"},
]
_IMPLEMENTED = {f.__name__.split("_")[0].upper() for f in OPENSEARCH_RULES} | {"O8"}
for _r in OPENSEARCH_RULE_CATALOG:
    _r["implemented"] = _r["id"] in _IMPLEMENTED
