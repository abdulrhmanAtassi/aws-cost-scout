"""
Generate tests/mock_data/metric_series_dynamodb_documentdb.json: CloudWatch data for
the mock DynamoDB tables and DocumentDB clusters, one scenario per rule, in the same
format as tests/mock_data/metric_series.json (metrics/fetch.py reads both).
Re-run whenever the data gets old (it covers the window ending "now").

    python scripts/make_mock_metrics_dynamodb_documentdb.py

Each resource lists only the metrics that make its scenario; everything else uses
DEFAULTS (provisioned capacity = configured capacity, healthy cache, no swap ...).
A metric with no profile is left out, as CloudWatch does for metrics a resource
doesn't publish (e.g. throttles that never happened: missing counters count as 0, doc 5.1).

Profile types: zero, constant(value), daily(base, peak), spiky(base, spike, every_hours,
spike_minutes), with optional noise, max and start_days_ago (a resource created later).

Scenarios (expected kept rules in tests/test_pipeline_mock_dynamodb_documentdb.py):
  DynamoDB   legacy-audit-log D1 · order-history D3 (+ by-status D2, by-customer D3)
             realtime-leaderboard D4 · product-archive D3 + D5 · dev-feature-flags D8
             user-profiles replica D7 · user-sessions D3 · metrics-ingest D3 · payments throttled (no D3)
             new-table too new · orders / product-catalog / inventory healthy · region D9
  DocumentDB docdb-legacy-reports C1 delete · catalog-prod writer C2, readers C3 x2, reader C6
             docdb-events-ingest C4 (+ C6 Savings Plan) · docdb-staging-api C5 + C6 Graviton
             docdb-archive C1 stopped · docdb-new-svc too new
"""

import json
import math
import random
from datetime import datetime, timedelta
from pathlib import Path

from aws_cost_scout.collectors.documentdb import DocumentDBCollector
from aws_cost_scout.collectors.dynamodb import DynamoDBCollector
from aws_cost_scout.metrics.fetch import _window_end
from aws_cost_scout.pricing.documentdb_prices import CLASS_SPECS

OUT = Path(__file__).resolve().parents[1] / "tests" / "mock_data" / "metric_series_dynamodb_documentdb.json"
GiB = GIB = 1024 ** 3

daily = lambda b, p, **kw: {"type": "daily", "base": b, "peak": p, "noise": 0.03, **kw}
const = lambda v, noise=0.05, **kw: {"type": "constant", "value": v, "noise": noise, **kw}
ZERO = {"type": "zero"}
ops_daily = lambda b, p: {m: daily(b, p) for m in ("OpcountersQuery", "OpcountersInsert", "OpcountersUpdate",
                                                   "OpcountersCommand")}
ops_zero = {m: ZERO for m in ("OpcountersQuery", "OpcountersInsert", "OpcountersUpdate", "OpcountersDelete",
                              "OpcountersCommand", "OpcountersGetmore")}
busy = lambda cpu_b, cpu_p, conn=(20, 120): {"CPUUtilization": daily(cpu_b, cpu_p, max=100),
                                             "DatabaseConnections": daily(*conn), **ops_daily(50, 400)}
idle_inst = {"CPUUtilization": const(2.5, 0.1), "DatabaseConnections": ZERO, **ops_zero}


