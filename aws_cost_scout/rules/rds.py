"""
rules/rds.py
------------
Amazon RDS rules from the Data Foundations and Rule Catalog, section 7.
Each rule: rule(resource, agg, prices) -> None | InsufficientData | Finding
  - resource : Resource (resource_type "instance")
  - agg      : {"Metric:Statistic": MetricAggregate} for this resource
  - prices   : object with instance_monthly() / storage_monthly() and .basis

Implemented: R1, R2, R6, R7, R8, R10.  Planned: R2–R5, R8, R9, R11, R12.
"""

from __future__ import annotations

from datetime import datetime, timezone

from aws_cost_scout.models import Resource, MetricAggregate, Finding, InsufficientData
from aws_cost_scout.pricing.class_specs import (
    spec, smaller, newer_equivalents, burstable_max_credits,
)
from aws_cost_scout.rules.common import (
    DAYS_TOLERANCE, missing_data, classify_env, is_ignored, observed_days, confidence_by_days,
)

Agg = dict[str, MetricAggregate]

CONN  = "DatabaseConnections:Maximum"
CPU   = "CPUUtilization:Maximum"
IOPS  = "ReadIOPS+WriteIOPS:Average"

# R1 thresholds (doc: tool default, [Convention], configurable)
R1_MIN_DAYS, R1_DEFAULT_DAYS, R1_HIGH_DAYS = 7, 14, 30   # minimum / default / high confidence
R1_CPU_P99_MAX   = 5.0      # %    [Convention] borrowed from Trusted Advisor's Redshift check
R1_IOPS_MEAN_MAX = 5.0      # IOPS [Convention] AWS publishes no value
R1_DELETE_AFTER_DAYS = 30   # doc: delete when idle > 30 d, otherwise stop


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------

def _instance_cost(res: Resource, prices) -> float | None:
    c = res.config
    return prices.instance_monthly(c.get("instance_class"), c.get("engine"), c.get("multi_az", False))


def _storage_cost(res: Resource, prices) -> float | None:
    c = res.config
    return prices.storage_monthly(c.get("storage_type"), c.get("allocated_storage_gb", 0),
                                  c.get("multi_az", False))


def _add(*parts: float | None) -> float | None:
    """Sum known costs; None only if every part is unknown."""
    known = [p for p in parts if p is not None]
    return round(sum(known), 2) if known else None


# ----------------------------------------------------------------------
# R1 — Idle DB instance
# ----------------------------------------------------------------------

