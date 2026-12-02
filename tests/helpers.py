"""Small builders shared by the tests: resources, series, aggregates and findings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from aws_cost_scout.models import Finding, MetricAggregate, MetricSeries, MetricSpec, Resource

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def resource(id="db-1", *, rtype="instance", status="available", config=None, tags=None,
             parent_arn=None, service="rds", age_days=365) -> Resource:
    kind = "cluster" if rtype == "cluster" else "db"
    return Resource(arn=f"arn:aws:rds:us-east-1:000000000000:{kind}:{id}", id=id, service=service,
                    resource_type=rtype, region="us-east-1", status=status,
                    created_at=NOW - timedelta(days=age_days), config=config or {}, tags=tags or {},
                    parent_arn=parent_arn)


def series(values, *, metric="CPUUtilization", stat="Maximum", days=1, period=300,
           arn="arn:x", missing_every=None) -> MetricSeries:
    """A series over `days` days; `values` is a list (cycled) or one number. Every n-th point dropped."""
    spec = MetricSpec("AWS/RDS", metric, (("DBInstanceIdentifier", "db-1"),), stat, period, days)
    start = NOW - timedelta(days=days)
    n = days * 86400 // period
    vals = values if isinstance(values, list) else [values]
    pts = [(start + timedelta(seconds=i * period), float(vals[i % len(vals)])) for i in range(n)
           if not (missing_every and i % missing_every == 0)]
    return MetricSeries(arn=arn, spec=spec, start=start, end=NOW, points=pts)


def agg(metric="CPUUtilization", stat="Maximum", *, window=30, coverage=1.0, **stats) -> MetricAggregate:
    """A MetricAggregate with only the statistics a test cares about."""
    a = MetricAggregate(metric=metric, statistic=stat, window_days=window, coverage=coverage,
                        count=int(coverage * window * 288))
    for k, v in stats.items():
        setattr(a, k, v)
    return a


def finding(rule_id, savings, arn="arn:x", rid="db-1") -> Finding:
    return Finding(rule_id=rule_id, arn=arn, resource_id=rid, title=rule_id, severity="MEDIUM",
                   confidence="HIGH", evidence={}, window_days=30, provenance="test",
                   action="test", savings_monthly=savings)
