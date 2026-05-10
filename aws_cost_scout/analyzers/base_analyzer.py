"""
analyzers/base_analyzer.py
--------------------------
Abstract base class and shared data structures for every cost analyzer.

All analyzers produce a list of Finding objects.  The Finding schema is the
single contract between analyzers and the recommendation / reporting layers:

    resource_id       : AWS identifier (e.g. DBInstanceIdentifier, TableName)
    resource_type     : "rds" | "dynamodb"
    issue_type        : "IDLE" | "OVER_PROVISIONED"
    severity          : "HIGH" | "MEDIUM" | "LOW"
    description       : Human-readable explanation of the finding
    monthly_savings   : Estimated USD saved per month if the action is taken
    recommended_action: What the operator should do
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Shared pricing tables (approximate on-demand, us-east-1, single-AZ,
# MySQL/PostgreSQL).  Defined here so every analyzer imports from one place.
# ---------------------------------------------------------------------------

# Monthly cost (USD) per RDS instance class
RDS_MONTHLY_PRICE: dict[str, float] = {
    "db.t3.micro":   12.41,
    "db.t3.small":   24.82,
    "db.t3.medium":  49.64,
    "db.t3.large":   99.28,
    "db.t3.xlarge":  198.56,
    "db.t3.2xlarge": 397.12,
    "db.m5.large":   125.28,
    "db.m5.xlarge":  250.56,
    "db.m5.2xlarge": 501.12,
    "db.m5.4xlarge": 1_002.24,
    "db.r5.large":   175.20,
    "db.r5.xlarge":  350.40,
    "db.r5.2xlarge": 700.80,
}

# One logical step down per instance class.
# Cross-family downsizes (e.g. m5.large → t3.large) are intentional —
# t3 is burstable and cheaper for low-throughput workloads.
RDS_DOWNSIZE_MAP: dict[str, str] = {
    "db.t3.small":   "db.t3.micro",
    "db.t3.medium":  "db.t3.small",
    "db.t3.large":   "db.t3.medium",
    "db.t3.xlarge":  "db.t3.large",
    "db.t3.2xlarge": "db.t3.xlarge",
    "db.m5.large":   "db.t3.large",   # switch family for big savings
    "db.m5.xlarge":  "db.m5.large",
    "db.m5.2xlarge": "db.m5.xlarge",
    "db.m5.4xlarge": "db.m5.2xlarge",
    "db.r5.large":   "db.m5.large",
    "db.r5.xlarge":  "db.r5.large",
    "db.r5.2xlarge": "db.r5.xlarge",
}

# Numeric rank for each severity level (lower = more urgent)
_SEVERITY_RANK: dict[str, int] = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}


# ---------------------------------------------------------------------------
# Finding — the universal output unit for every analyzer
# ---------------------------------------------------------------------------

@dataclass
class Finding:
    """A single cost-optimisation opportunity discovered by an analyzer."""

    resource_id: str
    resource_type: str       # "rds" | "dynamodb"
    issue_type: str          # "IDLE" | "OVER_PROVISIONED"
    severity: str            # "HIGH" | "MEDIUM" | "LOW"
    description: str
    monthly_savings: float   # USD
    recommended_action: str

    def to_dict(self) -> dict:
        return {
            "resource_id":       self.resource_id,
            "resource_type":     self.resource_type,
            "issue_type":        self.issue_type,
            "severity":          self.severity,
            "description":       self.description,
            "monthly_savings":   round(self.monthly_savings, 2),
            "recommended_action": self.recommended_action,
        }

    @property
    def severity_rank(self) -> int:
        """Lower is more urgent (HIGH=0, MEDIUM=1, LOW=2)."""
        return _SEVERITY_RANK.get(self.severity, 99)


# ---------------------------------------------------------------------------
# BaseAnalyzer — ABC every analyzer must subclass
# ---------------------------------------------------------------------------

class BaseAnalyzer(ABC):
    """
    Contract for all cost analyzers.

    Subclasses implement ``analyze(db_data, metrics)`` and return a list of
    Finding objects.  An empty list means the checked resources look healthy.
    """

    @abstractmethod
    def analyze(self, db_data: dict, metrics: dict) -> list[Finding]:
        """
        Examine resources and return cost-saving findings.

        Parameters
        ----------
        db_data : dict
            Output of DatabaseCollector.collect() with keys "rds" and "dynamodb".
        metrics : dict
            Output of CloudWatchCollector.collect(), keyed by resource ID.

        Returns
        -------
        list[Finding]
            Zero or more findings.
        """

    # ------------------------------------------------------------------
    # Shared stat helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _avg(datapoints: list[dict], key: str = "average") -> float:
        """Mean of a metric series; 0.0 when the series is empty."""
        if not datapoints:
            return 0.0
        return sum(dp[key] for dp in datapoints) / len(datapoints)

    @staticmethod
    def _max(datapoints: list[dict], key: str = "average") -> float:
        """Max of a metric series; 0.0 when the series is empty."""
        if not datapoints:
            return 0.0
        return max(dp[key] for dp in datapoints)