def r1_idle_instance(res: Resource, agg: Agg, prices) -> Finding | InsufficientData | None:
    """
    An instance nobody connects to and that does no work.

    Trigger: max connections = 0 AND CPU p99 < 5% AND mean Read+Write IOPS < 5,
    over at least 7 days of data (LOW), 14 (MEDIUM) or 30 (HIGH confidence).
    """
    c = res.config

    # ---- 1. Guards: cases owned by other rules ------------------------
    if res.status != "available":
        return None                          # stopped / starting / modifying -> R10 or skip
    if c.get("replica_source"):
        return None                          # read replica -> R6

    # ---- 2. Data checks ----------------------------------------------
    # The metrics must exist at all (coverage is judged below in days).
    if (r := missing_data("R1", res, agg, [CONN, CPU, IOPS], min_coverage=0.0)) is not None:
        return r

    conn, cpu, iops = agg[CONN], agg[CPU], agg[IOPS]

    # Days of data actually present; covers both "too new" and "gaps".
    days = min(observed_days(conn), observed_days(cpu), observed_days(iops))
    conf = confidence_by_days(days, R1_MIN_DAYS, R1_DEFAULT_DAYS, R1_HIGH_DAYS)
    if conf is None:
        return InsufficientData("R1", res.arn, res.id,
                                f"only {days:.1f} days of data (needs {R1_MIN_DAYS})")

    # ---- 3. Trigger ---------------------------------------------------
    no_connections = conn.max == 0
    low_cpu        = cpu.p99 < R1_CPU_P99_MAX
    low_io         = iops.mean < R1_IOPS_MEAN_MAX
    if not (no_connections and low_cpu and low_io):
        return None

    # ---- 4. Build the finding -----------------------------------------
    protected    = is_ignored(res) or bool(c.get("deletion_protection"))
    has_replicas = bool(c.get("replicas"))

    # When did anyone last connect? None = not once in the whole window.
    since = conn.days_since_nonzero
    if since is None:
        last_conn_text = f"none in the last {days:.0f} days"
        idle_long = days >= R1_DELETE_AFTER_DAYS * DAYS_TOLERANCE
    else:
        last_conn_text = f"{since:.1f} days ago"
        idle_long = since >= R1_DELETE_AFTER_DAYS

    # Action: delete if idle > 30 days, otherwise stop (doc R1 "Action")
    if has_replicas:
        action = ("This instance has read replicas, so it cannot be stopped. "
                  "Review the replicas first, then take a final snapshot and delete.")
    elif idle_long:
        action = (f"Idle for {R1_DELETE_AFTER_DAYS}+ days: take a final snapshot, then delete the instance. "
                  "Restore from the snapshot if it is needed again.")
    else:
        action = ("Take a snapshot, then stop the instance. "
                  f"If it stays unused for {R1_DELETE_AFTER_DAYS} days, delete it with a final snapshot.")

    # Savings: delete = instance + storage; stop = instance only (storage keeps billing)
    inst = _instance_cost(res, prices)
    stor = _storage_cost(res, prices)
    savings_delete = _add(inst, stor)
    savings = savings_delete if idle_long else inst

    constraints = [
        "A stopped instance restarts automatically after 7 days",
        "Stopped instances keep billing storage, provisioned IOPS and backups",
        "Snapshot storage after deletion is billed separately",
    ]
    if not idle_long and savings_delete is not None:
        constraints.insert(0, f"Deleting instead of stopping would save ~${savings_delete:.2f}/month")
    if protected:
        constraints.append("Deletion protection or cost-scout:ignore is set: informational only")

    return Finding(
        rule_id="R1",
        arn=res.arn,
        resource_id=res.id,
        title="Idle DB instance",
        severity="LOW" if protected else "HIGH",
        confidence=conf,
        evidence={
            "Connections (max)":        (conn.max, 0),
            "Last connection":          (last_conn_text, "—"),
            "CPU p99 (%)":              (round(cpu.p99, 2), f"< {R1_CPU_P99_MAX}"),
            "Read+Write IOPS (mean)":   (round(iops.mean, 2), f"< {R1_IOPS_MEAN_MAX}"),
            "Days of data":             (round(days, 1),
                                         f"≥ {R1_MIN_DAYS} (MEDIUM ≥ {R1_DEFAULT_DAYS}, HIGH ≥ {R1_HIGH_DAYS})"),
            "Trusted Advisor (7 d)":    ("idle" if days >= 7 else "n/a", "no connection in 7 d"),
            "Compute Optimizer (14 d)": ("idle" if days >= 14 else "not enough data", "14 d, multi-signal"),
        },
        window_days=round(days),
        provenance="[AWS] Trusted Advisor (no connection 7 d) + Compute Optimizer (idle criteria 14 d); "
                   "[Convention] CPU p99 < 5%, IOPS mean < 5",
        action=action,
        savings_monthly=savings,
        pricing_basis=prices.basis,
        constraints=constraints,
    )
    
    
# ----------------------------------------------------------------------
# R6 — Idle read replica  (doc section 7, R6)
# ----------------------------------------------------------------------

R6_MIN_DAYS, R6_HIGH_DAYS = 14, 30      # doc: "Period: 14–30 days" (no LOW tier)


