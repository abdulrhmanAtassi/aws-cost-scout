"""
tests/test_analyzers.py
-----------------------
Unit and integration tests for the Step-3 analysis engine.

All tests run in mock mode — no AWS credentials required.

Expected behaviour derived from tests/mock_data/ fixtures
----------------------------------------------------------
prod-mysql-large   (db.m5.large)
  CPU  : avg 2.4 %,  peak  3.0 %   → idle (< 5 %)
  Conns: avg 2.3               → NOT idle (>= 1.0)
  → IDLE finding, severity MEDIUM  (only CPU rule fires)
  → OVER_PROVISIONED finding, severity MEDIUM  (peak 3.0 % < 40 %)

staging-postgres-medium  (db.t3.medium)
  CPU  : avg 37.4 %, peak 39.2 %   → NOT idle;  peak < 40 % → over-provisioned
  → OVER_PROVISIONED finding, severity MEDIUM

dev-mysql-small  (db.t3.micro)
  CPU  : avg 72.5 %, peak 76.3 %   → neither idle nor over-provisioned
  → No findings

Run with:
    pytest tests/test_analyzers.py -v
"""

import pytest
from rich.console import Console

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

console = Console()

# ---------------------------------------------------------------------------
# Shared fixtures — load mock data once per session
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
# IdleDetector tests
# ---------------------------------------------------------------------------

class TestIdleDetector:

    def test_returns_a_list(self, idle_findings):
        assert isinstance(idle_findings, list)

    def test_prod_mysql_large_is_flagged_idle(self, idle_findings):
        """prod-mysql-large has avg CPU 2.4 % — below the 5 % threshold."""
        ids = [f.resource_id for f in idle_findings]
        assert "prod-mysql-large" in ids, (
            "prod-mysql-large should be flagged idle (avg CPU ~2.4 %)"
        )

    def test_staging_postgres_not_flagged_idle(self, idle_findings):
        """staging-postgres-medium avg CPU ~37 % — well above threshold."""
        ids = [f.resource_id for f in idle_findings]
        assert "staging-postgres-medium" not in ids

    def test_dev_mysql_small_not_flagged_idle(self, idle_findings):
        """dev-mysql-small avg CPU ~72 % — healthy utilisation."""
        ids = [f.resource_id for f in idle_findings]
        assert "dev-mysql-small" not in ids

    def test_idle_finding_has_correct_issue_type(self, idle_findings):
        for f in idle_findings:
            assert f.issue_type == "IDLE"

    def test_idle_finding_has_correct_resource_type(self, idle_findings):
        for f in idle_findings:
            assert f.resource_type == "rds"

    def test_severity_is_medium_when_only_cpu_fires(self, idle_findings):
        """
        prod-mysql-large: CPU idle but connections avg ~2.3 (>= 1.0).
        Only one rule fires → MEDIUM.
        """
        finding = next(
            f for f in idle_findings if f.resource_id == "prod-mysql-large"
        )
        assert finding.severity == "MEDIUM"

    def test_severity_is_high_when_both_rules_fire(self, db_data):
        """
        Inject a synthetic resource where both CPU and connections are near zero
        to verify the HIGH-severity path.
        """
        synthetic_db = {
            "rds": [{
                "id": "ghost-instance",
                "class": "db.t3.medium",
                "engine": "mysql",
                "engine_version": "8.0",
                "status": "available",
                "multi_az": False,
                "storage_gb": 20,
                "storage_type": "gp2",
                "endpoint": "",
                "port": 3306,
                "tags": {},
            }],
            "dynamodb": [],
        }
        synthetic_metrics = {
            "ghost-instance": {
                "CPUUtilization": [
                    {"timestamp": "2024-04-01T00:00:00Z", "average": 0.5, "unit": "Percent"},
                    {"timestamp": "2024-04-02T00:00:00Z", "average": 0.3, "unit": "Percent"},
                ],
                "DatabaseConnections": [
                    {"timestamp": "2024-04-01T00:00:00Z", "average": 0.0, "unit": "Count"},
                    {"timestamp": "2024-04-02T00:00:00Z", "average": 0.0, "unit": "Count"},
                ],
            }
        }
        findings = IdleDetector().analyze(synthetic_db, synthetic_metrics)
        assert len(findings) == 1
        assert findings[0].severity == "HIGH"

    def test_monthly_savings_equals_full_instance_cost(self, idle_findings):
        """Savings for an idle resource = full monthly cost (we stop it)."""
        finding = next(
            f for f in idle_findings if f.resource_id == "prod-mysql-large"
        )
        expected = RDS_MONTHLY_PRICE["db.m5.large"]
        assert finding.monthly_savings == pytest.approx(expected, rel=1e-3)

    def test_finding_has_all_required_fields(self, idle_findings):
        required = {
            "resource_id", "resource_type", "issue_type",
            "severity", "description", "monthly_savings", "recommended_action",
        }
        for f in idle_findings:
            missing = required - f.to_dict().keys()
            assert not missing, f"Finding missing fields: {missing}"

    def test_description_is_non_empty_string(self, idle_findings):
        for f in idle_findings:
            assert isinstance(f.description, str) and f.description.strip()

    def test_monthly_savings_is_positive(self, idle_findings):
        for f in idle_findings:
            assert f.monthly_savings > 0


