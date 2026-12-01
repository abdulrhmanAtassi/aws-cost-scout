"""
tests/test_analyzers.py
-----------------------
Unit and integration tests for the Step-3 analysis engine.

All tests run in mock mode — no AWS credentials required.

Expected behaviour from tests/mock_data/ fixtures
--------------------------------------------------
prod-mysql-large   (db.m5.large)
  CPU  avg 2.4 %,  peak  3.0 %   → idle (< 5 %)
  Conns avg 2.3               → NOT conn-idle (>= 1.0)
  → IDLE finding, severity MEDIUM  (only CPU rule fires)
  → OVER_PROVISIONED finding, severity MEDIUM  (peak 3.0 % < 40 %)

staging-postgres-medium  (db.t3.medium)
  CPU  avg 37.4 %, peak 39.2 %   → NOT idle; peak < 40 % → over-provisioned
  → OVER_PROVISIONED finding, severity MEDIUM

dev-mysql-small  (db.t3.micro)
  CPU  avg 72.5 %, peak 76.3 %   → neither idle nor over-provisioned
  → No findings

Run with:
    pytest tests/test_analyzers.py -v
"""

import pytest

from aws_cost_scout.collectors.databases import DatabaseCollector
from aws_cost_scout.collectors.cloudwatch import CloudWatchCollector
from aws_cost_scout.analyzers.idle_detector import (
    IdleDetector,
    CPU_IDLE_THRESHOLD,
    CONN_IDLE_THRESHOLD,
)
from aws_cost_scout.analyzers.overprovisioned import (
    OverprovisionedDetector,
    CPU_OVERPROVISIONED_THRESHOLD,
)
from aws_cost_scout.analyzers.recommendations import RecommendationEngine
from aws_cost_scout.analyzers.base_analyzer import RDS_MONTHLY_PRICE, RDS_DOWNSIZE_MAP


# ---------------------------------------------------------------------------
# Session-scoped fixtures — load mock data once
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def db_data():
    return DatabaseCollector(use_mock=True).collect()


@pytest.fixture(scope="session")
def metrics(db_data):
    rds_ids    = [i["id"] for i in db_data["rds"]]
    dynamo_ids = [t["id"] for t in db_data["dynamodb"]]
    return CloudWatchCollector(use_mock=True).collect(rds_ids + dynamo_ids)


@pytest.fixture(scope="session")
def idle_findings(db_data, metrics):
    return IdleDetector().analyze(db_data, metrics)


@pytest.fixture(scope="session")
def overprov_findings(db_data, metrics):
    return OverprovisionedDetector().analyze(db_data, metrics)


@pytest.fixture(scope="session")
def report(db_data, metrics):
    return RecommendationEngine().run(db_data, metrics)


# ---------------------------------------------------------------------------
# IdleDetector
# ---------------------------------------------------------------------------

