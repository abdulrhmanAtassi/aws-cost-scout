"""
analyzers/documentdb_analyzer.py
--------------------------------
Amazon DocumentDB rules C1–C6 from the rule catalog (§11).

AWS publishes no idle or rightsizing rule for DocumentDB (no Trusted Advisor
check, no Compute Optimizer support).  Following the catalog, thresholds here
are conventions modelled on the RDS/Aurora rules and anchored to the scale-up
guards AWS *does* publish (CPU > 80 %, FreeableMemory < 10 %, low cache-hit
ratio, swap > 0).

  C1  Idle cluster                   [Conv.] max connections = 0 on every member AND Σ opcounters = 0
      (+ stopped cluster)            [AWS] storage/backups billed while stopped; [Conv.] delete after 30 d
  C2  Over-provisioned instance      [Conv.] p99 CPU ≤ 40 %, cache hit ≥ 99 %, swap ≈ 0, memory projection
  C3  Surplus replicas               [Conv.] ≥ 2 replicas, idle one(s) 14 d; keep one for prod failover
  C4  Standard vs I/O-Optimized      [AWS] I/O > 25 % of spend; [Conv.] 10 % hysteresis
  C5  Backup above allowance         [AWS] free to 100 % of storage; [Conv.] old snapshots / long non-prod retention
  C6  Graviton + Savings Plans       [AWS] Graviton price-performance, Database Savings Plans (no DocDB RIs)

The analyzer reads ``db_data["docdb_scan"]`` (a ``ServiceScan`` from
``collectors.documentdb.scan_documentdb``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from rich.console import Console

from aws_cost_scout.analyzers.base_analyzer import BaseAnalyzer
from aws_cost_scout.analyzers.dynamodb_documentdb_common import (
    AWS, AWS_AND_CONVENTION, CONVENTION, GIB, HOURS_PER_MONTH as H,
    RuleFinding, Skip, _sentence, confidence_level, coverage_in, dedupe, downgrade, environment,
    is_ignored, last_active, margin_below, percentile, points_in, resolve_window,
    severity_for, total, values_in, Window,
)
from aws_cost_scout.dynamodb_documentdb_models import Resource, ServiceScan
from aws_cost_scout.pricing.documentdb_prices import (
    DOCDB_CLASS_SPECS, graviton_equivalent, next_smaller,
)

console = Console(stderr=True)

MIB = 1024 ** 2


@dataclass
class DocumentDBRuleConfig:
    # C1
    idle_window_days: int = 14
    idle_min_days: int = 7
    idle_high_confidence_days: int = 30
    idle_opcounters: tuple = ("OpcountersQuery", "OpcountersInsert", "OpcountersUpdate",
                              "OpcountersDelete", "OpcountersCommand")
    delete_after_idle_days: int = 30
    stopped_delete_days: int = 30
    # C2
    sizing_window_days: int = 28
    sizing_min_days: int = 14
    cpu_p99_max: float = 40.0                     # Well-Architected 40 % example
    cache_hit_min: float = 99.0
    swap_max_bytes: float = 1 * MIB               # "≈ 0"
    projected_cpu_max: float = 80.0
    freeable_after_shrink: float = 0.25           # of candidate RAM
    guard_cpu: float = 80.0                       # AWS scale-up signal
    guard_freeable: float = 0.10                  # AWS scale-up signal
    guard_freeable_interval_share: float = 0.01   # "frequently"
    working_set_guard: bool = True
    # C3
    replica_window_days: int = 14
    replica_min_days: int = 7
    # C4
    storage_window_days: int = 30
    storage_min_days: int = 14
    storage_hysteresis: float = 0.10
    # C5
    snapshot_age_days: int = 90
    nonprod_retention_max: int = 7
    # C6
    graviton_min_major: int = 4
    savings_plan_max_discount: float = 0.35
    savings_plan_run_fraction: float = 0.80
    high_severity_usd: float = 100.0
    report_zero_savings: bool = True


def _major(version: str) -> int:
    try:
        return int(str(version).split(".")[0])
    except (ValueError, IndexError):
        return 0


class DocumentDBAnalyzer(BaseAnalyzer):
    """Applies C1–C6 to a DocumentDB ``ServiceScan``."""

    def __init__(self, config: DocumentDBRuleConfig | None = None) -> None:
        self.cfg = config or DocumentDBRuleConfig()
        self.skipped: list[Skip] = []
        self.suppressed: list[RuleFinding] = []
        self.findings: list[RuleFinding] = []

    # ------------------------------------------------------------------
    def analyze(self, db_data: dict, metrics: dict) -> list[RuleFinding]:
        scan = db_data.get("docdb_scan")
        if scan is None:
            return []
        return self.evaluate(scan)

    def evaluate(self, scan: ServiceScan) -> list[RuleFinding]:
        self.scan, self.p, self.end = scan, scan.pricing, scan.window_end
        self.skipped, self.suppressed, self.findings = [], [], []
        clusters = scan.of_type("docdb:cluster")

        findings: list[RuleFinding] = []
        for cl in clusters:
            if is_ignored(cl):
                self._skip(cl, "*", "excluded by cost-scout:ignore tag")
                continue
            insts = scan.children(cl.arn, "docdb:instance")
            if cl.status == "stopped":
                f = self.c1_stopped(cl)
                if f:
                    findings.append(f)
                continue
            if cl.status != "available":
                self._skip(cl, "*", f"cluster status {cl.status}")
                continue
            candidates = [self.c1_idle(cl, insts), self.c4_storage_config(cl, insts),
                          self.c5_backup(cl), *self.c3_surplus_replicas(cl, insts)]
            for inst in insts:
                candidates += [self.c2_overprovisioned(cl, inst), self.c6_graviton(cl, inst)]
            findings.extend(f for f in candidates if f is not None)

        kept, self.suppressed = dedupe(findings)
        sp = self.c6_savings_plan(clusters, kept)
        if sp:
            kept.append(sp)
        self.findings = kept
        console.print(
            f"[dim]\\[docdb][/dim] DocumentDBAnalyzer: [bold]{len(kept)}[/bold] finding(s) from "
            f"{len(clusters)} cluster(s) ({len(self.suppressed)} folded into alternatives, "
            f"{len(self.skipped)} rule evaluation(s) inconclusive)."
        )
        return kept

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _skip(self, res: Resource, rule: str, reason: str) -> None:
        self.skipped.append(Skip(res.id, rule, reason))

    def _get(self, res, metric, stat):
        return self.scan.get(res, metric, stat)

    def _iopt(self, res: Resource) -> bool:
        return res.config.get("storage_type") == "iopt1"

    def _price(self, inst: Resource, instance_class: str | None = None) -> float | None:
        return self.p.instance(instance_class or inst.config["instance_class"], self._iopt(inst))

    def _last_event(self, res: Resource, names: set[str]):
        times = [e["time"] for e in res.config.get("events", []) if e["name"] in names and e["time"]]
        return max(times) if times else None

    def _latest(self, res, metric, stat) -> float | None:
        s = self._get(res, metric, stat)
        return s.points[-1][1] if s and s.points else None

    def _max(self, res, metric, stat) -> float | None:
        s = self._get(res, metric, stat)
        return max(v for _, v in s.points) if s and s.points else None

    def _cluster_storage_costs(self, cl: Resource, w: Window) -> dict:
        iopt = self._iopt(cl)
        vol_gb = (self._latest(cl, "VolumeBytesUsed", "Maximum")
                  or self._max(cl, "VolumeBytesUsed", "Maximum") or 0.0) / GIB
        io_total = (total(self._get(cl, "VolumeReadIOPs", "Sum"), w)
                    + total(self._get(cl, "VolumeWriteIOPs", "Sum"), w))
        io_monthly = io_total / w.hours * H if w.hours else 0.0
        backup_gb = (self._latest(cl, "TotalBackupStorageBilled", "Maximum") or 0.0) / GIB
        return {
            "volume_gib": vol_gb,
            "storage": vol_gb * self.p.storage(iopt),
            "io": 0.0 if iopt else io_monthly / 1e6 * self.p.io_million,
            "io_requests_monthly": io_monthly,
            "backup": backup_gb * self.p.backup_gb_month,
            "final_snapshot": vol_gb * self.p.backup_gb_month,
        }

    def _finding(self, res: Resource, cl: Resource, **kw) -> RuleFinding:
        conf = kw.pop("confidence")
        savings = max(0.0, kw.pop("monthly_savings"))
        informational = kw.pop("informational", False)
        severity = kw.pop("severity", None) or severity_for(
            savings, conf, high_usd=self.cfg.high_severity_usd, informational=informational)
        return RuleFinding(
            resource_id=res.id, resource_type="docdb", severity=severity, monthly_savings=savings,
            confidence=conf, pricing_basis=self.p.basis, resource_arn=res.arn, region=res.region,
            root_arn=cl.arn, **kw,
        )

    # ------------------------------------------------------------------
    # C1 — idle cluster
    # ------------------------------------------------------------------
    def c1_idle(self, cl: Resource, insts: list[Resource]):
        c = self.cfg
        if cl.config["global_secondary"]:
            return self._skip(cl, "C1", "guard: Global Cluster secondary")
        if cl.config["serverless"] or any(i.config["serverless"] for i in insts):
            return self._skip(cl, "C1", "serverless capacity pricing not modelled")
        if not insts:
            return self._skip(cl, "C1", "cluster has no instances")
        w, why = resolve_window(end=self.end, window_days=c.idle_window_days,
                                min_days=c.idle_min_days, created_at=cl.created_at)
        if not w:
            return self._skip(cl, "C1", why)

        conn_series, op_series, max_conn, ops, covs = [], [], 0.0, 0.0, []
        for i in insts:
            cs = self._get(i, "DatabaseConnections", "Maximum")
            cov = coverage_in(cs, w)
            if cov < 0.9:
                return self._skip(cl, "C1", f"insufficient data: {i.id} connection coverage {cov:.0%}")
            covs.append(cov)
            conn_series.append(cs)
            max_conn = max(max_conn, max(values_in(cs, w), default=0.0))
            for m in c.idle_opcounters:
                s = self._get(i, m, "Sum")
                op_series.append(s)
                ops += total(s, w)
        if max_conn > 0 or ops > 0:
            return None

        last = last_active(conn_series + op_series)
        fetched_days = max((s.end - s.start).total_seconds() / 86400 for s in conn_series)
        age_days = (self.end - cl.created_at).total_seconds() / 86400 if cl.created_at else fetched_days
        idle_days = ((self.end - last).total_seconds() / 86400 if last else min(fetched_days, age_days))
        verdicts = {f"idle_{d}d": idle_days >= d for d in (7, 14, 30)}
        conf = confidence_level(coverage=min(covs), window_days=idle_days,
                                high_days=c.idle_high_confidence_days, medium_days=c.idle_window_days,
                                margin=1.0)

        sc = self._cluster_storage_costs(cl, w)
        inst_cost, unpriced = 0.0, []
        for i in insts:
            p = self._price(i)
            if p is None:
                unpriced.append(i.config["instance_class"])
            else:
                inst_cost += p * H
        stop_savings = inst_cost
        delete_savings = inst_cost + sc["storage"] + sc["io"] + sc["backup"] - sc["final_snapshot"]
        delete = idle_days >= c.delete_after_idle_days

        constraints = ["A stopped cluster restarts automatically after 7 days and keeps paying for "
                       "storage and backups."]
        severity = None
        if cl.config["deletion_protection"]:
            constraints.append("Deletion protection is enabled — disable it deliberately before deleting.")
            if delete:
                conf, severity = downgrade(conf), "LOW"
        if unpriced:
            constraints.append(f"No price for {', '.join(set(unpriced))} — those instances are excluded "
                               "from the estimate.")
        action = (f"Take a final snapshot of '{cl.id}', then delete the cluster "
                  f"({len(insts)} instance(s)); restore from the snapshot if it is needed again."
                  if delete else
                  f"Stop '{cl.id}' now (it restarts after 7 days) and re-check; delete with a final "
                  f"snapshot if it stays idle for {c.delete_after_idle_days} days.")
        return self._finding(
            cl, cl, rule_id="C1", issue_type="IDLE", action_kind="lifecycle_root",
            provenance=CONVENTION, confidence=conf, severity=severity, window_days=w.days,
            monthly_savings=delete_savings if delete else stop_savings,
            description=(
                f"DocumentDB cluster '{cl.id}' had zero connections and zero operations on all "
                f"{len(insts)} instance(s) for {idle_days:.0f}+ days "
                f"(7/14/30-day verdicts: {', '.join(k for k, v in verdicts.items() if v) or 'none'})."
            ),
            recommended_action=action,
            evidence={"max_connections": max_conn, "opcounters_total": ops, "idle_days": idle_days,
                      **verdicts, "cpu_p99_by_instance": {
                          i.id: percentile(values_in(self._get(i, "CPUUtilization", "Maximum"), w), 99)
                          for i in insts},
                      "threshold": "max DatabaseConnections = 0 on every member AND Σ opcounters = 0 (14 d)",
                      "savings_breakdown": {"instances": inst_cost, **{k: v for k, v in sc.items()
                                                                       if k != "io_requests_monthly"}}},
            alternatives=[f"C1-stop {cl.id}: stop instead (est. ${stop_savings:,.2f}/mo, temporary)"]
            if delete else
            [f"C1-delete {cl.id}: snapshot and delete (est. ${delete_savings:,.2f}/mo)"],
            constraints=constraints,
        )

    def c1_stopped(self, cl: Resource):
        """Stopped cluster still paying for storage and backups (RDS R10 analogue)."""
        c = self.cfg
        stops = sorted(e["time"] for e in cl.config["events"] if e["name"] == "StopDBCluster" and e["time"])
        insts = self.scan.children(cl.arn, "docdb:instance")
        w = Window(start=stops[0] if stops else self.end, end=self.end,
                   requested_days=c.stopped_delete_days)
        vol = self._max(cl, "VolumeBytesUsed", "Maximum") or 0.0
        backup = self._max(cl, "TotalBackupStorageBilled", "Maximum") or 0.0
        storage = vol / GIB * self.p.storage(self._iopt(cl))
        savings = storage + backup / GIB * self.p.backup_gb_month - vol / GIB * self.p.backup_gb_month

        if not stops:
            if not self.cfg.report_zero_savings and savings <= 0:
                return None
            return self._finding(
                cl, cl, rule_id="C1", issue_type="STOPPED", action_kind="lifecycle_root",
                provenance=AWS, confidence="LOW", informational=True, window_days=0,
                monthly_savings=savings,
                description=(f"Cluster '{cl.id}' is stopped; storage ({vol / GIB:,.1f} GiB) and backups are "
                             f"still billed. Stop history unavailable (no CloudTrail events/access)."),
                recommended_action=f"If '{cl.id}' is no longer needed, take a final snapshot and delete it.",
                evidence={"volume_gib": vol / GIB, "backup_billed_gib": backup / GIB},
            )

        stopped_days = (self.end - stops[0]).total_seconds() / 86400
        if stopped_days < c.stopped_delete_days:
            return self._skip(cl, "C1-stopped", f"stopped for {stopped_days:.0f} d (< {c.stopped_delete_days} d)")
        used_between = any(
            v > 0 for i in insts for t, v in points_in(self._get(i, "DatabaseConnections", "Maximum"), w)
        )
        if used_between:
            return self._skip(cl, "C1-stopped", "connections seen during auto-restart periods — in use")
        return self._finding(
            cl, cl, rule_id="C1", issue_type="STOPPED", action_kind="lifecycle_root",
            provenance=AWS_AND_CONVENTION, confidence="HIGH" if stopped_days >= 60 else "MEDIUM",
            window_days=stopped_days, monthly_savings=savings,
            description=(
                f"Cluster '{cl.id}' has been kept stopped for {stopped_days:.0f} days "
                f"({len(stops)} stop event(s); no connections during the 7-day auto-restarts) while "
                f"paying for {vol / GIB:,.1f} GiB of storage and {backup / GIB:,.1f} GiB of billed backups."
            ),
            recommended_action=f"Take a final snapshot of '{cl.id}' and delete the cluster; restore when needed.",
            evidence={"stopped_days": stopped_days, "stop_events": len(stops), "volume_gib": vol / GIB,
                      "backup_billed_gib": backup / GIB,
                      "threshold": "stopped (or stop-start looping, unused) ≥ 30 d [Conv.]"},
            constraints=["The final snapshot is billed at the backup-storage rate (netted out above)."],
        )

    # ------------------------------------------------------------------
    # C2 — over-provisioned instance
    # ------------------------------------------------------------------
    def c2_overprovisioned(self, cl: Resource, inst: Resource):
        c, cfg = self.cfg, inst.config
        if cfg["serverless"] or inst.status != "available":
            return None
        cls = cfg["instance_class"]
        spec = DOCDB_CLASS_SPECS.get(cls)
        if spec is None:
            return self._skip(inst, "C2", f"unknown instance class {cls}")
        w, why = resolve_window(end=self.end, window_days=c.sizing_window_days, min_days=c.sizing_min_days,
                                created_at=inst.created_at,
                                changed_at=self._last_event(inst, {"ModifyDBInstance"}))
        if not w:
            return self._skip(inst, "C2", why)
        cpu_s = self._get(inst, "CPUUtilization", "Maximum")
        cov = coverage_in(cpu_s, w)
        if cov < 0.8:
            return self._skip(inst, "C2", f"insufficient data: CPU coverage {cov:.0%}")

        cpu = values_in(cpu_s, w)
        cpu_p99, cpu_p95, cpu_max = percentile(cpu, 99), percentile(cpu, 95), max(cpu)
        cache_p1 = percentile(values_in(self._get(inst, "BufferCacheHitRatio", "Minimum"), w), 1)
        idx_p1 = percentile(values_in(self._get(inst, "IndexBufferCacheHitRatio", "Minimum"), w), 1)
        swap_max = max(values_in(self._get(inst, "SwapUsage", "Maximum"), w), default=0.0)
        free = values_in(self._get(inst, "FreeableMemory", "Minimum"), w)
        ram = spec[1] * GIB
        if not free or cache_p1 is None or idx_p1 is None:
            return self._skip(inst, "C2", "insufficient data: memory / cache metrics missing")
        free_min = min(free)

        # Guards — AWS's published scale-up signals (any one suppresses)
        guards = []
        if cpu_p95 > c.guard_cpu:
            guards.append(f"CPU p95 {cpu_p95:.0f} % > {c.guard_cpu:.0f} %")
        low_mem = sum(1 for v in free if v < c.guard_freeable * ram) / len(free)
        if low_mem >= c.guard_freeable_interval_share:
            guards.append(f"FreeableMemory < 10 % of RAM in {low_mem:.1%} of intervals")
        lag = points_in(self._get(inst, "DBInstanceReplicaLag", "Maximum"), w)
        if lag:
            week = 7 * 288
            early = percentile([v for _, v in lag[:week]], 99) or 0.0
            late = percentile([v for _, v in lag[-week:]], 99) or 0.0
            if late > 1000 and late > 2 * early:
                guards.append(f"replica lag rising (p99 {early:.0f} → {late:.0f} ms)")
        if guards:
            return self._skip(inst, "C2", "guard: " + "; ".join(guards))

        if not (cpu_p99 <= c.cpu_p99_max and cache_p1 >= c.cache_hit_min
                and idx_p1 >= c.cache_hit_min and swap_max <= c.swap_max_bytes):
            return None

        smaller = next_smaller(cls)
        if smaller is None:
            return self._skip(inst, "C2", f"{cls} is the smallest class in its family")
        options = [smaller]
        g = graviton_equivalent(smaller)
        if g and _major(cfg["engine_version"]) >= c.graviton_min_major:
            options.append(g)
        cur_price = self._price(inst)
        vol = self._latest(cl, "VolumeBytesUsed", "Maximum") or 0.0
        best, rejected = None, {}
        for cand in options:
            vcpu_c, ram_gib_c = DOCDB_CLASS_SPECS[cand]
            ram_c = ram_gib_c * GIB
            price_c = self._price(inst, cand)
            cpu_c = cpu_p99 * spec[0] / vcpu_c
            mem_left = free_min - (ram - ram_c)
            reasons = []
            if price_c is None or cur_price is None:
                reasons.append("no price")
            if cpu_c > c.projected_cpu_max:
                reasons.append(f"projected CPU {cpu_c:.0f} %")
            if mem_left < c.freeable_after_shrink * ram_c:
                reasons.append(f"projected freeable {mem_left / GIB:.1f} GiB < 25 % of {ram_gib_c:g} GiB")
            if c.working_set_guard and ram_c <= ram / 2 and vol > (2 / 3) * ram_c:
                reasons.append(f"data volume {vol / GIB:.1f} GiB > ⅔ of candidate RAM")
            if reasons:
                rejected[cand] = reasons
                continue
            if best is None or price_c < best[1]:
                best = (cand, price_c, cpu_c, mem_left)
        if best is None:
            why = "; ".join(f"{k}: {', '.join(v)}" for k, v in rejected.items())
            return self._skip(inst, "C2", f"no safe smaller class ({why})")

        cand, price_c, cpu_c, mem_left = best
        savings = (cur_price - price_c) * H
        conf = confidence_level(coverage=cov, window_days=w.days, margin=margin_below(cpu_p99, c.cpu_p99_max))
        constraints = ["Instance restarts on class change — apply in the maintenance window, then watch "
                       "BufferCacheHitRatio for a week and roll back if it drops.",
                       "On Standard storage a smaller cache can raise billed I/O; not included in the estimate."]
        if cfg["is_writer"] or cfg["promotion_tier"] <= 1:
            constraints.append("Keep failover targets (promotion tier 0–1) the same class as the writer.")
        return self._finding(
            inst, cl, rule_id="C2", issue_type="OVER_PROVISIONED", action_kind="instance_class",
            provenance=CONVENTION, confidence=conf, window_days=w.days, monthly_savings=savings,
            description=(
                f"{'Writer' if cfg['is_writer'] else 'Replica'} '{inst.id}' ({cls}) peaks at p99 CPU "
                f"{cpu_p99:.1f} % (max {cpu_max:.1f} %), cache hit ≥ {cache_p1:.2f} %, no swap over "
                f"{w.days:.0f} days. On {cand} projected CPU is {cpu_c:.0f} % with "
                f"{mem_left / GIB:.1f} GiB still freeable."
            ),
            recommended_action=(f"Modify '{inst.id}' from {cls} to {cand} (one size step"
                                f"{', Graviton' if cand != smaller else ''})."),
            evidence={"cpu_p99": cpu_p99, "cpu_p95": cpu_p95, "cpu_max": cpu_max,
                      "buffer_cache_hit_p1": cache_p1, "index_cache_hit_p1": idx_p1,
                      "swap_max_bytes": swap_max, "freeable_min_gib": free_min / GIB,
                      "candidate": cand, "projected_cpu": cpu_c, "projected_freeable_gib": mem_left / GIB,
                      "rejected_candidates": rejected,
                      "threshold": "p99 CPU ≤ 40 % ∧ cache hit p1 ≥ 99 % ∧ swap ≈ 0; projections "
                                   "CPU ≤ 80 %, freeable ≥ 25 % [Conv.]"},
            constraints=constraints,
        )

    # ------------------------------------------------------------------
    # C3 — surplus replicas
    # ------------------------------------------------------------------
    def c3_surplus_replicas(self, cl: Resource, insts: list[Resource]) -> list[RuleFinding]:
        c = self.cfg
        readers = [i for i in insts if not i.config["is_writer"] and not i.config["serverless"]]
        if len(readers) < 2:
            return []
        w, why = resolve_window(end=self.end, window_days=c.replica_window_days,
                                min_days=c.replica_min_days, created_at=cl.created_at)
        if not w:
            self._skip(cl, "C3", why)
            return []
        idle = []
        for r in readers:
            cs = self._get(r, "DatabaseConnections", "Maximum")
            if coverage_in(cs, w) < 0.9:
                self._skip(r, "C3", "insufficient connection data")
                continue
            if max(values_in(cs, w), default=0.0) == 0:
                idle.append(r)
        if not idle:
            return []
        env = environment(cl)
        kept_for_failover = None
        if env != "nonprod" and len(idle) == len(readers):
            kept_for_failover = min(idle, key=lambda r: r.config["promotion_tier"])
            idle.remove(kept_for_failover)

        out = []
        for r in idle:
            price = self._price(r)
            if price is None:
                self._skip(r, "C3", f"no price for {r.config['instance_class']}")
                continue
            constraints = [f"Cluster keeps {len(readers) - len(idle)} replica(s) for failover."]
            if r.config["promotion_tier"] <= 1:
                constraints.append("This replica is a high-priority failover target (tier ≤ 1).")
            out.append(self._finding(
                r, cl, rule_id="C3", issue_type="IDLE", action_kind="lifecycle_resource",
                provenance=CONVENTION,
                confidence=confidence_level(coverage=1.0, window_days=w.days, high_days=30, margin=1.0),
                window_days=w.days, monthly_savings=price * H,
                description=(f"Replica '{r.id}' ({r.config['instance_class']}) in '{cl.id}' had zero "
                             f"connections for {w.days:.0f} days; the cluster has {len(readers)} replicas "
                             f"({env} environment)."),
                recommended_action=f"Delete replica instance '{r.id}'.",
                evidence={"max_connections": 0, "replicas_in_cluster": len(readers), "environment": env,
                          "kept_for_failover": kept_for_failover.id if kept_for_failover else None,
                          "threshold": "≥ 2 replicas and max DatabaseConnections = 0 over 14 d [Conv.]"},
                constraints=constraints,
            ))
        return out

    # ------------------------------------------------------------------
    # C4 — Standard vs I/O-Optimized
    # ------------------------------------------------------------------
    def c4_storage_config(self, cl: Resource, insts: list[Resource]):
        c = self.cfg
        if cl.config["serverless"] or not insts:
            return None
        w, why = resolve_window(end=self.end, window_days=c.storage_window_days, min_days=c.storage_min_days,
                                created_at=cl.created_at,
                                changed_at=self._last_event(cl, {"ModifyDBCluster"}))
        if not w:
            return self._skip(cl, "C4", why)
        rs = self._get(cl, "VolumeReadIOPs", "Sum")
        cov = coverage_in(rs, w)
        if cov < 0.8:
            return self._skip(cl, "C4", f"insufficient I/O data ({cov:.0%})")
        io_total = total(rs, w) + total(self._get(cl, "VolumeWriteIOPs", "Sum"), w)
        io_monthly = io_total / (w.hours * cov) * H
        vol_gb = (self._latest(cl, "VolumeBytesUsed", "Maximum") or 0.0) / GIB
        std_prices = [self.p.instance(i.config["instance_class"], False) for i in insts]
        iopt_prices = [self.p.instance(i.config["instance_class"], True) for i in insts]
        if None in std_prices or None in iopt_prices:
            return self._skip(cl, "C4", "price unknown for a member class")
        io_cost = io_monthly / 1e6 * self.p.io_million
        cost_std = sum(std_prices) * H + vol_gb * self.p.storage(False) + io_cost
        cost_iopt = sum(iopt_prices) * H + vol_gb * self.p.storage(True)
        io_share = io_cost / cost_std if cost_std else 0.0
        cur = cl.config["storage_type"]
        evidence = {"io_requests_monthly": io_monthly, "io_cost_monthly": io_cost, "io_share": io_share,
                    "volume_gib": vol_gb, "cost_standard": cost_std, "cost_io_optimized": cost_iopt,
                    "threshold": "AWS: I/O > 25 % of spend → I/O-Optimized; alternative cheaper by > 10 %"}
        conf = confidence_level(coverage=cov, window_days=w.days, high_days=30, medium_days=14)

        if cur != "iopt1":
            if _major(cl.config["engine_version"]) < 5:
                return self._skip(cl, "C4", "I/O-Optimized requires DocumentDB 5.0")
            if not cost_iopt < cost_std * (1 - c.storage_hysteresis):
                return None
            return self._finding(
                cl, cl, rule_id="C4", issue_type="STORAGE_CONFIG", action_kind="storage",
                provenance=AWS_AND_CONVENTION, confidence=conf, window_days=w.days,
                monthly_savings=cost_std - cost_iopt, evidence=evidence,
                description=(f"I/O is {io_share:.0%} of '{cl.id}' spend ({io_monthly / 1e6:,.0f} M requests/mo). "
                             f"Standard ≈ ${cost_std:,.2f}/mo vs I/O-Optimized ≈ ${cost_iopt:,.2f}/mo."),
                recommended_action=f"Switch '{cl.id}' to I/O-Optimized storage (ModifyDBCluster --storage-type iopt1).",
                constraints=["Switching to I/O-Optimized is allowed once every 30 days; reverting any time."],
            )
        if not cost_std < cost_iopt * (1 - c.storage_hysteresis):
            return None
        return self._finding(
            cl, cl, rule_id="C4", issue_type="STORAGE_CONFIG", action_kind="storage",
            provenance=AWS_AND_CONVENTION, confidence=conf, window_days=w.days,
            monthly_savings=cost_iopt - cost_std, evidence=evidence,
            description=(f"'{cl.id}' is I/O-Optimized but I/O would be only {io_share:.0%} of spend on Standard: "
                         f"I/O-Optimized ≈ ${cost_iopt:,.2f}/mo vs Standard ≈ ${cost_std:,.2f}/mo."),
            recommended_action=f"Switch '{cl.id}' back to Standard storage (ModifyDBCluster --storage-type standard).",
            constraints=["Returning to I/O-Optimized later is limited to once every 30 days."],
        )

    # ------------------------------------------------------------------
    # C5 — backup storage above the free allowance
    # ------------------------------------------------------------------
    def c5_backup(self, cl: Resource):
        c = self.cfg
        w, why = resolve_window(end=self.end, window_days=c.storage_window_days,
                                min_days=c.storage_min_days, created_at=cl.created_at)
        if not w:
            return self._skip(cl, "C5", why)
        billed = values_in(self._get(cl, "TotalBackupStorageBilled", "Maximum"), w)
        if not billed or min(billed) <= 0:
            return None                                    # not billed, or not sustained
        snaps = cl.config["manual_snapshots"]
        old = [s for s in snaps if s["created"] and (self.end - s["created"]).days > c.snapshot_age_days]
        env, retention = environment(cl), cl.config["backup_retention"]
        long_retention = env == "nonprod" and retention > c.nonprod_retention_max
        if not old and not long_retention:
            return None
        snap_used = self._latest(cl, "SnapshotStorageUsed", "Maximum") or 0.0
        ret_used = self._latest(cl, "BackupRetentionPeriodStorageUsed", "Maximum") or 0.0
        reclaim, parts = 0.0, []
        if old:
            reclaim += snap_used * len(old) / max(1, len(snaps))
            parts.append(f"delete or export {len(old)} manual snapshot(s) older than {c.snapshot_age_days} d")
        if long_retention:
            reclaim += ret_used * (1 - c.nonprod_retention_max / retention)
            parts.append(f"lower backup retention from {retention} to {c.nonprod_retention_max} days")
        reclaim = min(reclaim, billed[-1])
        return self._finding(
            cl, cl, rule_id="C5", issue_type="BACKUP", action_kind="hygiene",
            provenance=AWS_AND_CONVENTION,
            confidence=confidence_level(coverage=coverage_in(self._get(cl, "TotalBackupStorageBilled", "Maximum"), w),
                                        window_days=w.days, high_days=30),
            window_days=w.days, monthly_savings=reclaim / GIB * self.p.backup_gb_month,
            description=(f"'{cl.id}' ({env}) has paid for backup storage beyond the free allowance all window "
                         f"({billed[-1] / GIB:,.1f} GiB billed now)."),
            recommended_action=_sentence("; ".join(parts)),
            evidence={"billed_backup_gib": billed[-1] / GIB, "snapshot_storage_gib": snap_used / GIB,
                      "retention_storage_gib": ret_used / GIB, "retention_days": retention,
                      "old_snapshots": [{"id": s["id"], "age_days": (self.end - s["created"]).days} for s in old],
                      "reclaimable_gib": reclaim / GIB,
                      "threshold": "TotalBackupStorageBilled > 0 for 30 d AND (snapshots > 90 d OR "
                                   "non-prod retention > 7 d)"},
            constraints=["Reclaimable size is an estimate from cluster-level backup metrics."],
        )

    # ------------------------------------------------------------------
    # C6 — Graviton generation and Database Savings Plans
    # ------------------------------------------------------------------
    def c6_graviton(self, cl: Resource, inst: Resource):
        cfg = inst.config
        if cfg["serverless"]:
            return None
        cls = cfg["instance_class"]
        target = graviton_equivalent(cls)
        if not target:
            return None
        if _major(cfg["engine_version"]) < self.cfg.graviton_min_major:
            return self._skip(inst, "C6", f"Graviton classes need DocumentDB {self.cfg.graviton_min_major}.0+")
        cur, new = self._price(inst), self._price(inst, target)
        if cur is None or new is None or new >= cur:
            return None
        return self._finding(
            inst, cl, rule_id="C6", issue_type="GENERATION", action_kind="instance_class",
            provenance=AWS, confidence="HIGH", window_days=0, monthly_savings=(cur - new) * H,
            description=(f"'{inst.id}' runs {cls}; the Graviton equivalent {target} has the same vCPU/memory "
                         f"at ${new:.3f}/h vs ${cur:.3f}/h."),
            recommended_action=(f"Modify '{inst.id}' from {cls} to {target} in the maintenance window "
                                f"(change replicas first, then fail over to one)."),
            evidence={"current_class": cls, "target_class": target, "current_hourly": cur, "target_hourly": new},
            constraints=["Instance restarts on class change."],
        )

    def c6_savings_plan(self, clusters: list[Resource], kept: list[RuleFinding]):
        c = self.cfg
        if not c.report_zero_savings:
            return None
        blocked_roots = {f.root_arn for f in kept if f.rule_id == "C1"}
        blocked_res = {f.resource_arn for f in kept if f.rule_id in ("C2", "C3", "C6")}
        w = Window(start=self.end - timedelta(days=30), end=self.end, requested_days=30)
        steady, od = [], 0.0
        for cl in clusters:
            if cl.status != "available" or cl.arn in blocked_roots or is_ignored(cl) or cl.config["serverless"]:
                continue
            for i in self.scan.children(cl.arn, "docdb:instance"):
                if i.arn in blocked_res or i.config["serverless"]:
                    continue
                if coverage_in(self._get(i, "CPUUtilization", "Maximum"), w) < c.savings_plan_run_fraction:
                    continue
                price = self._price(i)
                if price:
                    steady.append(i.id)
                    od += price * H
        if od <= 0:
            return None
        upper = od * c.savings_plan_max_discount
        pseudo = Resource(arn=f"docdb-savings-plan:{self.scan.region}",
                          id=f"savings-plan ({self.scan.region})", service="docdb", region=self.scan.region,
                          status="n/a", resource_type="docdb:commitment", created_at=None)
        return self._finding(
            pseudo, pseudo, rule_id="C6", issue_type="COMMITMENT", action_kind="commitment",
            provenance=AWS, confidence="LOW", informational=True, window_days=30, monthly_savings=0.0,
            description=(f"{len(steady)} DocumentDB instance(s) ran ≥ 80 % of the last 30 days on On-Demand "
                         f"(≈ ${od:,.2f}/mo) with no open idle/rightsizing finding. DocumentDB has no RIs; "
                         f"Database Savings Plans save up to 35 % (≤ ${upper:,.2f}/mo)."),
            recommended_action=(f"Evaluate a 1-year Database Savings Plan covering ≈ ${od / H:,.2f}/h of "
                                f"DocumentDB usage — up to ${upper:,.2f}/mo (not counted in totals)."),
            evidence={"instances": steady, "on_demand_monthly": od, "upper_bound_monthly": upper},
            constraints=["Existing Savings Plans are not checked; the saving is an upper bound, so it is "
                         "reported as $0 to keep totals conservative."],
        )
