"""
metrics/fetch.py
----------------
Turns MetricSpecs into MetricSeries (the actual numbers from CloudWatch).

Pipeline stage 1b in the Data Foundations doc (section 6): fetch metrics
with GetMetricData in batches of up to 500 queries, Period=300, using
each spec's own statistic.

This module knows nothing about RDS, Aurora or DynamoDB: it just runs
whatever specs it is given.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aws_cost_scout.models import MetricSpec, MetricSeries

MAX_QUERIES_PER_CALL = 500        # GetMetricData limit
TRAILING_EXCLUDE_MIN = 15         # newest minutes are often incomplete (doc 5.3)

_MOCK_FILE = Path(__file__).resolve().parents[2] / "tests" / "mock_data" / "metric_series.json"


# ----------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------

def fetch(requests: list[tuple[str, MetricSpec]],
          session=None,
          use_mock: bool = False,
          now: datetime | None = None) -> list[MetricSeries]:
    """
    Fetch every requested metric.

    Parameters
    ----------
    requests : list of (arn, MetricSpec)
        Which metric to fetch, and which resource it belongs to.
        Build it from the collectors:
            [(res.arn, spec) for res in resources for spec in collector.metric_specs(res)]
    session : boto3.Session
        Needed in live mode. Its region decides which CloudWatch is queried.
    use_mock : bool
        Read tests/mock_data/metric_series.json instead of calling AWS.
    now : datetime, optional
        Override "now" (useful in tests so windows are reproducible).

    Returns
    -------
    list[MetricSeries]
        One per request, in the same order. A metric with no data comes
        back with an empty `points` list (coverage 0): missing is NOT zero.
    """
    end_base = _window_end(now)

    if use_mock:
        return _fetch_mock(requests, end_base)

    if session is None:
        raise RuntimeError("fetch() needs a boto3 Session when use_mock=False.")

    # GetMetricData uses one StartTime/EndTime per call, so group the
    # requests by window length first; and by Region, because a resource's
    # metrics live in its own Region (DynamoDB global-table replicas).
    by_window: dict[tuple, list[int]] = defaultdict(list)
    for i, (arn, spec) in enumerate(requests):
        by_window[(_region_of(arn, session), spec.window_days)].append(i)

    results: list[MetricSeries | None] = [None] * len(requests)
    clients: dict[str | None, object] = {}

    for (region, window_days), indexes in by_window.items():
        if region not in clients:
            clients[region] = session.client("cloudwatch", region_name=region) if region \
                else session.client("cloudwatch")
        client = clients[region]
        start = end_base - timedelta(days=window_days)
        for batch in _chunks(indexes, MAX_QUERIES_PER_CALL):
            points_by_index = _call_get_metric_data(client, requests, batch, start, end_base)
            for i in batch:
                arn, spec = requests[i]
                results[i] = MetricSeries(arn=arn, spec=spec, start=start, end=end_base,
                                          points=points_by_index.get(i, []))
    return results  # type: ignore[return-value]


# ----------------------------------------------------------------------
# Live mode
# ----------------------------------------------------------------------

def _call_get_metric_data(client, requests, batch, start, end) -> dict[int, list]:
    """One logical GetMetricData request (may span several pages)."""
    queries = []
    for i in batch:
        _, spec = requests[i]
        queries.append({
            "Id": f"m{i}",                                   # must start with a lowercase letter
            "MetricStat": {
                "Metric": {
                    "Namespace": spec.namespace,
                    "MetricName": spec.metric,
                    "Dimensions": [{"Name": n, "Value": v} for n, v in spec.dimensions],
                },
                "Period": spec.period_s,
                "Stat": spec.statistic,                      # "Maximum", "Average", "Minimum", "Sum", "p99"…
            },
            "ReturnData": True,
        })

    points: dict[int, list] = defaultdict(list)
    paginator = client.get_paginator("get_metric_data") # Helper we are not req here.
    for page in paginator.paginate(MetricDataQueries=queries,
                                   StartTime=start, EndTime=end,
                                   ScanBy="TimestampAscending"):
        # The same Id can appear on several pages; keep appending.
        for r in page["MetricDataResults"]:
            i = int(r["Id"][1:])
            points[i].extend(zip(r["Timestamps"], r["Values"]))
    return points


# ----------------------------------------------------------------------
# Mock mode
# ----------------------------------------------------------------------

def _fetch_mock(requests, end) -> list[MetricSeries]:
    """
    Expected fixture format (tests/mock_data/metric_series.json):

    {"series": [
        {"arn": "arn:aws:rds:...:db:test-db",
         "metric": "DatabaseConnections",
         "statistic": "Maximum",
         "points": [["2026-11-01T00:00:00+00:00", 0.0], ...]},
        ...
    ]}

    If the file or an entry is missing, that series comes back empty.
    Other services keep their mock data in metric_series_<name>.json next to it
    (e.g. metric_series_dynamodb_documentdb.json); every such file is read.
    """
    table = _mock_table()

    out = []
    for arn, spec in requests:
        start = end - timedelta(days=spec.window_days)
        pts = [(t, v) for t, v in table.get((arn, spec.metric, spec.statistic), [])
               if start <= t < end]
        out.append(MetricSeries(arn=arn, spec=spec, start=start, end=end, points=pts))
    return out


_MOCK_CACHE: dict[Path, tuple[float, dict]] = {}


def _mock_table() -> dict[tuple, list]:
    """(arn, metric, statistic) -> points, from every mock series file (parsed once per file version)."""
    table: dict[tuple, list] = {}
    for path in [_MOCK_FILE, *sorted(_MOCK_FILE.parent.glob("metric_series_*.json"))]:
        if not path.exists():
            continue
        mtime = path.stat().st_mtime
        cached = _MOCK_CACHE.get(path)
        if cached is None or cached[0] != mtime:
            data = json.loads(path.read_text(encoding="utf-8"))
            parsed = {(s["arn"], s["metric"], s["statistic"]):
                      [(datetime.fromisoformat(t), float(v)) for t, v in s["points"]]
                      for s in data.get("series", [])}
            cached = _MOCK_CACHE[path] = (mtime, parsed)
        table.update(cached[1])
    return table


def _region_of(arn: str, session) -> str | None:
    """Region field of an ARN (arn:aws:dynamodb:eu-west-1:...); None = the session's Region."""
    parts = arn.split(":")
    return parts[3] if len(parts) > 3 and parts[3] else getattr(session, "region_name", None)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def _window_end(now: datetime | None) -> datetime:
    """Now (UTC), minus the incomplete trailing minutes, rounded down to 5 minutes."""
    now = now or datetime.now(timezone.utc)
    t = now - timedelta(minutes=TRAILING_EXCLUDE_MIN)
    return t.replace(minute=t.minute - t.minute % 5, second=0, microsecond=0)


def _chunks(items: list, size: int):
    for k in range(0, len(items), size):
        yield items[k:k + size]