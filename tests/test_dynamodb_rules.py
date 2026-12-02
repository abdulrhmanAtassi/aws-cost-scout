"""DynamoDB rules D1–D9 against tests/mock_data/dynamodb_scan.json (one scenario per rule + controls)."""

import json

import pytest

from aws_cost_scout.analyzers.dynamodb_analyzer import DynamoDBAnalyzer, DynamoDBRuleConfig
from aws_cost_scout.collectors.dynamodb import scan_dynamodb


@pytest.fixture(scope="module")
def scan():
    return scan_dynamodb(use_mock=True)


@pytest.fixture(scope="module")
def result(scan):
    analyzer = DynamoDBAnalyzer()
    findings = analyzer.evaluate(scan)
    return analyzer, findings


def by(findings, resource_id, rule_id=None):
    return [f for f in findings if f.resource_id == resource_id and (rule_id is None or f.rule_id == rule_id)]


def one(findings, resource_id, rule_id):
    hits = by(findings, resource_id, rule_id)
    assert len(hits) == 1, f"expected one {rule_id} on {resource_id}, got {[(f.rule_id, f.issue_type) for f in hits]}"
    return hits[0]


# ---------------------------------------------------------------- inventory
def test_inventory_shapes(scan):
    types = [r.resource_type for r in scan.resources]
    assert types.count("dynamodb:table") == 13
    assert types.count("dynamodb:gsi") == 3
    replica = scan.by_arn("arn:aws:dynamodb:eu-west-1:111122223333:table/user-profiles")
    assert replica is not None and replica.region == "eu-west-1"
    assert replica.parent_arn.endswith(":table/user-profiles")


# ---------------------------------------------------------------- D1
def test_d1_unused_table_and_folding(result):
    _, fs = result
    f = one(fs, "legacy-audit-log", "D1")
    assert f.issue_type == "IDLE" and f.confidence == "HIGH"
    # capacity (50 RCU + 50 WCU) + 12 GiB storage + 12 GiB PITR
    expected = (50 * 0.00013 + 50 * 0.00065) * 730 + 12 * 0.25 + 12 * 0.20
    assert f.monthly_savings == pytest.approx(expected, rel=1e-3)
    assert len(by(fs, "legacy-audit-log")) == 1, "D3/TTL on an unused table must fold into D1"
    assert any(a.startswith("D3 ") for a in f.alternatives)


def test_d1_too_new_table_is_skipped(result):
    analyzer, fs = result
    assert by(fs, "new-table") == []
    assert any(s.resource_id == "new-table" and s.rule_id == "D1" and "too new" in s.reason
               for s in analyzer.skipped)


def test_d1_deletion_protection_downgrades(scan):
    t = next(r for r in scan.resources if r.id == "legacy-audit-log")
    t.config["deletion_protection"] = True
    try:
        f = one(DynamoDBAnalyzer().evaluate(scan), "legacy-audit-log", "D1")
        assert f.severity == "LOW" and any("Deletion protection" in c for c in f.constraints)
    finally:
        t.config["deletion_protection"] = False


# ---------------------------------------------------------------- D2
def test_d2_unused_gsi_beats_rightsizing(result):
    _, fs = result
    f = one(fs, "order-history/index/by-status", "D2")
    assert f.action_kind == "lifecycle_resource"
    assert len(by(fs, "order-history/index/by-status")) == 1
    assert not by(fs, "order-history/index/by-customer", "D2"), "a GSI with reads is in use"


# ---------------------------------------------------------------- D3
def test_d3_fixed_capacity(result):
    _, fs = result
    f = one(fs, "order-history", "D3")
    sides = f.evidence["sides"]
    assert sides["Read"]["util_p99"] <= 0.20 and sides["Write"]["util_p99"] <= 0.20
    assert sides["Read"]["new"] == pytest.approx(80 / 0.7, rel=0.1)
    assert "RCU" in f.recommended_action, "action text must keep unit case"


def test_d3_autoscaling_floor(result):
    _, fs = result
    f = one(fs, "metrics-ingest", "D3")
    assert {s["mode"] for s in f.evidence["sides"].values()} == {"autoscaling_min"}
    assert "auto scaling minimum" in f.recommended_action


def test_d3_gsi_only_overprovisioned_side(result):
    _, fs = result
    f = one(fs, "order-history/index/by-customer", "D3")
    assert set(f.evidence["sides"]) == {"Write"}, "read side runs ~30 % and must not be cut"


def test_d3_throttle_guard(result):
    analyzer, fs = result
    assert by(fs, "payments") == []
    reasons = [s.reason for s in analyzer.skipped if s.resource_id == "payments"]
    assert any("throttle" in r for r in reasons)


def test_healthy_autoscaled_table_is_clean(result):
    _, fs = result
    assert by(fs, "inventory") == []


