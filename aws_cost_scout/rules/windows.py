"""
rules/windows.py
----------------
Per-rule lookback windows (doc sections 4.1, 5.2, 7–11).

metrics/aggregate.py summarizes every series over the whole fetch window (30 days).
Some rules use a different period (C1 idle 14 d, C2 sizing 28 d) or must restart
the window at the last configuration change (doc 4.1: "evaluate metrics only for
the interval during which that configuration was in force") or at creation
(doc 5.2). These helpers slice the raw series that the runner passes in
ctx["series"] and summarize the slice with the same aggregate.summarize(), so the
statistics mean exactly the same thing as everywhere else.

    w = window(res, ctx, days=14, minimum=7, changed_at=last_modify)
    if isinstance(w, InsufficientData): ...
    a = windowed(ctx, res.arn, w)          # {"Metric:Statistic": MetricAggregate}
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from aws_cost_scout.metrics.aggregate import key, summarize
from aws_cost_scout.models import InsufficientData, MetricAggregate, MetricSeries, MetricSpec, Resource


@dataclass
class Window:
    start: datetime
    end: datetime
    note: str = ""                 # why it is shorter than the rule's period

    @property
    def days(self) -> float:
        return (self.end - self.start) / timedelta(days=1)

    @property
    def hours(self) -> float:
        return (self.end - self.start) / timedelta(hours=1)


def scan_end(ctx: dict) -> datetime:
    """End of the fetched window (all series share it), or now."""
    for lst in ctx.get("series", {}).values():
        for s in lst:
            return s.end
    return datetime.now(timezone.utc)


def window(res: Resource, ctx: dict, days: float, minimum: float, rule_id: str = "",
           changed_at: datetime | None = None) -> Window | InsufficientData:
    """The rule's window, shortened to the resource's age and its last configuration change."""
    end = scan_end(ctx)
    start, note = end - timedelta(days=days), ""
    if res.created_at and res.created_at > start:
        start, note = res.created_at, f"created {(end - res.created_at) / timedelta(days=1):.0f} days ago"
    if changed_at and changed_at > start:
        start, note = changed_at, f"configuration changed {changed_at:%Y-%m-%d}"
    w = Window(start=start, end=end, note=note)
    if w.days < minimum * 0.95:                       # doc 4.3: 95% of a period counts as reached
        return InsufficientData(rule_id, res.arn, res.id,
                                f"{note or 'window'}: {max(w.days, 0):.1f} days of usable data (needs {minimum})")
    return w


def series(ctx: dict, arn: str, k: str) -> MetricSeries | None:
    for s in ctx.get("series", {}).get(arn, []):
        if key(s.spec.metric, s.spec.statistic) == k:
            return s
    return None


def points(ctx: dict, arn: str, k: str, w: Window) -> list[tuple[datetime, float]]:
    s = series(ctx, arn, k)
    return [(t, v) for t, v in s.points if w.start <= t < w.end] if s else []


def windowed(ctx: dict, arn: str, w: Window) -> dict[str, MetricAggregate]:
    """Every series of `arn`, cut to the window and summarized."""
    out = {}
    for s in ctx.get("series", {}).get(arn, []):
        start = max(w.start, s.end - timedelta(days=s.spec.window_days))
        spec = MetricSpec(s.spec.namespace, s.spec.metric, s.spec.dimensions, s.spec.statistic,
                          s.spec.period_s, max(1, round((w.end - start) / timedelta(days=1))))
        cut = MetricSeries(arn=arn, spec=spec, start=start, end=w.end,
                           points=[(t, v) for t, v in s.points if start <= t < w.end])
        out[key(s.spec.metric, s.spec.statistic)] = summarize(cut)
    return out


def total(a: dict[str, MetricAggregate], k: str) -> float:
    """Sum of a counter; a missing counter counts as 0 (doc 5.1)."""
    x = a.get(k)
    return (x.sum or 0.0) if x and x.has_data else 0.0


def coverage(a: dict[str, MetricAggregate], k: str) -> float:
    x = a.get(k)
    return x.coverage if x else 0.0


def hourly(pts: list[tuple[datetime, float]], how: str = "sum") -> dict[datetime, float]:
    buckets: dict[datetime, list[float]] = {}
    for t, v in pts:
        buckets.setdefault(t.replace(minute=0, second=0, microsecond=0), []).append(v)
    agg = {"sum": sum, "max": max, "mean": lambda vs: sum(vs) / len(vs)}[how]
    return {h: agg(vs) for h, vs in buckets.items()}


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    pos = (len(s) - 1) * p / 100
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def last_nonzero(ctx: dict, arn: str, keys: list[str]) -> datetime | None:
    """Most recent timestamp with a value > 0 across the given series (whole fetch window)."""
    latest = None
    for k in keys:
        s = series(ctx, arn, k)
        for t, v in (s.points if s else []):
            if v > 0 and (latest is None or t > latest):
                latest = t
    return latest


def downgrade(conf: str) -> str:
    return {"HIGH": "MEDIUM", "MEDIUM": "LOW"}.get(conf, "LOW")
