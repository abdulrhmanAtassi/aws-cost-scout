"""
analyzers/overprovisioned.py
-----------------------------
Detects RDS instances that are consistently larger than their workload needs.

Rule
----
  If PEAK CPUUtilization over the past 7 days never exceeds 40 %, the instance
  has unused headroom → flag as OVER_PROVISIONED.

  Using the peak (not the average) keeps this check conservative: workloads
  with occasional bursts will NOT be flagged even if their daily average is low.

Severity
--------
  Always MEDIUM — wasteful but not urgent.

Monthly savings = price difference between current and next-size-down class.
"""

from rich.console import Console

from aws_cost_scout.analyzers.base_analyzer import (
    BaseAnalyzer,
    Finding,
    RDS_MONTHLY_PRICE,
    RDS_DOWNSIZE_MAP,
)

console = Console(stderr=True)

CPU_OVERPROVISIONED_THRESHOLD: float = 40.0  # percent


class OverprovisionedDetector(BaseAnalyzer):
    """Flags RDS instances that are consistently over-sized."""

    def analyze(self, db_data: dict, metrics: dict) -> list[Finding]:
        findings: list[Finding] = []

        for inst in db_data.get("rds", []):
            finding = self._check_rds(inst, metrics)
            if finding:
                findings.append(finding)

        console.print(
            f"[dim][overprovisioned][/dim] OverprovisionedDetector: "
            f"[bold]{len(findings)}[/bold] over-provisioned finding(s) from "
            f"{len(db_data.get('rds', []))} RDS instance(s)."
        )
        return findings

    def _check_rds(self, inst: dict, metrics: dict) -> Finding | None:
        rid        = inst["id"]
        cpu_series = metrics.get(rid, {}).get("CPUUtilization", [])

        if not cpu_series:
            return None

        peak_cpu = self._max(cpu_series)
        avg_cpu  = self._avg(cpu_series)

        if peak_cpu >= CPU_OVERPROVISIONED_THRESHOLD:
            return None

        instance_class = inst["class"]
        target_class   = RDS_DOWNSIZE_MAP.get(instance_class)

        # Already at the smallest known class — no downsize path available
        if not target_class:
            return None

        current_price   = RDS_MONTHLY_PRICE.get(instance_class, 0.0)
        target_price    = RDS_MONTHLY_PRICE.get(target_class, 0.0)
        monthly_savings = current_price - target_price

        return Finding(
            resource_id=rid,
            resource_type="rds",
            issue_type="OVER_PROVISIONED",
            severity="MEDIUM",
            description=(
                f"RDS instance '{rid}' ({instance_class}) is over-provisioned: "
                f"peak CPU {peak_cpu:.1f}%, avg {avg_cpu:.1f}% — "
                f"never reached the {CPU_OVERPROVISIONED_THRESHOLD}% threshold "
                f"over the past 7 days."
            ),
            monthly_savings=monthly_savings,
            recommended_action=(
                f"Downsize '{rid}' from {instance_class} to {target_class}. "
                f"Test on a non-production clone first. "
                f"Estimated saving: ${monthly_savings:.2f}/month."
            ),
        )
