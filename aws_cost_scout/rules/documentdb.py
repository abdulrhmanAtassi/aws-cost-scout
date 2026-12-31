"""
rules/documentdb.py
-------------------
Amazon DocumentDB rules from the Data Foundations and Rule Catalog, section 11.

AWS publishes no idle or rightsizing rule for DocumentDB (no Trusted Advisor check,
no Compute Optimizer support). As the catalog says, the thresholds reuse the
RDS/Aurora structure, are labelled [Convention], and are anchored to the scale-up
guards AWS does publish (CPU > 80%, FreeableMemory < 10%, low cache hit, swap).

Like Aurora, rules see the whole cluster:
    ctx = {"by_arn": ..., "aggs": ..., "members": {cluster_arn: [instances]}, "series": {arn: [...]}}

Each rule: rule(resource, agg, prices, ctx) -> None | InsufficientData | Finding
  - prices : pricing/documentdb_prices.DocumentDBPrices

Implemented: C1–C6. The C6 Database Savings Plans part runs account-wide after
de-duplication in engine/commitments_dynamodb_documentdb.py (doc 12: commitments last).
"""

from __future__ import annotations

from datetime import timedelta

from aws_cost_scout.models import Resource, MetricAggregate, Finding, InsufficientData
from aws_cost_scout.pricing.documentdb_prices import CLASS_SPECS, graviton_equivalents, next_smaller
from aws_cost_scout.rules.common import DAYS_TOLERANCE, classify_env, confidence_by_days, is_ignored
from aws_cost_scout.rules.windows import (
    coverage, downgrade, last_nonzero, percentile, points, total, window, windowed,
)

Agg = dict[str, MetricAggregate]
GiB = 1024 ** 3
MiB = 1024 ** 2
H = 730

CONN, CPU = "DatabaseConnections:Maximum", "CPUUtilization:Maximum"
FREE, SWAP = "FreeableMemory:Minimum", "SwapUsage:Maximum"
CACHE, ICACHE = "BufferCacheHitRatio:Minimum", "IndexBufferCacheHitRatio:Minimum"
LAG = "DBInstanceReplicaLag:Maximum"
VOL, BACKUP = "VolumeBytesUsed:Maximum", "TotalBackupStorageBilled:Maximum"
RD_IO, WR_IO = "VolumeReadIOPs:Sum", "VolumeWriteIOPs:Sum"
SNAP_USED, RET_USED = "SnapshotStorageUsed:Maximum", "BackupRetentionPeriodStorageUsed:Maximum"
OPCOUNTERS = ("OpcountersQuery", "OpcountersInsert", "OpcountersUpdate", "OpcountersDelete", "OpcountersCommand")

LOW_SAVINGS = 10.0             # $/month below which a class change is LOW severity [Convention]


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def _major(version: str) -> int:
    try:
        return int(str(version).split(".")[0])
    except (ValueError, IndexError):
        return 0


def _iopt(res: Resource) -> bool:
    return res.config.get("storage_type") == "iopt1"


def _last_event(res: Resource, names: set[str]):
    times = [e["time"] for e in res.config.get("events", []) if e["name"] in names and e["time"]]
    return max(times) if times else None


def _members(ctx, cluster: Resource) -> list[Resource]:
    return ctx["members"].get(cluster.arn, [])


def _cluster_storage(cluster_agg: Agg, iopt: bool, prices) -> dict:
    """Monthly storage, billed I/O and backup costs of one cluster (doc C1 / C4 savings)."""
    vol = cluster_agg.get(VOL)
    gb = vol.max / GiB if vol and vol.has_data else 0.0
    io_total = total(cluster_agg, RD_IO) + total(cluster_agg, WR_IO)
    rd = cluster_agg.get(RD_IO)
    hours = rd.coverage * rd.window_days * 24 if rd and rd.has_data else 0
    io_month = io_total / hours * H if hours else 0.0
    bk = cluster_agg.get(BACKUP)
    backup_gb = bk.max / GiB if bk and bk.has_data else 0.0
    return {"gb": gb, "storage": gb * prices.storage(iopt),
            "io_requests": io_month, "io": 0.0 if iopt else io_month / 1e6 * prices.io_million,
            "backup": backup_gb * prices.backup_gb_month, "snapshot": gb * prices.backup_gb_month}


