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
from aws_cost_scout import mockdata

MAX_QUERIES_PER_CALL = 500        # GetMetricData limit
TRAILING_EXCLUDE_MIN = 15         # newest minutes are often incomplete (doc 5.3)

_MOCK_NAME = "metric_series.json"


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
    client = session.client("cloudwatch")

    # GetMetricData uses one StartTime/EndTime per call, so group the
    # requests by window length first.
    by_window: dict[int, list[int]] = defaultdict(list)
    for i, (_, spec) in enumerate(requests):
        by_window[spec.window_days].append(i)

    results: list[MetricSeries | None] = [None] * len(requests)

    for window_days, indexes in by_window.items():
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
    """
    table: dict[tuple, list] = {}
    mock_path = mockdata.mock_file(_MOCK_NAME)
    if mock_path.exists():
        data = json.loads(mock_path.read_text(encoding="utf-8"))
        for s in data.get("series", []):
            pts = [(datetime.fromisoformat(t), float(v)) for t, v in s["points"]]
            table[(s["arn"], s["metric"], s["statistic"])] = pts

    out = []
    for arn, spec in requests:
        start = end - timedelta(days=spec.window_days)
        pts = [(t, v) for t, v in table.get((arn, spec.metric, spec.statistic), [])
               if start <= t < end]
        out.append(MetricSeries(arn=arn, spec=spec, start=start, end=end, points=pts))
    return out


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