def r6_idle_replica(res: Resource, agg: Agg, prices) -> Finding | InsufficientData | None:
    """
    A read replica that receives no read traffic.

    Trigger: replica with max connections = 0 over ≥ 14 days (MEDIUM) or
    ≥ 30 days (HIGH), and no purpose=dr tag.
    AWS's own idle logic excludes replicas, so this is presented as a
    policy question: confirm the replica is not a standby.
    """
    c = res.config

    # ---- 1. Guards ----------------------------------------------------
    if not c.get("replica_source"):
        return None                          # not a replica -> R1's job
    if res.status != "available":
        return None
    if str(res.tags.get("purpose", "")).lower() == "dr":
        return None                          # disaster-recovery replica: intentional

    # ---- 2. Data checks ----------------------------------------------
    if (r := missing_data("R6", res, agg, [CONN], min_coverage=0.0)) is not None:
        return r

    conn = agg[CONN]
    days = observed_days(conn)
    conf = confidence_by_days(days, R6_MIN_DAYS, R6_MIN_DAYS, R6_HIGH_DAYS)
    if conf is None:
        return InsufficientData("R6", res.arn, res.id,
                                f"only {days:.1f} days of data (needs {R6_MIN_DAYS})")

    # ---- 3. Trigger ---------------------------------------------------
    if conn.max != 0:
        return None

    # ---- 4. Build the finding -----------------------------------------
    since = conn.days_since_nonzero
    last_conn_text = f"none in the last {days:.0f} days" if since is None else f"{since:.1f} days ago"

    return Finding(
        rule_id="R6",
        arn=res.arn,
        resource_id=res.id,
        title="Idle read replica",
        severity="LOW" if is_ignored(res) else "MEDIUM",
        confidence=conf,
        evidence={
            "Connections on replica (max)": (conn.max, 0),
            "Last connection":              (last_conn_text, "—"),
            "Days of data":                 (round(days, 1), f"≥ {R6_MIN_DAYS} (HIGH ≥ {R6_HIGH_DAYS})"),
            "Source instance":              (c.get("replica_source"), "—"),
            "DR tag (purpose=dr)":          ("absent", "absent"),
            "Multi-AZ":                     (bool(c.get("multi_az")), "—"),
        },
        window_days=round(days),
        provenance="[Convention] replica with no connections for 14 d and no DR tag; "
                   "AWS idle logic (Compute Optimizer) excludes replicas",
        action=("Confirm this replica is not a standby or DR copy. If not needed, delete it "
                "(optionally promote and snapshot first). For DR, consider cross-Region automated "
                "backups instead of a running replica."),
        savings_monthly=_add(_instance_cost(res, prices), _storage_cost(res, prices)),
        pricing_basis=prices.basis,
        constraints=[
            "Read replicas cannot be stopped: the only saving is deletion",
            "Cross-Region data transfer is not included in the savings",
            "Policy question: a replica can be idle on purpose (standby)",
        ],
    )


# ----------------------------------------------------------------------
# R7 — Multi-AZ on non-production
# ----------------------------------------------------------------------

def r7_multi_az_nonprod(res: Resource, agg: Agg, prices) -> Finding | None:
    c = res.config
    if not c.get("multi_az") or is_ignored(res):
        return None
    env = classify_env(res)
    if env != "nonprod":
        return None                          # prod or unknown: no finding (classification must be explicit)

    multi = _add(prices.instance_monthly(c.get("instance_class"), c.get("engine"), True),
                 prices.storage_monthly(c.get("storage_type"), c.get("allocated_storage_gb", 0), True))
    single = _add(prices.instance_monthly(c.get("instance_class"), c.get("engine"), False),
                  prices.storage_monthly(c.get("storage_type"), c.get("allocated_storage_gb", 0), False))
    savings = round(multi - single, 2) if multi is not None and single is not None else None

    return Finding(
        rule_id="R7",
        arn=res.arn,
        resource_id=res.id,
        title="Multi-AZ on a non-production instance",
        severity="MEDIUM",
        confidence="HIGH",                   # configuration only
        evidence={
            "MultiAZ":     (True, False),
            "Environment": (env, "nonprod"),
            "Env source":  (", ".join(f"{k}={v}" for k, v in res.tags.items()) or res.id, "—"),
        },
        window_days=0,
        provenance="[Convention] FinOps: pre-production is the main target for footprint reduction",
        action="Convert to Single-AZ (ModifyDBInstance --no-multi-az; brief interruption) or document the exception.",
        savings_monthly=savings,
        pricing_basis=prices.basis,
        constraints=["Environment is inferred from tags/name: confirm before changing"],
    )

# ----------------------------------------------------------------------
# R10 — Stopped instance still paying for storage  (doc section 7, R10)
# ----------------------------------------------------------------------

