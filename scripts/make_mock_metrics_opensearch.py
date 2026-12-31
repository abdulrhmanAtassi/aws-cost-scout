"""
Generate tests/mock_data/metric_series_opensearch.json: CloudWatch data for the mock
OpenSearch domains, Serverless collections and the OCU pool, one scenario per rule,
in the same format as tests/mock_data/metric_series.json (metrics/fetch.py reads
every metric_series_*.json). Re-run whenever the data gets old (it covers the
window ending "now"); the pipeline test does it automatically.

    python scripts/make_mock_metrics_opensearch.py

Each resource lists only what makes its scenario; the rest comes from defaults()
(a healthy, moderately busy domain). A metric with no profile is left out, as
CloudWatch does for counters that never happened (missing counts as 0, doc 5.1).
Values are per 5-minute point (Sum statistics are already per interval).

Profile types: zero, const(v), daily(base, peak), hours(start, end, on, off),
ramp(end_value, per_day), spiky(base, spike, every_hours, minutes); optional
noise, max and start_days_ago.
"""

import json
import math
import random
from datetime import datetime, timedelta
from pathlib import Path

from aws_cost_scout.collectors.opensearch import OpenSearchCollector
from aws_cost_scout.metrics.fetch import _window_end

OUT = Path(__file__).resolve().parents[1] / "tests" / "mock_data" / "metric_series_opensearch.json"
GiB = 1024 ** 3
MiB_PER_GiB = 1024

ZERO = {"type": "zero"}
const = lambda v, noise=0.03, **kw: {"type": "constant", "value": v, "noise": noise, **kw}
daily = lambda b, p, **kw: {"type": "daily", "base": b, "peak": p, "noise": 0.03, **kw}
hours = lambda s, e, on, off, **kw: {"type": "hours", "start": s, "end": e, "on": on, "off": off, **kw}
ramp = lambda end_value, per_day, **kw: {"type": "ramp", "end": end_value, "per_day": per_day, **kw}
spiky = lambda base, spike, every=24, minutes=10: {"type": "spiky", "base": base, "spike": spike,
                                                    "every_hours": every, "spike_minutes": minutes}

# resource id -> scenario: "used_gb" (+ "growth_gb_day") drives the storage metrics, the rest are metric profiles
SCENARIOS = {
    "os-dev-sandbox": {"SearchRate": ZERO, "IndexingRate": ZERO, "CPUUtilization": const(3, 0.1),
                       "JVMMemoryPressure": const(15), "used_gb": 2},
    "os-search-prod": {"CPUUtilization": daily(10, 24), "JVMMemoryPressure": daily(22, 32),
                       "used_gb": 400, "growth_gb_day": 1},
    "os-logs-prod": {"CPUUtilization": daily(45, 70, max=100), "JVMMemoryPressure": daily(55, 70),
                     "IndexingRate": daily(20_000, 60_000), "used_gb": 8704, "growth_gb_day": 20},
    "os-staging-app": {"CPUUtilization": daily(30, 65), "JVMMemoryPressure": daily(50, 70), "used_gb": 120},
    "os-orders-prod": {"CPUUtilization": daily(40, 65), "JVMMemoryPressure": daily(50, 65), "used_gb": 330},
    "os-throttled": {"CPUUtilization": daily(10, 20), "JVMMemoryPressure": daily(30, 40), "used_gb": 110,
                     "ThreadpoolSearchRejected": spiky(0, 12)},
    "os-new-domain": {"SearchRate": {"type": "zero", "start_days_ago": 3},
                      "IndexingRate": {"type": "zero", "start_days_ago": 3},
                      "CPUUtilization": const(2, 0.1, start_days_ago=3), "used_gb": 1, "start_days_ago": 3},
    # Serverless
    "vectors-poc": {"SearchRequestRate": ZERO, "IngestionRequestRate": ZERO, "StorageUsedInS3": const(12 * GiB, 0)},
    "product-search": {"SearchRequestRate": hours(9, 17, 1500, 0, noise=0.05),
                       "IngestionRequestRate": hours(9, 17, 300, 0, noise=0.05),
                       "StorageUsedInS3": const(40 * GiB, 0)},
    "serverless-ocu (us-east-1)": {"IndexingOCU": hours(9, 17, 3, 2), "SearchOCU": hours(9, 17, 4, 2)},
}


