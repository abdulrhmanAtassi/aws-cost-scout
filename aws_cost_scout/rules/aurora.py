"""
rules/aurora.py
---------------
Amazon Aurora rules from the Data Foundations and Rule Catalog, section 8.

Aurora rules need to see a whole cluster (doc section 4.4: "a cluster is idle
only if all instances are idle"), so evaluate() gets a context with every
resource and aggregate of the scan:
    ctx = {"by_arn": {arn: Resource}, "aggs": {arn: {key: MetricAggregate}},
           "members": {cluster_arn: [member Resources]}}

Implemented: A1–A8 (A8 commitments run account-wide in engine/commitments.py).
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
# A2 — Over-provisioned writer or reader  (doc section 8, A2)
# ----------------------------------------------------------------------

A2_MIN_DAYS, A2_DEFAULT_DAYS, A2_HIGH_DAYS = 14, 28, 93
A2_CPU_P99_MAX   = 40.0          # [AWS] Well-Architected 40% / 4 weeks (as R2)
A2_MEM_USED_MAX  = 40.0
A2_HEADROOM      = 80.0          # projected on the candidate [Convention]
A2_CACHE_MIN     = 99.0          # guard: BufferCacheHitRatio p1 below 99% (doc A2)
A2_SWAP_MAX      = 256 * 1024**2 # guard: sustained swap [Convention]
A2_LAG_GROWTH_MS_DAY = 1.0       # guard: replica lag trending up [Convention]
MEM_FREE, SWAP, CACHE, LAG = ("FreeableMemory:Minimum", "SwapUsage:Maximum",
                              "BufferCacheHitRatio:Minimum", "AuroraReplicaLag:Maximum")


def a2_overprovisioned_member(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A provisioned writer or reader whose class is larger than its workload needs."""
    c = res.config
    if res.resource_type != "instance" or c.get("serverless"):
        return None                          # Serverless v2 is sized by A4
    if res.status != "available" or is_ignored(res) or not hasattr(prices, "hardware"):
        return None
    cluster = ctx["by_arn"].get(res.parent_arn)
    if cluster is None or a6_profile(cluster, ctx) is not None:
        return None                          # Serverless v2 candidate: A6 replaces the instances
    cpu, mem, conn = agg.get(CPU), agg.get(MEM_FREE), agg.get(CONN)
    if not (cpu and mem and cpu.has_data and mem.has_data):
        return InsufficientData("A2", res.arn, res.id, "no CPU / FreeableMemory data")
    if conn and conn.has_data and conn.max == 0:
        return None                          # idle member: A1 / A3 own it
    days = min(observed_days(cpu), observed_days(mem))
    conf = confidence_by_days(days, A2_MIN_DAYS, A2_DEFAULT_DAYS, A2_HIGH_DAYS)
    if conf is None:
        return InsufficientData("A2", res.arn, res.id, f"only {days:.1f} days of data (needs {A2_MIN_DAYS})")

    # failover convention: tier 0-1 readers keep the writer's size
    members = ctx["members"].get(cluster.arn, [])
    tier = c.get("promotion_tier")
    if not c.get("writer") and tier is not None and tier <= 1:
        return None
    paired = [m for m in members if not m.config.get("writer") and (m.config.get("promotion_tier") or 99) <= 1
              and m.config.get("instance_class") == c.get("instance_class")] if c.get("writer") else []

    cls, engine = c.get("instance_class"), c.get("engine")
    from aws_cost_scout.pricing.class_specs import spec, smaller, newer_equivalents
    cur = spec(cls, prices, engine)
    if cur is None or not cur.memory_gib:
        return InsufficientData("A2", res.arn, res.id, f"{cls} not found in the Price List for {engine}")

    cpu_p99 = cpu.p99
    mem_used = max(0.0, cur.memory_gib - mem.p1 / GiB)
    mem_pct = 100 * mem_used / cur.memory_gib
    if not (cpu_p99 <= A2_CPU_P99_MAX and mem_pct <= A2_MEM_USED_MAX):
        return None

    # guards (any one blocks downsizing)
    if (ch := agg.get(CACHE)) and ch.has_data and ch.p1 < A2_CACHE_MIN:
        return None                          # cache already under pressure; smaller class = more billed I/O
    if (sw := agg.get(SWAP)) and sw.has_data and sw.p95 > A2_SWAP_MAX:
        return None
    if (lg := agg.get(LAG)) and lg.has_data and (lg.slope_per_day or 0) > A2_LAG_GROWTH_MS_DAY:
        return None
    for key in ("ReadLatency:Maximum", "WriteLatency:Maximum"):
        if (lat := agg.get(key)) and lat.has_data and lat.p99 > 0.020:
            return None

    stype = cluster.config.get("storage_type", "aurora")
    iopt = stype == "aurora-iopt1"
    cur_price = prices.instance_monthly(cls, engine, False, io_optimized=iopt)
    one_down = smaller(cls, prices, 1, engine)
    if cur_price is None or one_down is None:
        return None
    options = []
    for cand in [one_down] + newer_equivalents(one_down, prices, engine):
        cs = spec(cand, prices, engine)
        price = prices.instance_monthly(cand, engine, False, io_optimized=iopt)
        if cs is None or price is None or not cs.memory_gib or price >= cur_price:
            continue
        cpu_c = cpu_p99 * cur.vcpu / cs.vcpu
        mem_c = 100 * mem_used / cs.memory_gib
        if cpu_c <= A2_HEADROOM and mem_c <= A2_HEADROOM:
            options.append((price, cand, cs, cpu_c, mem_c))
    if not options:
        return None
    price, target, tgt, cpu_c, mem_c = min(options, key=lambda o: o[0])
    n = 1 + len(paired)
    savings = round((cur_price - price) * n, 2)

    ch = agg.get(CACHE)
    constraints = [
        "Less memory means a smaller buffer cache: watch BufferCacheHitRatio after the change"
        + (" (on Standard storage, extra I/O is billed)" if stype == "aurora" else ""),
        "Network bandwidth of the target is not checked yet",
    ]
    if paired:
        constraints.insert(0, f"Resize the tier-0/1 readers too, so failover keeps the same capacity: "
                              + ", ".join(m.id for m in paired) + " (included in the saving)")
    if tgt.graviton and not cur.graviton:
        constraints.append("Graviton is ARM: test the application on the new class first")
    if getattr(prices, "used_static_fallback", False):
        constraints.append("Some prices come from the static table: refresh the price fixture")

    return Finding(
        rule_id="A2", arn=res.arn, resource_id=res.id, title="Over-provisioned Aurora instance",
        severity="MEDIUM", confidence=conf,
        evidence={
            "Role":                  (("writer" if c.get("writer") else f"reader, tier {tier}") + f" in {cluster.id}", "—"),
            "Current class":         (f"{cls} ({cur.vcpu} vCPU, {cur.memory_gib:g} GiB)", "—"),
            "CPU p99 (%)":           (round(cpu_p99, 1), f"<= {A2_CPU_P99_MAX:g}"),
            "Memory used p99":       (f"{mem_used:.1f} GiB ({mem_pct:.0f}%)", f"<= {A2_MEM_USED_MAX:g}% of RAM"),
            "Buffer cache hit (p1)": (f"{ch.p1:.2f}%" if ch and ch.has_data else "no data", f">= {A2_CACHE_MIN:g}%"),
            "Target class":          (f"{target} ({tgt.vcpu} vCPU, {tgt.memory_gib:g} GiB)", "one size smaller"),
            "Projected CPU / memory": (f"{cpu_c:.0f}% / {mem_c:.0f}%", f"<= {A2_HEADROOM:g}%"),
            "Price per instance":    (f"${cur_price:,.2f} -> ${price:,.2f}/month" + (f" (x{n} instances)" if n > 1 else ""), "—"),
            "Days of data":          (round(days, 1), f">= {A2_MIN_DAYS} (MEDIUM >= {A2_DEFAULT_DAYS}, HIGH >= {A2_HIGH_DAYS})"),
        },
        window_days=round(days),
        provenance="[AWS] Compute Optimizer over-provisioned finding; Well-Architected 40% example; "
                   "[Convention] 80% headroom, cache-hit and replica-lag guards (doc A2)",
        action=(f"ModifyDBInstance {res.id} to {target} in the maintenance window"
                + (" (reboot / failover); resize the writer last via a planned failover." if paired else " (reboot).")
                + " For mixed workloads, consider converting readers to db.serverless."),
        savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints,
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
# A6 — Provisioned cluster with intermittent load: Serverless v2 candidate  (doc section 8, A6)
# ----------------------------------------------------------------------

A6_MIN_DAYS, A6_HIGH_DAYS = 14, 28
A6_IDLE_SHARE = 0.50          # >= 50% of the time with no connections  [Convention]
A6_BURSTINESS = 5.0           # or CPU p99 / median >= 5               [Convention]


def a6_profile(cluster: Resource, ctx) -> dict | None:
    """Usage profile of a provisioned non-prod cluster, or None when A6 does not apply."""
    if cluster.resource_type != "cluster" or classify_env(cluster) != "nonprod":
        return None
    members = ctx["members"].get(cluster.arn, [])
    if not members or any(m.config.get("serverless") for m in members):
        return None                          # already (partly) Serverless v2: A4's job
    idle_shares, bursts, rows = [], [], []
    for m in members:
        a = ctx["aggs"].get(m.arn, {})
        cn, cp, mem = a.get(CONN), a.get(CPU), a.get("FreeableMemory:Minimum")
        if not (cn and cp and cn.has_data and cp.has_data):
            return None
        idle_shares.append(cn.zero_share or 0.0)
        bursts.append(cp.p99 / max(cp.p50, 0.5))
        rows.append((m, cn, cp, mem))
    if all(cn.max == 0 for _, cn, _, _ in rows):
        return None                          # fully idle: A1 deletes it
    idle, burst = min(idle_shares), max(bursts)
    if idle < A6_IDLE_SHARE and burst < A6_BURSTINESS:
        return None
    return {"idle": idle, "burst": burst, "rows": rows}


def a6_serverless_candidate(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A provisioned dev/test cluster that is idle most of the time or very bursty."""
    if res.resource_type != "cluster" or res.status != "available" or is_ignored(res):
        return None
    prof = a6_profile(res, ctx)
    if prof is None:
        return None
    days = min(observed_days(cp) for _, _, cp, _ in prof["rows"])
    conf = confidence_by_days(days, A6_MIN_DAYS, A6_MIN_DAYS, A6_HIGH_DAYS)
    if conf is None:
        return InsufficientData("A6", res.arn, res.id, f"only {days:.1f} days of data (needs {A6_MIN_DAYS})")

    stype = res.config.get("storage_type", "aurora")
    current, acu_hours, lines = 0.0, 0.0, []
    for m, cn, cp, mem in prof["rows"]:
        price = member_cost(m, ctx["aggs"].get(m.arn, {}), prices, stype)
        if price is None:
            return InsufficientData("A6", res.arn, res.id, f"no price for {m.config.get('instance_class')}")
        current += price
        from aws_cost_scout.pricing.class_specs import spec
        sp = spec(m.config.get("instance_class"), prices, m.config.get("engine")) if hasattr(prices, "hardware") else None
        ram = sp.memory_gib if sp else 16.0
        mem_frac = max(0.0, 1 - (mem.mean / GiB) / ram) if (mem and mem.has_data) else 0.5
        busy = 1 - (cn.zero_share or 0.0)
        # doc A6 model: ACU ~ RAM/2 x max(cpu, memory used), clamped to [0.5, RAM/2]; paused when idle (min 0 ACU)
        acu = min(max(ram / 2 * max(cp.mean / 100, mem_frac), 0.5), ram / 2)
        acu_hours += acu * busy * H
        lines.append(f"{m.id}: ~{acu:.1f} ACU while busy ({busy:.0%} of the time)")
    serverless = round(acu_hours * prices.acu_hourly(stype), 2)
    savings = round(current - serverless, 2)
    if savings <= 0:
        return None

    return Finding(
        rule_id="A6", arn=res.arn, resource_id=res.id, title="Serverless v2 candidate (intermittent load)",
        severity="MEDIUM", confidence=conf,
        evidence={
            "Members":                 (", ".join(f"{m.id} ({m.config.get('instance_class')})" for m, *_ in prof["rows"]), "provisioned"),
            "Environment":             (classify_env(res), "nonprod"),
            "Time with no connections": (f"{prof['idle']:.0%}", f">= {A6_IDLE_SHARE:.0%}"),
            "Burstiness (CPU p99 / median)": (f"{prof['burst']:.1f}", f">= {A6_BURSTINESS:g}"),
            "Estimated ACU profile":   ("; ".join(lines), "1 ACU ~ 2 GiB"),
            "Provisioned cost":        (f"${current:,.2f}/month", "—"),
            "Serverless v2 estimate":  (f"${serverless:,.2f}/month ({acu_hours:,.0f} ACU-hours, MinCapacity 0)", "—"),
            "Days of data":            (round(days, 1), f">= {A6_MIN_DAYS} (HIGH >= {A6_HIGH_DAYS})"),
        },
        window_days=round(days),
        provenance="[Convention] >= 50% idle or burstiness >= 5 on non-prod (doc A6); ACU model: 1 ACU ~ 2 GiB "
                   "(AWS); 5-minute data used in place of hourly",
        action=("Add a db.serverless reader, fail over to it, then remove the provisioned instances; "
                "set MinCapacity to 0 so the cluster pauses when idle."),
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=[
            "Estimate: the Serverless v2 cost is modelled, not measured; verify with a trial period",
            "Auto-pause needs Aurora PostgreSQL 13.15+/14.12+/15.7+/16.3+ or Aurora MySQL 3.08+",
            "Resuming from pause takes a few seconds on the first connection",
        ],
    )


# ----------------------------------------------------------------------
# A7 — Backup, snapshot and backtrack storage above allowance  (doc section 8, A7)
# ----------------------------------------------------------------------

A7_DAYS = 30
A7_RETENTION_NONPROD = 7      # [Convention] retention > 7 days on dev/test
BK_USED, SNAP, BACKTRACK = ("BackupRetentionPeriodStorageUsed:Maximum", "SnapshotStorageUsed:Maximum",
                            "BacktrackChangeRecordsStored:Maximum")


A7_SNAPSHOT_AGE_DAYS = 90     # [Convention] manual cluster snapshots older than 90 days (doc A7)


def _a7_snapshot(res: Resource, prices) -> Finding | None:
    """
    Manual Aurora cluster snapshot older than 90 days. Aurora bills manual
    snapshots once they are older than the cluster's backup retention period,
    at the cluster volume size when taken (AWS), so the size is the billed size.
    """
    from aws_cost_scout.pricing.engine_support import today
    c = res.config
    if c.get("snapshot_type") != "manual" or res.status != "available" or res.created_at is None:
        return None
    if any(k.lower() in ("retention", "retain", "keep", "legal-hold", "compliance") for k in res.tags):
        return None
    age = (today() - res.created_at.date()).days
    retention = c.get("source_retention_days") or 0
    if age <= max(A7_SNAPSHOT_AGE_DAYS, retention):
        return None
    size = c.get("allocated_storage_gb") or 0
    savings = prices.aurora_backup_monthly(size)
    if not savings:
        return None
    orphan = not c.get("source_exists")
    return Finding(
        rule_id="A7", arn=res.arn, resource_id=res.id,
        title="Old manual cluster snapshot" + (" of a deleted cluster" if orphan else ""),
        severity="MEDIUM" if (orphan or savings >= 20) else "LOW", confidence="HIGH",
        evidence={
            "Source cluster": (f"{c.get('source_cluster')} ({'deleted' if orphan else 'exists'})", "—"),
            "Age":            (f"{age} days (taken {res.created_at.date()})", f"> {A7_SNAPSHOT_AGE_DAYS} days"),
            "Size (billed)":  (f"{size:,} GiB ({c.get('engine')} {c.get('engine_version')})", "—"),
            "Free while":     (f"younger than retention ({retention} days)" if not orphan else "never (cluster deleted)", "—"),
        },
        window_days=0,
        provenance="[AWS] Aurora manual snapshots are billed per GB-month once older than the backup "
                   "retention period, at the volume size when taken; [Convention] > 90 days (doc A7)",
        action=("Delete the cluster snapshot (rds delete-db-cluster-snapshot). If it must be kept, "
                "export it to S3 and delete the Aurora copy."),
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Deleting a snapshot is permanent: export to S3 first if it is needed for compliance",
                     *(["Backup storage price from the static table (us-east-1): refresh the price fixture"]
                       if getattr(prices, "used_static_fallback", False) else [])],
        component="snapshot",
    )


def a7_backup_backtrack(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Billed backup storage beyond the free allowance on dev/test, or backtrack enabled on dev/test."""
    if res.resource_type == "cluster-snapshot":
        return _a7_snapshot(res, prices)
    if res.resource_type != "cluster" or res.status != "available" or is_ignored(res):
        return None
    if classify_env(res) != "nonprod":
        return None                          # doc: retention and backtrack findings target dev/test
    c = res.config
    if all((ctx["aggs"].get(m.arn, {}).get(CONN) or MetricAggregate("", "", 0, 0, 0)).max == 0
           for m in ctx["members"].get(res.arn, [])):
        return None                          # idle cluster: A1 deletes it (backups included)

    parts, evidence, savings = [], {}, 0.0
    days = 0.0
    billed, used = agg.get(BACKUP), agg.get(BK_USED)
    ret = int(c.get("backup_retention_days") or 0)
    if billed and billed.has_data:
        days = observed_days(billed)
        evidence["Backup billed (min over window)"] = (f"{billed.min / GiB:,.1f} GiB", "> 0 for 30 days")
        evidence["Retention"] = (f"{ret} days", f"<= {A7_RETENTION_NONPROD} on dev/test")
        if billed.min > 0 and ret > A7_RETENTION_NONPROD and used and used.has_data:
            reclaim = min(billed.min, used.max * (ret - A7_RETENTION_NONPROD) / ret) / GiB
            s = prices.aurora_backup_monthly(reclaim)
            savings += s
            parts.append(f"lower BackupRetentionPeriod from {ret} to {A7_RETENTION_NONPROD} days (~{reclaim:,.0f} GiB, ${s:,.2f}/month)")
    bt = agg.get(BACKTRACK)
    if c.get("backtrack_window_s") and bt and bt.has_data and bt.mean > 0:
        days = max(days, observed_days(bt))
        s = prices.backtrack_monthly(bt.mean / 1e6)
        savings += s
        evidence["Backtrack"] = (f"window {c['backtrack_window_s'] / 3600:g} h, ~{bt.mean / 1e6:,.1f} M change records", "off on dev/test")
        parts.append(f"disable backtrack (${s:,.2f}/month)")
    if not parts:
        return None
    if days < A7_DAYS * DAYS_TOLERANCE:
        return InsufficientData("A7", res.arn, res.id, f"only {days:.1f} days of data (needs {A7_DAYS})")
    snap = agg.get(SNAP)
    if snap and snap.has_data and snap.max > 0:
        evidence["Snapshot storage"] = (f"{snap.max / GiB:,.1f} GiB", "check manual snapshots > 90 days")
    evidence["Environment"] = (classify_env(res), "nonprod")

    return Finding(
        rule_id="A7", arn=res.arn, resource_id=res.id, title="Backup / backtrack storage on a dev/test cluster",
        severity="LOW" if savings < 20 else "MEDIUM", confidence="HIGH",
        evidence=evidence, window_days=round(days),
        provenance="[AWS] backup storage up to 100% of cluster storage is free, beyond that billed per GB-month; "
                   "[Convention] retention > 7 days or backtrack on dev/test (doc A7)",
        action="ModifyDBCluster: " + "; ".join(parts) + ".",
        savings_monthly=round(savings, 2), pricing_basis=prices.basis,
        constraints=[
            "Manual cluster snapshots older than 90 days are not checked yet (needs DescribeDBClusterSnapshots)",
            "Reclaimable backup is estimated from the retention share of backup storage",
            *(["Some prices come from the static table: refresh the price fixture"]
              if getattr(prices, "used_static_fallback", False) else []),
        ],
    )


# ----------------------------------------------------------------------
# A8 — Generation (R8 for Aurora)  (doc section 8, A8; R9 / R12 parts not implemented yet)
# ----------------------------------------------------------------------

def a8_newer_generation(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A same-size, newer-generation class (often Graviton) is cheaper for this Aurora member."""
    c = res.config
    if res.resource_type != "instance" or c.get("serverless") or res.status != "available" or is_ignored(res):
        return None
    if not hasattr(prices, "hardware"):
        return None
    cn = agg.get(CONN)
    if cn and cn.has_data and cn.max == 0:
        return None                          # idle member: A1 / A3 delete it
    cluster = ctx["by_arn"].get(res.parent_arn)
    if cluster is None or a6_profile(cluster, ctx) is not None:
        return None                          # cluster is a Serverless v2 candidate: A6 replaces the instances
    from aws_cost_scout.pricing.class_specs import spec, newer_equivalents
    cls, engine = c.get("instance_class"), c.get("engine")
    iopt = cluster.config.get("storage_type") == "aurora-iopt1"
    cur = spec(cls, prices, engine)
    cur_price = prices.instance_monthly(cls, engine, False, io_optimized=iopt)
    if cur is None or cur_price is None:
        return InsufficientData("A8", res.arn, res.id, f"no Price List data for {cls} / {engine}")
    priced = [(prices.instance_monthly(x, engine, False, io_optimized=iopt), x) for x in newer_equivalents(cls, prices, engine)]
    priced = [(pr, x) for pr, x in priced if pr is not None and pr < cur_price]
    if not priced:
        return None
    new_price, target = min(priced)
    tgt = spec(target, prices, engine)
    savings = round(cur_price - new_price, 2)
    return Finding(
        rule_id="A8", arn=res.arn, resource_id=res.id,
        title="Cheaper newer-generation class" + (" (Graviton)" if tgt.graviton and not cur.graviton else ""),
        severity="MEDIUM" if savings >= 10 else "LOW", confidence="MEDIUM",
        evidence={
            "Role":          (("writer" if c.get("writer") else "reader") + f" in {cluster.id}", "—"),
            "Current class": (f"{cls} ({cur.vcpu} vCPU, {cur.memory_gib:g} GiB)", "—"),
            "Target class":  (f"{target} ({tgt.vcpu} vCPU, {tgt.memory_gib:g} GiB)", "same size, newer gen"),
            "Price":         (f"${cur_price:,.2f} -> ${new_price:,.2f}/month", "< current"),
        },
        window_days=0,
        provenance="[AWS] Compute Optimizer recommends newer-generation classes; doc A8 = R8 applied to Aurora",
        action=f"Modify {res.id} to {target} (reboot / failover in the maintenance window).",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=[
            f"Check that {engine} {c.get('engine_version')} supports {target} before changing",
            *(["Graviton is ARM: test the application on the new class first"] if tgt.graviton and not cur.graviton else []),
            "Resize tier-0/1 readers together with the writer so failover keeps the same capacity",
        ],
    )


def a8_extended_support(res: Resource, agg: Agg, prices, ctx) -> Finding | None:
    """
    R9 for Aurora: each member instance pays RDS Extended Support per vCPU-hour
    (Serverless v2 per ACU-hour) once the Aurora major version is past standard support.
    Reported per member, so a reader that A3 deletes does not double count.
    """
    from aws_cost_scout.pricing.engine_support import status, UPGRADE_TO, DISABLED, WARN_DAYS, today, vcpu_from_class
    c = res.config
    if res.resource_type != "instance" or res.status != "available" or is_ignored(res):
        return None
    cluster = ctx["by_arn"].get(res.parent_arn)
    if cluster is None:
        return None
    members = ctx["members"].get(cluster.arn, [])
    if members and all((ctx["aggs"].get(m.arn, {}).get(CONN) or MetricAggregate("", "", 0, 0, 0)).max == 0
                       for m in members):
        return None                          # idle cluster: A1 deletes it, Extended Support included
    engine, version = c.get("engine"), c.get("engine_version") or cluster.config.get("engine_version")
    st = status(engine, version)
    if st.state in ("standard", "unknown"):
        return None

    serverless = bool(c.get("serverless"))
    cls = c.get("instance_class")
    if serverless:
        acu = agg.get("ServerlessDatabaseCapacity:Average")
        units, unit_name = ((acu.mean if acu and acu.has_data else None), "ACU (mean)")
    else:
        from aws_cost_scout.pricing.class_specs import spec
        sp = spec(cls, prices, engine) if hasattr(prices, "hardware") else None
        units, unit_name = ((sp.vcpu if sp and sp.vcpu else vcpu_from_class(cls)), "vCPU")
    disabled = (cluster.config.get("engine_lifecycle_support") or c.get("engine_lifecycle_support")) == DISABLED
    target = UPGRADE_TO.get(engine, "a supported major version")

    def monthly(rate_key):
        rate = prices.extended_support_hourly(engine, rate_key, serverless)
        return round(rate * units * H, 2) if (rate is not None and units) else None

    role = ("writer" if c.get("writer") else "reader") + f" in {cluster.id}"
    evidence = {
        "Role":                    (role, "—"),
        "Engine":                  (f"{engine} {version} (Aurora major {st.major})", "—"),
        "End of standard support": (st.end_standard.isoformat(), f"warn {WARN_DAYS} days before"),
        "End of Extended Support": (st.end_extended.isoformat(), "forced upgrade after"),
        "Billed units":            (f"{units:g} {unit_name}" if units else "unknown", "—"),
    }
    constraints = [
        "Upgrade the whole cluster (all members) together; test the application first",
        "Aurora MySQL 2 -> 3 and Aurora PostgreSQL majors: use Blue/Green Deployments or an in-place major upgrade",
    ]
    if disabled:
        title, sev, savings = "Extended Support disabled: automatic major-version upgrade", "MEDIUM", None
        action = f"Aurora will upgrade the cluster after {st.end_standard}. Upgrade to {target} yourself first."
    elif st.state == "upcoming":
        future = monthly("yr1-2")
        title, sev, savings = f"Extended Support starts in {st.days_left} days", "MEDIUM", None
        evidence["Cost if not upgraded"] = (f"${future:,.2f}/month from {st.end_standard}" if future else "unknown", "$0")
        action = f"Upgrade {cluster.id} to {target} before {st.end_standard} to avoid Extended Support charges."
    elif st.state == "extended":
        savings = monthly(st.rate_key)
        if savings is None:
            return None
        rate = prices.extended_support_hourly(engine, st.rate_key, serverless)
        title = f"Paying RDS Extended Support (year {'3' if st.year == 3 else '1-2'})"
        sev = "HIGH" if (savings >= 100 or st.year == 3) else "MEDIUM"
        evidence["Extended Support rate"] = (f"${rate:.3f} per {'ACU' if serverless else 'vCPU'}-hour", "$0 on a supported version")
        evidence["Extended Support cost"] = (f"${savings:,.2f}/month", "$0")
        if st.year != 3 and st.year3_start and (st.year3_start - today()).days <= WARN_DAYS:
            constraints.append(f"Year-3 pricing (double rate) starts on {st.year3_start}")
        action = f"Upgrade {cluster.id} to {target} to stop the Extended Support charge."
    else:
        title, sev, savings = "Past the end of Extended Support", "HIGH", None
        action = f"Aurora will force an upgrade; upgrade {cluster.id} to {target} now."
    if getattr(prices, "used_static_fallback", False):
        constraints.append("Extended Support rate from the static table (us-east-1): refresh the price fixture")

    return Finding(
        rule_id="A8", arn=res.arn, resource_id=res.id, title=title, severity=sev, confidence="HIGH",
        evidence=evidence, window_days=0,
        provenance="[AWS] RDS Extended Support for Aurora: per vCPU-hour (provisioned) or ACU-hour "
                   "(Serverless v2); doc A8 = R9 applied to Aurora",
        action=action, savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints,
        component="support",                 # an engine upgrade does not compete with a class change
    )


# ----------------------------------------------------------------------
# registry
# ----------------------------------------------------------------------

AURORA_RULES = [a1_idle_cluster, a2_overprovisioned_member, a3_surplus_reader,
                a4_serverless_range, a5_storage_config, a6_serverless_candidate,
                a7_backup_backtrack, a8_newer_generation, a8_extended_support]


def evaluate(res: Resource, agg: Agg, prices, ctx) -> list[Finding | InsufficientData]:
    results = []
    for rule in AURORA_RULES:
        prices.used_static_fallback = False      # the flag reports only this rule's own price lookups
        results.append(rule(res, agg, prices, ctx))
    return [r for r in results if r is not None]


# ----------------------------------------------------------------------
# catalog (printed by `aws-cost-scout rules --service aurora`)
# ----------------------------------------------------------------------

AURORA_RULE_CATALOG = [
    {"id": "A1", "name": "Idle cluster",
     "checks": "Every member: no connections, CPU p99 < 5%; skips Global DB secondaries and paused Serverless",
     "window": "7 / 14 / 30", "basis": "AWS + Conv.", "action": "Stop (up to 7 days) or snapshot and delete"},
    {"id": "A2", "name": "Over-provisioned member",
     "checks": "CPU p99 and memory used <= 40%, one size smaller <= 80%; guards: cache hit p1 < 99%, swap, lag trend, latency",
     "window": "14 / 28 / 93", "basis": "AWS (WA) + Conv.", "action": "Smaller class (writer + tier-0/1 readers together)"},
    {"id": "A3", "name": "Surplus reader",
     "checks": ">= 2 readers and an idle one (no connections, CPU p99 < 5%); keeps one reader in prod",
     "window": "14 / 30", "basis": "Conv.", "action": "Delete the reader"},
    {"id": "A4", "name": "Serverless v2 range",
     "checks": "Pinned at MinCapacity (lower it / auto-pause), >= 30% without connections (auto-pause), or ceiling binds",
     "window": "14 / 28", "basis": "AWS + Conv.", "action": "Change Min/Max ACU, MinCapacity 0"},
    {"id": "A5", "name": "Standard vs I/O-Optimized",
     "checks": "Monthly cost of both storage modes from billed I/O, storage and instances; 10% hysteresis to revert",
     "window": "14 / 30", "basis": "AWS pricing", "action": "Switch the cluster storage type"},
    {"id": "A6", "name": "Serverless v2 candidate",
     "checks": "Provisioned dev/test cluster with >= 50% of the time without connections or CPU p99/median >= 5",
     "window": "14 / 28", "basis": "Conv. (estimate)", "action": "Move to db.serverless, MinCapacity 0"},
    {"id": "A7", "name": "Backup / backtrack",
     "checks": "Manual cluster snapshots > 90 days (billed past retention); dev/test: retention > 7 days with billed backup, or backtrack on",
     "window": "30", "basis": "AWS + Conv.", "action": "Delete / export snapshots, lower retention, disable backtrack"},
    {"id": "A8", "name": "Generation + Extended Support",
     "checks": "R8 for members (cheaper newer class), R9 (major version past standard support) and R12 (steady members without RI / Savings Plan cover)",
     "window": "config / 30", "basis": "AWS + Conv.", "action": "Modify class / major-version upgrade / buy commitment"},
]

_IMPLEMENTED = {f.__name__.split("_")[0].upper() for f in AURORA_RULES}
for _r in AURORA_RULE_CATALOG:
    _r["implemented"] = _r["id"] in _IMPLEMENTED
    _r.setdefault("needs", "")