class TestIdleDetector:

    def test_returns_a_list(self, idle_findings):
        assert isinstance(idle_findings, list)

    def test_prod_mysql_large_flagged_idle(self, idle_findings):
        """avg CPU 2.4 % — below the 5 % threshold."""
        ids = [f.resource_id for f in idle_findings]
        assert "prod-mysql-large" in ids

    def test_staging_postgres_not_flagged_idle(self, idle_findings):
        """avg CPU ~37 % — well above threshold."""
        ids = [f.resource_id for f in idle_findings]
        assert "staging-postgres-medium" not in ids

    def test_dev_mysql_small_not_flagged_idle(self, idle_findings):
        """avg CPU ~72 % — healthy utilisation."""
        ids = [f.resource_id for f in idle_findings]
        assert "dev-mysql-small" not in ids

    def test_idle_finding_issue_type(self, idle_findings):
        for f in idle_findings:
            assert f.issue_type == "IDLE"

    def test_idle_finding_resource_type(self, idle_findings):
        for f in idle_findings:
            assert f.resource_type == "rds"

    def test_severity_medium_when_only_cpu_fires(self, idle_findings):
        """prod-mysql-large: CPU idle but conns avg ~2.3 (>= 1.0) → MEDIUM."""
        f = next(x for x in idle_findings if x.resource_id == "prod-mysql-large")
        assert f.severity == "MEDIUM"

    def test_severity_high_when_both_rules_fire(self):
        """Synthetic resource with both CPU and connections near zero → HIGH."""
        synthetic_db = {"rds": [{
            "id": "ghost", "class": "db.t3.medium", "engine": "mysql",
            "engine_version": "8.0", "status": "available", "multi_az": False,
            "storage_gb": 20, "storage_type": "gp2", "endpoint": "", "port": 3306,
            "tags": {},
        }], "dynamodb": []}
        synthetic_metrics = {"ghost": {
            "CPUUtilization":      [{"timestamp": "t", "average": 0.4, "unit": "Percent"}],
            "DatabaseConnections": [{"timestamp": "t", "average": 0.0, "unit": "Count"}],
        }}
        findings = IdleDetector().analyze(synthetic_db, synthetic_metrics)
        assert len(findings) == 1
        assert findings[0].severity == "HIGH"

    def test_monthly_savings_equals_full_instance_cost(self, idle_findings):
        f = next(x for x in idle_findings if x.resource_id == "prod-mysql-large")
        assert f.monthly_savings == pytest.approx(RDS_MONTHLY_PRICE["db.m5.large"], rel=1e-3)

    def test_finding_has_all_required_fields(self, idle_findings):
        required = {
            "resource_id", "resource_type", "issue_type",
            "severity", "description", "monthly_savings", "recommended_action",
        }
        for f in idle_findings:
            assert not (required - f.to_dict().keys())

    def test_monthly_savings_positive(self, idle_findings):
        for f in idle_findings:
            assert f.monthly_savings > 0


# ---------------------------------------------------------------------------
# OverprovisionedDetector
# ---------------------------------------------------------------------------

class TestOverprovisionedDetector:

    def test_returns_a_list(self, overprov_findings):
        assert isinstance(overprov_findings, list)

    def test_prod_mysql_large_flagged(self, overprov_findings):
        """Peak CPU 3.0 % < 40 %."""
        ids = [f.resource_id for f in overprov_findings]
        assert "prod-mysql-large" in ids

    def test_staging_postgres_flagged(self, overprov_findings):
        """Peak CPU 39.2 % — just under the 40 % threshold."""
        ids = [f.resource_id for f in overprov_findings]
        assert "staging-postgres-medium" in ids

    def test_dev_mysql_small_not_flagged(self, overprov_findings):
        """Peak CPU 76.3 % — above threshold, healthy."""
        ids = [f.resource_id for f in overprov_findings]
        assert "dev-mysql-small" not in ids

    def test_all_medium_severity(self, overprov_findings):
        for f in overprov_findings:
            assert f.severity == "MEDIUM"

    def test_issue_type(self, overprov_findings):
        for f in overprov_findings:
            assert f.issue_type == "OVER_PROVISIONED"

    def test_savings_delta_prod_mysql(self, overprov_findings):
        """db.m5.large → db.t3.large: $125.28 - $99.28 = $26.00."""
        f       = next(x for x in overprov_findings if x.resource_id == "prod-mysql-large")
        current = RDS_MONTHLY_PRICE["db.m5.large"]
        target  = RDS_MONTHLY_PRICE[RDS_DOWNSIZE_MAP["db.m5.large"]]
        assert f.monthly_savings == pytest.approx(current - target, rel=1e-3)

    def test_savings_delta_staging_postgres(self, overprov_findings):
        """db.t3.medium → db.t3.small: $49.64 - $24.82 = $24.82."""
        f       = next(x for x in overprov_findings if x.resource_id == "staging-postgres-medium")
        current = RDS_MONTHLY_PRICE["db.t3.medium"]
        target  = RDS_MONTHLY_PRICE[RDS_DOWNSIZE_MAP["db.t3.medium"]]
        assert f.monthly_savings == pytest.approx(current - target, rel=1e-3)

    def test_no_downsize_at_smallest_class(self):
        """db.t3.micro is not in RDS_DOWNSIZE_MAP — no finding emitted."""
        synthetic_db = {"rds": [{
            "id": "tiny", "class": "db.t3.micro", "engine": "mysql",
            "engine_version": "8.0", "status": "available", "multi_az": False,
            "storage_gb": 20, "storage_type": "gp2", "endpoint": "", "port": 3306,
            "tags": {},
        }], "dynamodb": []}
        synthetic_metrics = {"tiny": {"CPUUtilization": [
            {"timestamp": "t", "average": 1.0, "unit": "Percent"},
        ]}}
        assert OverprovisionedDetector().analyze(synthetic_db, synthetic_metrics) == []

    def test_monthly_savings_positive(self, overprov_findings):
        for f in overprov_findings:
            assert f.monthly_savings > 0


