from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime

@dataclass
class Resource:
    arn: str
    id: str
    service: str                 # "rds" | "dynamodb" | later "aurora", "opensearch", "docdb"
    region: str
    status: str
    resource_type: str
    created_at: datetime | None
    config: dict = field(default_factory=dict)
    tags: dict = field(default_factory=dict)
    parent_arn: str | None = None    # e.g. Aurora member -> its cluster


@dataclass(frozen=True)
class MetricSpec:
    namespace: str               # "AWS/RDS"
    metric: str                  # "DatabaseConnections"
    dimensions: tuple            # (("DBInstanceIdentifier", "my-db"),)
    statistic: str               # "Maximum" | "Average" | "Sum"
    period_s: int                # 300 or 86400
    window_days: int             # 14 or 30


@dataclass
class MetricSeries:
    arn: str
    spec: MetricSpec
    start: datetime
    end: datetime
    points: list[tuple[datetime, float]] = field(default_factory=list)

    @property
    def expected_points(self) -> int:
        return int((self.end - self.start).total_seconds() // self.spec.period_s)

    @property
    def coverage(self) -> float:
        return len(self.points) / self.expected_points if self.expected_points else 0.0

    def values(self) -> list[float]:
        return [v for _, v in self.points]
    
@dataclass
class MetricAggregate:
    """Summary of one MetricSeries: what the rules actually read."""
    metric: str                        # "CPUUtilization", or "ReadIOPS+WriteIOPS" for combined
    statistic: str                     # the CloudWatch stat the points came from ("Maximum", ...)
    window_days: int
    coverage: float                    # observed points / expected points (0.0 – 1.0)
    count: int                         # number of points actually present
    p1: float | None = None            # low percentiles: for gauges like FreeableMemory
    p5: float | None = None
    p50: float | None = None
    p95: float | None = None
    p99: float | None = None
    max: float | None = None
    mean: float | None = None
    min: float | None = None
    sum: float | None = None
    zero_share: float | None = None           # share of points equal to 0 (A4: hours with no connections)
    min_share: float | None = None            # share of points at the series minimum (A4: hours at the ACU floor)
    slope_per_day: float | None = None        # least-squares trend (units per day); R4 growth
    days_since_nonzero: float | None = None   # None = no non-zero value in the whole window
    hours_at_floor: float | None = None       # only filled when a floor is given (Aurora ACU)

    @property
    def has_data(self) -> bool:
        return self.count > 0
    
    
    
@dataclass
class Finding:
    rule_id: str                # "R1"                        which rule fired
    arn: str                    # "arn:...:db:dev-mysql-small" which resource
    resource_id: str            # "dev-mysql-small"            short name for the report
    title: str                  # "Idle DB instance"
    severity: str               # "HIGH" | "MEDIUM" | "LOW"    how urgent
    confidence: str             # "HIGH" | "MEDIUM" | "LOW"    how sure we are (data amount)
    evidence: dict              # {"connections max": (0, 0), "CPU p99 %": (3.0, 5.0), ...}
    window_days: int            # 14                           how far back we looked
    provenance: str             # "[AWS] Trusted Advisor + [Convention]"  where the threshold comes from
    action: str                 # "Snapshot, then stop or delete"
    savings_monthly: float | None = None   # 12.41 ($/month); None if no price available
    pricing_basis: str = ""     # "On-Demand list price, us-east-1, 2026-11-24"
    constraints: list[str] = field(default_factory=list)  # ["Stopped instances restart after 7 days"]
    component: str = ""         # dedupe cost component ("support"); "" = the rule's default
    review_only: bool = False   # True for review prompts that are not optimisation
                                # actions (OpenSearch O1-O8): savings stay null and
                                # the report must not label them "performance".
    alternatives: list[str] = field(default_factory=list)
                                # recommendations folded into this one by a service's
                                # own de-duplication (DynamoDB/DocumentDB). Reported
                                # for transparency and never counted again.

@dataclass
class InsufficientData:
    rule_id: str      # "R1"
    arn: str
    resource_id: str
    reason: str       # "only 3 days of data (needs 14)" / "coverage 20% (needs 80%)"