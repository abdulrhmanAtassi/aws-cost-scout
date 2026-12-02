"""DocumentDB rules C1–C6 against tests/mock_data/docdb_scan.json."""

import json

import pytest

from aws_cost_scout.analyzers.documentdb_analyzer import DocumentDBAnalyzer, DocumentDBRuleConfig
from aws_cost_scout.collectors.documentdb import scan_documentdb


@pytest.fixture(scope="module")
def scan():
    return scan_documentdb(use_mock=True)


@pytest.fixture(scope="module")
def result(scan):
    a = DocumentDBAnalyzer()
    return a, a.evaluate(scan)


def by(fs, rid, rule=None):
    return [f for f in fs if f.resource_id == rid and (rule is None or f.rule_id == rule)]


def one(fs, rid, rule):
    hits = by(fs, rid, rule)
    assert len(hits) == 1, f"{rule} on {rid}: {[(f.rule_id, f.issue_type) for f in hits]}"
    return hits[0]


def test_inventory(scan):
    assert len(scan.of_type("docdb:cluster")) == 6
    assert len(scan.of_type("docdb:instance")) == 10
    writer = scan.by_arn("arn:aws:rds:us-east-1:111122223333:db:catalog-prod-1")
    assert writer.config["is_writer"] and writer.parent_arn.endswith("cluster:docdb-catalog-prod")


# ---------------------------------------------------------------- C1
def test_c1_idle_cluster_delete(result):
    _, fs = result
    f = one(fs, "docdb-legacy-reports", "C1")
    assert f.issue_type == "IDLE" and f.evidence["idle_30d"]
    assert "delete" in f.recommended_action.lower()
    # db.r5.large + 50 GiB storage − final snapshot at backup rate
    assert f.monthly_savings == pytest.approx(0.277 * 730 + 50 * 0.10 - 50 * 0.02, rel=1e-3)
    assert len(by(fs, "legacy-reports-1")) == 0, "Graviton on an idle cluster folds into C1"


def test_c1_stopped_cluster(result):
    _, fs = result
    f = one(fs, "docdb-archive", "C1")
    assert f.issue_type == "STOPPED" and f.evidence["stopped_days"] >= 30
    assert f.monthly_savings == pytest.approx(200 * 0.10 - 200 * 0.02, rel=1e-3)


def test_c1_too_new(result):
    a, fs = result
    assert by(fs, "docdb-new-svc") == [] and by(fs, "new-svc-1") == []
    assert any(s.resource_id == "docdb-new-svc" and "too new" in s.reason for s in a.skipped)


def test_c1_global_secondary_guard(scan):
    cl = next(r for r in scan.resources if r.id == "docdb-legacy-reports")
    cl.config["global_secondary"] = True
    try:
        assert not by(DocumentDBAnalyzer().evaluate(scan), "docdb-legacy-reports", "C1")
    finally:
        cl.config["global_secondary"] = False


# ---------------------------------------------------------------- C2
def test_c2_writer_downsize_prefers_graviton(result):
    _, fs = result
    f = one(fs, "catalog-prod-1", "C2")
    assert f.evidence["candidate"] == "db.r6g.xlarge"
    assert f.evidence["projected_cpu"] <= 80
    assert f.monthly_savings == pytest.approx((1.108 - 0.498) * 730, rel=1e-3)
    assert any(a.startswith("C6 ") for a in f.alternatives), "C6 on the same instance becomes an alternative"
    assert any("failover" in c for c in f.constraints)


def test_c2_busy_instances_not_flagged(result):
    _, fs = result
    for rid in ("catalog-prod-2", "events-1", "events-2", "staging-api-1"):
        assert not by(fs, rid, "C2")


def test_c2_swap_blocks(scan):
    inst = next(r for r in scan.resources if r.id == "catalog-prod-1")
    series = next(s for k, s in scan.series[inst.arn].items() if k.startswith("SwapUsage"))
    saved = list(series.points)
    series.points = [(t, 500 * 1024 ** 2) for t, _ in saved]
    try:
        assert not by(DocumentDBAnalyzer().evaluate(scan), "catalog-prod-1", "C2")
    finally:
        series.points = saved


# ---------------------------------------------------------------- C3
def test_c3_idle_replicas(result):
    _, fs = result
    for rid in ("catalog-prod-3", "catalog-prod-4"):
        f = one(fs, rid, "C3")
        assert f.monthly_savings == pytest.approx(1.108 * 730, rel=1e-3)
    assert not by(fs, "catalog-prod-2", "C3"), "active replica stays"


def test_c3_keeps_one_replica_in_prod(scan):
    """If every replica is idle in prod, the best failover target is kept."""
    inst = next(r for r in scan.resources if r.id == "catalog-prod-2")
    conn = next(s for k, s in scan.series[inst.arn].items() if k.startswith("DatabaseConnections"))
    saved = list(conn.points)
    conn.points = [(t, 0.0) for t, _ in saved]
    try:
        fs = DocumentDBAnalyzer().evaluate(scan)
        flagged = {f.resource_id for f in fs if f.rule_id == "C3"}
        assert flagged == {"catalog-prod-3", "catalog-prod-4"}, "tier-1 replica kept for failover"
    finally:
        conn.points = saved


# ---------------------------------------------------------------- C4
def test_c4_switch_to_io_optimized(result):
    _, fs = result
    f = one(fs, "docdb-events-ingest", "C4")
    ev = f.evidence
    assert ev["io_share"] > 0.25
    assert ev["cost_io_optimized"] < 0.9 * ev["cost_standard"]
    assert "iopt1" in f.recommended_action


def test_c4_requires_v5(result):
    a, _ = result
    assert any(s.resource_id == "docdb-legacy-reports" and s.rule_id == "C4" for s in a.skipped)


# ---------------------------------------------------------------- C5
def test_c5_backup(result):
    _, fs = result
    f = one(fs, "docdb-staging-api", "C5")
    assert f.evidence["reclaimable_gib"] == pytest.approx(120, rel=1e-3)  # capped at billed
    assert f.monthly_savings == pytest.approx(120 * 0.02, rel=1e-3)


# ---------------------------------------------------------------- C6
def test_c6_graviton(result):
    _, fs = result
    assert one(fs, "catalog-prod-2", "C6").evidence["target_class"] == "db.r6g.2xlarge"
    assert one(fs, "staging-api-1", "C6").evidence["target_class"] == "db.t4g.medium"


def test_c6_savings_plan_is_conservative(result):
    _, fs = result
    f = one(fs, "savings-plan (us-east-1)", "C6")
    assert f.monthly_savings == 0 and f.severity == "LOW"
    assert set(f.evidence["instances"]) == {"events-1", "events-2"}, "only resources without open findings"


def test_serialisable(result):
    _, fs = result
    for d in json.loads(json.dumps([f.to_dict() for f in fs])):
        assert d["resource_type"] == "docdb" and d["rule_id"].startswith("C")


def test_no_zero_findings_mode(scan):
    fs = DocumentDBAnalyzer(DocumentDBRuleConfig(report_zero_savings=False)).evaluate(scan)
    assert all(f.monthly_savings > 0 for f in fs)