R10_WINDOW_DAYS     = 30     # doc: "Period: 30 days (CloudTrail limit 90)"
R10_MAX_RUNNING_SHARE = 0.10 # [Convention] ≤ 10% running ≈ stopped ≥ 27 of 30 days
                             # (RDS auto-restarts after 7 d, so exactly 30 d stopped is impossible)


def r10_stopped_instance(res: Resource, agg: Agg, prices) -> Finding | InsufficientData | None:
    """
    A stopped instance (or one caught in a stop / auto-restart loop) that still
    pays for storage, IOPS and backups.

    Stop duration is estimated from CloudWatch gaps: a stopped instance
    publishes no metrics, so CPU coverage ≈ share of time it was running.
    Once CloudTrail is collected (config "stop_events"), it confirms the
    duration and extends the lookback to 90 days.
    """
    c = res.config

    # ---- 1. Guards ----------------------------------------------------
    if res.status != "stopped":
        return None
    if is_ignored(res):
        return None

    # ---- 2. Data checks ----------------------------------------------
    cpu = agg.get(CPU)
    window = cpu.window_days if cpu else 0
    if window < R10_WINDOW_DAYS:
        return InsufficientData("R10", res.arn, res.id,
                                f"metric window is {window} days (needs {R10_WINDOW_DAYS}); set W = 30")

    if res.created_at is not None:
        age_days = (datetime.now(timezone.utc) - res.created_at).total_seconds() / 86400
        if age_days < R10_WINDOW_DAYS:
            return InsufficientData("R10", res.arn, res.id,
                                    f"created {age_days:.0f} days ago (needs {R10_WINDOW_DAYS})")

    # ---- 3. Measure how long it was stopped ----------------------------
    # No CPU points at all is consistent with "stopped the whole time".
    running_days = observed_days(cpu) if cpu.has_data else 0.0
    stopped_days = window - running_days
    running_share = running_days / window

    conn = agg.get(CONN)
    conn_while_running = conn.max if (conn and conn.has_data) else 0

    # CloudTrail confirmation (filled later by collectors/cloudtrail.py)
    stop_events = c.get("stop_events")          # None = not collected yet

    # ---- 4. Trigger ---------------------------------------------------
    if running_share > R10_MAX_RUNNING_SHARE:
        return None                             # ran regularly: likely a schedule, not abandoned
    if conn_while_running > 0:
        return None                             # someone used it while it was up: intentional

    # ---- 5. Build the finding -----------------------------------------
    stor = _storage_cost(res, prices)

    evidence = {
        "Status":                  ("stopped", "stopped"),
        "Stopped (est.)":          (f"{stopped_days:.1f} of {window} days", f"≥ {window * (1 - R10_MAX_RUNNING_SHARE):.0f} days"),
        "Running share":           (f"{running_share:.0%}", f"≤ {R10_MAX_RUNNING_SHARE:.0%}"),
        "Connections while running": (conn_while_running, 0),
        "Allocated storage":       (f"{c.get('allocated_storage_gb', 0)} GiB {c.get('storage_type')}", "—"),
        "CloudTrail stop events":  ("not collected yet" if stop_events is None else len(stop_events), "—"),
    }

    return Finding(
        rule_id="R10",
        arn=res.arn,
        resource_id=res.id,
        title="Stopped instance still paying for storage",
        severity="MEDIUM",
        confidence="MEDIUM" if stop_events is None else "HIGH",
        evidence=evidence,
        window_days=window,
        provenance="[AWS] stopped instances keep billing storage, provisioned IOPS, backups and public IPv4, "
                   "and restart after 7 days; [Convention] stopped ≥ 90% of 30 days, no connections",
        action=("Take a final snapshot and delete the instance; restore from the snapshot when it is needed. "
                "For periodic use, keep only a snapshot."),
        savings_monthly=stor,
        pricing_basis=prices.basis,
        constraints=[
            "Stop duration estimated from CloudWatch gaps until CloudTrail is collected",
            "The instance restarts automatically every 7 days; each restart bills instance hours",
            "Provisioned IOPS, backup storage and public IPv4 are not included in the savings",
            "Snapshot storage after deletion is billed separately",
        ],
    )

