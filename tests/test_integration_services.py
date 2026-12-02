"""
tests/test_integration_services.py
----------------------------------
Integration tests for the merged application: service routing, the report
contract, unknown savings, review-only findings, diagnostics and de-duplication.

These tests are offline: every service runs on the mock data bundled with its
contribution, so no AWS credentials or network access are involved.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from aws_cost_scout.engine.dedupe import ResourceResult
from aws_cost_scout.engine.runner import ALL_SERVICES, EXTRA_SERVICES, SERVICES, run
from aws_cost_scout.integration import evidence, opensearch
from aws_cost_scout.models import Finding, InsufficientData, Resource
from aws_cost_scout.report.json_out import build_report, finding_dict


# ---------------------------------------------------------------------------
# evidence adapter
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ((5, 10), (5, 10)),
    ([5, 10], (5, 10)),
    (7, (7, None)),
    ({"observed": 3, "limit": 50}, (3, 50)),
    ({"value": 0.4, "threshold": 0.5}, (0.4, 0.5)),
    ({"actual": 1}, (1, None)),
    ({"free_gib": 20}, ({"free_gib": 20}, None)),
])
def test_evidence_to_pair_always_yields_two_slots(value, expected):
    assert evidence.to_pair(value) == expected


def test_evidence_normalize_feeds_finding_dict_safely():
    """finding_dict unpacks (observed, limit); free-form evidence must survive."""
    finding = Finding(
        rule_id="D3", arn="arn:aws:dynamodb:::table/x", resource_id="x",
        title="over-provisioned", severity="HIGH", confidence="MEDIUM",
        evidence=evidence.normalize({"cpu_p99": 12.5, "threshold": {"limit": 40}}),
        window_days=30, provenance="AWS", action="rightsize", savings_monthly=10.0,
    )
    payload = finding_dict(finding)
    signals = {e["signal"]: (e["observed"], e["limit"]) for e in payload["evidence"]}
    assert signals["cpu_p99"] == (12.5, None)
    assert signals["threshold"] == (None, 40)


# ---------------------------------------------------------------------------
# service routing
# ---------------------------------------------------------------------------

def test_registry_covers_all_five_services():
    assert set(SERVICES) == {"rds", "aurora"}
    assert set(EXTRA_SERVICES) == {"dynamodb", "documentdb", "opensearch"}
    assert set(ALL_SERVICES) == {"rds", "aurora", "dynamodb", "documentdb", "opensearch"}


@pytest.mark.parametrize("service,allowed_tags", [
    ("rds", {"rds"}),
    ("aurora", {"aurora"}),
    ("dynamodb", {"dynamodb"}),
    ("documentdb", {"documentdb", "docdb"}),
    ("opensearch", {"opensearch"}),
])
def test_each_service_only_returns_its_own_resources(service, allowed_tags):
    result = run(use_mock=True, services=[service])
    assert result.results, f"{service} produced no resources"
    tags = {rr.resource.service for rr in result.results}
    assert tags <= allowed_tags, f"{service} leaked resources from {tags - allowed_tags}"


def test_combined_run_equals_sum_of_parts():
    parts = [run(use_mock=True, services=[s]).total_savings for s in ALL_SERVICES]
    combined = run(use_mock=True, services=list(ALL_SERVICES))
    assert combined.total_savings == pytest.approx(round(sum(parts), 2), abs=0.02)


def test_unknown_service_is_rejected():
    with pytest.raises(ValueError, match="Unknown service"):
        run(use_mock=True, services=["elasticache"])


# ---------------------------------------------------------------------------
# DynamoDB / DocumentDB adapters
# ---------------------------------------------------------------------------

def test_dynamo_resources_have_resource_type_and_findings_are_adapted():
    result = run(use_mock=True, services=["dynamodb", "documentdb"])
    assert all(rr.resource.resource_type for rr in result.results), "resource_type missing"
    kept = [f for rr in result.results for f in rr.kept]
    assert kept, "expected DynamoDB/DocumentDB findings"
    for finding in kept[:20]:
        assert finding.rule_id and finding.title and finding.action
        assert finding.savings_monthly is not None
        for observed, limit in finding.evidence.values():
            assert not isinstance(observed, tuple), "evidence must be a 2-tuple"
            assert not isinstance(limit, tuple), "evidence must be a 2-tuple"


def test_dynamo_dedupe_is_not_reapplied():
    """Yaman folds losers into winner.alternatives; we must not count them again."""
    result = run(use_mock=True, services=["dynamodb"])
    suppressed = [a for rr in result.results for f in rr.kept for a in f.alternatives]
    assert suppressed, "expected the sample to fold at least one finding away"
    # Alternatives are reported as text on the winner, never as extra kept findings.
    kept_ids = {(f.rule_id, f.resource_id) for rr in result.results for f in rr.kept}
    for text in suppressed[:5]:
        assert isinstance(text, str) and text
    assert len(kept_ids) == len([f for rr in result.results for f in rr.kept])


def test_dynamo_skipped_rules_become_not_evaluated():
    result = run(use_mock=True, services=["dynamodb"])
    insufficient = [x for rr in result.results for x in rr.insufficient]
    assert insufficient, "expected inconclusive rule evaluations to be reported"
    assert all(isinstance(x, InsufficientData) and x.reason for x in insufficient)


# ---------------------------------------------------------------------------
# OpenSearch: review-only, never money
# ---------------------------------------------------------------------------

def test_opensearch_findings_are_review_only_with_null_savings():
    result = run(use_mock=True, services=["opensearch"])
    reviews = [f for rr in result.results for f in rr.reviews]
    assert reviews, "expected the sample snapshot to produce review findings"
    assert {f.rule_id for f in reviews} == {"O5", "O8"}
    assert all(f.savings_monthly is None for f in reviews)
    assert all(f.review_only for f in reviews)
    assert result.total_savings == 0.0


def test_opensearch_diagnostics_are_preserved_without_duplicates():
    snapshot = opensearch.load_example_snapshot()
    outcome = opensearch.evaluate_snapshot(snapshot)
    assert len(outcome["diagnostics"]) == 12
    results, reported = opensearch.run(snapshot)
    assert reported == 12
    diagnostics = [x for rr in results for x in rr.insufficient]
    assert len(diagnostics) == 12, "diagnostics were duplicated or dropped"
    assert all(x.reason for x in diagnostics)


def test_opensearch_report_kind_is_review_not_performance():
    result = run(use_mock=True, services=["opensearch"])
    report = build_report(result, region="us-east-1", services=["opensearch"], mode="mock")
    kinds = {f["kind"] for r in report["resources"]
             for f in r["review_findings"] + r["performance_findings"]}
    assert "review" in kinds and "performance" not in kinds
    assert report["summary"]["estimated_monthly_savings"] == 0
    assert report["summary"]["review"] == 2


# ---------------------------------------------------------------------------
# report contract
# ---------------------------------------------------------------------------

def test_report_never_counts_null_savings_and_keeps_contract_fields():
    result = run(use_mock=True, services=list(ALL_SERVICES))
    report = build_report(result, region="us-east-1", services=list(ALL_SERVICES), mode="mock")
    summary = report["summary"]

    counted = 0.0
    for resource in report["resources"]:
        for finding in resource["recommendations"]:
            counted += finding["estimated_monthly_savings"]
        for finding in resource["review_findings"] + resource["performance_findings"]:
            assert finding["estimated_monthly_savings"] is None
    assert summary["estimated_monthly_savings"] == pytest.approx(round(counted, 2), abs=0.02)

    for service in ALL_SERVICES:
        tagged = [r for r in report["resources"] if r["service"] in (service, "docdb")]
        assert tagged, f"{service} missing from the combined report"
    assert summary["review"] >= 2
    assert report["schema_version"] and report["pricing_basis"]


def test_finding_dict_exposes_suppressed_alternatives():
    finding = Finding(
        rule_id="D1", arn="arn:aws:dynamodb:::table/t", resource_id="t", title="idle",
        severity="HIGH", confidence="HIGH", evidence={"idle_days": (30, 14)},
        window_days=30, provenance="AWS", action="delete", savings_monthly=12.0,
        alternatives=["D3 t: rightsize (est. $4.00/mo)"],
    )
    payload = finding_dict(finding)
    assert payload["suppressed_alternatives"] == ["D3 t: rightsize (est. $4.00/mo)"]
    assert payload["kind"] == "saving"


def test_resource_result_routes_review_only_to_reviews():
    resource = Resource(arn="a", id="d", service="opensearch", region="r", status="ACTIVE",
                        resource_type="domain", created_at=None)
    review = Finding(rule_id="O5", arn="a", resource_id="d", title="t", severity="INFO",
                     confidence="LOW", evidence={}, window_days=28, provenance="p",
                     action="a", savings_monthly=None, review_only=True)
    performance = Finding(rule_id="R3", arn="a", resource_id="d", title="t2", severity="LOW",
                          confidence="HIGH", evidence={}, window_days=14, provenance="p",
                          action="a2", savings_monthly=None)
    from aws_cost_scout.engine.dedupe import dedupe_resource
    result = dedupe_resource(resource, [review, performance])
    assert result.reviews == [review]
    assert result.performance == [performance]
    assert result.kept == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_scan_all_services_json():
    from aws_cost_scout.cli import cli
    res = CliRunner().invoke(cli, ["scan", "--mock", "--service", "all", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["services"] == list(ALL_SERVICES)
    summary = payload["summary"]
    assert summary["resources_scanned"] > 0
    assert summary["estimated_monthly_savings"] > 0
    assert summary["review"] == 2


def test_cli_opensearch_analyze_offline(tmp_path):
    from aws_cost_scout.cli import cli
    from aws_cost_scout.integration.opensearch import EXAMPLE_SNAPSHOT
    out = tmp_path / "os.json"
    res = CliRunner().invoke(cli, ["opensearch", "analyze", str(EXAMPLE_SNAPSHOT), "-o", str(out)])
    assert res.exit_code == 0, res.output
    data = json.loads(out.read_text(encoding="utf-8"))
    assert len(data["findings"]) == 2
    assert all(f["estimated_monthly_savings"] is None for f in data["findings"])


def test_cli_demo_runs_and_writes_combined_report(tmp_path, monkeypatch):
    """Regression: the demo renders contributor text that is not cp1252-encodable."""
    monkeypatch.chdir(tmp_path)
    from aws_cost_scout.cli import cli
    res = CliRunner().invoke(cli, ["demo"])
    assert res.exit_code == 0, res.output
    report = json.loads((tmp_path / "demo-report.json").read_text(encoding="utf-8"))
    assert report["services"] == list(ALL_SERVICES)
    assert report["summary"]["review"] == 2
    assert report["summary"]["estimated_monthly_savings"] > 0


def test_utf8_output_is_forced_for_unicode_findings():
    """The CLI must not crash when stdout cannot represent contributor text."""
    from aws_cost_scout.cli import _force_utf8_output
    _force_utf8_output()          # must be idempotent and never raise
    _force_utf8_output()