def defaults(res) -> dict:
    """A healthy, moderately busy domain; storage metrics from the scenario's used_gb."""
    if res.resource_type != "domain":
        return {}
    c, sc = res.config, SCENARIOS.get(res.id, {})
    n, size = c["instance_count"], c["volume_size_gb"]
    used = float(sc.get("used_gb", 0.3 * n * size))
    extra = {"start_days_ago": sc["start_days_ago"]} if "start_days_ago" in sc else {}
    out = {
        "SearchRate": daily(200, 2000, **extra), "IndexingRate": daily(100, 800, **extra),
        "CPUUtilization": daily(20, 45, **extra), "JVMMemoryPressure": daily(40, 60, **extra),
        "ClusterUsedSpace": ramp(used * MiB_PER_GiB, sc.get("growth_gb_day", 0) * MiB_PER_GiB, **extra),
        "FreeStorageSpace": const(max(0.0, size - used / n * 1.05) * MiB_PER_GiB, 0.01, **extra),
        "Nodes": const(n + c.get("master_count", 0), 0, **extra),
        "SearchLatency": const(15, **extra), "IndexingLatency": const(5, **extra),
        "ReadIOPS": const(400, **extra), "WriteIOPS": const(300, **extra),
        "MasterCPUUtilization": daily(5, 12, **extra), "MasterJVMMemoryPressure": daily(20, 30, **extra),
    }
    return out


def value(prof: dict, t: datetime, end: datetime, rng: random.Random) -> float:
    kind, hour = prof.get("type", "constant"), t.hour + t.minute / 60
    if kind == "zero":
        return 0.0
    if kind == "constant":
        v = float(prof["value"])
    elif kind == "daily":
        shape = (1 + math.cos(2 * math.pi * (hour - 14) / 24)) / 2
        v = prof["base"] + (prof["peak"] - prof["base"]) * shape
    elif kind == "hours":
        v = float(prof["on"] if prof["start"] <= hour < prof["end"] else prof["off"])
    elif kind == "ramp":
        v = prof["end"] - prof["per_day"] * (end - t) / timedelta(days=1)
    elif kind == "spiky":
        into = (t.timestamp() / 60) % (prof["every_hours"] * 60)
        v = float(prof["spike"] if into < prof["spike_minutes"] else prof["base"])
    else:
        raise ValueError(f"unknown mock profile type: {kind}")
    if prof.get("noise"):
        v *= 1 + rng.gauss(0, prof["noise"])
    v = max(0.0, v)
    return min(v, float(prof["max"])) if "max" in prof else v


def main():
    end = _window_end(None)
    collector = OpenSearchCollector(use_mock=True)
    series = []
    for res in collector.collect():
        profiles = {**defaults(res), **{k: v for k, v in SCENARIOS.get(res.id, {}).items() if isinstance(v, dict)}}
        for spec in collector.metric_specs(res):
            prof = profiles.get(spec.metric)
            if not prof:
                continue
            rng = random.Random(f"{res.arn}|{spec.metric}|{spec.statistic}")
            start = end - timedelta(days=spec.window_days)
            if "start_days_ago" in prof:
                start = max(start, end - timedelta(days=float(prof["start_days_ago"])))
            step = timedelta(seconds=spec.period_s)
            t = start + (-(start - start.replace(minute=0, second=0, microsecond=0)) % step)
            pts = []
            while t + step <= end:
                pts.append([t.isoformat(), round(value(prof, t, end, rng), 4)])
                t += step
            if pts:
                series.append({"arn": res.arn, "metric": spec.metric, "statistic": spec.statistic, "points": pts})
    OUT.write_text(json.dumps({"series": series}), encoding="utf-8")
    print(f"wrote {len(series)} series -> {OUT}")


if __name__ == "__main__":
    main()
