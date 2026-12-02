"""End to end on the mock data: every scenario gets the finding it was built for."""

import runpy
from pathlib import Path

from aws_cost_scout.engine.runner import run

ROOT = Path(__file__).resolve().parents[1]

# resource id -> rule ids kept after de-duplication
EXPECTED = {
    # RDS
    "prod-mysql-large": ["R8"], "old-reporting-db": ["R10"], "staging-postgres-medium": ["R2", "R4"],
    "dev-mysql-small": ["R1"], "prod-mysql-replica": ["R6"], "dev-postgres-m5": ["R3"],
    "test-mysql-burst": [], "reports-pg-io1": ["R5", "R8"],
    # Aurora
    "aurora-prod-orders": [], "aurora-dev-idle": ["A1"], "aurora-sls-reporting": [],
    "aurora-io-heavy": ["A5"], "aurora-staging-api": ["A7"], "aurora-qa-batch": ["A6", "A7"],
    "orders-writer": [], "orders-reader-1": [], "orders-reader-2": ["A3"], "dev-idle-writer": [],
    "reporting-sls-1": ["A4"], "ioheavy-writer": [], "staging-api-writer": ["A2"], "qa-batch-writer": [],
}

_RESULT = None


def result():
    """Regenerate the mock CloudWatch data (window ends now) and run the whole pipeline once."""
    global _RESULT
    if _RESULT is None:
        runpy.run_path(str(ROOT / "scripts" / "make_mock_metrics.py"), run_name="__main__")
        _RESULT = run(use_mock=True, services=["rds", "aurora"])
    return _RESULT


def test_every_resource_gets_the_expected_findings():
    got = {rr.resource.id: sorted(f.rule_id for f in rr.kept) for rr in result().results}
    assert got == EXPECTED


def test_r3_credit_starved_is_a_performance_finding():
    rr = next(r for r in result().results if r.resource.id == "test-mysql-burst")
    assert [f.rule_id for f in rr.performance] == ["R3"]


def test_r7_and_r8_are_alternatives_on_dev_postgres():
    rr = next(r for r in result().results if r.resource.id == "dev-postgres-m5")
    assert sorted(f.rule_id for f, _ in rr.alternatives) == ["R7", "R8"]


def test_total_savings_is_stable():
    assert abs(result().total_savings - 3267.7) / 3267.7 < 0.01


def test_every_finding_has_evidence_action_and_basis():
    for rr in result().results:
        for f in rr.kept + rr.performance:
            assert f.evidence and f.action and f.provenance
            assert f.confidence in ("LOW", "MEDIUM", "HIGH")
