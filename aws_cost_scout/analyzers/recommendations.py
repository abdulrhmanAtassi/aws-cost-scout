"""
analyzers/recommendations.py
-----------------------------
Orchestrates all analyzers and consolidates their findings into a single
sorted RecommendationReport.

Usage
-----
    from aws_cost_scout.analyzers.recommendations import RecommendationEngine

    engine = RecommendationEngine()
    report = engine.run(db_data, metrics)
    print(f"Potential savings: ${report.total_monthly_savings:.2f}/month")
"""

from dataclasses import dataclass, field

from rich.console import Console

from aws_cost_scout.analyzers.base_analyzer import BaseAnalyzer, Finding
from aws_cost_scout.analyzers.idle_detector import IdleDetector
from aws_cost_scout.analyzers.overprovisioned import OverprovisionedDetector

console = Console(stderr=True)

_SEVERITY_RANK: dict[str, int] = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}


@dataclass
class RecommendationReport:
    """
    Consolidated output of the recommendation engine.

    findings              — sorted HIGH → MEDIUM → LOW, then by resource_id
    total_monthly_savings — sum of monthly_savings across all findings (USD)
    count_idle            — number of IDLE findings
    count_overprovisioned — number of OVER_PROVISIONED findings
    count_high            — number of HIGH-severity findings
    count_medium          — number of MEDIUM-severity findings
    """

    findings:              list[Finding] = field(default_factory=list)
    total_monthly_savings: float         = 0.0
    count_idle:            int           = 0
    count_overprovisioned: int           = 0
    count_high:            int           = 0
    count_medium:          int           = 0

    def to_dict(self) -> dict:
        return {
            "findings":              [f.to_dict() for f in self.findings],
            "total_monthly_savings": round(self.total_monthly_savings, 2),
            "count_idle":            self.count_idle,
            "count_overprovisioned": self.count_overprovisioned,
            "count_high":            self.count_high,
            "count_medium":          self.count_medium,
        }


class RecommendationEngine:
    """
    Runs all registered analyzers and returns one consolidated report.

    Adding a new analyzer is a one-line change here — every downstream
    layer (CLI, reporter, AI) picks it up automatically.
    """

    def __init__(self) -> None:
        self._analyzers: list[BaseAnalyzer] = [
            IdleDetector(),
            OverprovisionedDetector(),
        ]

    def run(self, db_data: dict, metrics: dict) -> RecommendationReport:
        """
        Execute every analyzer and consolidate the results.

        Parameters
        ----------
        db_data : dict
            Output of DatabaseCollector.collect().
        metrics : dict
            Output of CloudWatchCollector.collect().
        """
        console.print("[bold cyan][*][/bold cyan] Running recommendation engine…")

        all_findings: list[Finding] = []
        for analyzer in self._analyzers:
            all_findings.extend(analyzer.analyze(db_data, metrics))

        # HIGH first; within the same severity sort by resource_id for
        # a deterministic, stable output order.
        all_findings.sort(
            key=lambda f: (_SEVERITY_RANK.get(f.severity, 99), f.resource_id)
        )

        report = RecommendationReport(
            findings=all_findings,
            total_monthly_savings=sum(f.monthly_savings for f in all_findings),
            count_idle=sum(1 for f in all_findings if f.issue_type == "IDLE"),
            count_overprovisioned=sum(
                1 for f in all_findings if f.issue_type == "OVER_PROVISIONED"
            ),
            count_high=sum(1 for f in all_findings if f.severity == "HIGH"),
            count_medium=sum(1 for f in all_findings if f.severity == "MEDIUM"),
        )

        console.print(
            f"[green][+][/green] Analysis complete — "
            f"[bold]{len(report.findings)}[/bold] finding(s): "
            f"[red]{report.count_high} HIGH[/red], "
            f"[yellow]{report.count_medium} MEDIUM[/yellow]. "
            f"Potential savings: "
            f"[bold green]${report.total_monthly_savings:.2f}[/bold green]/month."
        )

        return report
