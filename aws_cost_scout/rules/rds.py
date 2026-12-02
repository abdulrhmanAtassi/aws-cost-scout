"""
rules/rds.py
------------
Amazon RDS rules from the Data Foundations and Rule Catalog, section 7.
Each rule: rule(resource, agg, prices) -> None | InsufficientData | Finding
  - resource : Resource (resource_type "instance")
  - agg      : {"Metric:Statistic": MetricAggregate} for this resource
  - prices   : object with instance_monthly() / storage_monthly() and .basis

Implemented: R1–R11 (R12 runs account-wide in engine/commitments.py).
"""

from __future__ import annotations

from datetime import datetime, timezone

from aws_cost_scout.models import Resource, MetricAggregate, Finding, InsufficientData
from aws_cost_scout.pricing.class_specs import (
    spec, smaller, larger, newer_equivalents, burstable_max_credits,
    burstable_baseline_pct, kind_and_generation,
)
from aws_cost_scout.rules.common import (
    DAYS_TOLERANCE, missing_data, classify_env, is_ignored, observed_days, confidence_by_days,
)

Agg = dict[str, MetricAggregate]

CONN  = "DatabaseConnections:Maximum"
CPU   = "CPUUtilization:Maximum"
IOPS  = "ReadIOPS+WriteIOPS:Average"
HOURS = 730                # hours per month (AWS pricing convention)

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


def _es_vcpu(cls: str, prices, engine: str) -> int | None:
    """vCPU count for Extended Support billing: Price List hardware first, then the class name."""
    from aws_cost_scout.pricing.engine_support import vcpu_from_class
    if hasattr(prices, "hardware"):
        from aws_cost_scout.pricing.class_specs import spec
        sp = spec(cls, prices, engine)
        if sp is not None and sp.vcpu:
            return sp.vcpu
    return vcpu_from_class(cls)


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
    """A Multi-AZ standby paid for on a dev / test / staging instance."""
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

    if cur.burstable and (cr := agg.get(CREDITS)) and cr.has_data:
        cap = burstable_max_credits(cls)
        if cap and cr.min < 0.10 * cap:
            return None                      # out of credits: R3 says upsize, not swap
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
# R3 — Burstable-class fit: guard and opportunity  (doc section 7, R3)
# ----------------------------------------------------------------------

R3_MIN_DAYS, R3_HIGH_DAYS = 14, 30
R3_CREDIT_LOW_SHARE = 0.10        # credit balance below 10% of the class maximum [Convention]
R3_CPU_P99_MAX      = 20.0        # non-burstable with CPU p99 < 20% -> burstable candidate [Convention]
R3_HEADROOM         = 80.0        # projected CPU p99 / memory on the burstable target [Convention]