# ---------------------------------------------------------------------------
# OverprovisionedDetector tests
# ---------------------------------------------------------------------------

class TestOverprovisionedDetector:

    def test_returns_a_list(self, overprov_findings):
        assert isinstance(overprov_findings, list)

    def test_prod_mysql_large_flagged_overprovisioned(self, overprov_findings):
        """Peak CPU 3.0 % < 40 % threshold."""
        ids = [f.resource_id for f in overprov_findings]
        assert "prod-mysql-large" in ids

    def test_staging_postgres_flagged_overprovisioned(self, overprov_findings):
        """Peak CPU 39.2 % — just under the 40 % threshold."""
        ids = [f.resource_id for f in overprov_findings]
        assert "staging-postgres-medium" in ids

    def test_dev_mysql_small_not_flagged(self, overprov_findings):
        """Peak CPU 76.3 % — well above threshold, healthy utilisation."""
        ids = [f.resource_id for f in overprov_findings]
        assert "dev-mysql-small" not in ids

    def test_all_overprovisioned_findings_are_medium_severity(self, overprov_findings):
        for f in overprov_findings:
            assert f.severity == "MEDIUM"

    def test_all_overprovisioned_findings_have_correct_issue_type(self, overprov_findings):
        for f in overprov_findings:
            assert f.issue_type == "OVER_PROVISIONED"

    def test_savings_equals_price_delta_for_prod_mysql(self, overprov_findings):
        """db.m5.large → db.t3.large: $125.28 - $99.28 = $26.00."""
        finding = next(
            f for f in overprov_findings if f.resource_id == "prod-mysql-large"
        )
        current = RDS_MONTHLY_PRICE["db.m5.large"]
        target  = RDS_MONTHLY_PRICE[RDS_DOWNSIZE_MAP["db.m5.large"]]
        assert finding.monthly_savings == pytest.approx(current - target, rel=1e-3)

    def test_savings_equals_price_delta_for_staging_postgres(self, overprov_findings):
        """db.t3.medium → db.t3.small: $49.64 - $24.82 = $24.82."""
        finding = next(
            f for f in overprov_findings if f.resource_id == "staging-postgres-medium"
        )
        current = RDS_MONTHLY_PRICE["db.t3.medium"]
        target  = RDS_MONTHLY_PRICE[RDS_DOWNSIZE_MAP["db.t3.medium"]]
        assert finding.monthly_savings == pytest.approx(current - target, rel=1e-3)

    def test_recommended_action_mentions_target_class(self, overprov_findings):
        for f in overprov_findings:
            # The action must name the downsize target so operators know what to do
            assert any(
                cls in f.recommended_action
                for cls in RDS_DOWNSIZE_MAP.values()
            )

    def test_no_downsize_when_already_at_smallest_class(self, db_data):
        """db.t3.micro is not in the downsize map — no finding should be emitted."""
        synthetic_db = {
            "rds": [{
                "id": "tiny-db",
                "class": "db.t3.micro",  # smallest known class
                "engine": "mysql",
                "engine_version": "8.0",
                "status": "available",
                "multi_az": False,
                "storage_gb": 20,
                "storage_type": "gp2",
                "endpoint": "",
                "port": 3306,
                "tags": {},
            }],
            "dynamodb": [],
        }
        synthetic_metrics = {
            "tiny-db": {
                "CPUUtilization": [
                    {"timestamp": "2024-04-01T00:00:00Z", "average": 1.0, "unit": "Percent"},
                ]
            }
        }
        findings = OverprovisionedDetector().analyze(synthetic_db, synthetic_metrics)
        assert findings == [], "db.t3.micro has no smaller class to downsize to"

    def test_monthly_savings_is_positive(self, overprov_findings):
        for f in overprov_findings:
            assert f.monthly_savings > 0