# ----------------------------------------------------------------------
# R8 — Previous-generation or non-Graviton instance class  (doc section 7, R8)
# ----------------------------------------------------------------------

R8_LOW_SAVINGS = 10.0      # $/month below which the finding is LOW severity [Convention]


def r8_newer_generation(res: Resource, agg: Agg, prices) -> Finding | InsufficientData | None:
    """
    A cheaper, newer-generation class of the same kind and size exists
    (e.g. db.m5.large -> db.m6g.large). Configuration + pricing only.
    Needs a PriceList; with the static price table the rule is skipped.
    """
    c = res.config
    if not hasattr(prices, "hardware"):
        return None                          # StaticPrices: no class catalogue
    if res.status != "available" or is_ignored(res):
        return None

    conn = agg.get(CONN)
    if conn and conn.has_data and conn.max == 0:
        return None                          # idle: R1 / R6 recommend deleting it instead

    cls, engine = c.get("instance_class"), c.get("engine")
    multi, lic = bool(c.get("multi_az")), c.get("license_model")

    cur = spec(cls, prices, engine)
    if cur is None:
        return InsufficientData("R8", res.arn, res.id, f"{cls} not found in the Price List for {engine}")
    cur_price = prices.instance_monthly(cls, engine, multi, lic)
    if cur_price is None:
        return InsufficientData("R8", res.arn, res.id, f"no price for {cls} / {engine}")

    priced = [(prices.instance_monthly(x, engine, multi, lic), x) for x in newer_equivalents(cls, prices, engine)]
    priced = [(p_, x) for p_, x in priced if p_ is not None and p_ < cur_price]
    if not priced:
        return None
    new_price, target = min(priced)
    tgt = spec(target, prices, engine)
    savings = round(cur_price - new_price, 2)
    to_graviton = tgt.graviton and not cur.graviton

    return Finding(
        rule_id="R8",
        arn=res.arn,
        resource_id=res.id,
        title="Cheaper newer-generation class" + (" (Graviton)" if to_graviton else ""),
        severity="MEDIUM" if savings >= R8_LOW_SAVINGS else "LOW",
        confidence="MEDIUM",                 # engine-version support not checked yet
        evidence={
            "Current class":  (f"{cls} ({cur.vcpu} vCPU, {cur.memory_gib:g} GiB)", "—"),
            "Target class":   (f"{target} ({tgt.vcpu} vCPU, {tgt.memory_gib:g} GiB)", "same size, newer gen"),
            "Current price":  (f"${cur_price:.2f}/month", "—"),
            "Target price":   (f"${new_price:.2f}/month", "< current"),
            "Graviton (ARM)": (f"{cur.graviton} -> {tgt.graviton}", "—"),
            "Multi-AZ":       (multi, "—"),
        },
        window_days=0,
        provenance="[AWS] Compute Optimizer recommends newer-generation classes; Graviton offers better "
                   "price-performance; [Convention] fire when a same-size newer class is cheaper",
        action=(f"Modify the instance class to {target} (reboot; use the maintenance window). "
                "If R2 also fires, apply R2's smaller target instead, so the change is done once."),
        savings_monthly=savings,
        pricing_basis=prices.basis,
        constraints=[
            f"Check that {engine} {c.get('engine_version') or '(this version)'} supports {target} "
            "(rds:DescribeOrderableDBInstanceOptions) before changing",
            *(["Graviton is ARM: test the application on the new class first"] if to_graviton else []),
            "Reserved instances bought for the current class do not cover the new family",
        ],
    )


# ----------------------------------------------------------------------
# R2 — Over-provisioned DB instance  (doc section 7, R2)
# ----------------------------------------------------------------------

R2_MIN_DAYS, R2_DEFAULT_DAYS, R2_HIGH_DAYS = 14, 28, 93
R2_CPU_P99_MAX      = 40.0            # %  [AWS] Well-Architected: max CPU and memory < 40% over 4 weeks
R2_MEM_USED_MAX     = 40.0            # %  of RAM, same source
R2_HEADROOM         = 80.0            # %  projected on the candidate class [Convention]
R2_SWAP_MAX_BYTES   = 256 * 1024**2   # guard: sustained swap above this = memory pressure [Convention]
R2_LATENCY_MAX_S    = 0.020           # guard: read/write latency p99 above 20 ms [Convention]
R2_QUEUE_MAX        = 10.0            # guard: disk queue depth p99 [Convention]
R2_CREDIT_MIN_SHARE = 0.10            # guard: db.t* credit balance below 10% of max [Convention]

