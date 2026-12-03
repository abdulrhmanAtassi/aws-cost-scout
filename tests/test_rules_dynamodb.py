"""rules/dynamodb.py: D1–D8 with hand-built series, plus parent -> child folding and D9."""

import pytest

from aws_cost_scout.engine.commitments_dynamodb_documentdb import d9_reserved_capacity
from aws_cost_scout.engine.dedupe import ResourceResult, dedupe_resource, fold_children
from aws_cost_scout.models import Finding, InsufficientData
from aws_cost_scout.pricing.dynamodb_prices import DynamoDBPrices
from aws_cost_scout.rules import dynamodb as d
from tests.helpers import finding
from tests.helpers_dynamodb_documentdb import DAY, agg_of, ctx_for, spike, table

P = DynamoDBPrices()
H = 730
CR, CW, PR, PW = d.CR, d.CW, d.PR, d.PW


def run(rule, res, ctx):
    return rule(res, agg_of(ctx, res), P, ctx)


# ---------------------------------------------------------------- D1

def idle_table(**kw):
    rs = table("idle", rcu=5, wcu=5, size_gib=50, pitr=True, **kw)
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 0, CW: 0, PR: 5, PW: 5, d.RT: 0, d.WT: 0}})
    return rs, ctx


def test_d1_flags_unused_table_with_full_cost():
    (t,), ctx = idle_table()
    f = run(d.d1_unused_table, t, ctx)
    assert isinstance(f, Finding) and f.rule_id == "D1" and f.severity == "HIGH" and f.confidence == "HIGH"
    capacity = (5 * P.rcu_hour + 5 * P.wcu_hour) * H
    storage = (50 - P.free_storage_gb) * P.storage_gb_month           # only storage above the free tier
    assert f.savings_monthly == pytest.approx(capacity + storage + 50 * P.pitr_gb_month, abs=0.02)


def test_d1_protected_table_is_low_severity():
    (t,), ctx = idle_table(deletion_protection=True)
    assert run(d.d1_unused_table, t, ctx).severity == "LOW"


def test_d1_not_when_a_gsi_is_read():
    rs = table("t", rcu=5, wcu=5, gsis=[("g", 1, 5, 5)])
    t, g = rs
    ctx = ctx_for(rs, {t.arn: {CR: 0, CW: 0, PR: 5, PW: 5}, g.arn: {CR: 30, CW: 0}})
    assert run(d.d1_unused_table, t, ctx) is None


def test_d1_not_when_a_stream_consumer_reads():
    rs = table("t", rcu=5, wcu=5, stream=True)
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 0, CW: 0, PR: 5, PW: 5, d.STREAM: 4}})
    assert run(d.d1_unused_table, t, ctx) is None


def test_d1_too_new_is_insufficient():
    rs = table("t", rcu=5, wcu=5, age_days=5)
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 0, CW: 0, PR: 5, PW: 5}})
    r = run(d.d1_unused_table, t, ctx)
    assert isinstance(r, InsufficientData) and "needs 14" in r.reason


# ---------------------------------------------------------------- D2

def test_d2_gsi_with_writes_but_no_reads():
    rs = table("t", rcu=50, wcu=50, size_gib=100, gsis=[("by-x", 2, 50, 50)])
    t, g = rs
    ctx = ctx_for(rs, {t.arn: {CR: 3000, CW: 300}, g.arn: {CR: 0, CW: 300, PR: 50, PW: 50}})
    f = run(d.d2_unused_gsi, g, ctx)
    assert f.rule_id == "D2"
    assert f.savings_monthly == pytest.approx((50 * P.rcu_hour + 50 * P.wcu_hour) * H + 2 * P.storage_gb_month,
                                              abs=0.02)
    assert "by-x" in f.action and run(d.d2_unused_gsi, t, ctx) is None


# ---------------------------------------------------------------- D3

def overprovisioned(throttles=0, autoscaling=None, prov=1000):
    rs = table("busy", rcu=1000, wcu=100, autoscaling=autoscaling)
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 10 * 300, CW: 50 * 300, PR: prov, PW: 100, d.RT: throttles, d.WT: 0}})
    return t, ctx


def test_d3_read_side_overprovisioned():
    t, ctx = overprovisioned()
    f = run(d.d3_overprovisioned, t, ctx)
    assert f.rule_id == "D3" and f.component == "capacity"
    assert f.savings_monthly == pytest.approx((1000 - 15) * P.rcu_hour * H, abs=0.02)   # ceil(10 / 0.7) = 15
    assert f.action.startswith("Set provisioned RCU 1000 -> 15")     # 'RCU' keeps its capitals
    assert "WCU utilization p99" not in f.evidence                   # write side is 50% used