# ---------------------------------------------------------------------------
# RecommendationEngine tests
# ---------------------------------------------------------------------------

class TestRecommendationEngine:

    def test_report_has_correct_total_finding_count(self, report):
        # 1 IDLE + 2 OVER_PROVISIONED = 3
        assert len(report.findings) == 3

    def test_count_idle_is_one(self, report):
        assert report.count_idle == 1

    def test_count_overprovisioned_is_two(self, report):
        assert report.count_overprovisioned == 2

    def test_count_high_is_zero(self, report):
        """No resource triggers both idle rules → no HIGH findings."""
        assert report.count_high == 0

    def test_count_medium_is_three(self, report):
        assert report.count_medium == 3

    def test_total_savings_is_positive(self, report):
        assert report.total_monthly_savings > 0

    def test_total_savings_equals_sum_of_individual_savings(self, report):
        expected = sum(f.monthly_savings for f in report.findings)
        assert report.total_monthly_savings == pytest.approx(expected, rel=1e-6)

    def test_findings_sorted_high_before_medium(self, db_data):
        """Insert a synthetic HIGH finding and verify it surfaces first."""
        synthetic_db = {
            "rds": [
                {   # MEDIUM: only CPU idle
                    "id": "medium-resource",
                    "class": "db.t3.medium",
                    "engine": "mysql", "engine_version": "8.0",
                    "status": "available", "multi_az": False,
                    "storage_gb": 20, "storage_type": "gp2",
                    "endpoint": "", "port": 3306, "tags": {},
                },
                {   # HIGH: CPU + connections both idle
                    "id": "high-resource",
                    "class": "db.t3.medium",
                    "engine": "mysql", "engine_version": "8.0",
                    "status": "available", "multi_az": False,
                    "storage_gb": 20, "storage_type": "gp2",
                    "endpoint": "", "port": 3306, "tags": {},
                },
            ],
            "dynamodb": [],
        }
        synthetic_metrics = {
            "medium-resource": {
                "CPUUtilization": [
                    {"timestamp": "2024-04-01T00:00:00Z", "average": 2.0, "unit": "Percent"},
                ],
                "DatabaseConnections": [
                    {"timestamp": "2024-04-01T00:00:00Z", "average": 5.0, "unit": "Count"},
                ],
            },
            "high-resource": {
                "CPUUtilization": [
                    {"timestamp": "2024-04-01T00:00:00Z", "average": 0.5, "unit": "Percent"},
                ],
                "DatabaseConnections": [
                    {"timestamp": "2024-04-01T00:00:00Z", "average": 0.0, "unit": "Count"},
                ],
            },
        }
        result = RecommendationEngine().run(synthetic_db, synthetic_metrics)
        severities = [f.severity for f in result.findings]
        # All HIGH findings must appear before any MEDIUM finding
        seen_medium = False
        for s in severities:
            if s == "MEDIUM":
                seen_medium = True
            if seen_medium:
                assert s != "HIGH", "HIGH finding appeared after a MEDIUM finding"

    def test_report_to_dict_has_expected_keys(self, report):
        d = report.to_dict()
        expected_keys = {
            "findings", "total_monthly_savings",
            "count_idle", "count_overprovisioned",
            "count_high", "count_medium",
        }
        assert expected_keys <= d.keys()

    def test_normal_resource_generates_no_findings(self, db_data):
        """dev-mysql-small (CPU avg 72 %, peak 76 %) must produce zero findings."""
        normal_db = {
            "rds": [
                next(i for i in db_data["rds"] if i["id"] == "dev-mysql-small")
            ],
            "dynamodb": [],
        }
        normal_metrics = {
            "dev-mysql-small": CloudWatchCollector(use_mock=True).collect(
                ["dev-mysql-small"]
            )["dev-mysql-small"]
        }
        result = RecommendationEngine().run(normal_db, normal_metrics)
        assert result.findings == [], (
            "dev-mysql-small has healthy CPU and should produce no findings"
        )