def r3_burstable_fit(res: Resource, agg: Agg, prices) -> Finding | InsufficientData | None:
    """
    Two cases (doc R3):
      A. db.t* instance that runs out of CPU credits -> under-provisioned:
         suggest one size up (never downsize; R2 is suppressed by its credit guard).
      B. Non-burstable instance in dev/test with CPU p99 < 20% -> a db.t* class
         can carry it if projected CPU stays under the class baseline and memory fits.
    """
    c = res.config
    if not hasattr(prices, "hardware"):
        return None
    if res.status != "available" or is_ignored(res):
        return None
    if (r := missing_data("R3", res, agg, [CPU], min_coverage=0.0)) is not None:
        return r
    cpu = agg[CPU]
    days = observed_days(cpu)
    conf = confidence_by_days(days, R3_MIN_DAYS, R3_MIN_DAYS, R3_HIGH_DAYS)
    if conf is None:
        return InsufficientData("R3", res.arn, res.id, f"only {days:.1f} days of data (needs {R3_MIN_DAYS})")

    cls, engine = c.get("instance_class"), c.get("engine")
    multi, lic = bool(c.get("multi_az")), c.get("license_model")
    cur = spec(cls, prices, engine)
    if cur is None:
        return InsufficientData("R3", res.arn, res.id, f"{cls} not found in the Price List for {engine}")
    cur_price = prices.instance_monthly(cls, engine, multi, lic)

    # ---------------- Case A: burstable instance starving for credits ----------------
    if cur.burstable:
        cr = agg.get(CREDITS)
        cap = burstable_max_credits(cls)
        if not (cr and cr.has_data and cap):
            return None
        if cr.min >= R3_CREDIT_LOW_SHARE * cap:
            return None                      # credits never ran low: fits its class
        bigger = larger(cls, prices, 1, engine)
        big_price = prices.instance_monthly(bigger, engine, multi, lic) if bigger else None
        extra = round(big_price - cur_price, 2) if (big_price is not None and cur_price is not None) else None
        baseline = burstable_baseline_pct(cls)
        return Finding(
            rule_id="R3",
            arn=res.arn,
            resource_id=res.id,
            title="Out of CPU credits (under-sized)",
            severity="MEDIUM",
            confidence=conf,
            evidence={
                "Class":                 (f"{cls} ({cur.vcpu} vCPU, {cur.memory_gib:g} GiB)", "—"),
                "CPU credit balance (min)": (round(cr.min, 1), f">= {R3_CREDIT_LOW_SHARE * cap:.0f} (10% of {cap})"),
                "CPU p99 (%)":           (round(cpu.p99, 1), f"baseline {baseline}%" if baseline else "—"),
                "Suggested class":       (bigger or "next size not offered: consider a db.m* class", "one size up"),
                "Days of data":          (round(days, 1), f">= {R3_MIN_DAYS}"),
            },
            window_days=round(days),
            provenance="[AWS] credit metrics are published every 5 min; [Convention] balance < 10% of max "
                       "for any interval = under-provisioned (doc R3)",
            action=(f"Do not downsize. Move to {bigger} (or a non-burstable db.m* class if CPU stays above "
                    "the baseline most of the day)." if bigger else
                    "Do not downsize. Move to a non-burstable db.m* class."),
            savings_monthly=None,            # performance fix, not a saving
            pricing_basis=prices.basis,
            constraints=[
                *([f"Upsizing adds about ${extra:.2f}/month"] if extra is not None else []),
                "RDS db.t3/db.t4g run in Unlimited mode by default: running out of credits is billed "
                "as surplus credits (check the CPUSurplusCreditsCharged metric)",
                "R2 (downsizing) is suppressed for this instance by its CPU-credit guard",
            ],
        )

    # ---------------- Case B: non-burstable, low steady CPU, non-prod ----------------
    if classify_env(res) != "nonprod":
        return None                          # doc: only dev/test instances
    if cpu.p99 >= R3_CPU_P99_MAX or cur_price is None:
        return None
    conn = agg.get(CONN)
    if conn and conn.has_data and conn.max == 0:
        return None                          # idle: R1 owns it
    mem = agg.get(MEM_FREE)
    if not (mem and mem.has_data and cur.memory_gib):
        return None
    mem_used_gib = max(0.0, cur.memory_gib - mem.p1 / GiB)

    options = []
    for cand in prices.offered_classes(engine):
        cs = spec(cand, prices, engine)
        kg = kind_and_generation(cs.family) if cs else None
        if not cs or not cs.burstable or not kg or kg[1] < 3:   # current burstable families only (t3, t4g)
            continue
        price = prices.instance_monthly(cand, engine, multi, lic)
        base = burstable_baseline_pct(cand)
        if price is None or base is None or price >= cur_price or not cs.memory_gib:
            continue
        cpu_mean_c = cpu.mean * cur.vcpu / cs.vcpu          # sustained load vs the class baseline
        cpu_p99_c  = cpu.p99 * cur.vcpu / cs.vcpu
        mem_c      = 100 * mem_used_gib / cs.memory_gib
        if cpu_mean_c <= base and cpu_p99_c <= R3_HEADROOM and mem_c <= R3_HEADROOM:
            options.append((price, cand, cs, cpu_mean_c, cpu_p99_c, mem_c, base))
    if not options:
        return None
    price, target, tgt, cpu_mean_c, cpu_p99_c, mem_c, base = min(options, key=lambda o: o[0])

    return Finding(
        rule_id="R3",
        arn=res.arn,
        resource_id=res.id,
        title="Burstable candidate (low steady CPU)",
        severity="MEDIUM",
        confidence=conf,
        evidence={
            "Current class":            (f"{cls} ({cur.vcpu} vCPU, {cur.memory_gib:g} GiB)", "—"),
            "Environment":              (classify_env(res), "nonprod"),
            "CPU p99 (%)":              (round(cpu.p99, 1), f"< {R3_CPU_P99_MAX:g}"),
            "Memory used p99":          (f"{mem_used_gib:.2f} GiB", "—"),
            "Target class":             (f"{target} ({tgt.vcpu} vCPU, {tgt.memory_gib:g} GiB)", "burstable"),
            "Projected CPU mean":       (f"{cpu_mean_c:.0f}%", f"<= baseline {base:g}%"),
            "Projected CPU p99 / memory": (f"{cpu_p99_c:.0f}% / {mem_c:.0f}%", f"<= {R3_HEADROOM:g}%"),
            "Price":                    (f"${cur_price:.2f} -> ${price:.2f}/month", "—"),
        },
        window_days=round(days),
        provenance="[Convention] doc R3: non-burstable class with CPU p99 < 20% and a dev/test tag; "
                   "target must sustain the mean load under its baseline",
        action=(f"Move to {target} during the maintenance window (reboot). Watch CPUCreditBalance for "
                "two weeks after the change."),
        savings_monthly=round(cur_price - price, 2),
        pricing_basis=prices.basis,
        constraints=[
            "Burstable classes in Unlimited mode bill surplus credits if load grows",
            "Environment is inferred from tags/name: confirm it is not production",
            *(["Graviton is ARM: test the application on the new class first"] if tgt.graviton and not cur.graviton else []),
        ],
    )


