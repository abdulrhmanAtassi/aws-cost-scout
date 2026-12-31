"""Writes tests/mock_data/cloudwatch_metrics.json in the new "Metric:Statistic" format."""
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

END = datetime(2026, 11, 9, tzinfo=timezone.utc)   # the fixture's fixed "now"
random.seed(42)                                     # same numbers every run
r = random.uniform


def ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def series(days, period_s, value_fn):
    start = END - timedelta(days=days)
    points = []
    for i in range(days * 86400 // period_s):
        t = start + timedelta(seconds=i * period_s)
        points.append([ts(t), round(value_fn(t), 2)])
    return points


def rds(days, conn, cpu, iops):
    return {
        "DatabaseConnections:Maximum": series(days, 300, conn),
        "CPUUtilization:Maximum":      series(days, 300, cpu),
        "ReadIOPS:Average":            series(days, 300, iops),
        "WriteIOPS:Average":           series(days, 300, iops),
    }


def ddb(days, reads, writes):
    return {
        "ConsumedReadCapacityUnits:Sum":  series(days, 86400, reads),
        "ConsumedWriteCapacityUnits:Sum": series(days, 86400, writes),
    }


def batch(t):           # nightly job runs 02:00-02:59 UTC
    return t.hour == 2


data = {
    "_meta": {"end": ts(END)},
    # --- RDS (5-minute points, 14 days) ---
    "prod-mysql-large":        rds(14, lambda t: int(r(1, 6)),   lambda t: r(3, 8),   lambda t: r(20, 60)),
    "staging-postgres-medium": rds(14, lambda t: int(r(5, 20)),  lambda t: r(30, 39), lambda t: r(50, 150)),
    "dev-mysql-small":         rds(14, lambda t: int(r(10, 40)), lambda t: r(65, 85), lambda t: r(100, 300)),
    "legacy-reporting-db":     rds(14, lambda t: 0,              lambda t: r(1, 2.5), lambda t: r(0.2, 0.6)),
    "nightly-batch-db":        rds(14, lambda t: 3 if batch(t) else 0,
                                       lambda t: 85 if batch(t) else r(1, 3),
                                       lambda t: 400 if batch(t) else r(0.2, 0.6)),
    "new-analytics-db":        rds(3,  lambda t: 0,              lambda t: r(1, 2),   lambda t: r(0.1, 0.3)),
    # --- DynamoDB (daily points, 30 days) ---
    "orders":            ddb(30, lambda t: r(1.5e6, 2.5e6), lambda t: r(3e5, 6e5)),
    "user-sessions":     ddb(30, lambda t: r(4e6, 6e6),     lambda t: r(2e6, 3e6)),
    "product-catalog":   ddb(30, lambda t: r(2e5, 4e5),     lambda t: r(500, 2000)),
    "legacy-audit-log":  ddb(30, lambda t: 0,               lambda t: 0),
    "feature-flags-v2":  ddb(5,  lambda t: 0,               lambda t: 0),
}

out = Path(__file__).parent / "cloudwatch_metrics.json"
out.write_text(json.dumps(data))
print(f"Wrote {out} ({out.stat().st_size // 1024} KB)")