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
from aws_cost_scout.collectors.aurora import AuroraCollector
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
    "dev-postgres-m5":         "lowcpu",    # -> R3 burstable candidate (+ R7 Multi-AZ on dev)
    "test-mysql-burst":        "starved",   # -> R3 out of CPU credits
    "reports-pg-io1":          "io_light",  # -> R5 io1 with 10,000 IOPS, uses ~1,500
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
            "FreeableMemory": (3.3 - 0.3 * day) * GiB,
            "SwapUsage": 0,
            "FreeStorageSpace": 92 * GiB,          # 8 of 100 GiB used -> R4
            "ReadThroughput": (50 + 300 * day) * 1024, "WriteThroughput": (30 + 150 * day) * 1024,
            "NetworkReceiveThroughput": (20 + 200 * day) * 1024, "NetworkTransmitThroughput": (20 + 250 * day) * 1024,
            "ReadLatency": j(0.0008, 0.0015), "WriteLatency": j(0.0015, 0.003),
            "DiskQueueDepth": j(0, 0.2),
            "BurstBalance": j(97, 100), "CPUCreditBalance": j(500, 576), "CPUCreditUsage": j(0.2, 1.0),
        }
    elif scenario == "lowcpu":
        table = {
            "DatabaseConnections": round(3 + 10 * day + j(0, 2)),
            "CPUUtilization": 2 + 6 * day + j(0, 2),
            "ReadIOPS": 5 + 20 * day + j(0, 4), "WriteIOPS": 3 + 10 * day + j(0, 2),
            "FreeableMemory": (6.2 - 0.4 * day) * GiB,
            "SwapUsage": 0,
            "FreeStorageSpace": 40 * GiB,
            "ReadThroughput": (20 + 200 * day) * 1024, "WriteThroughput": (10 + 100 * day) * 1024,
            "NetworkReceiveThroughput": (20 + 150 * day) * 1024, "NetworkTransmitThroughput": (20 + 200 * day) * 1024,
            "ReadLatency": j(0.0008, 0.0015), "WriteLatency": j(0.0015, 0.003),
            "DiskQueueDepth": j(0, 0.1),
        }
    elif scenario == "starved":
        table = {
            "DatabaseConnections": round(5 + 25 * day + j(0, 3)),
            "CPUUtilization": min(100, 25 + 55 * day + j(0, 8)),
            "ReadIOPS": 50 + 300 * day + j(0, 30), "WriteIOPS": 30 + 150 * day + j(0, 20),
            "FreeableMemory": (0.9 - 0.3 * day) * GiB,
            "SwapUsage": j(0, 20) * 1024 ** 2,
            "FreeStorageSpace": 30 * GiB,
            "ReadThroughput": (1 + 6 * day) * 1024 ** 2, "WriteThroughput": (0.5 + 3 * day) * 1024 ** 2,
            "NetworkReceiveThroughput": (0.5 + 4 * day) * 1024 ** 2, "NetworkTransmitThroughput": (0.5 + 5 * day) * 1024 ** 2,
            "ReadLatency": j(0.001, 0.003), "WriteLatency": j(0.002, 0.005),
            "DiskQueueDepth": j(0.2, 2),
            "CPUCreditBalance": max(0.0, 576 * (1 - day) - 40 + j(0, 10)),   # drains to ~0 every afternoon
            "CPUCreditUsage": 2 + 8 * day + j(0, 1),
        }
    elif scenario == "io_light":
        table = {
            "DatabaseConnections": round(15 + 40 * day + j(0, 5)),
            "CPUUtilization": 35 + 35 * day + j(0, 6),
            "ReadIOPS": 150 + 900 * day + j(0, 80), "WriteIOPS": 80 + 400 * day + j(0, 40),
            "FreeableMemory": (6 - 2.5 * day) * GiB,
            "SwapUsage": 0,
            "FreeStorageSpace": 150 * GiB,
            "ReadThroughput": (5 + 40 * day) * 1024 ** 2, "WriteThroughput": (2 + 15 * day) * 1024 ** 2,
            "NetworkReceiveThroughput": (2 + 15 * day) * 1024 ** 2, "NetworkTransmitThroughput": (3 + 25 * day) * 1024 ** 2,
            "ReadLatency": j(0.0005, 0.0012), "WriteLatency": j(0.001, 0.002),
            "DiskQueueDepth": j(0.1, 1),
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


# ----------------------------------------------------------------------
# Aurora: one scenario per cluster and per member instance
# ----------------------------------------------------------------------

AURORA_SCENARIO = {
    # clusters (storage, billed I/O, backup)
    "aurora-prod-orders":   "c_normal",
    "aurora-dev-idle":      "c_idle",       # -> A1 idle cluster
    "aurora-sls-reporting": "c_low",
    "aurora-io-heavy":      "c_io_heavy",   # -> A5 Standard -> I/O-Optimized
    "aurora-staging-api":   "c_backup",     # -> A7 35-day retention on staging, backup billed
    "aurora-qa-batch":      "c_backtrack",  # -> A7 backtrack on a test cluster
    # member instances
    "orders-writer":   "a_busy",
    "orders-reader-1": "a_reader",
    "orders-reader-2": "a_idle",            # -> A3 surplus reader
    "dev-idle-writer": "a_idle",            # -> A1 (every member idle)
    "reporting-sls-1": "a_sls_floor",       # -> A4 ACU floor too high / auto-pause unused
    "ioheavy-writer":  "a_busy",
    "qa-batch-writer": "a_batch",        # -> A6 busy ~2 h a night, idle the rest
    "staging-api-writer": "a_oversized",   # -> A2 db.r6g.2xlarge using ~20% CPU, 15 of 64 GiB
}


def aurora_value(metric, stat, scenario, hour, rnd):
    day = (math.sin((hour - 8) / 24 * 2 * math.pi) + 1) / 2
    j = lambda lo, hi: rnd.uniform(lo, hi)
    night = hour < 7 or hour >= 19

    if scenario.startswith("c_"):                       # cluster-level metrics
        size, rd, wr = {"c_normal": (300, 40e3, 15e3), "c_idle": (20, 300, 200),
                        "c_low": (50, 2e3, 1e3), "c_io_heavy": (500, 400e3, 150e3),
                        "c_backup": (300, 30e3, 10e3), "c_backtrack": (80, 5e3, 3e3)}[scenario]
        if scenario == "c_backup" and metric in ("TotalBackupStorageBilled", "BackupRetentionPeriodStorageUsed"):
            return {"TotalBackupStorageBilled": 120 * GiB, "BackupRetentionPeriodStorageUsed": 420 * GiB}[metric]
        if metric == "BacktrackChangeRecordsStored":
            return 5e6 * j(0.9, 1.1)
        return {
            "VolumeBytesUsed": size * GiB,
            "VolumeReadIOPs":  rd * (0.4 + 0.6 * day) * j(0.9, 1.1),   # count per 5 minutes
            "VolumeWriteIOPs": wr * (0.4 + 0.6 * day) * j(0.9, 1.1),
            "TotalBackupStorageBilled": 0.0,
            "BackupRetentionPeriodStorageUsed": size * 0.3 * GiB,
            "SnapshotStorageUsed": 0.0,
        }.get(metric)

    # Serverless v2 (min 4 ACU, max 16): pinned at the floor at night, a little above it by day
    acu = 4.0 if night else 4.0 + 2.0 * day * j(0.5, 1.0)
    table = {
        "a_busy":   {"DatabaseConnections": round(30 + 120 * day + j(0, 10)), "CPUUtilization": 30 + 40 * day + j(0, 5),
                     "FreeableMemory": (14 - 5 * day) * GiB, "BufferCacheHitRatio": j(99.5, 99.9),
                     "Queries": 200 + 1300 * day, "SelectThroughput": 150 + 900 * day},
        "a_reader": {"DatabaseConnections": round(10 + 50 * day + j(0, 5)), "CPUUtilization": 15 + 25 * day + j(0, 4),
                     "FreeableMemory": (18 - 4 * day) * GiB, "BufferCacheHitRatio": j(99.3, 99.8),
                     "Queries": 80 + 600 * day, "SelectThroughput": 80 + 600 * day, "AuroraReplicaLag": j(10, 30)},
        "a_oversized": {"DatabaseConnections": round(5 + 35 * day + j(0, 4)), "CPUUtilization": 8 + 14 * day + j(0, 3),
                        "FreeableMemory": (52 - 3 * day) * GiB, "BufferCacheHitRatio": j(99.7, 99.95),
                        "Queries": 30 + 250 * day, "SelectThroughput": 25 + 200 * day},
        "a_batch":  {"DatabaseConnections": round(8 + j(0, 4)) if 1 <= hour < 3 else 0,
                     "CPUUtilization": 55 + j(0, 25) if 1 <= hour < 3 else j(1, 3),
                     "FreeableMemory": (10.5 if 1 <= hour < 3 else 12.0) * GiB, "BufferCacheHitRatio": j(99.2, 99.8),
                     "Queries": 400.0 if 1 <= hour < 3 else 0.1, "SelectThroughput": 300.0 if 1 <= hour < 3 else 0.0},
        "a_idle":   {"DatabaseConnections": 0, "CPUUtilization": j(1, 3),
                     "FreeableMemory": j(10, 11) * GiB, "BufferCacheHitRatio": j(99.9, 100),
                     "Queries": j(0.1, 0.3), "SelectThroughput": 0.0, "AuroraReplicaLag": j(10, 25)},
        "a_sls_floor": {"DatabaseConnections": 0 if night else round(1 + 4 * day),
                        "CPUUtilization": j(1, 3) if night else 3 + 10 * day,
                        "FreeableMemory": (acu * 2 - 1.2) * GiB, "BufferCacheHitRatio": j(99, 99.8),
                        "Queries": 0.2 if night else 5 + 30 * day, "SelectThroughput": 0.0 if night else 3 + 20 * day,
                        "ServerlessDatabaseCapacity": acu, "ACUUtilization": acu / 16 * 100},
    }[scenario]
    common = {"SwapUsage": 0.0, "NetworkThroughput": (0.2 + 8 * day) * 1024 ** 2,
              "StorageNetworkThroughput": (0.1 + 5 * day) * 1024 ** 2,
              "ReadIOPS": 2 + 50 * day, "WriteIOPS": 1 + 20 * day,
              "ReadLatency": j(0.0005, 0.0015), "WriteLatency": j(0.001, 0.003)}
    v = table.get(metric, common.get(metric))
    if scenario == "a_idle" and metric in ("ReadIOPS", "WriteIOPS", "NetworkThroughput", "StorageNetworkThroughput"):
        v = j(0, 0.5) if "IOPS" in metric else j(100, 300)
    return v


def aurora_series(rnd, end):
    c = AuroraCollector(use_mock=True)
    out = []
    for res in c.collect():
        scenario = AURORA_SCENARIO.get(res.id)
        if scenario is None:
            continue
        for spec in c.metric_specs(res):
            start = end - timedelta(days=spec.window_days)
            pts, t = [], start
            while t < end:
                v = aurora_value(spec.metric, spec.statistic, scenario, t.hour + t.minute / 60, rnd)
                if v is not None:
                    pts.append([t.isoformat(), round(float(v), 4)])
                t += timedelta(seconds=spec.period_s)
            if pts:
                out.append({"arn": res.arn, "metric": spec.metric, "statistic": spec.statistic, "points": pts})
    return out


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

    series += aurora_series(rnd, end)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"series": series}), encoding="utf-8")
    print(f"wrote {len(series)} series -> {OUT}")


if __name__ == "__main__":
    main()
