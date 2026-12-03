"""rules/aurora.py: A7 backtrack on dev/test, with a hand-built cluster context."""

from aws_cost_scout.models import Finding
from aws_cost_scout.pricing.static import StaticPrices
import os

from aws_cost_scout.rules.aurora import a1_idle_cluster, a7_backup_backtrack, a8_extended_support
from tests.helpers import agg, resource

PRICES = StaticPrices()


def cluster_ctx(env="test", conn_max=10.0, backtrack=True):
    cl = resource("aurora-c", rtype="cluster", tags={"Environment": env},
                  config={"engine": "aurora-mysql", "storage_type": "aurora", "backup_retention_days": 7,
                          "backtrack_window_s": 86400 if backtrack else 0})
    m = resource("c-writer", parent_arn=cl.arn,
                 config={"instance_class": "db.r6g.large", "engine": "aurora-mysql", "writer": True})
    member_aggs = {"DatabaseConnections:Maximum": agg("DatabaseConnections", max=conn_max, zero_share=0.0),
                   "CPUUtilization:Maximum": agg(p99=1.0, p50=1.0, max=1.0, mean=1.0)}
    cl_aggs = {"BacktrackChangeRecordsStored:Maximum": agg("BacktrackChangeRecordsStored", mean=5e6, max=5e6)}
    ctx = {"by_arn": {cl.arn: cl, m.arn: m}, "aggs": {cl.arn: cl_aggs, m.arn: member_aggs},
           "members": {cl.arn: [m]}}
    return cl, cl_aggs, ctx


def test_a7_backtrack_on_test_cluster():
    cl, a, ctx = cluster_ctx()
    f = a7_backup_backtrack(cl, a, PRICES, ctx)
    assert isinstance(f, Finding) and f.rule_id == "A7"
    assert abs(f.savings_monthly - 0.012 * 5 * 730) < 0.05     # $0.012 per M records per hour
    assert "backtrack" in f.action


def test_a7_not_on_prod():
    cl, a, ctx = cluster_ctx(env="prod")
    assert a7_backup_backtrack(cl, a, PRICES, ctx) is None


def test_a7_nothing_to_do_without_backtrack():
    cl, a, ctx = cluster_ctx(backtrack=False)
    assert a7_backup_backtrack(cl, a, PRICES, ctx) is None


def test_a7_leaves_idle_cluster_to_a1():
    cl, a, ctx = cluster_ctx(conn_max=0.0)
    assert a7_backup_backtrack(cl, a, PRICES, ctx) is None


def test_a1_flags_cluster_when_every_member_is_idle():
    cl, a, ctx = cluster_ctx(conn_max=0.0)
    f = a1_idle_cluster(cl, a, PRICES, ctx)
    assert isinstance(f, Finding) and f.rule_id == "A1"


def test_a1_not_when_a_member_is_used():
    cl, a, ctx = cluster_ctx(conn_max=5.0)
    assert a1_idle_cluster(cl, a, PRICES, ctx) is None


def _a8(version, conn_max=10.0):
    cl, a, ctx = cluster_ctx(conn_max=conn_max)
    m = ctx["members"][cl.arn][0]
    m.config["engine_version"] = version
    os.environ["COST_SCOUT_TODAY"] = "2026-12-02"
    try:
        return a8_extended_support(m, ctx["aggs"][m.arn], PRICES, ctx)
    finally:
        os.environ.pop("COST_SCOUT_TODAY", None)


def test_a8_aurora_mysql_2_pays_year_3_rate():
    f = _a8("5.7.mysql_aurora.2.11.5")
    assert isinstance(f, Finding) and f.rule_id == "A8" and f.component == "support"
    assert f.savings_monthly == 0.20 * 2 * 730                 # db.r6g.large = 2 vCPU, year-3 rate


def test_a8_supported_aurora_version_is_fine():
    assert _a8("8.0.mysql_aurora.3.08.0") is None


def test_a8_idle_cluster_is_left_to_a1():
    assert _a8("5.7.mysql_aurora.2.11.5", conn_max=0.0) is None


def _cluster_snap(created, retention=7, exists=True):
    from datetime import datetime, timezone
    res = resource("cs-1", rtype="cluster-snapshot", service="aurora",
                   config={"snapshot_type": "manual", "source_cluster": "c", "source_exists": exists,
                           "source_retention_days": retention, "allocated_storage_gb": 1000,
                           "engine": "aurora-mysql", "engine_version": "3.08"})
    res.created_at = datetime.fromisoformat(created).replace(tzinfo=timezone.utc)
    os.environ["COST_SCOUT_TODAY"] = "2026-12-02"
    try:
        return a7_backup_backtrack(res, {}, PRICES, {"by_arn": {}, "aggs": {}, "members": {}})
    finally:
        os.environ.pop("COST_SCOUT_TODAY", None)


def test_a7_old_cluster_snapshot_is_billed_at_full_size():
    f = _cluster_snap("2025-06-01")
    assert f.rule_id == "A7" and f.savings_monthly == round(0.021 * 1000, 2)


def test_a7_recent_cluster_snapshot_is_free():
    assert _cluster_snap("2026-11-25") is None
