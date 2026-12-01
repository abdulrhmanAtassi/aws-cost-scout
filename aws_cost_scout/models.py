from dataclasses import dataclass, field
from datetime import datetime
from __future__ import annotations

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