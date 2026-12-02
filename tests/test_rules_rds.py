"""rules/rds.py: R1 idle instance and R7 Multi-AZ on non-prod, with synthetic aggregates."""

import os

from aws_cost_scout.models import Finding, InsufficientData
from aws_cost_scout.pricing.static import StaticPrices
from aws_cost_scout.rules.rds import r1_idle_instance, r7_multi_az_nonprod, r9_extended_support, r11_backup_snapshots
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


def _r9(version, **cfg):
    os.environ["COST_SCOUT_TODAY"] = "2026-12-02"
    try:
        res = resource(config={**CFG, "engine": cfg.pop("engine", "mysql"), "engine_version": version, **cfg})
        return r9_extended_support(res, {}, PRICES)
    finally:
        os.environ.pop("COST_SCOUT_TODAY", None)


def test_r9_mysql_80_pays_extended_support():
    f = _r9("8.0.35")
    assert isinstance(f, Finding) and f.rule_id == "R9"
    assert f.savings_monthly == 0.10 * 2 * 730                 # db.m5.large = 2 vCPU, Single-AZ


def test_r9_multi_az_doubles_the_charge():
    assert _r9("8.0.35", multi_az=True).savings_monthly == 0.10 * 2 * 2 * 730


def test_r9_upcoming_is_a_warning_without_saving():
    f = _r9("14.12", engine="postgres")
    assert f.savings_monthly is None and "88 days" in f.title


def test_r9_supported_version_is_fine():
    assert _r9("8.4.3") is None and _r9("15.4", engine="postgres") is None


def test_r9_disabled_lifecycle_means_forced_upgrade_not_charge():
    f = _r9("8.0.35", engine_lifecycle_support="open-source-rds-extended-support-disabled")
    assert f.savings_monthly is None and "automatic" in f.title.lower()


def _snap(created, *, free=1000, manual=2000, size=500, exists=False, tags=None):
    os.environ["COST_SCOUT_TODAY"] = "2026-12-02"
    try:
        res = resource("snap-1", rtype="snapshot", age_days=0, tags=tags,
                       config={"snapshot_type": "manual", "source_instance": "gone", "source_exists": exists,
                               "allocated_storage_gb": size, "region_free_backup_gb": free,
                               "region_manual_snapshot_gb": manual, "engine": "mysql", "engine_version": "8.0"})
        from datetime import datetime, timezone
        res.created_at = datetime.fromisoformat(created).replace(tzinfo=timezone.utc)
        return r11_backup_snapshots(res, {}, PRICES)
    finally:
        os.environ.pop("COST_SCOUT_TODAY", None)


def test_r11_old_snapshot_billed_share():
    f = _snap("2025-01-01")
    assert f.rule_id == "R11" and f.component == "snapshot"
    assert f.savings_monthly == round(0.095 * 500 * 0.5, 2)     # half of the snapshot storage is above the allowance


def test_r11_skips_recent_free_and_compliance_snapshots():
    assert _snap("2026-11-01") is None                           # < 90 days
    assert _snap("2025-01-01", free=3000) is None               # inside the free allowance
    assert _snap("2025-01-01", tags={"legal-hold": "yes"}) is None


def test_r11_retention_on_dev_instance_is_a_warning():
    res = resource("dev-db", config={**CFG, "backup_retention_days": 14}, tags={"Environment": "dev"})
    f = r11_backup_snapshots(res, {}, PRICES)
    assert f.savings_monthly is None and f.component == "backup"
