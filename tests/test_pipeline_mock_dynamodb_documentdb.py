"""End to end on the DynamoDB / DocumentDB mock data: every scenario gets the finding it was built for."""

import json
import runpy
from pathlib import Path

from click.testing import CliRunner

from aws_cost_scout.cli import cli
from aws_cost_scout.engine.runner import run
from aws_cost_scout.report.json_out import build_report

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ["dynamodb", "documentdb"]

# resource id -> rule ids kept after de-duplication
EXPECTED = {
    # DynamoDB tables
    "orders": [], "product-catalog": [], "inventory": [], "payments": [],      # payments: throttled -> no D3
    "user-sessions": ["D3"], "legacy-audit-log": ["D1"], "order-history": ["D3"],
    "realtime-leaderboard": ["D4"], "product-archive": ["D3", "D5"], "dev-feature-flags": ["D8"],
    "user-profiles": [], "new-table": [], "metrics-ingest": ["D3"],
    # GSIs and replicas
    "orders/index/customer-index": [], "order-history/index/by-customer": ["D3"], "order-history/index/by-status": ["D2"],
    "user-profiles@eu-west-1": ["D7"],
    # account level
    "reserved-capacity (us-east-1)": ["D9"],
    # DocumentDB clusters
    "docdb-legacy-reports": ["C1"], "docdb-catalog-prod": [], "docdb-events-ingest": ["C4"],
    "docdb-staging-api": ["C5"], "docdb-archive": ["C1"], "docdb-new-svc": [],
    # DocumentDB instances
    "legacy-reports-1": [], "catalog-prod-1": ["C2"], "catalog-prod-2": ["C6"], "catalog-prod-3": ["C3"],
    "catalog-prod-4": ["C3"], "events-1": [], "events-2": [], "staging-api-1": ["C6"], "archive-1": [],
    "new-svc-1": [],
}

_RESULT = None


def result():
    """Regenerate the mock CloudWatch data (window ends now) and run the pipeline once."""
    global _RESULT
    if _RESULT is None:
        runpy.run_path(str(ROOT / "scripts" / "make_mock_metrics_dynamodb_documentdb.py"), run_name="__main__")
        _RESULT = run(use_mock=True, services=SERVICES)
    return _RESULT


def by_id(rid):
    return next(r for r in result().results if r.resource.id == rid)


def test_every_resource_gets_the_expected_findings():
    got = {rr.resource.id: sorted(f.rule_id for f in rr.kept) for rr in result().results}
    assert got == EXPECTED


def test_no_saving_findings_are_reported_but_not_counted():
    assert [f.rule_id for f in by_id("user-profiles").performance] == ["D7"]            # stream without readers
    assert [f.title for f in by_id("metrics-ingest").performance] == ["Time-bound data without TTL"]


def test_delete_supersedes_rightsizing_and_too_new_is_not_evaluated():
    assert [f.rule_id for f, _ in by_id("legacy-audit-log").alternatives] == ["D3"]
    assert [f.rule_id for f, _ in by_id("order-history/index/by-status").alternatives] == ["D3"]
    assert {x.rule_id for x in by_id("new-table").insufficient} >= {"D1", "D3"}
    assert {x.rule_id for x in by_id("docdb-new-svc").insufficient} >= {"C1", "C4"}


def test_key_savings():
    s = lambda rid: by_id(rid).savings_monthly
    assert abs(s("docdb-legacy-reports") - 206.21) < 0.05
    assert abs(s("catalog-prod-1") - 445.30) < 0.05
    assert abs(s("docdb-archive") - 16.00) < 0.05
    assert abs(s("user-profiles@eu-west-1") - 61.94) < 0.05
    assert abs(s("dev-feature-flags") - 0.80) < 0.01


def test_total_savings_is_stable():
    assert abs(result().total_savings - 6349.56) / 6349.56 < 0.01


def test_report_action_types_and_commitment_summary():
    rep = build_report(result(), region="us-east-1", services=SERVICES, mode="mock")
    types = {(r["id"], f["rule_id"]): f["action_type"] for r in rep["resources"] for f in r["recommendations"]}
    assert types[("realtime-leaderboard", "D4")] == "Change capacity mode"
    assert types[("product-archive", "D5")] == "Change table class"
    assert types[("catalog-prod-1", "C2")] == "Rightsize"
    assert types[("docdb-archive", "C1")] == "Delete"
    assert types[("reserved-capacity (us-east-1)", "D9")] == "Purchase commitment"
    perf = {f["action_type"]: f["kind"] for r in rep["resources"] for f in r["performance_findings"]}
    assert perf == {"Disable stream": "warning", "Enable TTL": "warning"}
    extra = rep["commitments"]["dynamodb_documentdb"]
    assert extra["dynamodb_reserved_capacity"]["reserve_units"] == {"Read": 700, "Write": 500}
    json.dumps(rep, default=str)                       # JSON-safe


def test_cli_scan_and_rules():
    result()                                           # mock metrics generated
    runner = CliRunner()
    out = runner.invoke(cli, ["scan", "--mock", "--service", "dynamodb", "--service", "documentdb", "--json",
                                "--no-history"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.output)["summary"]["estimated_monthly_savings"] > 0
    out = runner.invoke(cli, ["rules", "--service", "documentdb"])
    assert out.exit_code == 0 and "6 of 6" in out.output
