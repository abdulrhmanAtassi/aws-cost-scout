"""
rules/aurora.py
---------------
Amazon Aurora rules from the Data Foundations and Rule Catalog, section 8.

Aurora rules need to see a whole cluster (doc section 4.4: "a cluster is idle
only if all instances are idle"), so evaluate() gets a context with every
resource and aggregate of the scan:
    ctx = {"by_arn": {arn: Resource}, "aggs": {arn: {key: MetricAggregate}},
           "members": {cluster_arn: [member Resources]}}

Implemented: A1 idle cluster (on the cluster), A3 surplus readers (on each reader).
"""

from __future__ import annotations

from aws_cost_scout.models import Resource, MetricAggregate, Finding, InsufficientData
from aws_cost_scout.rules.common import (
    DAYS_TOLERANCE, classify_env, is_ignored, observed_days, confidence_by_days,
)

Agg = dict[str, MetricAggregate]
CONN = "DatabaseConnections:Maximum"
CPU  = "CPUUtilization:Maximum"
ACU  = "ServerlessDatabaseCapacity:Average"
VOL  = "VolumeBytesUsed:Maximum"
RD_IO, WR_IO = "VolumeReadIOPs:Sum", "VolumeWriteIOPs:Sum"
BACKUP = "TotalBackupStorageBilled:Maximum"
GiB = 1024 ** 3
H = 730


# ----------------------------------------------------------------------
# shared helpers
# ----------------------------------------------------------------------

def member_cost(m: Resource, agg: Agg, prices, storage_type: str) -> float | None:
    """Monthly compute cost of one member: instance hours, or mean ACU x ACU price for Serverless v2."""
    iopt = storage_type == "aurora-iopt1"
    if m.config.get("serverless"):
        a = agg.get(ACU)
        return round(a.mean * prices.acu_hourly(storage_type) * H, 2) if (a and a.has_data) else None
    return prices.instance_monthly(m.config.get("instance_class"), m.config.get("engine"), False,
                                   io_optimized=iopt)


def billed_io_millions_per_month(cagg: Agg) -> float | None:
    """(read + write I/O over the window / hours covered) x 730, in millions (doc 4.2)."""
    rd, wr = cagg.get(RD_IO), cagg.get(WR_IO)
    if not (rd and wr and rd.has_data and wr.has_data):
        return None
    hours = rd.count * 300 / 3600                     # 5-minute points
    return (rd.sum + wr.sum) / hours * H / 1e6


def _add(*parts):
    known = [p for p in parts if p is not None]
    return round(sum(known), 2) if known else None


# ----------------------------------------------------------------------
# A1 — Idle Aurora cluster  (doc section 8, A1)
# ----------------------------------------------------------------------

A1_MIN_DAYS, A1_DEFAULT_DAYS, A1_HIGH_DAYS = 7, 14, 30
A1_CPU_P99_MAX = 5.0
A1_DELETE_AFTER_DAYS = 30


