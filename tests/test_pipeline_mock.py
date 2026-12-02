"""End to end on the mock data: every scenario gets the finding it was built for."""

import os
import runpy
from pathlib import Path

from aws_cost_scout.engine.runner import run

ROOT = Path(__file__).resolve().parents[1]
TODAY = "2026-12-02"          # Extended Support findings depend on the date: pin it

# resource id -> rule ids kept after de-duplication
EXPECTED = {
    # RDS
    "prod-mysql-large": ["R8", "R9"], "old-reporting-db": ["R10"], "staging-postgres-medium": ["R2", "R4"],
    "dev-mysql-small": ["R1"], "prod-mysql-replica": ["R6"], "dev-postgres-m5": ["R3"],
    "test-mysql-burst": ["R9"], "reports-pg-io1": ["R5", "R8"],
    # Aurora
    "aurora-prod-orders": [], "aurora-dev-idle": ["A1"], "aurora-sls-reporting": [],
    "aurora-io-heavy": ["A5"], "aurora-staging-api": ["A7"], "aurora-qa-batch": ["A6", "A7"],
    "orders-writer": ["A8"], "orders-reader-1": ["A8"], "orders-reader-2": ["A3"], "dev-idle-writer": [],
    "reporting-sls-1": ["A4"], "ioheavy-writer": [], "staging-api-writer": ["A2"], "qa-batch-writer": [],
}

_RESULT = None


def result():
    """Regenerate the mock CloudWatch data (window ends now) and run the whole pipeline once."""
    global _RESULT
    if _RESULT is None:
        runpy.run_path(str(ROOT / "scripts" / "make_mock_metrics.py"), run_name="__main__")
        old = os.environ.get("COST_SCOUT_TODAY")
        os.environ["COST_SCOUT_TODAY"] = TODAY
        try:
            _RESULT = run(use_mock=True, services=["rds", "aurora"])
        finally:
            if old is None:
                os.environ.pop("COST_SCOUT_TODAY", None)
            else:
                os.environ["COST_SCOUT_TODAY"] = old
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
    assert abs(result().total_savings - 4873.7) / 4873.7 < 0.01


def test_every_finding_has_evidence_action_and_basis():
    for rr in result().results:
        for f in rr.kept + rr.performance:
            assert f.evidence and f.action and f.provenance
            assert f.confidence in ("LOW", "MEDIUM", "HIGH")


def _rr(rid):
    return next(r for r in result().results if r.resource.id == rid)


def test_delete_beats_extended_support():
    assert [f.rule_id for f, _ in _rr("dev-mysql-small").alternatives] == ["R9"]     # R1 deletes it
    assert [f.rule_id for f, _ in _rr("orders-reader-2").alternatives] == ["A8"]     # A3 deletes it


def test_upcoming_extended_support_is_a_warning_without_saving():
    perf = _rr("staging-api-writer").performance
    assert [f.rule_id for f in perf] == ["A8"] and "88 days" in perf[0].title


def test_static_price_warning_only_where_a_static_price_was_used():
    a3 = _rr("orders-reader-2").kept[0]
    assert not any("static" in c for c in a3.constraints)      # real r6g.xlarge price from the fixture