# ----------------------------------------------------------------------
# C1 — Idle cluster  (doc section 11, C1)
# ----------------------------------------------------------------------

C1_MIN_DAYS, C1_DAYS, C1_HIGH_DAYS = 7, 14, 30    # [Convention] 7 strict / 14 default / 30 HIGH
C1_DELETE_AFTER_DAYS = 30


def c1_idle_cluster(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """No connections and no operations on any member instance."""
    c = res.config
    if res.resource_type != "cluster" or res.status != "available":
        return None
    if c.get("global_secondary"):
        return None                            # Global Cluster secondary: excluded (doc C1 guard)
    members = _members(ctx, res)
    if not members:
        return None
    if c.get("serverless") or any(m.config.get("serverless") for m in members):
        return InsufficientData("C1", res.arn, res.id, "serverless capacity (DCU) pricing is not modelled")
    w = window(res, ctx, C1_DAYS, C1_MIN_DAYS, "C1")
    if isinstance(w, InsufficientData):
        return w

    rows, keys = [], [CONN] + [f"{o}:Sum" for o in OPCOUNTERS]
    for m in members:
        a = windowed(ctx, m.arn, w)
        conn = a.get(CONN)
        if conn is None or coverage(a, CONN) < 0.9:
            return InsufficientData("C1", res.arn, res.id,
                                    f"connection data for {m.id} covers {coverage(a, CONN):.0%} (needs 90%)")
        ops = sum(total(a, f"{o}:Sum") for o in OPCOUNTERS)
        if conn.max > 0 or ops > 0:
            return None                        # AND across members: one active member = not idle
        rows.append((m, conn, ops, a.get(CPU)))

    lasts = [t for m in members if (t := last_nonzero(ctx, m.arn, keys))]
    fetched = max((s.end - s.start) / timedelta(days=1) for m in members for s in ctx["series"].get(m.arn, []))
    age = (w.end - res.created_at) / timedelta(days=1) if res.created_at else fetched
    idle_days = (w.end - max(lasts)) / timedelta(days=1) if lasts else min(fetched, age)
    conf = confidence_by_days(idle_days, C1_MIN_DAYS, C1_DAYS, C1_HIGH_DAYS) or "LOW"

    st = _cluster_storage(agg, _iopt(res), prices)
    inst, unpriced = 0.0, []
    for m, *_ in rows:
        p = prices.instance(m.config["instance_class"], _iopt(res))
        if p is None:
            unpriced.append(m.config["instance_class"])
        else:
            inst += p * H
    delete_savings = round(inst + st["storage"] + st["io"] + st["backup"] - st["snapshot"], 2)
    idle_long = idle_days >= C1_DELETE_AFTER_DAYS * DAYS_TOLERANCE
    savings = delete_savings if idle_long else round(inst, 2)
    protected = bool(c.get("deletion_protection")) or is_ignored(res)

    action = (f"Idle for {C1_DELETE_AFTER_DAYS}+ days: take a final snapshot, then delete the cluster and its "
              f"{len(rows)} instance(s). Restore from the snapshot if it is needed again." if idle_long else
              "Stop the cluster (storage and backups keep billing; it restarts after 7 days), "
              f"or snapshot and delete it if it stays unused for {C1_DELETE_AFTER_DAYS} days.")
    constraints = ["A stopped cluster restarts automatically after 7 days",
                   "The final snapshot is billed at the backup-storage rate (netted out of the delete saving)"]
    if not idle_long:
        constraints.insert(0, f"Deleting instead of stopping would save ~${delete_savings:.2f}/month")
    if unpriced:
        constraints.append(f"No price for {', '.join(sorted(set(unpriced)))}: excluded from the saving")
    if protected:
        constraints.append("Deletion protection or cost-scout:ignore is set: informational only")
    return Finding(
        rule_id="C1", arn=res.arn, resource_id=res.id, title="Idle DocumentDB cluster",
        severity="LOW" if protected else "HIGH", confidence=conf,
        evidence={
            "Members":                       (", ".join(f"{m.id} ({m.config['instance_class']}"
                                                        + (", writer" if m.config.get("writer") else "") + ")"
                                                        for m, *_ in rows), "all idle"),
            "Connections (max, all members)": (max(cn.max for _, cn, _, _ in rows), 0),
            "Operations (opcounters, total)":  (sum(o for _, _, o, _ in rows), 0),
            "CPU p99 (highest member, %)":     (round(max((cp.p99 or 0) for *_, cp in rows if cp and cp.has_data)
                                                      if any(cp and cp.has_data for *_, cp in rows) else 0, 2), "—"),
            "Idle for":                        (f"{idle_days:.1f} days", f">= {C1_MIN_DAYS} (MEDIUM >= {C1_DAYS}, "
                                                                        f"HIGH >= {C1_HIGH_DAYS}; delete >= {C1_DELETE_AFTER_DAYS})"),
            "7 / 14 / 30-day verdict":         (" / ".join("idle" if idle_days >= d * DAYS_TOLERANCE else "—"
                                                           for d in (7, 14, 30)), "—"),
            "Volume":                          (f"{st['gb']:,.0f} GiB {c.get('storage_type')}", "—"),
        },
        window_days=round(w.days),
        provenance="[Convention] max connections = 0 on every member AND opcounters = 0 over 14 days "
                   "(7 strict, 30 HIGH), modelled on the RDS/Aurora idle definitions",
        action=action, savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints,
    )


# ----------------------------------------------------------------------
# C1 (stopped) — Stopped cluster still paying for storage  (doc C1 guard -> as R10)
# ----------------------------------------------------------------------

C1S_WINDOW_DAYS = 30
C1S_MAX_RUNNING_SHARE = 0.10   # [Convention] as R10: running <= 10% of 30 days (auto-restart every 7 days)


def c1_stopped_cluster(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A cluster kept stopped (or in a stop / auto-restart loop) that still pays for storage and backups."""
    if res.resource_type != "cluster" or res.status != "stopped" or is_ignored(res):
        return None
    members = _members(ctx, res)
    w = window(res, ctx, C1S_WINDOW_DAYS, C1S_WINDOW_DAYS, "C1")
    if isinstance(w, InsufficientData):
        return w
    # a stopped instance publishes nothing: CPU coverage ~ share of time it was running
    shares, conn_max = [], 0.0
    for m in members:
        a = windowed(ctx, m.arn, w)
        shares.append(coverage(a, CPU))
        if a.get(CONN) and a[CONN].has_data:
            conn_max = max(conn_max, a[CONN].max)
    running = max(shares) if shares else 0.0
    stops = sorted(e["time"] for e in res.config.get("events", []) if e["name"] == "StopDBCluster" and e["time"])
    stopped_days = (w.end - stops[0]) / timedelta(days=1) if stops else w.days * (1 - running)
    if running > C1S_MAX_RUNNING_SHARE or conn_max > 0:
        return None                            # ran regularly or was used while up: intentional
    st = _cluster_storage(agg, _iopt(res), prices)
    savings = round(st["storage"] + st["backup"] - st["snapshot"], 2)
    return Finding(
        rule_id="C1", arn=res.arn, resource_id=res.id, title="Stopped DocumentDB cluster still paying for storage",
        severity="MEDIUM", confidence="HIGH" if stops else "MEDIUM",
        evidence={
            "Status":                    ("stopped", "stopped"),
            "Stopped for":               (f"{stopped_days:.0f} days" + (" (CloudTrail)" if stops else " (est. from gaps)"),
                                          f">= {C1S_WINDOW_DAYS} days"),
            "Running share":             (f"{running:.0%}", f"<= {C1S_MAX_RUNNING_SHARE:.0%}"),
            "Connections while running": (conn_max, 0),
            "CloudTrail stop events":    (len(stops) if stops else "none collected", "—"),
            "Volume / billed backups":   (f"{st['gb']:,.0f} GiB / ${st['backup']:,.2f} per month", "—"),
        },
        window_days=round(w.days),
        provenance="[AWS] a stopped cluster keeps billing storage, snapshots and backups and restarts after "
                   "7 days; [Convention] stopped >= 90% of 30 days, no connections (as R10)",
        action="Take a final snapshot and delete the cluster; restore from the snapshot when it is needed.",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Each 7-day auto-restart bills instance hours until it is stopped again",
                     "The final snapshot is billed at the backup-storage rate (netted out above)"],
    )


# ----------------------------------------------------------------------
# C2 — Over-provisioned instance
# ----------------------------------------------------------------------

C2_MIN_DAYS, C2_DAYS = 14, 28
C2_CPU_P99_MAX = 40.0          # [Convention] Well-Architected 40% example
C2_CACHE_MIN = 99.0            # [Convention] buffer and index cache hit p1 >= 99%
C2_SWAP_MAX = 1 * MiB          # [Convention] swap "approximately 0"
C2_HEADROOM = 80.0             # [Convention] projected CPU on the candidate
C2_FREE_AFTER = 0.25           # [Convention] >= 25% of candidate RAM still freeable
GUARD_CPU, GUARD_FREE, GUARD_FREE_SHARE = 80.0, 0.10, 0.01   # [AWS] scale-up signals


def c2_overprovisioned(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Instance class larger than needed while the cache still fits."""
    c = res.config
    if res.resource_type != "instance" or c.get("serverless") or res.status != "available" or is_ignored(res):
        return None
    cls = c.get("instance_class")
    spec = CLASS_SPECS.get(cls)
    if spec is None:
        return InsufficientData("C2", res.arn, res.id, f"no specification for {cls}")
    w = window(res, ctx, C2_DAYS, C2_MIN_DAYS, "C2", changed_at=_last_event(res, {"ModifyDBInstance"}))
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    cpu, free, cache, icache = a.get(CPU), a.get(FREE), a.get(CACHE), a.get(ICACHE)
    for k, x in ((CPU, cpu), (FREE, free), (CACHE, cache), (ICACHE, icache)):
        if x is None or x.coverage < 0.8:
            return InsufficientData("C2", res.arn, res.id, f"{k} coverage {coverage(a, k):.0%} (needs 80%)")
    ram = spec[1] * GiB
    swap = a.get(SWAP).max if a.get(SWAP) and a[SWAP].has_data else 0.0

    # guards: AWS's scale-up signals (any one suppresses)
    free_pts = [v for _, v in points(ctx, res.arn, FREE, w)]
    if cpu.p95 > GUARD_CPU:
        return None
    if sum(1 for v in free_pts if v < GUARD_FREE * ram) / max(1, len(free_pts)) >= GUARD_FREE_SHARE:
        return None
    lag = [v for _, v in points(ctx, res.arn, LAG, w)]
    if lag:
        week = 7 * 288
        early, late = percentile(lag[:week], 99) or 0.0, percentile(lag[-week:], 99) or 0.0
        if late > 1000 and late > 2 * early:
            return None                        # replica lag rising
    if not (cpu.p99 <= C2_CPU_P99_MAX and cache.p1 >= C2_CACHE_MIN and icache.p1 >= C2_CACHE_MIN and swap <= C2_SWAP_MAX):
        return None

    smaller = next_smaller(cls)
    if smaller is None:
        return None                            # already the smallest class of its family
    cur_price = prices.instance(cls, _iopt(res))
    cluster = ctx["by_arn"].get(res.parent_arn)
    vol = (ctx["aggs"].get(cluster.arn, {}).get(VOL) if cluster else None)
    vol_bytes = vol.max if vol and vol.has_data else 0.0
    best, rejected = None, []
    for cand in [smaller, *graviton_equivalents(smaller, _major(c.get("engine_version")))]:
        vcpu_c, ram_c_gib = CLASS_SPECS[cand]
        ram_c = ram_c_gib * GiB
        price_c = prices.instance(cand, _iopt(res))
        cpu_c = cpu.p99 * spec[0] / vcpu_c
        left = free.min - (ram - ram_c)
        why = ("no price" if price_c is None or cur_price is None else
               f"projected CPU {cpu_c:.0f}%" if cpu_c > C2_HEADROOM else
               f"projected freeable {left / GiB:.1f} GiB" if left < C2_FREE_AFTER * ram_c else
               f"data {vol_bytes / GiB:.0f} GiB > 2/3 of {ram_c_gib:g} GiB RAM"
               if ram_c <= ram / 2 and vol_bytes > (2 / 3) * ram_c else None)
        if why:
            rejected.append(f"{cand}: {why}")
        elif best is None or price_c < best[1]:
            best = (cand, price_c, cpu_c, left)
    if best is None:
        return None
    cand, price_c, cpu_c, left = best
    savings = round((cur_price - price_c) * H, 2)
    conf = confidence_by_days(w.days, C2_MIN_DAYS, C2_MIN_DAYS, C2_DAYS) or "LOW"
    if C2_CPU_P99_MAX - cpu.p99 < 0.25 * C2_CPU_P99_MAX:
        conf = downgrade(conf)
    return Finding(
        rule_id="C2", arn=res.arn, resource_id=res.id, title="Over-provisioned DocumentDB instance",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW", confidence=conf,
        evidence={
            "CPU p99 / max (%)":              (f"{cpu.p99:.1f} / {cpu.max:.1f}", f"p99 <= {C2_CPU_P99_MAX:.0f}"),
            "Buffer / index cache hit p1 (%)": (f"{cache.p1:.2f} / {icache.p1:.2f}", f">= {C2_CACHE_MIN:.0f}"),
            "Swap (max)":                     (f"{swap / MiB:.1f} MiB", "~0"),
            "Freeable memory (min)":          (f"{free.min / GiB:.1f} GiB of {spec[1]:g}", "guard: < 10% of RAM"),
            "Candidate":                      (f"{cls} -> {cand}", "one size smaller (Graviton where cheaper)"),
            "Projected CPU / freeable":       (f"{cpu_c:.0f}% / {left / GiB:.1f} GiB",
                                               f"<= {C2_HEADROOM:.0f}% / >= {C2_FREE_AFTER:.0%} of RAM"),
            **({"Rejected candidates": ("; ".join(rejected), "—")} if rejected else {}),
            "Days of data":                   (round(w.days, 1), f">= {C2_MIN_DAYS} (HIGH >= {C2_DAYS})"
                                               + (f"; {w.note}" if w.note else "")),
        },
        window_days=round(w.days),
        provenance="[AWS] DocumentDB scale-up guards (CPU > 80%, freeable < 10%, low cache hit, swap); "
                   "[Convention] p99 CPU <= 40% (Well-Architected example), cache hit >= 99%, projections",
        action=f"Modify {res.id} from {cls} to {cand} in the maintenance window (instance restarts), "
               "then watch BufferCacheHitRatio for a week and roll back if it drops.",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["On Standard storage a smaller cache can raise billed I/O (not in the estimate)",
                     *(["Keep failover targets (promotion tier 0-1) the same class as the writer"]
                       if c.get("writer") or (c.get("promotion_tier") or 2) <= 1 else [])],
        component="instance",
    )


# ----------------------------------------------------------------------
# C3 — Surplus replica instances
# ----------------------------------------------------------------------

C3_DAYS, C3_HIGH_DAYS = 14, 30


def c3_surplus_replica(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A replica with no connections in a cluster with >= 2 replicas; production keeps one."""
    c = res.config
    if res.resource_type != "instance" or c.get("writer") or c.get("serverless") or res.status != "available":
        return None
    if is_ignored(res):
        return None
    cluster = ctx["by_arn"].get(res.parent_arn)
    if cluster is None:
        return None
    members = _members(ctx, cluster)
    readers = [m for m in members if not m.config.get("writer") and not m.config.get("serverless")]
    if len(readers) < 2:
        return None                            # doc: clusters with >= 2 replicas
    w = window(cluster, ctx, C3_DAYS, C3_DAYS, "C3")
    if isinstance(w, InsufficientData):
        return w

    def idle(m):
        a = windowed(ctx, m.arn, w)
        return coverage(a, CONN) >= 0.9 and a[CONN].max == 0

    if all(idle(m) for m in members):
        return None                            # whole cluster idle: C1 owns it
    a = windowed(ctx, res.arn, w)
    if coverage(a, CONN) < 0.9:
        return InsufficientData("C3", res.arn, res.id, f"connection data covers {coverage(a, CONN):.0%} (needs 90%)")
    if not idle(res):
        return None
    active = [m for m in readers if not idle(m)]
    if classify_env(cluster) == "prod" and not active:
        keep = min(readers, key=lambda m: (m.config.get("promotion_tier") or 99, m.id))
        if keep.arn == res.arn:
            return None                        # stays as the production failover replica
    price = prices.instance(c["instance_class"], _iopt(res))
    return Finding(
        rule_id="C3", arn=res.arn, resource_id=res.id, title="Surplus DocumentDB replica",
        severity="MEDIUM", confidence=confidence_by_days(w.days, C3_DAYS, C3_DAYS, C3_HIGH_DAYS) or "LOW",
        evidence={
            "Cluster":                   (f"{cluster.id} ({len(readers)} replicas, {classify_env(cluster)})", ">= 2 replicas"),
            "Connections (max)":         (a[CONN].max, 0),
            "Other replicas serving reads": (", ".join(m.id for m in active) or "none", "—"),
            "Promotion tier":            (c.get("promotion_tier"), "tier 0-1 are failover targets"),
            "Days of data":              (round(w.days, 1), f">= {C3_DAYS} (HIGH >= {C3_HIGH_DAYS})"),
        },
        window_days=round(w.days),
        provenance="[Convention] replica with no connections over 14 days in a cluster with >= 2 replicas; "
                   "keep one replica for production failover (doc C3)",
        action=f"Delete replica instance {res.id}.",
        savings_monthly=round(price * H, 2) if price is not None else None, pricing_basis=prices.basis,
        constraints=["Check the replica is not the designated failover target before deleting",
                     "Applications pinned to this instance endpoint must move to the reader endpoint"],
    )


# ----------------------------------------------------------------------
# C4 — Storage configuration (Standard vs I/O-Optimized)
# ----------------------------------------------------------------------

C4_MIN_DAYS, C4_DAYS = 14, 30
C4_HYSTERESIS = 0.10           # [Convention] the other configuration cheaper by more than 10%


def c4_storage_config(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Whether I/O charges justify the I/O-Optimized premium, in either direction."""
    c = res.config
    if res.resource_type != "cluster" or res.status != "available" or c.get("serverless"):
        return None
    members = _members(ctx, res)
    if not members:
        return None
    w = window(res, ctx, C4_DAYS, C4_MIN_DAYS, "C4", changed_at=_last_event(res, {"ModifyDBCluster"}))
    if isinstance(w, InsufficientData):
        return w
    a = windowed(ctx, res.arn, w)
    if coverage(a, RD_IO) < 0.8:
        return InsufficientData("C4", res.arn, res.id, f"I/O data covers {coverage(a, RD_IO):.0%} (needs 80%)")
    std = [prices.instance(m.config["instance_class"], False) for m in members]
    io_opt = [prices.instance(m.config["instance_class"], True) for m in members]
    if None in std or None in io_opt:
        return InsufficientData("C4", res.arn, res.id, "no price for a member instance class")
    st = _cluster_storage(a, False, prices)
    io_cost = st["io_requests"] / 1e6 * prices.io_million
    cost_std = sum(std) * H + st["gb"] * prices.storage(False) + io_cost
    cost_iopt = sum(io_opt) * H + st["gb"] * prices.storage(True)
    share = io_cost / cost_std if cost_std else 0.0
    current = "iopt1" if _iopt(res) else "standard"
    if current == "standard":
        if _major(c.get("engine_version")) < 5:
            return None                        # I/O-Optimized needs DocumentDB 5.0
        if not cost_iopt < cost_std * (1 - C4_HYSTERESIS):
            return None
        target, savings = "iopt1", round(cost_std - cost_iopt, 2)
    else:
        if not cost_std < cost_iopt * (1 - C4_HYSTERESIS):
            return None
        target, savings = "standard", round(cost_iopt - cost_std, 2)
    return Finding(
        rule_id="C4", arn=res.arn, resource_id=res.id,
        title="Switch to I/O-Optimized storage" if target == "iopt1" else "Switch back to Standard storage",
        severity="MEDIUM", confidence=confidence_by_days(w.days, C4_MIN_DAYS, C4_MIN_DAYS, C4_DAYS) or "LOW",
        evidence={
            "I/O share of spend (Standard)": (f"{share:.0%}", "I/O-Optimized pays off above ~25% (AWS)"),
            "Billed I/O":                    (f"{st['io_requests'] / 1e6:,.0f} M requests / month", "—"),
            "Standard cost":                 (f"${cost_std:,.2f}/month", "—"),
            "I/O-Optimized cost":            (f"${cost_iopt:,.2f}/month", f"other config cheaper by > {C4_HYSTERESIS:.0%}"),
            "Volume":                        (f"{st['gb']:,.0f} GiB", "—"),
            "Days of data":                  (round(w.days, 1), f">= {C4_MIN_DAYS} (HIGH >= {C4_DAYS})"),
        },
        window_days=round(w.days),
        provenance="[AWS] I/O-Optimized is cost-effective when I/O exceeds 25% of cluster spend; "
                   "[Convention] 10% hysteresis",
        action=f"ModifyDBCluster --storage-type {target} on {res.id} (no downtime).",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Switching to I/O-Optimized is allowed once every 30 days; switching back any time"],
        component="storage",
    )


# ----------------------------------------------------------------------
# C5 — Backup storage above the free allowance
# ----------------------------------------------------------------------

C5_DAYS = 30
C5_SNAPSHOT_AGE_DAYS = 90      # [Convention]
C5_RETENTION_NONPROD = 7       # [Convention]


def c5_backup(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """Billed backup storage from old manual snapshots or long retention on dev/test."""
    c = res.config
    if res.resource_type != "cluster":
        return None
    w = window(res, ctx, C5_DAYS, C5_DAYS, "C5")
    if isinstance(w, InsufficientData):
        return w
    billed = [v for _, v in points(ctx, res.arn, BACKUP, w)]
    if not billed or min(billed) <= 0:
        return None                            # not billed all window
    snaps = c.get("manual_snapshots", [])
    old = [s for s in snaps if s["created"] and (w.end - s["created"]).days > C5_SNAPSHOT_AGE_DAYS]
    env, retention = classify_env(res), c.get("backup_retention_days", 1)
    long_ret = env == "nonprod" and retention > C5_RETENTION_NONPROD
    if not old and not long_ret:
        return None
    a = windowed(ctx, res.arn, w)
    snap_used = a[SNAP_USED].max if a.get(SNAP_USED) and a[SNAP_USED].has_data else 0.0
    ret_used = a[RET_USED].max if a.get(RET_USED) and a[RET_USED].has_data else 0.0
    reclaim, parts = 0.0, []
    if old:
        reclaim += snap_used * len(old) / max(1, len(snaps))
        parts.append(f"delete or export {len(old)} manual snapshot(s) older than {C5_SNAPSHOT_AGE_DAYS} days")
    if long_ret:
        reclaim += ret_used * (1 - C5_RETENTION_NONPROD / retention)
        parts.append(f"lower backup retention from {retention} to {C5_RETENTION_NONPROD} days")
    reclaim = min(reclaim, billed[-1])
    savings = round(reclaim / GiB * prices.backup_gb_month, 2)
    return Finding(
        rule_id="C5", arn=res.arn, resource_id=res.id, title="Backup storage above the free allowance",
        severity="MEDIUM" if savings >= 20 else "LOW", confidence="HIGH" if w.days >= C5_DAYS * DAYS_TOLERANCE else "MEDIUM",
        evidence={
            "Billed backup storage (now)": (f"{billed[-1] / GiB:,.1f} GiB", "> 0 for 30 days"),
            "Old manual snapshots":        (", ".join(f"{s['id']} ({(w.end - s['created']).days} d)" for s in old) or "none",
                                            f"<= {C5_SNAPSHOT_AGE_DAYS} days"),
            "Retention":                   (f"{retention} days ({env})", f"<= {C5_RETENTION_NONPROD} on dev/test"),
            "Reclaimable (estimate)":      (f"{reclaim / GiB:,.1f} GiB", "—"),
        },
        window_days=round(w.days),
        provenance="[AWS] backup storage up to 100% of cluster storage is free, then from $0.02/GB-month; "
                   "[Convention] snapshots > 90 days, retention > 7 days on dev/test",
        action=parts[0][:1].upper() + "; ".join(parts)[1:] + ".",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Reclaimable size is estimated from cluster-level backup metrics",
                     "Check the retention policy before deleting snapshots"],
        component="backup",
    )


# ----------------------------------------------------------------------
# C6 — Graviton generation  (doc C6 -> R8)
# ----------------------------------------------------------------------

def c6_graviton(res: Resource, agg: Agg, prices, ctx) -> Finding | InsufficientData | None:
    """A cheaper same-size Graviton class exists and the engine version supports it."""
    c = res.config
    if res.resource_type != "instance" or c.get("serverless") or res.status != "available" or is_ignored(res):
        return None
    conn = agg.get(CONN)
    if conn and conn.has_data and conn.max == 0:
        return None                            # idle: C1 / C3 recommend deleting it instead
    cls = c.get("instance_class")
    cur = prices.instance(cls, _iopt(res))
    if cur is None:
        return None
    options = [(p, x) for x in graviton_equivalents(cls, _major(c.get("engine_version")))
               if (p := prices.instance(x, _iopt(res))) is not None and p < cur]
    if not options:
        return None
    new, target = min(options)
    savings = round((cur - new) * H, 2)
    vcpu, ram = CLASS_SPECS.get(cls, (None, None))
    return Finding(
        rule_id="C6", arn=res.arn, resource_id=res.id, title="Cheaper Graviton instance class",
        severity="MEDIUM" if savings >= LOW_SAVINGS else "LOW", confidence="MEDIUM",
        evidence={
            "Current class": (f"{cls} ({vcpu} vCPU, {ram:g} GiB)" if vcpu else cls, "—"),
            "Target class":  (target, "same size, Graviton"),
            "Price":         (f"${cur:.3f}/h -> ${new:.3f}/h", "< current"),
            "Engine version": (c.get("engine_version"), "r6g/t4g need 4.0+, r8g needs 5.0+"),
        },
        window_days=0,
        provenance="[AWS] Graviton classes offer better price-performance; [Convention] fire when a same-size "
                   "Graviton class is cheaper and supported by the engine version (doc C6 -> R8)",
        action=f"Modify {res.id} from {cls} to {target} in the maintenance window "
               "(change replicas first, then fail over to one).",
        savings_monthly=savings, pricing_basis=prices.basis,
        constraints=["Instance restarts on a class change",
                     "Check the class is offered in this Region (rds:DescribeOrderableDBInstanceOptions)"],
        component="instance",
    )


# ----------------------------------------------------------------------
# evaluate
# ----------------------------------------------------------------------

DOCUMENTDB_RULES = [c1_idle_cluster, c1_stopped_cluster, c2_overprovisioned, c3_surplus_replica,
                    c4_storage_config, c5_backup, c6_graviton]


def evaluate(res: Resource, agg: Agg, prices, ctx) -> list[Finding | InsufficientData]:
    return [r for r in (rule(res, agg, prices, ctx) for rule in DOCUMENTDB_RULES) if r is not None]


# ----------------------------------------------------------------------
# catalog (printed by `aws-cost-scout rules --service documentdb`)
# ----------------------------------------------------------------------

DOCUMENTDB_RULE_CATALOG = [
    {"id": "C1", "name": "Idle cluster",
     "checks": "Every member: no connections and no operations; stopped clusters as R10 (CloudTrail when available)",
     "window": "7 / 14 / 30", "basis": "Conv. (+ AWS for stopped)", "action": "Stop, or snapshot and delete"},
    {"id": "C2", "name": "Over-provisioned instance",
     "checks": "CPU p99 <= 40%, cache hit p1 >= 99%, swap ~0; projected CPU <= 80% and >= 25% RAM freeable",
     "window": "14 / 28", "basis": "AWS guards + Conv.", "action": "One class step down (Graviton where cheaper)"},
    {"id": "C3", "name": "Surplus replicas",
     "checks": ">= 2 replicas and one with no connections; keeps one replica in prod",
     "window": "14 / 30", "basis": "Conv.", "action": "Delete the replica"},
    {"id": "C4", "name": "Standard vs I/O-Optimized",
     "checks": "Cost under both storage configurations; the other cheaper by > 10% (I/O-Optimized needs 5.0)",
     "window": "14 / 30", "basis": "AWS + Conv.", "action": "Modify storage type"},
    {"id": "C5", "name": "Backup above allowance",
     "checks": "Billed backup > 0 for 30 days + old manual snapshots or long dev/test retention",
     "window": "30", "basis": "AWS + Conv.", "action": "Delete snapshots, lower retention"},
    {"id": "C6", "name": "Generation and commitments",
     "checks": "Cheaper same-size Graviton class; steady instances -> Database Savings Plan (no DocumentDB RIs)",
     "window": "config / 30", "basis": "AWS + Conv.", "action": "Modify class / buy a Savings Plan"},
]
_IMPLEMENTED = {f.__name__.split("_")[0].upper() for f in DOCUMENTDB_RULES}
for _r in DOCUMENTDB_RULE_CATALOG:
    _r["implemented"] = _r["id"] in _IMPLEMENTED
