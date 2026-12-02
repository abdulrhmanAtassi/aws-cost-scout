"""
analyzers/dynamodb_analyzer.py
------------------------------
DynamoDB rules D1–D9 from the rule catalog (§9).

  D1  Unused table                     [AWS] Σ reads = Σ writes = 0 over 30 d
  D2  Unused GSI                       [AWS] Σ GSI reads = 0 over 30 d (writes are not evidence)
  D3  Over-provisioned capacity        [AWS] utilization < 20 % (≥ 3 weeks); [Conv.] new = ceil(p99 ÷ 0.7)
  D4  Capacity-mode mismatch           [AWS] on-demand cheaper below ~35 % utilization; [Conv.] 10 / 20 % margins
  D5  Table-class mismatch             [AWS] Standard-IA when storage ≳ 50 % of cost; [Conv.] 10 % hysteresis
  D6  Auto scaling misconfiguration    [AWS] target 20–90 %; [Conv.] no policy on variable load, target < 50
  D7  Unused replicas / streams        [Conv.] zero reads 30 d, no DR tag; stream with zero GetRecords
  D8  Backup / TTL hygiene             [Conv.] PITR on non-prod, on-demand backups > 90 d, TTL hint
  D9  Reserved capacity                [AWS] CE recommendation; [Conv.] regional p10 of hourly provisioned units

Ordering (§12): guards first (throttles suppress D3), then waste rules, then
de-duplication (delete > mode change > rightsizing > storage), then D9 last,
computed only over tables without open D1/D3/D4/D6 findings.

The analyzer reads ``db_data["dynamodb_scan"]`` (a ``ServiceScan`` built by
``collectors.dynamodb.scan_dynamodb``); it ignores the legacy ``metrics`` dict.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from rich.console import Console

from aws_cost_scout.analyzers.base_analyzer import BaseAnalyzer
from aws_cost_scout.analyzers.dynamodb_documentdb_common import (
    AWS, AWS_AND_CONVENTION, CONVENTION, GIB, HOURS_PER_MONTH as H,
    RuleFinding, Skip, Window, _sentence, confidence_level, coverage_in, dedupe, downgrade,
    environment, has_dr_tag, hourly, is_ignored, last_active, margin_below,
    percentile, points_in, resolve_window, severity_for, total, values_in,
)
from aws_cost_scout.dynamodb_documentdb_models import Resource, ServiceScan

console = Console(stderr=True)

_PROV = "PROVISIONED"
_TTL_HINTS = {"session", "sessions", "log", "logs", "event", "events", "audit", "cache",
              "token", "tokens", "tmp", "temp", "history", "otp", "metrics", "telemetry"}


@dataclass
class DynamoDBRuleConfig:
    unused_window_days: int = 30          # D1/D2/D7 [AWS]
    unused_min_days: int = 14             # [Conv.] shorter windows → lower confidence
    sizing_window_days: int = 30          # D3/D4/D5/D6 [AWS] "at least one month"
    sizing_min_days: int = 21             # [AWS] "three weeks minimum"
    overprovisioned_util: float = 0.20    # D3 [AWS]
    target_util: float = 0.70             # [Conv.] inside AWS's 20–90 % range
    floor_binding_fraction: float = 0.80  # D3/D6 [Conv.]
    to_on_demand_margin: float = 0.90     # D4 [Conv.]
    to_provisioned_margin: float = 0.80   # D4 [Conv.]
    max_peak_to_mean: float = 3.0         # D4 [Conv.]
    class_hysteresis: float = 0.10        # D5 [Conv.]
    variable_load_ratio: float = 2.0      # D6 [Conv.]
    min_autoscaling_target: float = 50.0  # D6 [Conv.]
    backup_age_days: int = 90             # D8 [Conv.]
    commitment_percentile: float = 10.0   # D9 [Conv.]
    reserved_lot: int = 100               # D9 [AWS]
    high_severity_usd: float = 100.0
    report_zero_savings: bool = True      # emit $0 hygiene findings (unread streams, TTL hints)


class DynamoDBAnalyzer(BaseAnalyzer):
    """Applies D1–D9 to a DynamoDB ``ServiceScan``."""

    def __init__(self, config: DynamoDBRuleConfig | None = None) -> None:
        self.cfg = config or DynamoDBRuleConfig()
        self.skipped: list[Skip] = []
        self.suppressed: list[RuleFinding] = []
        self.findings: list[RuleFinding] = []

    # ------------------------------------------------------------------
    # BaseAnalyzer contract
    # ------------------------------------------------------------------
    def analyze(self, db_data: dict, metrics: dict) -> list[RuleFinding]:
        scan = db_data.get("dynamodb_scan")
        if scan is None:
            return []
        return self.evaluate(scan)

    def evaluate(self, scan: ServiceScan) -> list[RuleFinding]:
        self.scan, self.p, self.end = scan, scan.pricing, scan.window_end
        self.skipped, self.suppressed, self.findings = [], [], []
        tables = scan.of_type("dynamodb:table")
        self._std_storage_gb = sum(
            (t.config["size_bytes"] + t.config["gsi_size_bytes"]) / GIB
            for t in tables if t.config["table_class"] == "STANDARD"
        )

        findings: list[RuleFinding] = []
        for t in tables:
            if is_ignored(t):
                self._skip(t, "*", "excluded by cost-scout:ignore tag")
                continue
            if t.status != "ACTIVE":
                self._skip(t, "*", f"table status {t.status}")
                continue
            gsis = scan.children(t.arn, "dynamodb:gsi")
            replicas = scan.children(t.arn, "dynamodb:replica")
            candidates = [
                self.d1_unused_table(t, gsis, replicas),
                self.d3_overprovisioned(t),
                self.d4_capacity_mode(t, gsis),
                self.d5_table_class(t, gsis),
                self.d6_autoscaling(t),
                self.d7_stream(t),
                *self.d8_backup_ttl(t),
            ]
            for g in gsis:
                candidates += [self.d2_unused_gsi(t, g), self.d3_overprovisioned(g, table=t),
                               self.d6_autoscaling(g, table=t)]
            for r in replicas:
                candidates.append(self.d7_replica(t, r))
            findings.extend(f for f in candidates if f is not None)

        kept, self.suppressed = dedupe(findings)
        d9 = self.d9_reserved_capacity(tables, kept)
        if d9:
            kept.append(d9)
        self.findings = kept

        console.print(
            f"[dim]\\[dynamodb][/dim] DynamoDBAnalyzer: [bold]{len(kept)}[/bold] finding(s) from "
            f"{len(tables)} table(s) ({len(self.suppressed)} folded into alternatives, "
            f"{len(self.skipped)} rule evaluation(s) inconclusive)."
        )
        return kept

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _skip(self, res: Resource, rule: str, reason: str) -> None:
        self.skipped.append(Skip(res.id, rule, reason))

    def _get(self, res, metric, stat="Sum", period=300):
        return self.scan.get(res, metric, stat, period)

    def _avg_provisioned(self, res: Resource, side: str, w: Window) -> float:
        vals = values_in(self._get(res, f"Provisioned{side}CapacityUnits", "Average"), w)
        if vals:
            return sum(vals) / len(vals)
        return float(res.config.get("rcu" if side == "Read" else "wcu", 0))

    def _changed_at(self, res: Resource) -> datetime | None:
        """Last manual capacity change; ignored when auto scaling owns the capacity."""
        if res.config.get("autoscaling"):
            return None
        stamps = [s for s in (res.config.get("last_increase"), res.config.get("last_decrease")) if s]
        return max(stamps) if stamps else None

    def _storage_savings(self, gb: float, table_class: str) -> float:
        if table_class != "STANDARD":
            return gb * self.p.storage(table_class)
        billable_total = max(0.0, self._std_storage_gb - self.p.free_storage_gb)
        return min(gb, billable_total) * self.p.storage(table_class)

    def _rates(self, res: Resource, side: str, w: Window) -> list[tuple[datetime, float]]:
        """Consumed units per second for every 5-minute interval (missing → 0)."""
        return [(t, v / 300.0) for t, v in points_in(self._get(res, f"Consumed{side}CapacityUnits"), w)]

    def _sim_autoscaled_units(self, res: Resource, side: str, w: Window, target: float) -> float:
        """Mean provisioned units if auto scaling tracked `target` hour by hour."""
        hmax = hourly(self._rates(res, side, w), "max")
        hours = max(1, int(w.hours))
        start = w.start.replace(minute=0, second=0, microsecond=0)
        caps = []
        for i in range(hours):
            h = start + timedelta(hours=i)
            caps.append(max(1, math.ceil(hmax.get(h, 0.0) / target)))
        return sum(caps) / len(caps)

    def _finding(self, res: Resource, table: Resource, **kw) -> RuleFinding:
        conf = kw.pop("confidence")
        savings = max(0.0, kw.pop("monthly_savings"))
        informational = kw.pop("informational", False)
        severity = kw.pop("severity", None) or severity_for(
            savings, conf, high_usd=self.cfg.high_severity_usd, informational=informational)
        return RuleFinding(
            resource_id=res.id, resource_type="dynamodb", severity=severity,
            monthly_savings=savings, confidence=conf, pricing_basis=self.p.basis,
            resource_arn=res.arn, region=res.region, root_arn=table.arn, **kw,
        )

    # ------------------------------------------------------------------
    # D1 — unused table
    # ------------------------------------------------------------------
    def d1_unused_table(self, t: Resource, gsis: list[Resource], replicas: list[Resource]):
        c = self.cfg
        w, why = resolve_window(end=self.end, window_days=c.unused_window_days,
                                min_days=c.unused_min_days, created_at=t.created_at)
        if not w:
            return self._skip(t, "D1", why)
        rs, ws = self._get(t, "ConsumedReadCapacityUnits"), self._get(t, "ConsumedWriteCapacityUnits")
        reads, writes = total(rs, w), total(ws, w)
        gsi_reads = sum(total(self._get(g, "ConsumedReadCapacityUnits"), w) for g in gsis)
        rep_activity = sum(total(self._get(r, m), w) for r in replicas
                           for m in ("ConsumedReadCapacityUnits", "ConsumedWriteCapacityUnits"))
        if reads or writes or gsi_reads or rep_activity:
            return None
        stream_calls = total(self._get(t, "SuccessfulRequestLatency", "SampleCount"), w)
        if stream_calls > 0:
            return self._skip(t, "D1", "guard: stream has active consumers")

        cfg, cls = t.config, t.config["table_class"]
        cov = max(coverage_in(rs, w), coverage_in(ws, w))
        conf = confidence_level(coverage=1.0, window_days=w.days, high_days=30, margin=1.0)
        notes = []
        if cov < 0.9:
            conf = downgrade(conf)
            notes.append("consumed-capacity metrics absent or sparse; treated as zero (§5.1)")

        capacity = 0.0
        if cfg["billing_mode"] == _PROV:
            for m in [t, *gsis]:
                capacity += (self._avg_provisioned(m, "Read", w) * self.p.rcu(cls)
                             + self._avg_provisioned(m, "Write", w) * self.p.wcu(cls)) * H
        size_gb = (cfg["size_bytes"] + cfg["gsi_size_bytes"]) / GIB
        storage = self._storage_savings(size_gb, cls)
        pitr = cfg["size_bytes"] / GIB * self.p.pitr_gb_month if cfg["pitr_status"] == "ENABLED" else 0.0
        replica_cost = 0.0
        for r in replicas:
            if cfg["billing_mode"] == _PROV:
                replica_cost += (r.config["rcu"] * self.p.rcu(cls)
                                 + r.config["wcu"] * self.p.replicated_wcu_hour) * H
            replica_cost += r.config["size_bytes"] / GIB * self.p.storage(r.config["table_class"])
        delete_savings = capacity + storage + pitr + replica_cost
        keep_savings = capacity + pitr

        last = last_active([rs, ws])
        constraints = ["Take an on-demand backup or export to S3 before deleting; restores create a new table."]
        severity = None
        if cfg["deletion_protection"]:
            constraints.append("Deletion protection is enabled — disable it deliberately before deleting.")
            conf, severity = downgrade(conf), "LOW"
        rep_txt = f" and its {len(replicas)} replica(s)" if replicas else ""
        return self._finding(
            t, t, rule_id="D1", issue_type="IDLE", action_kind="lifecycle_root",
            provenance=AWS if w.days >= 30 else AWS_AND_CONVENTION,
            confidence=conf, severity=severity, window_days=w.days,
            monthly_savings=delete_savings,
            description=(
                f"Table '{t.id}' had no reads and no writes for {w.days:.0f} days "
                f"(Σ reads = 0, Σ writes = 0, GSI reads = 0{', replicas idle' if replicas else ''}). "
                f"{cfg['item_count']:,} items, {size_gb:.2f} GiB stored, {cfg['billing_mode'].lower()} mode."
                + (f" Note: {'; '.join(notes)}." if notes else "")
            ),
            recommended_action=(
                f"Back up '{t.id}' (on-demand backup or S3 export), then delete it{rep_txt}. "
                f"If it must be kept, switch to on-demand and disable PITR "
                f"(saves ${keep_savings:,.2f}/mo instead)."
            ),
            evidence={
                "reads": reads, "writes": writes, "gsi_reads": gsi_reads,
                "replica_activity": rep_activity, "stream_getrecords_calls": stream_calls,
                "days_since_activity": (round((self.end - last).total_seconds() / 86400, 1)
                                        if last else f"> {w.days:.0f}"),
                "empty_table": cfg["size_bytes"] == 0, "metric_coverage": cov,
                "threshold": "Σ ConsumedRead = 0 AND Σ ConsumedWrite = 0 over 30 d",
                "savings_breakdown": {"capacity": capacity, "storage": storage,
                                      "pitr": pitr, "replicas": replica_cost},
            },
            constraints=constraints,
            alternatives=[f"D1-keep {t.id}: switch to on-demand + disable PITR (est. ${keep_savings:,.2f}/mo)"]
            if keep_savings > 0 and keep_savings < delete_savings else [],
        )

    # ------------------------------------------------------------------
    # D2 — unused GSI
    # ------------------------------------------------------------------
    def d2_unused_gsi(self, t: Resource, g: Resource):
        c = self.cfg
        w, why = resolve_window(end=self.end, window_days=c.unused_window_days,
                                min_days=c.unused_min_days, created_at=t.created_at)
        if not w:
            return self._skip(g, "D2", why)
        if g.status != "ACTIVE" or g.config["backfilling"]:
            return self._skip(g, "D2", "GSI is creating/backfilling")
        probes = [self._get(g, "ConsumedWriteCapacityUnits")]
        if g.config["billing_mode"] == _PROV:
            probes.append(self._get(g, "ProvisionedReadCapacityUnits", "Average"))
        if max(coverage_in(s, w) for s in probes) < 0.9:
            return self._skip(g, "D2", "insufficient data: GSI series too sparse to prove it existed all window")
        reads = total(self._get(g, "ConsumedReadCapacityUnits"), w)
        if reads > 0:
            return None

        cls = g.config["table_class"]
        gsi_writes = total(self._get(g, "ConsumedWriteCapacityUnits"), w)
        if g.config["billing_mode"] == _PROV:
            capacity = (self._avg_provisioned(g, "Read", w) * self.p.rcu(cls)
                        + self._avg_provisioned(g, "Write", w) * self.p.wcu(cls)) * H
        else:
            capacity = gsi_writes / w.hours * H / 1e6 * self.p.wru(cls)
        size_gb = g.config["size_bytes"] / GIB
        storage = self._storage_savings(size_gb, cls)
        conf = confidence_level(coverage=1.0, window_days=w.days, high_days=30, margin=1.0)
        return self._finding(
            g, t, rule_id="D2", issue_type="IDLE", action_kind="lifecycle_resource",
            provenance=AWS, confidence=conf, window_days=w.days,
            monthly_savings=capacity + storage,
            description=(
                f"GSI '{g.config['index_name']}' on '{t.id}' served no reads in {w.days:.0f} days but "
                f"absorbed {gsi_writes:,.0f} write units propagated from the base table and stores "
                f"{size_gb:.2f} GiB ({g.config['projection']} projection)."
            ),
            recommended_action=(
                f"Delete GSI '{g.config['index_name']}' from '{t.id}' after confirming no code path "
                f"(rare reports, batch jobs) queries it. Re-creating it later requires a full backfill."
            ),
            evidence={"gsi_reads": reads, "gsi_write_units": gsi_writes, "size_gib": size_gb,
                      "threshold": "Σ GSI ConsumedRead = 0 over 30 d (writes are not evidence of use)",
                      "savings_breakdown": {"capacity_or_writes": capacity, "storage": storage}},
        )

    # ------------------------------------------------------------------
    # D3 — over-provisioned capacity (provisioned mode; table or GSI)
    # ------------------------------------------------------------------
    def d3_overprovisioned(self, res: Resource, table: Resource | None = None):
        table = table or res
        c, cfg = self.cfg, res.config
        if cfg["billing_mode"] != _PROV:
            return None
        if cfg.get("backfilling"):
            return self._skip(res, "D3", "GSI backfilling")
        w, why = resolve_window(end=self.end, window_days=c.sizing_window_days, min_days=c.sizing_min_days,
                                created_at=res.created_at, changed_at=self._changed_at(res))
        if not w:
            return self._skip(res, "D3", why)
        throttles = total(self._get(res, "ReadThrottleEvents"), w) + total(self._get(res, "WriteThrottleEvents"), w)
        if throttles > 0:
            return self._skip(res, "D3", f"guard: {throttles:,.0f} throttle events (under-provisioned signal)")

        cls = cfg["table_class"]
        sides, covs, utils_p99 = {}, [], []
        for side, price in (("Read", self.p.rcu(cls)), ("Write", self.p.wcu(cls))):
            prov_s = self._get(res, f"Provisioned{side}CapacityUnits", "Average")
            cov = coverage_in(prov_s, w)
            if cov < 0.8:
                self._skip(res, f"D3-{side}", f"insufficient data: provisioned coverage {cov:.0%}")
                continue
            prov = dict(points_in(prov_s, w))
            rate_at = dict(self._rates(res, side, w))
            rates = [rate_at.get(ts, 0.0) for ts in prov]
            utils = [rate_at.get(ts, 0.0) / pv for ts, pv in prov.items() if pv > 0]
            util_p99, rate_p99 = percentile(utils, 99) or 0.0, percentile(rates, 99) or 0.0
            prov_mean = sum(prov.values()) / len(prov)
            auto = (cfg.get("autoscaling") or {}).get(side.lower())
            if auto and auto.get("min") is not None:
                floor = float(auto["min"])
                at_floor = [ts for ts, pv in prov.items() if pv <= floor + 1e-9]
                frac = len(at_floor) / len(prov)
                floor_util = percentile([rate_at.get(ts, 0.0) / floor for ts in at_floor], 99) if floor else None
                if frac < c.floor_binding_fraction or floor_util is None or floor_util > c.overprovisioned_util:
                    continue
                new_min = max(1, math.ceil(rate_p99 / c.target_util))
                if new_min >= floor:
                    continue
                new_mean = prov_mean - (floor - new_min) * frac
                sides[side] = {"mode": "autoscaling_min", "current": floor, "new": new_min,
                               "hours_at_floor_pct": frac * 100, "util_p99": util_p99,
                               "consumed_rate_p99": rate_p99, "saving": (prov_mean - new_mean) * price * H}
                utils_p99.append(floor_util)
            else:
                if util_p99 > c.overprovisioned_util:
                    continue
                new = max(1, math.ceil(rate_p99 / c.target_util))
                if new >= prov_mean:
                    continue
                sides[side] = {"mode": "fixed", "current": prov_mean, "new": new, "util_p99": util_p99,
                               "util_mean": sum(utils) / len(utils) if utils else 0.0,
                               "consumed_rate_p99": rate_p99, "saving": (prov_mean - new) * price * H}
                utils_p99.append(util_p99)
            covs.append(cov)
        if not sides:
            return None

        savings = sum(s["saving"] for s in sides.values())
        conf = confidence_level(coverage=min(covs), window_days=w.days, high_days=30, medium_days=21,
                                margin=margin_below(max(utils_p99), c.overprovisioned_util))
        unit = {"Read": "RCU", "Write": "WCU"}
        steps = []
        for side, s in sides.items():
            if s["mode"] == "autoscaling_min":
                steps.append(f"lower the auto scaling minimum {unit[side]} {s['current']:.0f}→{s['new']}")
            else:
                steps.append(f"set provisioned {unit[side]} {s['current']:.0f}→{s['new']}")
        if not cfg.get("autoscaling"):
            steps.append("enable auto scaling (70 % target) so peaks stay covered")
        label = "table" if res.resource_type == "dynamodb:table" else f"GSI on '{table.id}'"
        return self._finding(
            res, table, rule_id="D3", issue_type="OVER_PROVISIONED", action_kind="capacity",
            provenance=AWS_AND_CONVENTION, confidence=conf, window_days=w.days,
            monthly_savings=savings,
            description=(
                f"Provisioned {label} '{res.id}' uses at most "
                + ", ".join(f"{s['util_p99']:.1%} (p99) of {unit[k]}" for k, s in sides.items())
                + f" over {w.days:.0f} days with zero throttles; AWS treats < 20 % as over-provisioned."
                + (f" ({w.note})" if w.note else "")
            ),
            recommended_action=_sentence("; ".join(steps)),
            evidence={"sides": sides, "throttle_events": throttles,
                      "threshold": "p99 utilization ≤ 20 % [AWS]; new capacity = ceil(p99 rate ÷ 0.70) [Conv.]"},
            constraints=[
                "Capacity decreases are rate-limited per table per UTC day "
                f"(decreases already today: {cfg.get('decreases_today', 0)}).",
                "Savings are lower if this capacity is covered by reserved capacity.",
            ],
        )

    # ------------------------------------------------------------------
    # D4 — capacity mode mismatch (table + GSIs together)
    # ------------------------------------------------------------------
    def d4_capacity_mode(self, t: Resource, gsis: list[Resource]):
        c, cfg = self.cfg, t.config
        w, why = resolve_window(end=self.end, window_days=c.sizing_window_days, min_days=c.sizing_min_days,
                                created_at=t.created_at, changed_at=cfg.get("last_update_to_ppr"))
        if not w:
            return self._skip(t, "D4", why)
        cls, members = cfg["table_class"], [t, *gsis]
        reads = sum(total(self._get(m, "ConsumedReadCapacityUnits"), w) for m in members)
        writes = sum(total(self._get(m, "ConsumedWriteCapacityUnits"), w) for m in members)
        if reads + writes == 0:
            return None                      # unused → D1's territory
        od = (reads / 1e6 * self.p.rru(cls) + writes / 1e6 * self.p.wru(cls)) / w.hours * H
        sim = sum(
            (self._sim_autoscaled_units(m, "Read", w, c.target_util) * self.p.rcu(cls)
             + self._sim_autoscaled_units(m, "Write", w, c.target_util) * self.p.wcu(cls)) * H
            for m in members
        )
        hourly_units: dict = {}
        for m in members:
            for side in ("Read", "Write"):
                for h, v in hourly(points_in(self._get(m, f"Consumed{side}CapacityUnits"), w)).items():
                    hourly_units[h] = hourly_units.get(h, 0.0) + v
        hv = list(hourly_units.values())
        peak_to_mean = max(hv) / (sum(hv) / len(hv)) if hv and sum(hv) else 0.0
        constraints = ["Capacity-mode switches are limited (four per table per 24 h per the catalog)."]

        if cfg["billing_mode"] == _PROV:
            covs = [coverage_in(self._get(m, f"Provisioned{s}CapacityUnits", "Average"), w)
                    for m in members for s in ("Read", "Write")]
            if min(covs) < 0.8:
                return self._skip(t, "D4", "insufficient provisioned-capacity data")
            prov = sum((self._avg_provisioned(m, "Read", w) * self.p.rcu(cls)
                        + self._avg_provisioned(m, "Write", w) * self.p.wcu(cls)) * H for m in members)
            prov_units = sum(self._avg_provisioned(m, s, w) for m in members for s in ("Read", "Write"))
            util_mean = ((reads + writes) / (w.hours * 3600)) / prov_units if prov_units else 0.0
            best_provisioned = min(prov, sim)
            if not od < c.to_on_demand_margin * best_provisioned:
                return None
            savings = prov - od
            conf = confidence_level(coverage=min(covs), window_days=w.days, high_days=30, medium_days=21,
                                    margin=1 - od / best_provisioned)
            return self._finding(
                t, t, rule_id="D4", issue_type="CAPACITY_MODE", action_kind="capacity_root",
                provenance=AWS_AND_CONVENTION, confidence=conf, window_days=w.days,
                monthly_savings=savings,
                description=(
                    f"'{t.id}' (provisioned, mean utilization {util_mean:.1%}) would cost "
                    f"${od:,.2f}/mo on-demand vs ${prov:,.2f}/mo as provisioned today and "
                    f"${sim:,.2f}/mo even with ideal auto scaling — traffic is too sparse/spiky for "
                    f"provisioned capacity (AWS break-even ≈ 35 % utilization)."
                ),
                recommended_action=f"Switch '{t.id}' to on-demand (PAY_PER_REQUEST) capacity mode.",
                evidence={"cost_provisioned_now": prov, "cost_on_demand": od,
                          "cost_provisioned_autoscaled_sim": sim, "util_mean": util_mean,
                          "peak_to_mean_hourly": peak_to_mean, "reads": reads, "writes": writes,
                          "threshold": "on-demand < 0.9 × min(current, simulated auto-scaled provisioned)"},
                constraints=constraints,
            )

        # on-demand → provisioned
        if environment(t) == "nonprod":
            return self._skip(t, "D4", "non-production tables are AWS's recommended on-demand case")
        if not (sim < c.to_provisioned_margin * od and peak_to_mean < c.max_peak_to_mean):
            return None
        savings = od - sim
        rate_p50 = {s: percentile([r for m in members for _, r in self._rates(m, s, w)], 50) or 0.0
                    for s in ("Read", "Write")}
        conf = confidence_level(coverage=1.0, window_days=w.days, high_days=30, medium_days=21,
                                margin=1 - sim / od)
        return self._finding(
            t, t, rule_id="D4", issue_type="CAPACITY_MODE", action_kind="capacity_root",
            provenance=AWS_AND_CONVENTION, confidence=conf, window_days=w.days,
            monthly_savings=savings,
            description=(
                f"On-demand table '{t.id}' carries steady traffic (hourly peak/mean {peak_to_mean:.2f}): "
                f"${od:,.2f}/mo on-demand vs ≈ ${sim:,.2f}/mo provisioned with auto scaling at 70 % "
                f"(simulated hour by hour from observed consumption)."
            ),
            recommended_action=(
                f"Switch '{t.id}' to provisioned mode with auto scaling at a 70 % target "
                f"(start near {math.ceil(rate_p50['Read'] / c.target_util)} RCU / "
                f"{math.ceil(rate_p50['Write'] / c.target_util)} WCU minimum)."
            ),
            evidence={"cost_on_demand": od, "cost_provisioned_autoscaled_sim": sim,
                      "peak_to_mean_hourly": peak_to_mean, "reads": reads, "writes": writes,
                      "threshold": "simulated provisioned < 0.8 × on-demand AND peak/mean < 3"},
            constraints=constraints + ["The 20 % margin covers auto scaling lag and throttling risk; "
                                       "the simulation is optimistic about scale-in speed."],
        )

    # ------------------------------------------------------------------
    # D5 — table class
    # ------------------------------------------------------------------
    def d5_table_class(self, t: Resource, gsis: list[Resource]):
        c, cfg = self.cfg, t.config
        w, why = resolve_window(end=self.end, window_days=c.sizing_window_days,
                                min_days=c.sizing_min_days, created_at=t.created_at)
        if not w:
            return self._skip(t, "D5", why)
        members = [t, *gsis]
        size_gb = (cfg["size_bytes"] + cfg["gsi_size_bytes"]) / GIB
        reads = sum(total(self._get(m, "ConsumedReadCapacityUnits"), w) for m in members)
        writes = sum(total(self._get(m, "ConsumedWriteCapacityUnits"), w) for m in members)

        def cost(cls: str) -> tuple[float, float]:
            storage = size_gb * self.p.storage(cls)
            if cfg["billing_mode"] == _PROV:
                thr = sum((self._avg_provisioned(m, "Read", w) * self.p.rcu(cls)
                           + self._avg_provisioned(m, "Write", w) * self.p.wcu(cls)) * H for m in members)
            else:
                thr = (reads / 1e6 * self.p.rru(cls) + writes / 1e6 * self.p.wru(cls)) / w.hours * H
            return storage, thr

        cur = cfg["table_class"]
        other = "STANDARD_INFREQUENT_ACCESS" if cur == "STANDARD" else "STANDARD"
        s_cur, t_cur = cost(cur)
        s_oth, t_oth = cost(other)
        total_cur, total_oth = s_cur + t_cur, s_oth + t_oth
        if total_cur <= 0 or total_oth >= total_cur * (1 - c.class_hysteresis):
            return None
        share = s_cur / total_cur
        constraints = ["Table class can be changed at most twice per 30 days.",
                       "Standard-class figures ignore the 25 GB/Region free tier."]
        if other != "STANDARD":
            constraints.append("Standard-IA tables cannot use reserved capacity.")
        return self._finding(
            t, t, rule_id="D5", issue_type="TABLE_CLASS", action_kind="storage",
            provenance=AWS_AND_CONVENTION,
            confidence=confidence_level(coverage=1.0, window_days=w.days, high_days=30, medium_days=21,
                                        margin=1 - total_oth / total_cur),
            window_days=w.days, monthly_savings=total_cur - total_oth,
            description=(
                f"Storage is {share:.0%} of '{t.id}' cost ({size_gb:,.1f} GiB). "
                f"{cur} ≈ ${total_cur:,.2f}/mo vs {other} ≈ ${total_oth:,.2f}/mo "
                f"(AWS: Standard-IA pays off when storage is ≳ 50 % of table cost)."
            ),
            recommended_action=f"Change the table class of '{t.id}' to {other} (UpdateTable, no downtime).",
            evidence={"storage_share": share, "size_gib": size_gb,
                      "current": {"class": cur, "storage": s_cur, "throughput": t_cur},
                      "alternative": {"class": other, "storage": s_oth, "throughput": t_oth},
                      "threshold": "alternative class cheaper by > 10 %"},
            constraints=constraints,
        )

    # ------------------------------------------------------------------
    # D6 — auto scaling misconfiguration
    # ------------------------------------------------------------------
    def d6_autoscaling(self, res: Resource, table: Resource | None = None):
        table = table or res
        c, cfg = self.cfg, res.config
        if cfg["billing_mode"] != _PROV:
            return None
        w, why = resolve_window(end=self.end, window_days=c.sizing_window_days, min_days=c.sizing_min_days,
                                created_at=res.created_at, changed_at=self._changed_at(res))
        if not w:
            return self._skip(res, "D6", why)
        throttles = total(self._get(res, "ReadThrottleEvents"), w) + total(self._get(res, "WriteThrottleEvents"), w)
        if throttles > 0:
            # §12: any under-provisioned signal blocks recommendations that lower capacity
            return self._skip(res, "D6", f"guard: {throttles:,.0f} throttle events — fix peaks before tuning")
        cls, auto = cfg["table_class"], cfg.get("autoscaling") or {}
        unit = {"Read": "RCU", "Write": "WCU"}
        sides, steps = {}, []
        for side, price in (("Read", self.p.rcu(cls)), ("Write", self.p.wcu(cls))):
            if coverage_in(self._get(res, f"Provisioned{side}CapacityUnits", "Average"), w) < 0.8:
                continue
            prov_mean = self._avg_provisioned(res, side, w)
            hmean = list(hourly(self._rates(res, side, w), "mean").values())
            policy = auto.get(side.lower())
            case = None
            if not policy:
                ratio = max(hmean) / (sum(hmean) / len(hmean)) if hmean and sum(hmean) else 0.0
                if ratio > c.variable_load_ratio:
                    case = ("no_policy", ratio)
            elif policy.get("target") is not None and policy["target"] < c.min_autoscaling_target:
                case = ("low_target", policy["target"])
            if not case:
                continue
            sim = self._sim_autoscaled_units(res, side, w, c.target_util)
            saving = (prov_mean - sim) * price * H
            if saving <= 0:
                continue
            p50 = percentile([r for _, r in self._rates(res, side, w)], 50) or 0.0
            new_min = max(1, math.ceil(p50 / c.target_util))
            sides[side] = {"case": case[0], "value": case[1], "provisioned_mean": prov_mean,
                           "simulated_mean": sim, "saving": saving, "suggested_min": new_min}
            steps.append(
                f"register {unit[side]} auto scaling (70 % target, min ≈ {new_min})" if case[0] == "no_policy"
                else f"raise the {unit[side]} auto scaling target from {case[1]:.0f} % to 70 %")
        if not sides:
            return None
        return self._finding(
            res, table, rule_id="D6", issue_type="AUTOSCALING", action_kind="capacity",
            provenance=AWS_AND_CONVENTION,
            confidence=confidence_level(coverage=1.0, window_days=w.days, high_days=30, medium_days=21),
            window_days=w.days, monthly_savings=sum(s["saving"] for s in sides.values()),
            description=(
                f"'{res.id}': " + "; ".join(
                    f"{unit[k]} has no auto scaling despite hourly peak/mean {s['value']:.1f}"
                    if s["case"] == "no_policy" else f"{unit[k]} auto scaling target is only {s['value']:.0f} %"
                    for k, s in sides.items())
                + ". Savings simulated against observed consumption."
            ),
            recommended_action=_sentence("; ".join(steps)),
            evidence={"sides": sides,
                      "threshold": "no policy with peak/mean > 2, or target < 50 % [Conv.]; AWS range 20–90 %"},
        )

    # ------------------------------------------------------------------
    # D7 — replicas and streams
    # ------------------------------------------------------------------
    def d7_replica(self, t: Resource, r: Resource):
        c = self.cfg
        w, why = resolve_window(end=self.end, window_days=c.unused_window_days,
                                min_days=c.unused_min_days, created_at=t.created_at)
        if not w:
            return self._skip(r, "D7", why)
        reads = total(self._get(r, "ConsumedReadCapacityUnits"), w)
        if reads > 0:
            return None
        if has_dr_tag(t) or has_dr_tag(r):
            return self._skip(r, "D7", "tagged as disaster-recovery replica")
        cls = r.config["table_class"]
        if r.config["billing_mode"] == _PROV:
            capacity = (r.config["rcu"] * self.p.rcu(cls) + r.config["wcu"] * self.p.replicated_wcu_hour) * H
        else:
            base_writes = total(self._get(t, "ConsumedWriteCapacityUnits"), w)
            capacity = base_writes / w.hours * H / 1e6 * self.p.replicated_wru_million
        storage = r.config["size_bytes"] / GIB * self.p.storage(cls)
        conf = min(confidence_level(coverage=1.0, window_days=w.days, high_days=30, margin=1.0),
                   "MEDIUM", key=["LOW", "MEDIUM", "HIGH"].index)
        return self._finding(
            r, t, rule_id="D7", issue_type="IDLE", action_kind="lifecycle_resource",
            provenance=CONVENTION, confidence=conf, window_days=w.days,
            monthly_savings=capacity + storage,
            description=(
                f"Global-table replica of '{t.id}' in {r.region} served no reads in {w.days:.0f} days "
                f"but still pays replicated writes and {r.config['size_bytes'] / GIB:.2f} GiB of storage."
            ),
            recommended_action=(
                f"Remove the {r.region} replica of '{t.id}' if it is not a DR or multi-Region write target "
                f"(UpdateTable → ReplicaUpdates Delete)."
            ),
            evidence={"replica_reads": reads, "replica_region": r.region,
                      "savings_breakdown": {"replicated_writes_and_capacity": capacity, "storage": storage},
                      "threshold": "Σ replica reads = 0 over 30 d and no DR tag [Conv.]"},
            constraints=["AWS publishes no idle rule for replicas — confirm the DR / write-locality policy.",
                         "Confirm no application writes originate in this Region."],
        )

    def d7_stream(self, t: Resource):
        cfg = t.config
        if not (cfg["stream_enabled"] and cfg.get("stream_label")) or not self.cfg.report_zero_savings:
            return None
        w, why = resolve_window(end=self.end, window_days=self.cfg.unused_window_days,
                                min_days=self.cfg.unused_min_days, created_at=t.created_at)
        if not w:
            return self._skip(t, "D7-stream", why)
        calls = total(self._get(t, "SuccessfulRequestLatency", "SampleCount"), w)
        if calls > 0:
            return None
        return self._finding(
            t, t, rule_id="D7", issue_type="UNUSED_STREAM", action_kind="hygiene",
            provenance=CONVENTION, confidence="MEDIUM", informational=True,
            window_days=w.days, monthly_savings=0.0,
            description=(
                f"DynamoDB Stream on '{t.id}' had no GetRecords calls in {w.days:.0f} days. Streams are "
                f"billed only on reads, so this saves $0 — it removes unused configuration."
            ),
            recommended_action=f"Disable the stream on '{t.id}' after checking for Lambda triggers / KCL consumers.",
            evidence={"getrecords_calls": calls, "stream_label": cfg["stream_label"]},
        )

    # ------------------------------------------------------------------
    # D8 — backup & TTL hygiene
    # ------------------------------------------------------------------
    def d8_backup_ttl(self, t: Resource) -> list[RuleFinding | None]:
        cfg, out = t.config, []
        parts, savings, ev = [], 0.0, {}
        env = environment(t)
        if cfg["pitr_status"] == "ENABLED" and env == "nonprod":
            pitr = cfg["size_bytes"] / GIB * self.p.pitr_gb_month
            savings += pitr
            parts.append("disable point-in-time recovery (non-production table)")
            ev["pitr_monthly"] = pitr
        old = [b for b in cfg["backups"] if b["type"] == "USER" and b["created"]
               and (self.end - b["created"]).days > self.cfg.backup_age_days]
        if old:
            gb = sum(b["size_bytes"] for b in old) / GIB
            savings += gb * self.p.backup_gb_month
            parts.append(f"delete or archive {len(old)} on-demand backup(s) older than {self.cfg.backup_age_days} d")
            ev["old_backups"] = [{"name": b["name"], "age_days": (self.end - b["created"]).days,
                                  "size_gib": b["size_bytes"] / GIB} for b in old]
        if parts:
            out.append(self._finding(
                t, t, rule_id="D8", issue_type="BACKUP", action_kind="hygiene",
                provenance=CONVENTION, confidence="HIGH", window_days=0, monthly_savings=savings,
                description=f"'{t.id}' ({env}): " + "; ".join(parts) + ".",
                recommended_action=_sentence("; ".join(parts)),
                evidence={**ev, "environment": env,
                          "threshold": "PITR on non-prod; USER backups older than 90 d [Conv.]"},
                constraints=["Check the backup-retention policy before deleting backups."],
            ))

        tokens = set(t.id.lower().replace("_", "-").split("-"))
        if (self.cfg.report_zero_savings and cfg["ttl_status"] in ("DISABLED", None)
                and tokens & _TTL_HINTS and cfg["size_bytes"] > GIB):
            out.append(self._finding(
                t, t, rule_id="D8", issue_type="TTL", action_kind="hygiene",
                provenance=CONVENTION, confidence="LOW", informational=True,
                window_days=0, monthly_savings=0.0,
                description=(
                    f"'{t.id}' looks like time-bound data ({cfg['size_bytes'] / GIB:.1f} GiB) but TTL is "
                    f"disabled. TTL deletes are free; savings depend on how much data has expired."
                ),
                recommended_action=f"Consider enabling TTL on '{t.id}' with an expiry attribute.",
                evidence={"ttl_status": cfg["ttl_status"], "size_gib": cfg["size_bytes"] / GIB},
            ))
        return out

    # ------------------------------------------------------------------
    # D9 — reserved capacity (evaluated last)
    # ------------------------------------------------------------------
    def d9_reserved_capacity(self, tables: list[Resource], kept: list[RuleFinding]):
        c = self.cfg
        blocked_roots = {f.root_arn for f in kept if f.rule_id in ("D1", "D3", "D4", "D6")}
        blocked_res = {f.resource_arn for f in kept if f.rule_id in ("D2", "D3", "D6")}
        eligible = [t for t in tables if t.config["billing_mode"] == _PROV
                    and t.config["table_class"] == "STANDARD" and t.status == "ACTIVE"
                    and not is_ignored(t) and t.arn not in blocked_roots]
        members = [m for t in eligible for m in [t, *self.scan.children(t.arn, "dynamodb:gsi")]
                   if m.arn not in blocked_res]
        sums = {"Read": {}, "Write": {}}
        for m in members:
            for side in sums:
                s = self._get(m, f"Provisioned{side}CapacityUnits", "Average", 3600)
                for ts, v in (s.points if s else []):
                    sums[side][ts] = sums[side].get(ts, 0.0) + v
        expected_hours = (self.end - (self.end - timedelta(days=60))).total_seconds() / 3600
        cov = len(sums["Read"]) / expected_hours if expected_hours else 0.0
        lot = c.reserved_lot
        p10 = {s: percentile(list(v.values()), c.commitment_percentile) or 0.0 for s, v in sums.items()}
        units = {s: int(p10[s] // lot) * lot for s in p10}
        est = (units["Read"] * (self.p.rcu_hour - self.p.reserved_rcu_hour)
               + units["Write"] * (self.p.wcu_hour - self.p.reserved_wcu_hour)) * H

        ce = self.scan.extras.get("ce_reserved_capacity")
        if ce is not None:
            if ce["monthly_savings"] <= 0:
                return None
            savings, provenance, source = ce["monthly_savings"], AWS, (
                f"Cost Explorer recommendation (60-day lookback, 1-year, {ce['scope']} scope; "
                f"net of existing reservations)")
            constraints = []
        elif units["Read"] + units["Write"] >= lot:
            savings, provenance, source = est, CONVENTION, "regional p10 of hourly provisioned units over 60 d"
            constraints = ["Existing reserved capacity has no public describe API — net it out in the "
                           "Billing console before purchasing."]
        else:
            return None

        pseudo = Resource(arn=f"dynamodb-reserved-capacity:{self.scan.region}",
                          id=f"reserved-capacity ({self.scan.region})", service="dynamodb",
                          region=self.scan.region, status="n/a", resource_type="dynamodb:commitment",
                          created_at=None)
        conf = confidence_level(coverage=cov, window_days=60, high_days=60, medium_days=30)
        if provenance == AWS:
            conf = "HIGH"
        return self._finding(
            pseudo, pseudo, rule_id="D9", issue_type="COMMITMENT", action_kind="commitment",
            provenance=provenance, confidence=conf,
            severity="MEDIUM" if savings > 0 and conf != "LOW" else "LOW",
            window_days=60, monthly_savings=savings,
            description=(
                f"{len(members)} steady provisioned Standard-class table/GSI capacity series in "
                f"{self.scan.region} hold ≥ {p10['Read']:,.0f} RCU and ≥ {p10['Write']:,.0f} WCU 90 % of "
                f"hours. Source: {source}."
            ),
            recommended_action=(
                f"Purchase 1-year DynamoDB reserved capacity in {self.scan.region}: "
                f"{units['Read']} RCU and {units['Write']} WCU (100-unit lots) — after acting on the open "
                f"capacity findings."
            ),
            evidence={"p10_rcu": p10["Read"], "p10_wcu": p10["Write"], "reserve_rcu": units["Read"],
                      "reserve_wcu": units["Write"], "convention_estimate": est, "hourly_coverage": cov,
                      "tables": [t.id for t in eligible], "excluded_with_open_findings": len(blocked_roots)},
            constraints=constraints + ["Reserved capacity is billed whether used or not for the full term."],
        )