MEM_FREE  = "FreeableMemory:Minimum"
SWAP      = "SwapUsage:Maximum"
R_LAT     = "ReadLatency:Maximum"
W_LAT     = "WriteLatency:Maximum"
QUEUE     = "DiskQueueDepth:Maximum"
CREDITS   = "CPUCreditBalance:Minimum"
DBLOAD    = "DBLoad:Maximum"
GiB       = 1024 ** 3


def r2_overprovisioned(res: Resource, agg: Agg, prices) -> Finding | InsufficientData | None:
    """
    The instance class is larger than the workload needs.

    Trigger: CPU p99 <= 40% AND memory used p99 <= 40% of RAM, AND a class one
    size smaller (or its newer-generation equivalent) keeps projected CPU and
    memory <= 80%. Guards (any one suppresses): swap pressure, high latency,
    deep disk queue, low CPU credits, DBLoad above vCPU count.
    Network / EBS bandwidth are not projected yet (not in the Price List data).
    """
    c = res.config
    if not hasattr(prices, "hardware"):
        return None                          # needs the class catalogue
    if res.status != "available" or is_ignored(res):
        return None

    if (r := missing_data("R2", res, agg, [CPU, MEM_FREE], min_coverage=0.0)) is not None:
        return r
    cpu, mem = agg[CPU], agg[MEM_FREE]
    days = min(observed_days(cpu), observed_days(mem))
    conf = confidence_by_days(days, R2_MIN_DAYS, R2_DEFAULT_DAYS, R2_HIGH_DAYS)
    if conf is None:
        return InsufficientData("R2", res.arn, res.id, f"only {days:.1f} days of data (needs {R2_MIN_DAYS})")

    conn = agg.get(CONN)
    if conn and conn.has_data and conn.max == 0:
        return None                          # idle: R1 / R6 own it (delete beats rightsize)

    cls, engine = c.get("instance_class"), c.get("engine")
    multi, lic = bool(c.get("multi_az")), c.get("license_model")
    cur = spec(cls, prices, engine)
    if cur is None or not cur.memory_gib:
        return InsufficientData("R2", res.arn, res.id, f"{cls} not found in the Price List for {engine}")

    # ---- usage on the current class ----
    cpu_p99 = cpu.p99
    mem_used_gib = max(0.0, cur.memory_gib - mem.p1 / GiB)      # worst 1% of free memory
    mem_used_pct = 100 * mem_used_gib / cur.memory_gib
    if not (cpu_p99 <= R2_CPU_P99_MAX and mem_used_pct <= R2_MEM_USED_MAX):
        return None

    # ---- guards (OR): any under-provisioned signal blocks downsizing ----
    guards = []
    if (sw := agg.get(SWAP)) and sw.has_data and sw.p95 > R2_SWAP_MAX_BYTES:
        guards.append(f"swap p95 {sw.p95 / 1024**2:.0f} MiB")
    for key, name in ((R_LAT, "read"), (W_LAT, "write")):
        if (lat := agg.get(key)) and lat.has_data and lat.p99 > R2_LATENCY_MAX_S:
            guards.append(f"{name} latency p99 {lat.p99 * 1000:.0f} ms")
    if (q := agg.get(QUEUE)) and q.has_data and q.p99 > R2_QUEUE_MAX:
        guards.append(f"disk queue p99 {q.p99:.1f}")
    if cur.burstable and (cr := agg.get(CREDITS)) and cr.has_data:
        cap = burstable_max_credits(cls)
        if cap and cr.min < R2_CREDIT_MIN_SHARE * cap:
            guards.append(f"CPU credits fell to {cr.min:.0f} of {cap}")
    if (ld := agg.get(DBLOAD)) and ld.has_data and ld.p99 > cur.vcpu:
        guards.append(f"DBLoad p99 {ld.p99:.1f} > {cur.vcpu} vCPU")
    if guards:
        return None                          # doc 12: no downsizing with any under-provisioned signal

    # ---- candidates: one size smaller (conservative), plus its newer-gen equivalents ----
    one_down = smaller(cls, prices, 1, engine)
    if one_down is None:
        return None                          # already the smallest size of this family
    cur_price = prices.instance_monthly(cls, engine, multi, lic)
    if cur_price is None:
        return InsufficientData("R2", res.arn, res.id, f"no price for {cls} / {engine}")

    options = []
    for cand in [one_down] + newer_equivalents(one_down, prices, engine):
        cs = spec(cand, prices, engine)
        price = prices.instance_monthly(cand, engine, multi, lic)
        if cs is None or price is None or not cs.memory_gib or price >= cur_price:
            continue
        cpu_c = cpu_p99 * cur.vcpu / cs.vcpu
        mem_c = 100 * mem_used_gib / cs.memory_gib
        if cpu_c <= R2_HEADROOM and mem_c <= R2_HEADROOM:
            options.append((price, cand, cs, cpu_c, mem_c))
    if not options:
        return None
    price, target, tgt, cpu_c, mem_c = min(options, key=lambda o: o[0])
    savings = round(cur_price - price, 2)

    return Finding(
        rule_id="R2",
        arn=res.arn,
        resource_id=res.id,
        title="Over-provisioned DB instance",
        severity="MEDIUM",
        confidence=conf,
        evidence={
            "Current class":         (f"{cls} ({cur.vcpu} vCPU, {cur.memory_gib:g} GiB)", "—"),
            "CPU p99 (%)":           (round(cpu_p99, 1), f"<= {R2_CPU_P99_MAX:g}"),
            "Memory used p99":       (f"{mem_used_gib:.2f} GiB ({mem_used_pct:.0f}%)", f"<= {R2_MEM_USED_MAX:g}% of RAM"),
            "Target class":          (f"{target} ({tgt.vcpu} vCPU, {tgt.memory_gib:g} GiB)", "one size smaller"),
            "Projected CPU on target": (f"{cpu_c:.0f}%", f"<= {R2_HEADROOM:g}%"),
            "Projected memory on target": (f"{mem_c:.0f}%", f"<= {R2_HEADROOM:g}%"),
            "Guards":                ("none (swap, latency, queue, credits, DBLoad)", "none"),
            "Days of data":          (round(days, 1), f">= {R2_MIN_DAYS} (MEDIUM >= {R2_DEFAULT_DAYS}, HIGH >= {R2_HIGH_DAYS})"),
            "Price":                 (f"${cur_price:.2f} -> ${price:.2f}/month", "—"),
        },
        window_days=round(days),
        provenance="[AWS] Well-Architected COST06-BP03 (max CPU and memory < 40% over 4 weeks), "
                   "Compute Optimizer method (5-min maxima); [Convention] 80% headroom on the target",
        action=(f"Modify the instance class to {target} during the maintenance window (reboot), "
                "one size step at a time, then re-check after 14 days."
                + ("" if c.get("performance_insights") else
                   " Enable Performance Insights (free 7-day tier) first for better memory signals.")),
        savings_monthly=savings,
        pricing_basis=prices.basis,
        constraints=[
            "Network and EBS bandwidth of the target are not checked yet",
            "Usage trend and recent configuration changes (CloudTrail) are not checked yet",
            "Reserved instances for the current class may cover it until they expire",
            *(["Graviton is ARM: test the application on the new class first"] if tgt.graviton and not cur.graviton else []),
        ],
    )


# ----------------------------------------------------------------------
# registry
# ----------------------------------------------------------------------

RDS_RULES = [r1_idle_instance, r2_overprovisioned, r6_idle_replica,
             r7_multi_az_nonprod, r8_newer_generation, r10_stopped_instance]


def evaluate(res: Resource, agg: Agg, prices) -> list[Finding | InsufficientData]:
    """Run every RDS rule on one instance; drop the None results."""
    if res.resource_type != "instance":
        return []
    results = [rule(res, agg, prices) for rule in RDS_RULES]
    return [r for r in results if r is not None]