def test_d3_suppressed_by_throttling():
    t, ctx = overprovisioned(throttles=3)
    assert run(d.d3_overprovisioned, t, ctx) is None


def test_d3_autoscaling_minimum_binds():
    t, ctx = overprovisioned(autoscaling={"read": {"min": 500, "max": 4000, "target": 70}}, prov=500)
    f = run(d.d3_overprovisioned, t, ctx)
    assert "auto scaling minimum 500 -> 15" in f.action
    assert f.savings_monthly == pytest.approx((500 - 15) * P.rcu_hour * H, abs=0.02)


# ---------------------------------------------------------------- D4

def test_d4_spiky_provisioned_table_cheaper_on_demand():
    rs = table("spiky", rcu=1000, wcu=1000)
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: spike(500 * 300), CW: 0, PR: 1000, PW: 1000}})
    f = run(d.d4_capacity_mode, t, ctx)
    assert f.title == "Provisioned table cheaper on-demand"
    od = 500 * 300 * 30 / 1e6 * P.rru_million / (30 * 24) * H
    assert f.savings_monthly == pytest.approx((1000 * P.rcu_hour + 1000 * P.wcu_hour) * H - od, abs=0.05)


def test_d4_steady_on_demand_table_cheaper_provisioned():
    rs = table("steady", tags={"env": "prod"})
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 100 * 300, CW: 50 * 300}})
    f = run(d.d4_capacity_mode, t, ctx)
    assert f.title == "Steady on-demand table cheaper provisioned"
    od = (100 * P.rru_million + 50 * P.wru_million) * 3600 * H / 1e6
    sim = (143 * P.rcu_hour + 72 * P.wcu_hour) * H                  # ceil(100/0.7), ceil(50/0.7)
    assert f.savings_monthly == pytest.approx(od - sim, abs=0.05)


def test_d4_never_moves_dev_tables_off_on_demand():
    rs = table("steady", tags={"env": "dev"})
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 100 * 300, CW: 50 * 300}})
    assert run(d.d4_capacity_mode, t, ctx) is None


# ---------------------------------------------------------------- D5

def test_d5_storage_heavy_table_to_standard_ia():
    rs = table("archive", size_gib=1000)
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 1, CW: 0}})
    f = run(d.d5_table_class, t, ctx)
    assert f.component == "table_class" and "STANDARD_INFREQUENT_ACCESS" in f.action
    assert f.savings_monthly == pytest.approx(1000 * (P.storage_gb_month - P.storage_gb_month_ia), abs=0.5)


def test_d5_not_for_a_throughput_heavy_table():
    rs = table("hot", size_gib=1)
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 100 * 300, CW: 100 * 300}})
    assert run(d.d5_table_class, t, ctx) is None


# ---------------------------------------------------------------- D6

def test_d6_variable_load_without_auto_scaling():
    rs = table("bursty", rcu=1000, wcu=10)
    t = rs[0]
    reads = [600 * 300] * 12 + [50 * 300] * (DAY - 12)               # one busy hour a day
    ctx = ctx_for(rs, {t.arn: {CR: reads, CW: 0, PR: 1000, PW: 10}})
    f = run(d.d6_autoscaling, t, ctx)
    assert f.rule_id == "D6" and f.action.startswith("Register RCU auto scaling")
    sim = (858 + 23 * 72) / 24                                       # hourly ceil(max / 0.7)
    assert f.savings_monthly == pytest.approx((1000 - sim) * P.rcu_hour * H, abs=0.05)


def test_d6_low_target_utilization():
    rs = table("t", rcu=1000, wcu=10, autoscaling={"read": {"min": 1, "max": 4000, "target": 30}})
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {CR: 100 * 300, CW: 0, PR: 1000, PW: 10}})
    f = run(d.d6_autoscaling, t, ctx)
    assert "Raise the RCU target to 70%" in f.action


# ---------------------------------------------------------------- D7

def test_d7_unused_replica_and_dr_tag():
    rs = table("profiles", rcu=10, wcu=10, size_gib=10, replicas=["eu-west-1"])
    t, rep = rs
    ctx = ctx_for(rs, {t.arn: {CR: 3000, CW: 300}, rep.arn: {CR: 0, CW: 300}})
    f = run(d.d7_unused_replica, rep, ctx)
    assert f.rule_id == "D7" and "eu-west-1" in f.action
    assert f.savings_monthly == pytest.approx((10 * P.rcu_hour + 10 * P.replicated_wcu_hour) * H
                                              + 10 * P.storage_gb_month, abs=0.02)
    rs = table("profiles", rcu=10, wcu=10, replicas=["eu-west-1"], tags={"purpose": "dr"})
    ctx = ctx_for(rs, {rs[0].arn: {CR: 3000}, rs[1].arn: {CR: 0}})
    assert run(d.d7_unused_replica, rs[1], ctx) is None


