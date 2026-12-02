"""
rules/aurora.py
---------------
Amazon Aurora rules from the Data Foundations and Rule Catalog, section 8.

Aurora rules need to see a whole cluster (doc section 4.4: "a cluster is idle
only if all instances are idle"), so evaluate() gets a context with every
resource and aggregate of the scan:
    ctx = {"by_arn": {arn: Resource}, "aggs": {arn: {key: MetricAggregate}},
           "members": {cluster_arn: [member Resources]}}

Implemented: A1 idle cluster, A3 surplus reader, A4 Serverless v2 range, A5 Standard vs I/O-Optimized.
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
# A4 — Serverless v2 capacity range mismatch  (doc section 8, A4)
# ----------------------------------------------------------------------

A4_MIN_DAYS, A4_HIGH_DAYS = 14, 28
A4_FLOOR_SHARE   = 0.50     # >= 50% of the time pinned at MinCapacity  [Convention]
A4_FLOOR_MARGIN  = 1.10     # and ACU p99 <= MinCapacity x 1.1          [Convention]
A4_NOCONN_SHARE  = 0.30     # >= 30% of the time with no connections -> auto-pause [Convention]
A4_CEILING_PCT   = 90.0     # ACUUtilization >= 90% in >= 1% of intervals -> ceiling binds [AWS signal]
ACU_MAX, ACU_MIN, ACU_UTIL = ("ServerlessDatabaseCapacity:Maximum", "ServerlessDatabaseCapacity:Minimum",
                              "ACUUtilization:Maximum")


def _supports_auto_pause(engine: str, version: str) -> bool:
    """Aurora PostgreSQL 16.3 / 15.7 / 14.12 / 13.15+ or Aurora MySQL 3.08+ (doc A4)."""
    try:
        if engine == "aurora-postgresql":
            major, minor = (int(x) for x in version.split(".")[:2])
            need = {16: 3, 15: 7, 14: 12, 13: 15}
            return major > 16 or (major in need and minor >= need[major])
        if engine == "aurora-mysql":
            v = version.split("mysql_aurora.")[-1]
            major, minor = (int(x) for x in v.split(".")[:2])
            return (major, minor) >= (3, 8)
    except (ValueError, AttributeError):
        pass
    return False


def a4_serverless_range(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Serverless v2 paying for an ACU floor it does not use, not pausing when idle, or capped by its ceiling."""
    c = res.config
    if res.resource_type != "instance" or not c.get("serverless") or res.status != "available" or is_ignored(res):
        return None
    cluster = ctx["by_arn"].get(res.parent_arn)
    if cluster is None:
        return None
    cc = cluster.config
    min_acu, max_acu = cc.get("serverless_min_acu"), cc.get("serverless_max_acu")
    if min_acu is None:
        return None
    acu_max, conn = agg.get(ACU_MAX), agg.get(CONN)
    if not (acu_max and conn and acu_max.has_data and conn.has_data):
        return InsufficientData("A4", res.arn, res.id, "no ServerlessDatabaseCapacity / connection data")
    days = min(observed_days(acu_max), observed_days(conn))
    conf = confidence_by_days(days, A4_MIN_DAYS, A4_MIN_DAYS, A4_HIGH_DAYS)
    if conf is None:
        return InsufficientData("A4", res.arn, res.id, f"only {days:.1f} days of data (needs {A4_MIN_DAYS})")

    stype = cc.get("storage_type", "aurora")
    p_acu = prices.acu_hourly(stype)
    at_floor = acu_max.min_share if acu_max.min <= min_acu + 1e-6 else 0.0
    no_conn = conn.zero_share or 0.0
    nonprod = classify_env(cluster) == "nonprod"
    members = ctx["members"].get(cluster.arn, [])
    mixed = any(not m.config.get("serverless") for m in members)
    excluded = bool(cc.get("global_cluster_id") or cc.get("replication_source") or mixed)
    pause_ok = _supports_auto_pause(cc.get("engine", ""), cc.get("engine_version", ""))

    util = agg.get(ACU_UTIL)
    ceiling = bool(util and util.has_data and util.p99 >= A4_CEILING_PCT)

    options = []        # (savings, kind, new_min, text)
    if min_acu > 0 and nonprod and pause_ok and not excluded and no_conn >= A4_NOCONN_SHARE:
        sav = round(min_acu * no_conn * H * p_acu, 2)
        options.append((sav, "pause", 0.0, f"set MinCapacity to 0 with SecondsUntilAutoPause = 300"))
    if min_acu > 0.5 and at_floor >= A4_FLOOR_SHARE and acu_max.p99 <= min_acu * A4_FLOOR_MARGIN:
        mn = agg.get(ACU_MIN)
        new_min = max(0.5, round((mn.p1 if (mn and mn.has_data) else 0.5) * 2) / 2)   # observed p1, 0.5-ACU steps
        new_min = min(new_min, min_acu - 0.5)
        if new_min < min_acu:
            sav = round((min_acu - new_min) * at_floor * H * p_acu, 2)
            options.append((sav, "floor", new_min, f"lower MinCapacity from {min_acu:g} to {new_min:g} ACU"))

    if not options and not ceiling:
        return None

    evidence = {
        "Capacity range":            (f"{min_acu:g} - {max_acu:g} ACU", "—"),
        "ACU mean / p99 (5-min max)": (f"{(agg.get(ACU).mean if agg.get(ACU) else acu_max.mean):.2f} / {acu_max.p99:.2f}", "—"),
        "Time at the floor":         (f"{at_floor:.0%}", f">= {A4_FLOOR_SHARE:.0%} (and p99 <= {min_acu * A4_FLOOR_MARGIN:.2f})"),
        "Time with no connections":  (f"{no_conn:.0%}", f">= {A4_NOCONN_SHARE:.0%} for auto-pause"),
        "Auto-pause supported":      (f"{pause_ok} ({cc.get('engine')} {cc.get('engine_version')})", "True"),
        "Environment":               (classify_env(cluster), "auto-pause: nonprod only"),
        "ACUUtilization p99":        (f"{util.p99:.0f}%" if util and util.has_data else "no data", f"< {A4_CEILING_PCT:g}% (ceiling)"),
        "Days of data":              (round(days, 1), f">= {A4_MIN_DAYS} (HIGH >= {A4_HIGH_DAYS})"),
    }
    constraints = [
        "Auto-pause is not available with Global Database, logical replication, zero-ETL or RDS Proxy "
        "(RDS Proxy / replication not checked yet)",
        "Resuming from pause takes a few seconds on the first connection",
    ]
    if getattr(prices, "used_static_fallback", False):
        constraints.append("Some prices come from the static table: refresh the price fixture")

    if not options:            # ceiling only: performance finding, no saving
        return Finding(
            rule_id="A4", arn=res.arn, resource_id=res.id, title="Serverless v2 ceiling binds (raise MaxCapacity)",
            severity="MEDIUM", confidence=conf, evidence=evidence, window_days=round(days),
            provenance="[AWS] ACUUtilization near 100% means MaxCapacity is too low (doc A4)",
            action=f"Raise MaxCapacity above {max_acu:g} ACU.", savings_monthly=None,
            pricing_basis=prices.basis, constraints=constraints)

    sav, kind, new_min, text = max(options)
    others = [o for o in options if o[1] != kind]
    if ceiling:
        constraints.insert(0, f"ACUUtilization also reaches {util.p99:.0f}%: raise MaxCapacity above {max_acu:g} ACU")
    if others:
        constraints.append(f"Alternative: {others[0][3]} (~${others[0][0]:.2f}/month)")
    return Finding(
        rule_id="A4", arn=res.arn, resource_id=res.id,
        title="Serverless v2: enable auto-pause" if kind == "pause" else "Serverless v2: ACU floor too high",
        severity="MEDIUM", confidence=conf, evidence=evidence, window_days=round(days),
        provenance="[AWS] billing on ServerlessDatabaseCapacity; MinCapacity 0 pauses with no connections; "
                   "[Convention] 50% at floor / 30% no connections (doc A4)",
        action=f"ModifyDBCluster: {text}.", savings_monthly=sav, pricing_basis=prices.basis,
        constraints=constraints)


