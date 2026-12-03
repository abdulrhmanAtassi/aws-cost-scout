"""rules/documentdb.py: C1–C6 with hand-built clusters, plus the C6 Savings Plans step and pricing helpers."""

import pytest

from aws_cost_scout.engine.commitments_dynamodb_documentdb import DB_SP_DISCOUNT, c6_savings_plans
from aws_cost_scout.engine.dedupe import ResourceResult
from aws_cost_scout.models import Finding
from aws_cost_scout.pricing.documentdb_prices import DocumentDBPrices, graviton_equivalents, next_smaller
from aws_cost_scout.rules import documentdb as c
from tests.helpers import agg, finding
from tests.helpers_dynamodb_documentdb import GiB, agg_of, ctx_for, docdb_cluster

P = DocumentDBPrices()
H = 730
OPS = {f"{o}:Sum": 0 for o in c.OPCOUNTERS}


def run(rule, res, ctx):
    return rule(res, agg_of(ctx, res), P, ctx)


def busy(conn=5, cpu=10, free_gib=45, cache=99.9):
    return {c.CONN: conn, c.CPU: cpu, c.FREE: free_gib * GiB, c.CACHE: cache, c.ICACHE: cache, c.SWAP: 0,
            "OpcountersQuery:Sum": 100}


def cluster_metrics(vol_gib=100, io=0, backup_gib=0):
    return {c.VOL: vol_gib * GiB, c.RD_IO: io, c.WR_IO: io, c.BACKUP: backup_gib * GiB}


# ---------------------------------------------------------------- C1

def idle(days=30, conn=(0, 0)):
    rs = docdb_cluster("idle", members=(("w", "db.r5.large", True, 0), ("r", "db.r5.large", False, 1)))
    cl, w, r = rs
    ctx = ctx_for(rs, {cl.arn: cluster_metrics(),
                       w.arn: {c.CONN: (conn[0], days, 300), c.CPU: (1, days, 300),
                               **{k: (0, days, 300) for k in OPS}},
                       r.arn: {c.CONN: (conn[1], days, 300), c.CPU: (1, days, 300),
                               **{k: (0, days, 300) for k in OPS}}})
    return cl, ctx


def test_c1_idle_30_days_is_a_delete():
    cl, ctx = idle()
    f = run(c.c1_idle_cluster, cl, ctx)
    assert f.rule_id == "C1" and f.confidence == "HIGH" and "delete the cluster" in f.action
    expected = 2 * P.instance("db.r5.large") * H + 100 * P.storage_gb_month - 100 * P.backup_gb_month
    assert f.savings_monthly == pytest.approx(expected, abs=0.02)      # final snapshot netted out


def test_c1_idle_10_days_is_a_stop():
    cl, ctx = idle(days=10)
    f = run(c.c1_idle_cluster, cl, ctx)
    assert f.action.startswith("Stop the cluster") and f.confidence == "LOW"
    assert f.savings_monthly == pytest.approx(2 * P.instance("db.r5.large") * H, abs=0.02)


def test_c1_one_active_member_means_not_idle():
    cl, ctx = idle(conn=(0, 3))
    assert run(c.c1_idle_cluster, cl, ctx) is None


def test_c1_stopped_cluster_still_paying_for_storage():
    rs = docdb_cluster("archive", status="stopped", events=[("StopDBCluster", 40)])
    cl = rs[0]
    ctx = ctx_for(rs, {cl.arn: cluster_metrics(backup_gib=20)})
    f = run(c.c1_stopped_cluster, cl, ctx)
    assert f.confidence == "HIGH" and "40 days (CloudTrail)" in f.evidence["Stopped for"][0]
    assert f.savings_monthly == pytest.approx(100 * P.storage_gb_month + 20 * P.backup_gb_month
                                              - 100 * P.backup_gb_month, abs=0.02)


# ---------------------------------------------------------------- C2

