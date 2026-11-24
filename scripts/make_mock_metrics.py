"""
Generate tests/mock_data/metric_series.json for the mock RDS instances,
with one realistic scenario per instance. Re-run whenever the fixture gets
old (the data covers the window ending "now").

    python scripts/make_mock_metrics.py

Scenarios:
    prod-mysql-large         busy       -> healthy, should trigger nothing
    staging-postgres-medium  oversized  -> should later trigger R2 (over-provisioned)
    dev-mysql-small          idle       -> should later trigger R1 (idle)

EBSIOBalance% / EBSByteBalance% are left out on purpose, to mimic instance
types that don't publish them (the series comes back empty, coverage 0).
"""

import json
import math
import random
from datetime import timedelta
from pathlib import Path

from aws_cost_scout.collectors.rds import RDSCollector
from aws_cost_scout.metrics.fetch import _window_end

OUT = Path(__file__).resolve().parents[1] / "tests" / "mock_data" / "metric_series.json"
GiB = 1024 ** 3

# scenario per instance id (anything not listed uses "busy")
SCENARIO = {
    "prod-mysql-large":        "busy",
    "staging-postgres-medium": "oversized",
    "dev-mysql-small":         "idle",
    "prod-mysql-replica":      "idle",      # -> R6 idle replica
    "old-reporting-db":        "stopped",   # -> R10 stopped, auto-restarts every 7 days
}


def value(metric: str, stat: str, scenario: str, hour: float, rnd: random.Random):
    """One data point. `hour` = hour of day (0-24) for a daily cycle."""
    day = (math.sin((hour - 8) / 24 * 2 * math.pi) + 1) / 2        # 0 at night -> 1 mid-day
    j = lambda lo, hi: rnd.uniform(lo, hi)                          # jitter

    if scenario in ("idle", "stopped"):
        table = {
            "DatabaseConnections": 0,
            "CPUUtilization": j(1, 3),
            "ReadIOPS": j(0, 0.5), "WriteIOPS": j(0.2, 1),
            "FreeableMemory": j(1.5, 1.7) * GiB,
            "SwapUsage": 0,
            "FreeStorageSpace": 18 * GiB,
            "ReadThroughput": j(0, 500), "WriteThroughput": j(100, 2000),
            "NetworkReceiveThroughput": j(100, 400), "NetworkTransmitThroughput": j(100, 400),
            "ReadLatency": j(0.0005, 0.001), "WriteLatency": j(0.001, 0.002),
            "DiskQueueDepth": j(0, 0.01),
            "BurstBalance": 100, "CPUCreditBalance": j(140, 144), "CPUCreditUsage": j(0, 0.05),
            "ReplicaLag": j(0, 1),          # seconds behind the source (replicas only)
        }
    elif scenario == "oversized":
        table = {
            "DatabaseConnections": round(2 + 8 * day + j(0, 2)),
            "CPUUtilization": 5 + 10 * day + j(0, 3),
            "ReadIOPS": 5 + 30 * day + j(0, 5), "WriteIOPS": 3 + 15 * day + j(0, 3),
            "FreeableMemory": (2.8 - 0.4 * day) * GiB,
            "SwapUsage": 0,
            "FreeStorageSpace": 80 * GiB,
            "ReadThroughput": (50 + 300 * day) * 1024, "WriteThroughput": (30 + 150 * day) * 1024,
            "NetworkReceiveThroughput": (20 + 200 * day) * 1024, "NetworkTransmitThroughput": (20 + 250 * day) * 1024,
            "ReadLatency": j(0.0008, 0.0015), "WriteLatency": j(0.0015, 0.003),
            "DiskQueueDepth": j(0, 0.2),
            "BurstBalance": j(97, 100), "CPUCreditBalance": j(500, 576), "CPUCreditUsage": j(0.2, 1.0),
        }
    else:  # busy
        table = {
            "DatabaseConnections": round(20 + 60 * day + j(0, 10)),
            "CPUUtilization": min(100, 30 + 50 * day + j(0, 8)),
            "ReadIOPS": 300 + 1500 * day + j(0, 200), "WriteIOPS": 200 + 800 * day + j(0, 100),
            "FreeableMemory": (4 - 2.5 * day) * GiB,
            "SwapUsage": j(0, 5) * 1024 ** 2,
            "FreeStorageSpace": 120 * GiB,
            "ReadThroughput": (5 + 40 * day) * 1024 ** 2, "WriteThroughput": (3 + 20 * day) * 1024 ** 2,
            "NetworkReceiveThroughput": (2 + 20 * day) * 1024 ** 2, "NetworkTransmitThroughput": (3 + 30 * day) * 1024 ** 2,
            "ReadLatency": j(0.001, 0.004), "WriteLatency": j(0.002, 0.006),
            "DiskQueueDepth": j(0.5, 3),
        }

    v = table.get(metric)
    if v is None:
        return None
    # Average series are a bit lower than Maximum series
    if stat == "Average" and metric in ("ReadIOPS", "WriteIOPS"):
        return v * 0.7
    return v


def main():
    rnd = random.Random(42)                        # same output every run
    c = RDSCollector(use_mock=True)
    end = _window_end(None)

    series = []
    for res in c.collect():
        scenario = SCENARIO.get(res.id, "busy")
        for spec in c.metric_specs(res):
            start = end - timedelta(days=spec.window_days)
            pts, t = [], start
            while t < end:
                # stopped: CloudWatch only has data for ~3 h after each 7-day auto-restart
                if scenario == "stopped" and (t - start) % timedelta(days=7) >= timedelta(hours=3):
                    t += timedelta(seconds=spec.period_s)
                    continue
                v = value(spec.metric, spec.statistic, scenario, t.hour + t.minute / 60, rnd)
                if v is not None:
                    pts.append([t.isoformat(), round(float(v), 4)])
                t += timedelta(seconds=spec.period_s)
            # a metric with no values is left out entirely, like CloudWatch
            # does for metrics an instance doesn't publish
            if pts:
                series.append({"arn": res.arn, "metric": spec.metric,
                               "statistic": spec.statistic, "points": pts})

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"series": series}), encoding="utf-8")
    print(f"wrote {len(series)} series -> {OUT}")


if __name__ == "__main__":
    main()