# ----------------------------------------------------------------------
# A5 — Storage configuration: Standard vs I/O-Optimized  (doc section 8, A5)
# ----------------------------------------------------------------------

A5_MIN_DAYS, A5_HIGH_DAYS = 14, 30
A5_REVERT_MARGIN = 0.90       # revert only when Standard is >= 10% cheaper (hysteresis) [Convention]


def a5_storage_config(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Whether the cluster's I/O spend justifies the I/O-Optimized premium, in either direction."""
    if res.resource_type != "cluster" or res.status != "available" or is_ignored(res):
        return None
    c = res.config
    stype = c.get("storage_type", "aurora")
    members = ctx["members"].get(res.arn, [])
    vol = agg.get(VOL)
    io_m = billed_io_millions_per_month(agg)
    if not members or not (vol and vol.has_data) or io_m is None:
        return InsufficientData("A5", res.arn, res.id, "no volume / billed I/O data")
    days = min(observed_days(vol), observed_days(agg[RD_IO]))
    conf = confidence_by_days(days, A5_MIN_DAYS, A5_MIN_DAYS, A5_HIGH_DAYS)
    if conf is None:
        return InsufficientData("A5", res.arn, res.id, f"only {days:.1f} days of data (needs {A5_MIN_DAYS})")
    def no_connections(m):
        cn = ctx["aggs"].get(m.arn, {}).get(CONN)
        return bool(cn and cn.has_data and cn.max == 0)
    if all(no_connections(m) for m in members):
        return None                                  # idle cluster: A1 recommends deleting it

    gib = vol.max / GiB
    inst_std = _add(*[member_cost(m, ctx["aggs"].get(m.arn, {}), prices, "aurora") for m in members])
    inst_iopt = _add(*[member_cost(m, ctx["aggs"].get(m.arn, {}), prices, "aurora-iopt1") for m in members])
    if inst_std is None or inst_iopt is None:
        return InsufficientData("A5", res.arn, res.id, "no instance price for a member")
    io_cost = prices.aurora_io_monthly(io_m)
    cost_std = round(inst_std + prices.aurora_storage_monthly(gib, "aurora") + io_cost, 2)
    cost_iopt = round(inst_iopt + prices.aurora_storage_monthly(gib, "aurora-iopt1"), 2)
    io_share = io_cost / cost_std if cost_std else 0

    if stype == "aurora" and cost_iopt < cost_std:
        target, savings = "aurora-iopt1", round(cost_std - cost_iopt, 2)
        title = "Switch to Aurora I/O-Optimized"
    elif stype == "aurora-iopt1" and cost_std < cost_iopt * A5_REVERT_MARGIN:
        target, savings = "aurora", round(cost_iopt - cost_std, 2)
        title = "Switch back to Aurora Standard"
    else:
        return None

    constraints = [
        "I/O-Optimized can be chosen once every 30 days; switching back to Standard is allowed any time",
        "Reserved instances cover instance hours only: I/O-Optimized needs about 30% more RI coverage",
        "No downtime for the storage configuration change",
    ]
    nxt = c.get("io_optimized_next_change")
    if target == "aurora-iopt1" and nxt:
        constraints.insert(0, f"Next allowed switch to I/O-Optimized: {nxt}")
    if getattr(prices, "used_static_fallback", False):
        constraints.append("Some prices come from the static table: refresh the price fixture")

    return Finding(
        rule_id="A5", arn=res.arn, resource_id=res.id, title=title, severity="MEDIUM", confidence=conf,
        evidence={
            "Current storage":         ("Standard" if stype == "aurora" else "I/O-Optimized", "—"),
            "Billed I/O":              (f"{io_m:,.0f} M requests / month", "—"),
            "I/O share of spend":      (f"{io_share:.0%}", ">= ~25% favours I/O-Optimized (AWS)"),
            "Volume":                  (f"{gib:,.0f} GiB", "—"),
            "Monthly cost: Standard":  (f"${cost_std:,.2f} (instances ${inst_std:,.2f} + storage + I/O ${io_cost:,.2f})", "—"),
            "Monthly cost: I/O-Optimized": (f"${cost_iopt:,.2f} (instances ${inst_iopt:,.2f} + storage, no I/O charge)", "—"),
            "Days of data":            (round(days, 1), f">= {A5_MIN_DAYS} (HIGH >= {A5_HIGH_DAYS})"),
        },
        window_days=round(days),
        provenance="[AWS] I/O-Optimized is cost-effective when I/O is >= 25% of Aurora spend; Compute Optimizer "
                   "needs 14 d of data; [Convention] 10% hysteresis for reverting (doc A5)",
        action=f"ModifyDBCluster --storage-type {target}.",
        savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints,
    )


# ----------------------------------------------------------------------
# registry
# ----------------------------------------------------------------------

AURORA_RULES = [a1_idle_cluster, a3_surplus_reader, a4_serverless_range, a5_storage_config]


def evaluate(res: Resource, agg: Agg, prices, ctx) -> list[Finding | InsufficientData]:
    results = [rule(res, agg, prices, ctx) for rule in AURORA_RULES]
    return [r for r in results if r is not None]