# resource id -> {metric: profile}
DYNAMODB = {
        "orders": {"ConsumedReadCapacityUnits": const(87.0, 0.04), "ConsumedWriteCapacityUnits": const(43.3, 0.04)},
        "orders/index/customer-index": {"ConsumedReadCapacityUnits": const(30, 0.05),
                                        "ConsumedWriteCapacityUnits": const(20, 0.05)},
        "user-sessions": {"ConsumedReadCapacityUnits": const(8.0, 0.1), "ConsumedWriteCapacityUnits": const(3.0, 0.1)},
        "product-catalog": {"ConsumedReadCapacityUnits": const(21.3, 0.05), "ConsumedWriteCapacityUnits": const(7.6, 0.05)},
        "legacy-audit-log": {"ConsumedReadCapacityUnits": ZERO, "ConsumedWriteCapacityUnits": ZERO},
        "order-history": {"ConsumedReadCapacityUnits": daily(10, 80), "ConsumedWriteCapacityUnits": daily(5, 40)},
        "order-history/index/by-customer": {"ConsumedReadCapacityUnits": daily(20, 120),
                                     "ConsumedWriteCapacityUnits": daily(5, 40)},
        "order-history/index/by-status": {"ConsumedReadCapacityUnits": ZERO,
                                   "ConsumedWriteCapacityUnits": daily(5, 40)},
        "realtime-leaderboard": {"ConsumedReadCapacityUnits": const(2000, 0.08),
                     "ConsumedWriteCapacityUnits": const(800, 0.08)},
        "product-archive": {"ConsumedReadCapacityUnits": const(0.5, 0.25),
                            "ConsumedWriteCapacityUnits": const(0.3, 0.25)},
        "dev-feature-flags": {"ConsumedReadCapacityUnits": const(5), "ConsumedWriteCapacityUnits": const(0.5)},
        "user-profiles": {"ConsumedReadCapacityUnits": daily(40, 70), "ConsumedWriteCapacityUnits": daily(40, 70),
                          "ProvisionedReadCapacityUnits": daily(60, 100, noise=0),
                          "ProvisionedWriteCapacityUnits": daily(60, 100, noise=0)},
        "user-profiles@eu-west-1": {"ConsumedReadCapacityUnits": ZERO, "ConsumedWriteCapacityUnits": ZERO},
        "payments": {"ConsumedReadCapacityUnits": {"type": "spiky", "base": 10, "spike": 260,
                                                   "every_hours": 24, "spike_minutes": 10},
                     "ConsumedWriteCapacityUnits": const(15),
                     "ReadThrottleEvents": {"type": "spiky", "base": 0, "spike": 0.05,
                                            "every_hours": 24, "spike_minutes": 10}},
        "new-table": {"ConsumedReadCapacityUnits": ZERO, "ConsumedWriteCapacityUnits": ZERO},
        "metrics-ingest": {"ConsumedReadCapacityUnits": const(20, 0.15),
                           "ConsumedWriteCapacityUnits": const(30, 0.15)},
        "inventory": {"ConsumedReadCapacityUnits": daily(200, 300), "ConsumedWriteCapacityUnits": daily(100, 140),
                    "ProvisionedReadCapacityUnits": daily(350, 450, noise=0),
                    "ProvisionedWriteCapacityUnits": daily(180, 220, noise=0)},
    }

DOCUMENTDB = {
        "docdb-legacy-reports": {"VolumeBytesUsed": const(50 * GIB, 0), "VolumeReadIOPs": ZERO,
                                 "VolumeWriteIOPs": ZERO},
        "legacy-reports-1": idle_inst,
        "docdb-catalog-prod": {"VolumeBytesUsed": const(15 * GIB, 0), "VolumeReadIOPs": const(200),
                               "VolumeWriteIOPs": const(100)},
        "catalog-prod-1": {**busy(8, 20, (50, 200)), "FreeableMemory": const(45 * GIB, 0.01)},
        "catalog-prod-2": busy(20, 55),
        "catalog-prod-3": idle_inst,
        "catalog-prod-4": idle_inst,
        "docdb-events-ingest": {"VolumeBytesUsed": const(500 * GIB, 0), "VolumeReadIOPs": const(2000),
                                "VolumeWriteIOPs": const(1000)},
        "events-1": busy(40, 70), "events-2": busy(35, 65),
        "docdb-staging-api": {"VolumeBytesUsed": const(60 * GIB, 0), "VolumeReadIOPs": const(20),
                              "VolumeWriteIOPs": const(10),
                              "TotalBackupStorageBilled": const(120 * GIB, 0),
                              "SnapshotStorageUsed": const(60 * GIB, 0),
                              "BackupRetentionPeriodStorageUsed": const(180 * GIB, 0)},
        "staging-api-1": busy(20, 50, (5, 30)),
        "docdb-archive": {"VolumeBytesUsed": const(200 * GIB, 0)},
        "archive-1": {"DatabaseConnections": ZERO},
        "docdb-new-svc": {"VolumeBytesUsed": const(1 * GIB, 0, start_days_ago=3)},
        "new-svc-1": {"CPUUtilization": const(3, 0.1, start_days_ago=3),
                      "DatabaseConnections": {"type": "zero", "start_days_ago": 3}},
    }

