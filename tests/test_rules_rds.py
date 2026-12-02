"""rules/rds.py: R1 idle instance and R7 Multi-AZ on non-prod, with synthetic aggregates."""

from aws_cost_scout.models import Finding, InsufficientData
from aws_cost_scout.pricing.static import StaticPrices
from aws_cost_scout.rules.rds import r1_idle_instance, r7_multi_az_nonprod
from tests.helpers import agg, resource

PRICES = StaticPrices()
CFG = {"instance_class": "db.m5.large", "engine": "mysql", "multi_az": False,
       "allocated_storage_gb": 100, "storage_type": "gp3"}


def idle_aggs(window=30, conn_max=0.0, cpu_p99=2.0, iops_mean=1.0):
    return {
        "DatabaseConnections:Maximum": agg("DatabaseConnections", window=window, max=conn_max,
                                           days_since_nonzero=None),
        "CPUUtilization:Maximum": agg(window=window, p99=cpu_p99, max=cpu_p99),
        "ReadIOPS+WriteIOPS:Average": agg("ReadIOPS+WriteIOPS", "Average", window=window, mean=iops_mean),
    }


def test_r1_flags_idle_instance_with_high_confidence():
    f = r1_idle_instance(resource(config=CFG), idle_aggs(), PRICES)
    assert isinstance(f, Finding)
    assert f.rule_id == "R1" and f.confidence == "HIGH"
    assert f.savings_monthly > 0
    assert "delete" in f.action.lower()          # idle 30 days -> delete


def test_r1_ignores_instance_with_connections():
    assert r1_idle_instance(resource(config=CFG), idle_aggs(conn_max=3), PRICES) is None


def test_r1_ignores_busy_cpu():
    assert r1_idle_instance(resource(config=CFG), idle_aggs(cpu_p99=40), PRICES) is None


def test_r1_not_enough_days_is_insufficient_data():
    out = r1_idle_instance(resource(config=CFG), idle_aggs(window=3), PRICES)
    assert isinstance(out, InsufficientData)


def test_r1_skips_replicas_and_stopped():
    assert r1_idle_instance(resource(config={**CFG, "replica_source": "x"}), idle_aggs(), PRICES) is None
    assert r1_idle_instance(resource(config=CFG, status="stopped"), idle_aggs(), PRICES) is None


def test_r7_multi_az_on_dev_saves_the_standby():
    res = resource("dev-db", config={**CFG, "multi_az": True}, tags={"Environment": "dev"})
    f = r7_multi_az_nonprod(res, {}, PRICES)
    assert isinstance(f, Finding) and f.savings_monthly > 0


def test_r7_never_on_prod_or_unknown():
    for tags in ({"Environment": "prod"}, {}):
        res = resource("orders", config={**CFG, "multi_az": True}, tags=tags)
        assert r7_multi_az_nonprod(res, {}, PRICES) is None