def a1_idle_cluster(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """No member instance has had connections or meaningful work."""
    if res.resource_type != "cluster":
        return None
    c = res.config
    if res.status != "available" or is_ignored(res):
        return None
    if c.get("replication_source") or c.get("global_cluster_id"):
        return None                          # Global Database member: excluded (doc A1 guard)
    members = ctx["members"].get(res.arn, [])
    if not members:
        return None

    days_list, rows = [], []
    for m in members:
        magg = ctx["aggs"].get(m.arn, {})
        conn, cpu = magg.get(CONN), magg.get(CPU)
        if not (conn and cpu and conn.has_data and cpu.has_data):
            return InsufficientData("A1", res.arn, res.id, f"no connection/CPU data for member {m.id}")
        if conn.max > 0 or cpu.p99 >= A1_CPU_P99_MAX:
            return None                      # AND across members: one active member = not idle
        if m.config.get("serverless"):
            acu = magg.get(ACU)
            if acu and acu.has_data and acu.mean < 0.1:
                return None                  # auto-paused Serverless v2: already optimized
        days_list.append(min(observed_days(conn), observed_days(cpu)))
        rows.append((m, conn, cpu))

    days = min(days_list)
    conf = confidence_by_days(days, A1_MIN_DAYS, A1_DEFAULT_DAYS, A1_HIGH_DAYS)
    if conf is None:
        return InsufficientData("A1", res.arn, res.id, f"only {days:.1f} days of data (needs {A1_MIN_DAYS})")

    stype = c.get("storage_type", "aurora")
    compute = _add(*[member_cost(m, ctx["aggs"].get(m.arn, {}), prices, stype) for m, _, _ in rows])
    vol = agg.get(VOL)
    storage = prices.aurora_storage_monthly(vol.max / GiB, stype) if (vol and vol.has_data) else None
    io_m = billed_io_millions_per_month(agg)
    io_cost = prices.aurora_io_monthly(io_m) if (io_m is not None and stype == "aurora") else 0.0
    bk = agg.get(BACKUP)
    idle_long = days >= A1_DELETE_AFTER_DAYS * DAYS_TOLERANCE
    savings = _add(compute, storage, io_cost) if idle_long else compute

    nonprod = classify_env(res) == "nonprod"
    if idle_long:
        action = ("Idle for 30+ days: take a final cluster snapshot, then delete the cluster and its instances."
                  + (" If it must stay available for dev/test, convert it to Serverless v2 with MinCapacity 0 "
                     "so it pauses itself." if nonprod else ""))
    else:
        action = ("Stop the cluster (storage keeps billing; it restarts automatically after 7 days), "
                  "or snapshot and delete it if it stays unused for 30 days.")

    evidence = {
        "Members": (", ".join(f"{m.id} ({m.config.get('instance_class')}"
                              + (", writer" if m.config.get("writer") else "") + ")" for m, _, _ in rows), "all idle"),
        "Connections (max, all members)": (max(cn.max for _, cn, _ in rows), 0),
        "CPU p99 (highest member, %)":    (round(max(cp.p99 for _, _, cp in rows), 2), f"< {A1_CPU_P99_MAX}"),
        "Billed I/O":                     (f"{io_m:,.1f} M / month" if io_m is not None else "no data", "—"),
        "Volume":                         (f"{vol.max / GiB:,.0f} GiB {stype}" if vol else "no data", "—"),
        "Days of data":                   (round(days, 1), f">= {A1_MIN_DAYS} (MEDIUM >= {A1_DEFAULT_DAYS}, HIGH >= {A1_HIGH_DAYS})"),
        "Trusted Advisor (7 d) / Compute Optimizer (14 d)": (
            f"{'idle' if days >= 7 * DAYS_TOLERANCE else 'n/a'} / {'idle' if days >= 14 * DAYS_TOLERANCE else 'not enough data'}", "—"),
    }
    return Finding(
        rule_id="A1", arn=res.arn, resource_id=res.id, title="Idle Aurora cluster",
        severity="LOW" if c.get("deletion_protection") else "HIGH",
        confidence=conf, evidence=evidence, window_days=round(days),
        provenance="[AWS] Compute Optimizer idle criteria for Aurora (no connections, low CPU, low I/O, 14 d); "
                   "Trusted Advisor 7-day no-connection check; [Convention] CPU p99 < 5%",
        action=action, savings_monthly=savings, pricing_basis=prices.basis,
        constraints=[
            "Stopping keeps storage and backup billing; the cluster restarts after 7 days",
            "RDS Proxy is not checked: a proxy can hold connections to an otherwise idle cluster",
            *([f"Delete savings would be ~${_add(compute, storage, io_cost):.2f}/month"] if not idle_long else []),
            *(["Backup storage above the free allowance is billed separately"] if (bk and bk.has_data and bk.max > 0) else []),
            *(["Some prices come from the static table: refresh the price fixture"]
              if getattr(prices, "used_static_fallback", False) else []),
        ],
    )


# ----------------------------------------------------------------------
# A3 — Surplus reader instances  (doc section 8, A3)
# ----------------------------------------------------------------------

A3_MIN_DAYS, A3_HIGH_DAYS = 14, 30
A3_CPU_P99_MAX = 5.0


def a3_surplus_reader(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A reader that serves no reads in a cluster that has other readers."""
    c = res.config
    if res.resource_type != "instance" or c.get("writer") or res.status != "available" or is_ignored(res):
        return None
    cluster = ctx["by_arn"].get(res.parent_arn)
    if cluster is None:
        return None
    members = ctx["members"].get(cluster.arn, [])
    readers = [m for m in members if not m.config.get("writer")]
    if len(readers) < 2:
        return None                          # doc: clusters with >= 2 readers

    def idle(m):
        a = ctx["aggs"].get(m.arn, {})
        cn, cp = a.get(CONN), a.get(CPU)
        return bool(cn and cp and cn.has_data and cp.has_data and (cn.max == 0 or cp.p99 < A3_CPU_P99_MAX))

    if all(idle(m) for m in members):
        return None                          # whole cluster idle: A1 owns it (delete the cluster)
    conn, cpu = agg.get(CONN), agg.get(CPU)
    if not (conn and cpu and conn.has_data and cpu.has_data):
        return InsufficientData("A3", res.arn, res.id, "no connection/CPU data")
    days = min(observed_days(conn), observed_days(cpu))
    conf = confidence_by_days(days, A3_MIN_DAYS, A3_MIN_DAYS, A3_HIGH_DAYS)
    if conf is None:
        return InsufficientData("A3", res.arn, res.id, f"only {days:.1f} days of data (needs {A3_MIN_DAYS})")
    if not idle(res):
        return None

    # production: keep at least one reader as the failover target
    active_readers = [m for m in readers if not idle(m)]
    if classify_env(cluster) == "prod" and not active_readers:
        keep = min(readers, key=lambda m: (m.config.get("promotion_tier") or 99, m.id))
        if keep.arn == res.arn:
            return None                      # this one stays as the failover reader

    stype = cluster.config.get("storage_type", "aurora")
    cost = member_cost(res, agg, prices, stype)
    return Finding(
        rule_id="A3", arn=res.arn, resource_id=res.id, title="Surplus Aurora reader",
        severity="MEDIUM", confidence=conf,
        evidence={
            "Cluster":                (f"{cluster.id} ({len(readers)} readers)", ">= 2 readers"),
            "Connections (max)":      (conn.max, 0),
            "CPU p99 (%)":            (round(cpu.p99, 2), f"< {A3_CPU_P99_MAX}"),
            "Other readers serving reads": (", ".join(m.id for m in active_readers) or "none", "—"),
            "Promotion tier":         (c.get("promotion_tier"), "tier 0-1 readers are failover targets"),
            "Days of data":           (round(days, 1), f">= {A3_MIN_DAYS} (HIGH >= {A3_HIGH_DAYS})"),
        },
        window_days=round(days),
        provenance="[Convention] reader with no connections or CPU p99 < 5% over 14 d in a cluster with >= 2 "
                   "readers; keep one reader in production (doc A3)",
        action=(f"Delete reader {res.id}. If read load is bursty, use Aurora Auto Scaling for replicas "
                "instead of fixed readers."),
        savings_monthly=cost, pricing_basis=prices.basis,
        constraints=[
            "Check the reader is not the designated failover target before deleting",
            "Applications pinned to this reader's instance endpoint must move to the reader endpoint",
            *(["Some prices come from the static table: refresh the price fixture"]
              if getattr(prices, "used_static_fallback", False) else []),
        ],
    )


# ----------------------------------------------------------------------
# registry
# ----------------------------------------------------------------------

AURORA_RULES = [a1_idle_cluster, a3_surplus_reader]


def evaluate(res: Resource, agg: Agg, prices, ctx) -> list[Finding | InsufficientData]:
    results = [rule(res, agg, prices, ctx) for rule in AURORA_RULES]
    return [r for r in results if r is not None]
