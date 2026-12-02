"""
analyzers/idle_detector.py
--------------------------
Detects RDS instances with no meaningful activity over the past 7 days.

Rules
-----
  CPU_IDLE   : 7-day average CPUUtilization  < 5 %
  CONN_IDLE  : 7-day average DatabaseConnections < 1

Severity
--------
  Both rules fire  → HIGH   (almost certainly unused — stop or delete it)
  One rule fires   → MEDIUM (investigate before taking action)

Monthly savings = full on-demand cost of the instance class.
"""

from rich.console import Console

from aws_cost_scout.analyzers.base_analyzer import BaseAnalyzer, Finding, RDS_MONTHLY_PRICE

console = Console(stderr=True)

CPU_IDLE_THRESHOLD: float  = 5.0   # percent
CONN_IDLE_THRESHOLD: float = 1.0   # average connection count


class IdleDetector(BaseAnalyzer):
    """Flags RDS instances that appear idle."""

    def analyze(self, db_data: dict, metrics: dict) -> list[Finding]:
        findings: list[Finding] = []

        for inst in db_data.get("rds", []):
            finding = self._check_rds(inst, metrics)
            if finding:
                findings.append(finding)

        console.print(
            f"[dim][idle][/dim] IdleDetector: "
            f"[bold]{len(findings)}[/bold] idle finding(s) from "
            f"{len(db_data.get('rds', []))} RDS instance(s)."
        )
        return findings

    def _check_rds(self, inst: dict, metrics: dict) -> Finding | None:
        rid = inst["id"]
        resource_metrics = metrics.get(rid, {})

        avg_cpu  = self._avg(resource_metrics.get("CPUUtilization", []))
        avg_conn = self._avg(resource_metrics.get("DatabaseConnections", []))

        cpu_idle  = avg_cpu  < CPU_IDLE_THRESHOLD
        conn_idle = avg_conn < CONN_IDLE_THRESHOLD

        if not (cpu_idle or conn_idle):
            return None

        severity     = "HIGH" if (cpu_idle and conn_idle) else "MEDIUM"
        monthly_cost = RDS_MONTHLY_PRICE.get(inst["class"], 0.0)

        reasons: list[str] = []
        if cpu_idle:
            reasons.append(f"avg CPU {avg_cpu:.1f}% (threshold < {CPU_IDLE_THRESHOLD}%)")
        if conn_idle:
            reasons.append(f"avg connections {avg_conn:.1f} (threshold < {CONN_IDLE_THRESHOLD})")

        return Finding(
            resource_id=rid,
            resource_type="rds",
            issue_type="IDLE",
            severity=severity,
            description=(
                f"RDS instance '{rid}' ({inst['class']}) appears idle over the last "
                f"7 days: {'; '.join(reasons)}."
            ),
            monthly_savings=monthly_cost,
            recommended_action=(
                f"Stop or terminate '{rid}'. "
                "For dev/test instances, schedule automatic stop outside business hours."
            ),
        )
