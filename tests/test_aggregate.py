"""metrics/aggregate.py: percentiles, coverage, combined series, missing data stays missing."""

from aws_cost_scout.metrics.aggregate import (_percentile, aggregate_all, combine, key, summarize)
from tests.helpers import series


def test_percentile_interpolates_linearly():
    assert _percentile([1, 2, 3, 4], 50) == 2.5
    assert _percentile([10], 99) == 10
    assert _percentile([0, 100], 99) == 99


def test_summarize_basic_stats():
    a = summarize(series([0, 10, 20, 30]))
    assert a.has_data
    assert a.coverage == 1.0
    assert a.max == 30 and a.min == 0
    assert a.mean == 15
    assert a.zero_share == 0.25


def test_empty_series_is_missing_not_zero():
    a = summarize(series([5], missing_every=1))          # every point dropped
    assert not a.has_data
    assert a.coverage == 0
    assert a.max is None and a.mean is None


def test_gaps_lower_coverage():
    a = summarize(series([5], missing_every=2))          # half the points dropped
    assert abs(a.coverage - 0.5) < 0.01


def test_days_since_nonzero_none_when_always_zero():
    assert summarize(series([0])).days_since_nonzero is None


def test_combine_keeps_only_common_timestamps():
    a = series([1])
    b = series([2], missing_every=2)
    c = combine(a, b, "A+B")
    assert len(c.points) == len(b.points)
    assert all(v == 3 for v in c.values())
    assert c.spec.metric == "A+B"


def test_aggregate_all_adds_combined_iops():
    r = series([3], metric="ReadIOPS", stat="Average")
    w = series([4], metric="WriteIOPS", stat="Average")
    out = aggregate_all([r, w])["arn:x"]
    assert key("ReadIOPS+WriteIOPS", "Average") in out
    assert out["ReadIOPS+WriteIOPS:Average"].mean == 7