# ---------------------------------------------------------------- team fixture tables
def test_team_tables_match_dynamodb_tables_json(scan):
    """orders / user-sessions / product-catalog mirror tests/mock_data/dynamodb_tables.json."""
    import json, pathlib
    legacy = json.loads((pathlib.Path(__file__).parent / "mock_data" / "dynamodb_tables.json").read_text())
    for name, raw in legacy["Tables"].items():
        t = next(r for r in scan.resources if r.id == name)
        assert t.config["rcu"] == raw["ProvisionedThroughput"]["ReadCapacityUnits"]
        assert t.config["wcu"] == raw["ProvisionedThroughput"]["WriteCapacityUnits"]
        assert t.config["item_count"] == raw["ItemCount"]


def test_user_sessions_overprovisioned(result):
    _, fs = result
    f = one(fs, "user-sessions", "D3")
    assert f.evidence["sides"]["Read"]["util_p99"] < 0.05
    assert f.evidence["sides"]["Read"]["new"] < 25


def test_busy_team_tables_are_clean(result):
    _, fs = result
    for name in ("orders", "orders/index/customer-index", "product-catalog"):
        assert by(fs, name) == [], f"{name} runs at 60–90 % utilisation"


# ---------------------------------------------------------------- D4
def test_d4_on_demand_to_provisioned(result):
    _, fs = result
    f = one(fs, "realtime-leaderboard", "D4")
    od = (2000 * 0.125 + 800 * 0.625) * 730 * 3600 / 1e6
    assert f.evidence["cost_on_demand"] == pytest.approx(od, rel=0.03)
    assert f.evidence["cost_provisioned_autoscaled_sim"] < 0.8 * f.evidence["cost_on_demand"]


def test_d4_non_prod_stays_on_demand(result):
    _, fs = result
    assert not by(fs, "dev-feature-flags", "D4")


# ---------------------------------------------------------------- D5
def test_d5_standard_ia(result):
    _, fs = result
    f = one(fs, "product-archive", "D5")
    assert f.evidence["storage_share"] > 0.9
    assert "STANDARD_INFREQUENT_ACCESS" in f.recommended_action
    assert any("reserved capacity" in c for c in f.constraints)


# ---------------------------------------------------------------- D7
def test_d7_idle_replica_and_stream(result):
    _, fs = result
    rep = one(fs, "user-profiles@eu-west-1", "D7")
    assert rep.region == "eu-west-1" and rep.severity != "HIGH", "replicas are a policy question"
    stream = one(fs, "user-profiles", "D7")
    assert stream.monthly_savings == 0 and stream.severity == "LOW"


def test_d7_dr_tag_suppresses(scan):
    t = next(r for r in scan.resources if r.id == "user-profiles")
    t.tags["purpose"] = "dr"
    try:
        assert not by(DynamoDBAnalyzer().evaluate(scan), "user-profiles@eu-west-1")
    finally:
        del t.tags["purpose"]


# ---------------------------------------------------------------- D8
def test_d8_backup_hygiene(result):
    _, fs = result
    f = one(fs, "dev-feature-flags", "D8")
    assert f.monthly_savings == pytest.approx(3 * 0.20 + 2 * 0.10, rel=1e-3)
    assert len(f.evidence["old_backups"]) == 1


# ---------------------------------------------------------------- D9
def test_d9_reserved_capacity_after_rightsizing(result):
    _, fs = result
    f = one(fs, "reserved-capacity (us-east-1)", "D9")
    ev = f.evidence
    assert ev["reserve_rcu"] % 100 == 0 and ev["reserve_rcu"] >= 100
    for blocked in ("order-history", "metrics-ingest", "product-archive", "legacy-audit-log", "user-sessions"):
        assert blocked not in ev["tables"], f"{blocked} has an open capacity finding"
    assert {"inventory", "orders", "product-catalog"} <= set(ev["tables"])


def test_d9_cost_explorer_overrides(scan):
    scan.extras["ce_reserved_capacity"] = {"monthly_savings": 42.0, "scope": "region", "details": 1}
    try:
        f = one(DynamoDBAnalyzer().evaluate(scan), "reserved-capacity (us-east-1)", "D9")
        assert f.monthly_savings == 42.0 and f.provenance == "[AWS]"
    finally:
        scan.extras["ce_reserved_capacity"] = None


# ---------------------------------------------------------------- contract
def test_ignore_tag(scan):
    t = next(r for r in scan.resources if r.id == "realtime-leaderboard")
    t.tags["cost-scout:ignore"] = "true"
    try:
        assert not by(DynamoDBAnalyzer().evaluate(scan), "realtime-leaderboard")
    finally:
        del t.tags["cost-scout:ignore"]


def test_findings_serialise_and_carry_catalog_fields(result):
    _, fs = result
    payload = json.dumps([f.to_dict() for f in fs])
    for d in json.loads(payload):
        assert d["rule_id"] and d["provenance"] and d["pricing_basis"]
        assert d["resource_type"] == "dynamodb"
        assert d["severity"] in {"HIGH", "MEDIUM", "LOW"}


def test_zero_savings_findings_can_be_disabled(scan):
    fs = DynamoDBAnalyzer(DynamoDBRuleConfig(report_zero_savings=False)).evaluate(scan)
    assert all(f.monthly_savings > 0 for f in fs)