def test_d7_stream_without_readers_is_a_no_saving_finding():
    rs = table("t", stream=True)
    ctx = ctx_for(rs, {rs[0].arn: {CR: 30, CW: 30, d.STREAM: 0}})
    f = run(d.d7_unused_stream, rs[0], ctx)
    assert f.savings_monthly is None and "stream" in f.action


# ---------------------------------------------------------------- D8

def test_d8_pitr_on_dev_and_old_backups():
    rs = table("flags", size_gib=4, pitr=True, tags={"env": "dev"}, backups=[("old", 200, 10), ("new", 5, 10)])
    ctx = ctx_for(rs, {rs[0].arn: {CR: 30, CW: 30}})
    f = run(d.d8_backup, rs[0], ctx)
    assert f.savings_monthly == pytest.approx(4 * P.pitr_gb_month + 10 * P.backup_gb_month, abs=0.01)
    assert "1 on-demand backup" in f.action


def test_d8_pitr_on_prod_is_fine():
    rs = table("orders", size_gib=4, pitr=True, tags={"env": "prod"})
    ctx = ctx_for(rs, {rs[0].arn: {CR: 30, CW: 30}})
    assert run(d.d8_backup, rs[0], ctx) is None


def test_d8_ttl_hint_only_for_time_bound_names_with_writes():
    rs = table("user-sessions", size_gib=5)
    ctx = ctx_for(rs, {rs[0].arn: {CR: 30, CW: 30}})
    assert run(d.d8_ttl_hint, rs[0], ctx).savings_monthly is None
    ctx = ctx_for(rs, {rs[0].arn: {CR: 30, CW: 0}})
    assert run(d.d8_ttl_hint, rs[0], ctx) is None


# ---------------------------------------------------------------- folding and D9

def test_parent_delete_supersedes_child_findings():
    rs = table("t", rcu=5, wcu=5, gsis=[("g", 1, 5, 5)])
    t, g = rs
    parent = dedupe_resource(t, [finding("D1", 30.0, arn=t.arn)])
    child = dedupe_resource(g, [finding("D3", 10.0, arn=g.arn)])
    fold_children([parent, child])
    assert child.kept == [] and "superseded by D1" in child.alternatives[0][1]


def test_capacity_mode_change_supersedes_gsi_capacity_findings():
    rs = table("t", rcu=5, wcu=5, gsis=[("g", 1, 5, 5)])
    t, g = rs
    parent = dedupe_resource(t, [finding("D4", 30.0, arn=t.arn)])
    child = dedupe_resource(g, [finding("D3", 10.0, arn=g.arn), finding("D2", 4.0, arn=g.arn)])
    fold_children([parent, child])
    assert [f.rule_id for f in child.kept] == ["D2"]       # D2 is a delete: it already won inside the GSI


def d9_setup(days=60, blocked=False):
    rs = table("steady", rcu=1000, wcu=300)
    t = rs[0]
    ctx = ctx_for(rs, {t.arn: {"ProvisionedReadCapacityUnits:Minimum": (1000, days, 3600),
                           "ProvisionedWriteCapacityUnits:Minimum": (300, days, 3600)}})
    rr = ResourceResult(resource=t, kept=[finding("D3", 5.0, arn=t.arn)] if blocked else [])
    return [rr], ctx["series"]


def test_d9_reserved_capacity_in_100_unit_lots():
    results, series = d9_setup()
    rr, summary = d9_reserved_capacity(results, series, P, "us-east-1")
    f = rr.kept[0]
    assert f.rule_id == "D9" and summary["reserve_units"] == {"Read": 1000, "Write": 300}
    assert f.savings_monthly == pytest.approx(
        (1000 * (P.rcu_hour - P.reserved_rcu_hour) + 300 * (P.wcu_hour - P.reserved_wcu_hour)) * H, abs=0.02)


def test_d9_waits_for_open_capacity_changes():
    results, series = d9_setup(blocked=True)
    rr, summary = d9_reserved_capacity(results, series, P, "us-east-1")
    assert rr is None and summary["skipped_for_open_changes"] == {"steady": "D3"}


def test_d9_needs_30_days_of_hourly_data():
    results, series = d9_setup(days=10)
    rr, _ = d9_reserved_capacity(results, series, P, "us-east-1")
    assert rr.kept == [] and rr.insufficient[0].rule_id == "D9"


def test_catalog_marks_all_rules_implemented():
    assert [r["id"] for r in d.DYNAMODB_RULE_CATALOG] == [f"D{i}" for i in range(1, 10)]
    assert all(r["implemented"] for r in d.DYNAMODB_RULE_CATALOG)
