"""
metrics/aggregate.py
--------------------
Turns MetricSeries (thousands of raw points) into MetricAggregate (a small
summary the rules read): percentiles, max, mean, min, sum, coverage, days
since the last non-zero value.

Pipeline stage 4 in the Data Foundations doc (section 6): "Per series:
distribution of per-interval maxima (p50, p95, p99, max), mean, totals of
counters, minimum of gauges, hours-at-floor".

Pure functions only: no AWS calls, easy to test.
"""

from __future__ import annotations

from datetime import timedelta

from aws_cost_scout.models import MetricSpec, MetricSeries, MetricAggregate

# Pairs the rules use as one number (doc: "ReadIOPS + WriteIOPS", etc.)
COMBINED = {
    "ReadIOPS+WriteIOPS":             ("ReadIOPS", "WriteIOPS"),
    "ReadThroughput+WriteThroughput": ("ReadThroughput", "WriteThroughput"),
    "NetworkReceive+Transmit":        ("NetworkReceiveThroughput", "NetworkTransmitThroughput"),
}


# ----------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------

def key(metric: str, statistic: str) -> str:
    """How aggregates are looked up: 'CPUUtilization:Maximum', 'ReadIOPS:Average'…"""
    return f"{metric}:{statistic}"


def summarize(series: MetricSeries, floor: float | None = None) -> MetricAggregate:
    """Summarize one series. `floor` (optional) enables hours_at_floor (Aurora MinCapacity)."""
    values = sorted(series.values())
    n = len(values)

    agg = MetricAggregate(
        metric=series.spec.metric,
        statistic=series.spec.statistic,
        window_days=series.spec.window_days,
        coverage=round(series.coverage, 4),
        count=n,
    )
    if n == 0:
        return agg                               # empty: all stats stay None

    agg.p1   = _percentile(values, 1)
    agg.p5   = _percentile(values, 5)
    agg.p50  = _percentile(values, 50)
    agg.p95  = _percentile(values, 95)
    agg.p99  = _percentile(values, 99)
    agg.max  = values[-1]
    agg.min  = values[0]
    agg.sum  = sum(values)
    agg.mean = agg.sum / n
    agg.days_since_nonzero = _days_since_nonzero(series)
    agg.zero_share = sum(1 for v in values if v == 0) / n
    agg.min_share = sum(1 for v in values if v <= values[0] + 1e-9) / n
    agg.slope_per_day = _slope_per_day(series)

    if floor is not None:
        at_floor = sum(1 for v in values if v <= floor)
        agg.hours_at_floor = at_floor * series.spec.period_s / 3600
    return agg


def combine(a: MetricSeries, b: MetricSeries, name: str) -> MetricSeries:
    """
    Add two series point by point (e.g. ReadIOPS + WriteIOPS).
    Only timestamps present in BOTH are kept: if one side is missing at a
    timestamp, adding just the other side would understate the total.
    """
    b_by_time = dict(b.points)
    points = [(t, v + b_by_time[t]) for t, v in a.points if t in b_by_time]

    spec = MetricSpec(a.spec.namespace, name, a.spec.dimensions,
                      a.spec.statistic, a.spec.period_s, a.spec.window_days)
    return MetricSeries(arn=a.arn, spec=spec, start=a.start, end=a.end, points=points)


def aggregate_resource(series_list: list[MetricSeries]) -> dict[str, MetricAggregate]:
    """
    All series of ONE resource -> {"Metric:Statistic": MetricAggregate},
    including the combined pairs from COMBINED.
    """
    by_key = {key(s.spec.metric, s.spec.statistic): s for s in series_list}
    out = {k: summarize(s) for k, s in by_key.items()}

    for name, (left, right) in COMBINED.items():
        for stat in ("Average", "Maximum"):
            a, b = by_key.get(key(left, stat)), by_key.get(key(right, stat))
            if a is not None and b is not None:
                out[key(name, stat)] = summarize(combine(a, b, name))
    return out


def aggregate_all(series: list[MetricSeries]) -> dict[str, dict[str, MetricAggregate]]:
    """Every series from fetch() -> {arn: {"Metric:Statistic": MetricAggregate}}."""
    by_arn: dict[str, list[MetricSeries]] = {}
    for s in series:
        by_arn.setdefault(s.arn, []).append(s)
    return {arn: aggregate_resource(lst) for arn, lst in by_arn.items()}


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

def _percentile(sorted_values: list[float], p: float) -> float:
    """Linear interpolation between closest ranks (same as numpy's default)."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * p / 100
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def _slope_per_day(series: MetricSeries) -> float | None:
    """Least-squares slope of value over time, in units per day (None with < 2 points)."""
    pts = series.points
    if len(pts) < 2:
        return None
    t0 = pts[0][0]
    xs = [(t - t0) / timedelta(days=1) for t, _ in pts]
    ys = [v for _, v in pts]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    var = sum((x - mx) ** 2 for x in xs)
    if var == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var


def _days_since_nonzero(series: MetricSeries) -> float | None:
    """Days from the end of the window back to the last point with value > 0."""
    last = None
    for t, v in series.points:
        if v > 0 and (last is None or t > last):
            last = t
    if last is None:
        return None                              # never non-zero in this window
    return round((series.end - last) / timedelta(days=1), 2)