# ----------------------------------------------------------------------
# R4 — Over-allocated storage  (doc section 7, R4)
# ----------------------------------------------------------------------

R4_MIN_DAYS, R4_DEFAULT_DAYS, R4_TREND_DAYS = 14, 28, 180   # trend needs 180+ d (doc); we fetch 30
R4_USED_MAX_PCT     = 20.0     # used < 20% of allocation  [Convention] Cloud Custodian example
R4_PROJECTED_MAX    = 50.0     # projected use in 12 months < 50% of allocation [Convention]
R4_HEADROOM         = 0.70     # target = projected use / 0.7 (30% headroom) [Convention]
R4_MIN_TARGET_GIB   = 20       # RDS minimum for gp2/gp3
R4_LOW_SAVINGS      = 20.0     # $/month below which severity is LOW [Convention]
GP3_BIG_VOLUME_GIB  = 400      # gp3 baseline 12,000 IOPS at >= 400 GiB (MySQL, PostgreSQL, MariaDB, Db2)

FREE_STORAGE = "FreeStorageSpace:Minimum"
IOPS_MAX     = "ReadIOPS+WriteIOPS:Maximum"


def r4_overallocated_storage(res: Resource, agg: Agg, prices) -> Finding | InsufficientData | None:
    """
    Much more storage allocated than used. RDS storage can only be increased,
    so the fix is migrating to a smaller volume on a new instance.
    """
    c = res.config
    if res.status != "available" or is_ignored(res):
        return None
    stype = c.get("storage_type")
    engine = (c.get("engine") or "").lower()
    alloc = float(c.get("allocated_storage_gb") or 0)
    if alloc <= R4_MIN_TARGET_GIB:
        return None
    # Guards that depend only on configuration (doc R4)
    if stype in ("io1", "io2"):
        return None                          # IOPS-to-GiB ratio drives the size
    if engine.startswith(("sqlserver", "oracle")):
        return None                          # size follows licence / tempdb needs

    if (r := missing_data("R4", res, agg, [FREE_STORAGE], min_coverage=0.0)) is not None:
        return r
    free = agg[FREE_STORAGE]
    days = observed_days(free)
    conf = confidence_by_days(days, R4_MIN_DAYS, R4_DEFAULT_DAYS, R4_TREND_DAYS)
    if conf is None:
        return InsufficientData("R4", res.arn, res.id, f"only {days:.1f} days of data (needs {R4_MIN_DAYS})")

    conn = agg.get(CONN)
    if conn and conn.has_data and conn.max == 0:
        return None                          # idle: R1 / R6 recommend deleting the whole instance

    used_gib = max(0.0, alloc - free.min / GiB)              # worst moment = least free space
    used_pct = 100 * used_gib / alloc
    growth_gib_month = max(0.0, -(free.slope_per_day or 0.0) * 30 / GiB)   # free space shrinking = growth
    used_12m = used_gib + 12 * growth_gib_month
    projected_pct = 100 * used_12m / alloc
    if not (used_pct < R4_USED_MAX_PCT and projected_pct < R4_PROJECTED_MAX):
        return None

    target = max(R4_MIN_TARGET_GIB, int(-(-used_12m // R4_HEADROOM)))   # ceil(used_12m / 0.7)
    if target >= alloc:
        return None

    # IOPS guards: shrinking must not cut the volume's baseline IOPS below what is used
    iops = agg.get(IOPS_MAX)
    need = iops.p99 if (iops and iops.has_data) else None
    if need is not None:
        if stype == "gp2" and need > 0.8 * max(100, 3 * target):
            return None                      # gp2 size was chosen for its 3 IOPS/GiB
        if (stype == "gp3" and alloc >= GP3_BIG_VOLUME_GIB and target < GP3_BIG_VOLUME_GIB
                and need > 0.8 * 3000):
            return None                      # would drop from 12,000 to 3,000 baseline IOPS

    multi = bool(c.get("multi_az"))
    savings = prices.storage_monthly(stype, alloc - target, multi)

    return Finding(
        rule_id="R4",
        arn=res.arn,
        resource_id=res.id,
        title="Over-allocated storage",
        severity="MEDIUM" if (savings or 0) >= R4_LOW_SAVINGS else "LOW",
        confidence=conf,
        evidence={
            "Allocated":               (f"{alloc:g} GiB {stype}", "—"),
            "Used (peak)":             (f"{used_gib:.1f} GiB ({used_pct:.0f}%)", f"< {R4_USED_MAX_PCT:g}%"),
            "Growth":                  (f"{growth_gib_month:.2f} GiB/month", "from the last 30 days"),
            "Projected use in 12 months": (f"{used_12m:.1f} GiB ({projected_pct:.0f}%)", f"< {R4_PROJECTED_MAX:g}%"),
            "Target size":             (f"{target} GiB", "projected / 0.7, min 20"),
            "IOPS p99 (peak)":         (round(need, 1) if need is not None else "no data",
                                        f"<= 80% of target baseline ({max(100, 3 * target) if stype == 'gp2' else 3000})"),
            "Days of data":            (round(days, 1), f">= {R4_MIN_DAYS} (trend wants {R4_TREND_DAYS})"),
        },
        window_days=round(days),
        provenance="[Convention] Cloud Custodian (< 20% used); [AWS] modify can only increase storage, "
                   "Blue/Green Deployments support storage shrink (Nov 2024); target with 30% headroom (doc R4)",
        action=(f"RDS cannot shrink storage with a normal modify. Use an RDS Blue/Green Deployment with "
                f"{target} GiB gp3 storage on the green instance, then switch over "
                "(supported for PostgreSQL 12+, MySQL 5.7+, MariaDB 10.4+). Otherwise create a new instance "
                f"with {target} GiB and move the data with dump/restore or AWS DMS. A snapshot restore "
                "cannot be smaller than the original allocation."
                + (f" Keep storage autoscaling on (max {c.get('max_allocated_storage_gb')} GiB)."
                   if c.get("max_allocated_storage_gb") else "")),
        savings_monthly=savings,
        pricing_basis=prices.basis,
        constraints=[
            "Blue/Green switchover still drops writes briefly; plan a window",
            "Blue/Green shrink may fail with storage autoscaling on: disable it during the deployment",
            "Growth is estimated from 30 days only; the doc recommends 180+ days for the trend",
            "Provisioned IOPS / throughput extras are not included in the savings",
        ],
    )


# ----------------------------------------------------------------------
# R5 — Storage type and provisioned IOPS / throughput mismatch  (doc section 7, R5)
# ----------------------------------------------------------------------

R5_MIN_DAYS, R5_HIGH_DAYS = 14, 28
R5_FACTOR        = 0.8       # usage must stay under 80% of the gp3 baseline [Convention]
R5_TARGET_MARGIN = 1.25      # extra gp3 IOPS/throughput set to p99 x 1.25 (doc R5 action)
R5_BALANCE_MIN   = 20.0      # guard: credit balances below 20% = credit-starved volume (doc R5)
R5_GP3_BIG_ENGINES = ("mysql", "postgres", "mariadb", "db2")

TPUT_MAX = "ReadThroughput+WriteThroughput:Maximum"
BALANCES = ("BurstBalance:Minimum", "EBSIOBalance%:Minimum", "EBSByteBalance%:Minimum")
MiB = 1024 ** 2


def _gp3_baseline(engine: str, gib: float) -> tuple[int, int]:
    """gp3 baseline (IOPS, MiB/s) for RDS: 12,000 / 500 at >= 400 GiB for MySQL, PostgreSQL,
    MariaDB and Db2; otherwise 3,000 / 125 (doc R5, RDS storage docs)."""
    if gib >= GP3_BIG_VOLUME_GIB and (engine or "").lower().startswith(R5_GP3_BIG_ENGINES):
        return 12000, 500
    return 3000, 125


def r5_storage_type_mismatch(res: Resource, agg: Agg, prices) -> Finding | InsufficientData | None:
    """
    Paying for storage performance the workload does not use:
      A. io1 / io2 whose peak IOPS and throughput fit inside the gp3 baseline -> gp3
      B. gp3 with extra IOPS / throughput above the baseline that is not used -> remove extras
      C. gp2 -> gp3 when gp3 is cheaper per GB in the region (no credit pressure)
    """
    c = res.config
    if res.status != "available" or is_ignored(res):
        return None
    stype = c.get("storage_type")
    if stype not in ("io1", "io2", "gp3", "gp2"):
        return None
    if (r := missing_data("R5", res, agg, [IOPS_MAX, TPUT_MAX], min_coverage=0.0)) is not None:
        return r
    iops, tput = agg[IOPS_MAX], agg[TPUT_MAX]
    days = min(observed_days(iops), observed_days(tput))
    conf = confidence_by_days(days, R5_MIN_DAYS, R5_MIN_DAYS, R5_HIGH_DAYS)
    if conf is None:
        return InsufficientData("R5", res.arn, res.id, f"only {days:.1f} days of data (needs {R5_MIN_DAYS})")
    conn = agg.get(CONN)
    if conn and conn.has_data and conn.max == 0:
        return None                          # idle: R1 / R6 recommend deleting it

    # ---- guards: credit-starved volume or disk under pressure ----
    for key in BALANCES:
        if (b := agg.get(key)) and b.has_data and b.min < R5_BALANCE_MIN:
            return None
    for key in (R_LAT, W_LAT):
        if (lat := agg.get(key)) and lat.has_data and lat.p99 > R2_LATENCY_MAX_S:
            return None
    if (q := agg.get(QUEUE)) and q.has_data and q.p99 > R2_QUEUE_MAX:
        return None

    engine = c.get("engine") or ""
    gib = float(c.get("allocated_storage_gb") or 0)
    multi = bool(c.get("multi_az"))
    cur_iops = float(c.get("iops") or 0)
    cur_tput = float(c.get("storage_throughput") or 0)
    base_iops, base_tput = _gp3_baseline(engine, gib)
    iops_p99, iops_max = iops.p99, iops.max
    tput_p99 = tput.p99 / MiB

    def extra_needed(p99: float, base: float) -> float:
        need = p99 * R5_TARGET_MARGIN
        return max(0.0, need - base)

    case = None
    if stype in ("io1", "io2"):
        if iops_max <= R5_FACTOR * base_iops and tput_p99 <= R5_FACTOR * base_tput:
            case = "A"
            tgt_iops_extra, tgt_tput_extra = 0.0, 0.0
            cur_cost = _add(prices.storage_monthly(stype, gib, multi),
                            prices.iops_monthly(stype, cur_iops, multi))
            new_cost = prices.storage_monthly("gp3", gib, multi)
            title, target_desc = f"{stype} storage fits gp3", f"gp3, {gib:g} GiB at baseline ({base_iops:,} IOPS, {base_tput} MiB/s)"
    elif stype == "gp3":
        extra_iops = max(0.0, cur_iops - base_iops)
        extra_tput = max(0.0, cur_tput - base_tput)
        if (extra_iops or extra_tput) and iops_p99 <= R5_FACTOR * max(cur_iops, base_iops):
            tgt_iops_extra = min(extra_iops, extra_needed(iops_p99, base_iops))
            tgt_tput_extra = min(extra_tput, extra_needed(tput_p99, base_tput))
            if tgt_iops_extra < extra_iops or tgt_tput_extra < extra_tput:
                case = "B"
                cur_cost = _add(prices.iops_monthly("gp3", extra_iops, multi),
                                prices.throughput_monthly(extra_tput, multi))
                new_cost = _add(prices.iops_monthly("gp3", tgt_iops_extra, multi),
                                prices.throughput_monthly(tgt_tput_extra, multi)) or 0.0
                title = "Unused gp3 IOPS / throughput"
                target_desc = (f"gp3 {base_iops + tgt_iops_extra:,.0f} IOPS, "
                               f"{base_tput + tgt_tput_extra:,.0f} MiB/s")
    elif stype == "gp2":
        cur_cost = prices.storage_monthly("gp2", gib, multi)
        new_cost = prices.storage_monthly("gp3", gib, multi)
        if cur_cost is not None and new_cost is not None and new_cost < cur_cost:
            case = "C"
            tgt_iops_extra, tgt_tput_extra = 0.0, 0.0
            title, target_desc = "gp2 storage: gp3 is cheaper", f"gp3, {gib:g} GiB at baseline"
    if case is None or cur_cost is None or new_cost is None:
        return None
    savings = round(cur_cost - new_cost, 2)
    if savings <= 0:
        return None

    evidence = {
        "Current storage":       (f"{gib:g} GiB {stype}" + (f", {cur_iops:,.0f} IOPS" if cur_iops else "")
                                  + (f", {cur_tput:,.0f} MiB/s" if cur_tput else ""), "—"),
        "IOPS p99 / max":        (f"{iops_p99:,.0f} / {iops_max:,.0f}", f"<= {R5_FACTOR * base_iops:,.0f} (80% of gp3 baseline)"),
        "Throughput p99":        (f"{tput_p99:,.1f} MiB/s", f"<= {R5_FACTOR * base_tput:,.0f} MiB/s"),
        "gp3 baseline":          (f"{base_iops:,} IOPS, {base_tput} MiB/s", f"{'>= 400 GiB' if base_iops == 12000 else '< 400 GiB or other engine'}"),
        "Target":                (target_desc, "—"),
        "Credit balances / latency": ("no pressure", "no guard triggered"),
        "Cost":                  (f"${cur_cost:.2f} -> ${new_cost:.2f}/month", "—"),
        "Days of data":          (round(days, 1), f">= {R5_MIN_DAYS} (HIGH >= {R5_HIGH_DAYS})"),
    }
    constraints = [
        "At most four storage modifications per 24 hours; storage optimization can take several hours",
        "IOPS/throughput changes on gp3 need no downtime",
    ]
    if getattr(prices, "used_static_fallback", False):
        constraints.append("IOPS / throughput prices from the static table: refresh the price fixture")

    return Finding(
        rule_id="R5",
        arn=res.arn,
        resource_id=res.id,
        title=title,
        severity="MEDIUM" if savings >= R4_LOW_SAVINGS else "LOW",
        confidence=conf,
        evidence=evidence,
        window_days=round(days),
        provenance="[AWS] RDS storage baselines (gp3 3,000 IOPS / 125 MiB/s, 12,000 / 500 at >= 400 GiB); "
                   "Compute Optimizer 'IOPS over-provisioned'; [Convention] 80% factor (doc R5)",
        action=(f"ModifyDBInstance --storage-type gp3" + (f" --iops {base_iops + tgt_iops_extra:.0f}"
                if case == "B" else "") + (f" --storage-throughput {base_tput + tgt_tput_extra:.0f}" if case == "B" else "")
                + ". Apply in a low-traffic window and watch latency afterwards."),
        savings_monthly=savings,
        pricing_basis=prices.basis,
        constraints=constraints,
    )


# ----------------------------------------------------------------------
# R9 — RDS Extended Support charges  (doc section 7, R9)
# ----------------------------------------------------------------------

def r9_extended_support(res: Resource, agg: Agg, prices) -> Finding | None:
    """
    The engine major version is past (or within 90 days of) the RDS end of
    standard support, so RDS Extended Support is billed per vCPU-hour
    (x2 for Multi-AZ: the standby is charged too).
    """
    from aws_cost_scout.pricing.engine_support import status, UPGRADE_TO, DISABLED, WARN_DAYS, today
    c = res.config
    if res.status != "available" or is_ignored(res):
        return None                          # stopped: no instance-hours, no Extended Support
    engine, version = c.get("engine"), c.get("engine_version")
    st = status(engine, version)
    if st.state in ("standard", "unknown"):
        return None

    cls = c.get("instance_class")
    vcpu = _es_vcpu(cls, prices, engine)
    multi = 2 if c.get("multi_az") else 1
    disabled = c.get("engine_lifecycle_support") == DISABLED
    target = UPGRADE_TO.get(engine, "a supported major version")

    def monthly(rate_key):
        rate = prices.extended_support_hourly(engine, rate_key)
        return round(rate * vcpu * multi * HOURS, 2) if (rate is not None and vcpu) else None

    evidence = {
        "Engine":                 (f"{engine} {version} (major {st.major})", "—"),
        "End of standard support": (st.end_standard.isoformat(), f"warn {WARN_DAYS} days before"),
        "End of Extended Support": (st.end_extended.isoformat(), "forced upgrade after"),
        "Billed vCPUs":           (f"{vcpu} x {multi} ({'Multi-AZ' if multi == 2 else 'Single-AZ'})", "—"),
    }
    constraints = [
        "A major-version upgrade needs application testing; use RDS Blue/Green Deployments to cut over",
        "Extended Support dates come from the AWS release calendars (pricing/engine_support.py)",
    ]

    if disabled:
        title, sev, savings = "Extended Support disabled: automatic major-version upgrade", "MEDIUM", None
        evidence["Lifecycle support"] = (c.get("engine_lifecycle_support"), "—")
        action = (f"RDS will upgrade this instance to a supported version at/after {st.end_standard}. "
                  f"Upgrade to {target} yourself first, in a tested window.")
    elif st.state == "upcoming":
        future = monthly("yr1-2")
        title = f"Extended Support starts in {st.days_left} days"
        sev, savings = "MEDIUM", None        # nothing is billed yet: a warning, not a saving
        evidence["Cost if not upgraded"] = (f"${future:,.2f}/month from {st.end_standard}" if future else "unknown", "$0")
        action = f"Upgrade to {target} before {st.end_standard} to avoid Extended Support charges."
    elif st.state == "extended":
        savings = monthly(st.rate_key)
        if savings is None:
            return None
        title = f"Paying RDS Extended Support (year {'3' if st.year == 3 else '1-2'})"
        sev = "HIGH" if (savings >= 100 or st.year == 3) else "MEDIUM"
        rate = prices.extended_support_hourly(engine, st.rate_key)
        evidence["Extended Support rate"] = (f"${rate:.3f} per vCPU-hour", "$0 on a supported version")
        evidence["Extended Support cost"] = (f"${savings:,.2f}/month", "$0")
        if st.year != 3 and st.year3_start and (st.year3_start - today()).days <= WARN_DAYS:
            constraints.append(f"Year-3 pricing (double rate) starts on {st.year3_start}")
        action = f"Upgrade the major version to {target} (Blue/Green deployment) to stop the charge."
    else:                                    # past the end of Extended Support
        title, sev, savings = "Past the end of Extended Support", "HIGH", None
        action = f"RDS will force an upgrade; upgrade to {target} now."

    if getattr(prices, "used_static_fallback", False):
        constraints.append("Extended Support rate from the static table (us-east-1): refresh the price fixture")

    return Finding(
        rule_id="R9", arn=res.arn, resource_id=res.id, title=title, severity=sev, confidence="HIGH",
        evidence=evidence, window_days=0,
        provenance="[AWS] RDS Extended Support: per vCPU-hour, standby included, from the day after "
                   "end of standard support (release calendars)",
        action=action, savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints,
    )


# ----------------------------------------------------------------------
# R11 — Backup / snapshot waste  (doc section 7, R11)
# ----------------------------------------------------------------------

R11_SNAPSHOT_AGE_DAYS = 90          # [Convention] manual snapshots older than 90 days (doc R11)
R11_RETENTION_NONPROD = 7           # [Convention] automated backup retention > 7 days on dev/test
KEEP_TAG_KEYS = ("retention", "retain", "keep", "legal-hold", "compliance")


def _kept_on_purpose(res: Resource) -> str | None:
    """A tag that says the snapshot is kept deliberately (compliance, legal hold)."""
    for k, v in res.tags.items():
        if k.lower() in KEEP_TAG_KEYS:
            return f"{k}={v}"
    return None


def r11_backup_snapshots(res: Resource, agg: Agg, prices) -> Finding | None:
    """
    Snapshot resource: manual snapshot older than 90 days that is billed (the
    Region's manual snapshots exceed the free allowance = provisioned storage).
    Instance resource: automated backup retention > 7 days on a dev/test instance.
    """
    from aws_cost_scout.pricing.engine_support import today
    c = res.config
    if is_ignored(res):
        return None

    if res.resource_type == "snapshot":
        if c.get("snapshot_type") != "manual" or res.status != "available" or res.created_at is None:
            return None
        if _kept_on_purpose(res):
            return None                      # compliance / legal hold: not waste
        age = (today() - res.created_at.date()).days
        if age <= R11_SNAPSHOT_AGE_DAYS:
            return None
        size = c.get("allocated_storage_gb") or 0
        free, manual = c.get("region_free_backup_gb") or 0, c.get("region_manual_snapshot_gb") or 0
        # AWS spreads the free allowance evenly over all snapshot storage (same % free on each snapshot)
        billed_share = max(0.0, (manual - free) / manual) if manual else 0.0
        if billed_share <= 0 or size <= 0:
            return None                      # inside the free allowance: costs nothing today
        savings = round(prices.rds_backup_monthly(size) * billed_share, 2)
        orphan = not c.get("source_exists")
        constraints = [
            "Size = the source's allocated storage at snapshot time: an upper bound (snapshots hold used blocks only)",
            "Automated backups also use the free allowance, so the real billed share can be higher",
            "Deleting a snapshot is permanent: export it to S3 first if it must be kept for compliance",
        ]
        if getattr(prices, "used_static_fallback", False):
            constraints.append("Backup storage price from the static table (us-east-1): refresh the price fixture")
        return Finding(
            rule_id="R11", arn=res.arn, resource_id=res.id,
            title="Old manual snapshot" + (" of a deleted instance" if orphan else ""),
            severity="MEDIUM" if (orphan or savings >= 20) else "LOW", confidence="MEDIUM",
            evidence={
                "Source instance":  (f"{c.get('source_instance')} ({'deleted' if orphan else 'exists'})", "—"),
                "Age":              (f"{age} days (taken {res.created_at.date()})", f"> {R11_SNAPSHOT_AGE_DAYS} days"),
                "Size":             (f"{size:,} GiB ({c.get('engine')} {c.get('engine_version')})", "—"),
                "Region backup allowance": (f"{free:,} GiB free vs {manual:,} GiB of manual snapshots", "within allowance = free"),
                "Billed share":     (f"{billed_share:.0%}", "> 0%"),
                "Keep tag":         ("none", "retention / legal-hold tag skips the snapshot"),
            },
            window_days=0,
            provenance="[AWS] backup storage free up to 100% of provisioned storage per Region, beyond that "
                       "per GB-month, allowance spread evenly over snapshots; [Convention] > 90 days (doc R11)",
            action=("Delete the snapshot (rds delete-db-snapshot). If it must be kept, export it to S3 "
                    "(snapshot export, Parquet) and delete the RDS copy."),
            savings_monthly=savings, pricing_basis=prices.basis, constraints=constraints,
            component="snapshot",
        )

    if res.resource_type != "instance" or res.status != "available":
        return None
    ret = int(c.get("backup_retention_days") or 0)
    if classify_env(res) != "nonprod" or ret <= R11_RETENTION_NONPROD:
        return None
    return Finding(
        rule_id="R11", arn=res.arn, resource_id=res.id, title="Long backup retention on a non-production instance",
        severity="LOW", confidence="HIGH",
        evidence={
            "Backup retention": (f"{ret} days", f"<= {R11_RETENTION_NONPROD} on dev/test"),
            "Environment":      (classify_env(res), "nonprod"),
        },
        window_days=0,
        provenance="[Convention] retention > 7 days on dev/test (doc R11); RDS publishes no per-instance "
                   "backup-storage metric, so the saving needs Cost Explorer (ChargedBackupUsage)",
        action=f"ModifyDBInstance --backup-retention-period {R11_RETENTION_NONPROD}.",
        savings_monthly=None, pricing_basis=prices.basis,
        constraints=["Only billed if the Region's backups exceed the free allowance; check ChargedBackupUsage in Cost Explorer"],
        component="backup",
    )


# ----------------------------------------------------------------------
# registry
# ----------------------------------------------------------------------

RDS_RULES = [r1_idle_instance, r2_overprovisioned, r3_burstable_fit, r4_overallocated_storage,
             r5_storage_type_mismatch, r6_idle_replica, r7_multi_az_nonprod, r8_newer_generation,
             r9_extended_support, r10_stopped_instance,
             r11_backup_snapshots]


def evaluate(res: Resource, agg: Agg, prices) -> list[Finding | InsufficientData]:
    """Run every RDS rule on one instance; drop the None results."""
    if res.resource_type == "snapshot":
        rules = [r11_backup_snapshots]         # snapshots only have configuration
    elif res.resource_type == "instance":
        rules = RDS_RULES
    else:
        return []
    results = []
    for rule in rules:
        prices.used_static_fallback = False      # the flag reports only this rule's own price lookups
        results.append(rule(res, agg, prices))
    return [r for r in results if r is not None]


# ----------------------------------------------------------------------
# catalog: what `aws-cost-scout rules` prints (doc section 7, R1–R12)
# ----------------------------------------------------------------------

RULE_CATALOG = [
    {"id": "R1",  "name": "Idle instance",
     "checks": "No connections, CPU p99 < 5% and IOPS mean < 5",
     "window": "7 / 14 / 30", "basis": "AWS + Conv.", "action": "Snapshot, then stop or delete"},
    {"id": "R2",  "name": "Over-provisioned instance",
     "checks": "CPU p99 and memory used <= 40%; one size smaller stays <= 80%; no pressure guards",
     "window": "14 / 28 / 93", "basis": "AWS (WA) + Conv.", "action": "Move to a smaller (Graviton) class"},
    {"id": "R3",  "name": "Burstable fit",
     "checks": "db.t* out of CPU credits (upsize), or dev/test m/r class with CPU p99 < 20% (move to db.t*)",
     "window": "14", "basis": "Conv.", "action": "Change class"},
    {"id": "R4",  "name": "Over-allocated storage",
     "checks": "Used < 20% and projected 12-month use < 50% of the allocation",
     "window": "28 (+180 trend)", "basis": "Conv.", "action": "Blue/Green storage shrink or migrate"},
    {"id": "R5",  "name": "Storage type / IOPS mismatch",
     "checks": "io1/io2 that fits the gp3 baseline, unused gp3 extras, or gp2 where gp3 is cheaper",
     "window": "28", "basis": "AWS-derived", "action": "Convert to gp3 / remove extras"},
    {"id": "R6",  "name": "Idle read replica",
     "checks": "Replica with no connections and no purpose=dr tag",
     "window": "14 - 30", "basis": "Conv.", "action": "Delete the replica"},
    {"id": "R7",  "name": "Multi-AZ on non-production",
     "checks": "MultiAZ = true on an instance tagged dev / test / staging",
     "window": "config", "basis": "Conv.", "action": "Convert to Single-AZ"},
    {"id": "R8",  "name": "Newer-generation class",
     "checks": "A same-size, newer-generation class (often Graviton) is cheaper",
     "window": "config", "basis": "AWS + Conv.", "action": "Modify class"},
    {"id": "R9",  "name": "Extended Support charges",
     "checks": "Engine version past (or within 90 days of) end of standard support",
     "window": "config", "basis": "AWS", "action": "Major-version upgrade (Blue/Green)"},
    {"id": "R10", "name": "Stopped, still paying",
     "checks": "Stopped (or stop/auto-restart loop) for >= 90% of 30 days, no connections",
     "window": "30", "basis": "AWS + Conv.", "action": "Final snapshot, then delete"},
    {"id": "R11", "name": "Backup / snapshot waste",
     "checks": "Old manual snapshots, long retention on dev/test, backup above the free allowance",
     "window": "config", "basis": "AWS + Conv.", "action": "Delete / export snapshots, lower retention"},
    {"id": "R12", "name": "Commitments",
     "checks": "Steady On-Demand usage with no open R1/R2/R8 finding and no coverage",
     "window": "30", "basis": "AWS + FinOps", "action": "Reserved instance or Database Savings Plan (account-wide)"},
]

_IMPLEMENTED = {f.__name__.split("_")[0].upper() for f in RDS_RULES}
_IMPLEMENTED.add("R12")                     # account-level step: engine/commitments.py
for _r in RULE_CATALOG:
    _r["implemented"] = _r["id"] in _IMPLEMENTED