def big_writer(cpu=10, vol_gib=10):
    rs = docdb_cluster("cat", members=(("w", "db.r5.2xlarge", True, 0),))
    cl, w = rs
    return w, ctx_for(rs, {cl.arn: cluster_metrics(vol_gib=vol_gib), w.arn: busy(cpu=cpu)})


def test_c2_one_size_down_on_the_cheapest_supported_class():
    w, ctx = big_writer()
    f = run(c.c2_overprovisioned, w, ctx)
    assert f.rule_id == "C2" and "db.r5.2xlarge to db.r6g.xlarge" in f.action    # r8g: no price -> rejected
    assert f.savings_monthly == pytest.approx((P.instance("db.r5.2xlarge") - P.instance("db.r6g.xlarge")) * H,
                                              abs=0.02)


def test_c2_cpu_guard():
    w, ctx = big_writer(cpu=85)
    assert run(c.c2_overprovisioned, w, ctx) is None


def test_c2_working_set_must_fit_the_smaller_cache():
    w, ctx = big_writer(vol_gib=200)                       # 200 GiB of data > 2/3 of 32 GiB
    assert run(c.c2_overprovisioned, w, ctx) is None


# ---------------------------------------------------------------- C3

def replicas(conns, env="prod"):
    members = (("w", "db.r5.large", True, 0),) + tuple((f"r{i}", "db.r5.large", False, i + 1)
                                                       for i in range(len(conns)))
    rs = docdb_cluster("cat", members=members, tags={"env": env})
    data = {rs[0].arn: cluster_metrics(), rs[1].arn: {c.CONN: 10}}
    for res, n in zip(rs[2:], conns):
        data[res.arn] = {c.CONN: n}
    return rs, ctx_for(rs, data)


def test_c3_idle_replicas_when_another_replica_serves_reads():
    rs, ctx = replicas([5, 0, 0])
    got = {r.id: run(c.c3_surplus_replica, r, ctx) for r in rs[2:]}
    assert got["r0"] is None
    assert got["r1"].savings_monthly == pytest.approx(P.instance("db.r5.large") * H, abs=0.02)
    assert got["r2"].rule_id == "C3"


def test_c3_production_keeps_one_failover_replica():
    rs, ctx = replicas([0, 0])
    assert run(c.c3_surplus_replica, rs[2], ctx) is None     # lowest promotion tier stays
    assert isinstance(run(c.c3_surplus_replica, rs[3], ctx), Finding)


def test_c3_needs_two_replicas():
    rs, ctx = replicas([0])
    assert run(c.c3_surplus_replica, rs[2], ctx) is None


# ---------------------------------------------------------------- C4

def io_cluster(engine="5.0.0"):
    rs = docdb_cluster("ingest", engine=engine, members=(("w", "db.r6g.large", True, 0), ("r", "db.r6g.large", False, 1)))
    return rs[0], ctx_for(rs, {rs[0].arn: cluster_metrics(vol_gib=200, io=1_000_000)})


def test_c4_io_heavy_cluster_to_io_optimized():
    cl, ctx = io_cluster()
    f = run(c.c4_storage_config, cl, ctx)
    io = 2_000_000 * 288 * H / 24 / 1e6 * P.io_million          # read + write requests per month
    std = 2 * P.instance("db.r6g.large") * H + 200 * P.storage_gb_month + io
    iopt = 2 * P.instance("db.r6g.large", True) * H + 200 * P.storage_gb_month_iopt
    assert f.component == "storage" and "iopt1" in f.action
    assert f.savings_monthly == pytest.approx(std - iopt, rel=0.01)


def test_c4_io_optimized_needs_docdb_5():
    cl, ctx = io_cluster(engine="4.0.0")
    assert run(c.c4_storage_config, cl, ctx) is None


# ---------------------------------------------------------------- C5