PROFILES = {**DYNAMODB, **DOCUMENTDB}


def default_profile(res, metric: str) -> dict | None:
    """Healthy defaults so scenarios only list what is interesting."""
    c = res.config
    if metric == "ProvisionedReadCapacityUnits":
        return {"type": "constant", "value": c.get("rcu", 0)}
    if metric == "ProvisionedWriteCapacityUnits":
        return {"type": "constant", "value": c.get("wcu", 0)}
    if res.service == "documentdb" and res.resource_type == "instance":
        ram = CLASS_SPECS.get(c.get("instance_class"), (2, 16))[1] * GiB
        return {"BufferCacheHitRatio": {"type": "constant", "value": 99.9, "max": 100},
                "IndexBufferCacheHitRatio": {"type": "constant", "value": 99.95, "max": 100},
                "SwapUsage": ZERO,
                "FreeableMemory": {"type": "constant", "value": ram * 0.6},
                "DBInstanceReplicaLag": {"type": "constant", "value": 15}}.get(metric)
    if res.service == "documentdb" and metric in ("TotalBackupStorageBilled", "SnapshotStorageUsed",
                                                  "BackupRetentionPeriodStorageUsed"):
        return ZERO
    return None


def _profile_value(prof: dict, t: datetime, end: datetime, rng: random.Random) -> float:
    kind = prof.get("type", "constant")
    noise = float(prof.get("noise", 0.0))
    hour = t.hour + t.minute / 60.0
    if kind == "zero":
        return 0.0
    if kind == "constant":
        v = float(prof["value"])
    elif kind == "daily":
        base, peak = float(prof["base"]), float(prof["peak"])
        shape = (1 + math.cos(2 * math.pi * (hour - float(prof.get("peak_hour", 14))) / 24)) / 2
        v = base + (peak - base) * shape
        if t.weekday() >= 5:
            v *= float(prof.get("weekend_factor", 1.0))
    elif kind == "spiky":
        every = float(prof.get("every_hours", 24))
        minutes_into_cycle = (t.timestamp() / 60.0) % (every * 60)
        v = float(prof["spike"]) if minutes_into_cycle < float(prof.get("spike_minutes", 10)) else float(prof["base"])
    elif kind == "step":
        change = end - timedelta(days=float(prof["change_days_ago"]))
        v = float(prof["before"] if t < change else prof["after"])
    else:
        raise ValueError(f"unknown mock profile type: {kind}")
    if noise:
        v *= 1 + rng.gauss(0, noise)
    v = max(0.0, v)
    if "max" in prof:
        v = min(v, float(prof["max"]))
    return v


def main():
    end = _window_end(None)
    series = []
    for collector in (DynamoDBCollector(use_mock=True), DocumentDBCollector(use_mock=True)):
        for res in collector.collect():
            for spec in collector.metric_specs(res):
                per_res = PROFILES.get(res.id, {})
                prof = per_res.get(f"{spec.metric}|{spec.statistic}") or per_res.get(spec.metric) \
                    or default_profile(res, spec.metric)
                if not prof or prof.get("type") == "absent":
                    continue
                rng = random.Random(f"{res.arn}|{spec.metric}|{spec.statistic}|{spec.period_s}")
                start = end - timedelta(days=spec.window_days)
                if "start_days_ago" in prof:
                    start = max(start, end - timedelta(days=float(prof["start_days_ago"])))
                step = timedelta(seconds=spec.period_s)
                t = start + (-(start - start.replace(minute=0, second=0, microsecond=0)) % step)
                per_second = spec.statistic in ("Sum", "SampleCount") and prof.get("per_second", True)
                pts = []
                while t + step <= end:
                    v = _profile_value(prof, t, end, rng) * (spec.period_s if per_second else 1)
                    pts.append([t.isoformat(), round(v, 4)])
                    t += step
                if pts:
                    series.append({"arn": res.arn, "metric": spec.metric, "statistic": spec.statistic,
                                   "points": pts})
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"series": series}), encoding="utf-8")
    print(f"wrote {len(series)} series -> {OUT}")


if __name__ == "__main__":
    main()