# ---------------------------------------------------------------------------
# RecommendationEngine
# ---------------------------------------------------------------------------

class TestRecommendationEngine:

    def test_total_finding_count(self, report):
        # 1 IDLE + 2 OVER_PROVISIONED = 3
        assert len(report.findings) == 3

    def test_count_idle(self, report):
        assert report.count_idle == 1

    def test_count_overprovisioned(self, report):
        assert report.count_overprovisioned == 2

    def test_count_high_zero(self, report):
        """No resource triggers both idle rules."""
        assert report.count_high == 0

    def test_count_medium_three(self, report):
        assert report.count_medium == 3

    def test_total_savings_positive(self, report):
        assert report.total_monthly_savings > 0

    def test_total_savings_sum(self, report):
        expected = sum(f.monthly_savings for f in report.findings)
        assert report.total_monthly_savings == pytest.approx(expected, rel=1e-6)

    def test_high_findings_sorted_before_medium(self):
        """Inject a synthetic HIGH finding and verify it surfaces first."""
        synthetic_db = {"rds": [
            {"id": "med", "class": "db.t3.medium", "engine": "mysql",
             "engine_version": "8.0", "status": "available", "multi_az": False,
             "storage_gb": 20, "storage_type": "gp2", "endpoint": "", "port": 3306, "tags": {}},
            {"id": "hi",  "class": "db.t3.medium", "engine": "mysql",
             "engine_version": "8.0", "status": "available", "multi_az": False,
             "storage_gb": 20, "storage_type": "gp2", "endpoint": "", "port": 3306, "tags": {}},
        ], "dynamodb": []}
        synthetic_metrics = {
            "med": {
                "CPUUtilization":      [{"timestamp": "t", "average": 2.0, "unit": "Percent"}],
                "DatabaseConnections": [{"timestamp": "t", "average": 5.0, "unit": "Count"}],
            },
            "hi": {
                "CPUUtilization":      [{"timestamp": "t", "average": 0.5, "unit": "Percent"}],
                "DatabaseConnections": [{"timestamp": "t", "average": 0.0, "unit": "Count"}],
            },
        }
        result       = RecommendationEngine().run(synthetic_db, synthetic_metrics)
        severities   = [f.severity for f in result.findings]
        seen_medium  = False
        for s in severities:
            if s == "MEDIUM":
                seen_medium = True
            if seen_medium:
                assert s != "HIGH", "HIGH finding appeared after a MEDIUM finding"

    def test_report_to_dict_keys(self, report):
        d = report.to_dict()
        assert {"findings", "total_monthly_savings", "count_idle",
                "count_overprovisioned", "count_high", "count_medium"} <= d.keys()

    def test_normal_resource_no_findings(self, db_data):
        """dev-mysql-small (peak CPU 76 %) must produce zero findings."""
        normal_db = {
            "rds": [next(i for i in db_data["rds"] if i["id"] == "dev-mysql-small")],
            "dynamodb": [],
        }
        normal_metrics = {
            "dev-mysql-small": CloudWatchCollector(use_mock=True)
                .collect(["dev-mysql-small"])["dev-mysql-small"]
        }
        assert RecommendationEngine().run(normal_db, normal_metrics).findings == []