def test_c5_old_snapshot_and_long_dev_retention():
    rs = docdb_cluster("staging", tags={"env": "staging"}, retention=14, snapshots=[("old", 120), ("new", 3)])
    cl = rs[0]
    ctx = ctx_for(rs, {cl.arn: {**cluster_metrics(backup_gib=50), c.SNAP_USED: 20 * GiB, c.RET_USED: 30 * GiB}})
    f = run(c.c5_backup, cl, ctx)
    reclaim = 20 * 1 / 2 + 30 * (1 - 7 / 14)                      # 1 of 2 snapshots old; retention 14 -> 7
    assert f.savings_monthly == pytest.approx(reclaim * P.backup_gb_month, abs=0.01)
    assert f.action.startswith("Delete or export 1 manual snapshot")


def test_c5_nothing_billed_nothing_to_do():
    rs = docdb_cluster("staging", tags={"env": "staging"}, retention=14, snapshots=[("old", 120)])
    ctx = ctx_for(rs, {rs[0].arn: cluster_metrics(backup_gib=0)})
    assert run(c.c5_backup, rs[0], ctx) is None


# ---------------------------------------------------------------- C6

def graviton(engine="4.0.0", conn=5):
    rs = docdb_cluster("api", engine=engine, members=(("w", "db.r5.large", True, 0),))
    return rs[1], ctx_for(rs, {rs[0].arn: cluster_metrics(), rs[1].arn: {c.CONN: conn}})


def test_c6_graviton_class_supported_by_the_engine():
    w, ctx = graviton()
    f = run(c.c6_graviton, w, ctx)
    assert "db.r5.large to db.r6g.large" in f.action
    assert f.savings_monthly == pytest.approx((P.instance("db.r5.large") - P.instance("db.r6g.large")) * H, abs=0.02)


def test_c6_leaves_idle_instances_to_c1_c3():
    w, ctx = graviton(conn=0)
    assert run(c.c6_graviton, w, ctx) is None


def sp_results(env="prod", blocked=False):
    rs = docdb_cluster("events", tags={"env": env}, members=(("w", "db.r6g.large", True, 0),))
    cl, w = rs
    rr_cl = ResourceResult(resource=cl, kept=[finding("C4", 50.0, arn=cl.arn)] if blocked else [])
    for f in rr_cl.kept:
        f.component = "storage"
    return [rr_cl, ResourceResult(resource=w)], {w.arn: {c.CPU: agg(coverage=1.0)}}, {r.arn: r for r in rs}


def test_c6_savings_plan_for_steady_production_instance():
    results, aggs, by_arn = sp_results()
    summary = c6_savings_plans(results, aggs, P, {"savings_plans": []}, by_arn)
    f = results[1].kept[0]
    assert summary["findings"] == 1 and f.component == "commitment" and f.confidence == "LOW"
    assert f.savings_monthly == pytest.approx(P.instance("db.r6g.large") * H * DB_SP_DISCOUNT, abs=0.02)


def test_c6_savings_plan_waits_for_storage_change_and_skips_dev():
    results, aggs, by_arn = sp_results(blocked=True)
    assert c6_savings_plans(results, aggs, P, {"savings_plans": []}, by_arn)["skipped_for_open_changes"] == {"w": "C4"}
    results, aggs, by_arn = sp_results(env="dev")
    assert c6_savings_plans(results, aggs, P, {"savings_plans": []}, by_arn)["findings"] == 0


# ---------------------------------------------------------------- pricing helpers

def test_class_helpers():
    assert next_smaller("db.r6g.xlarge") == "db.r6g.large"
    assert next_smaller("db.r6g.large") is None                 # never r -> t
    assert graviton_equivalents("db.r5.large", 4) == ["db.r6g.large"]
    assert graviton_equivalents("db.r5.large", 5) == ["db.r6g.large", "db.r8g.large"]
    assert P.instance("db.r8g.large") is None                   # no static price: rules skip it
    assert P.instance("db.r6g.large", iopt=True) > P.instance("db.r6g.large")


def test_catalog_marks_all_rules_implemented():
    assert [r["id"] for r in c.DOCUMENTDB_RULE_CATALOG] == [f"C{i}" for i in range(1, 7)]
    assert all(r["implemented"] for r in c.DOCUMENTDB_RULE_CATALOG)
