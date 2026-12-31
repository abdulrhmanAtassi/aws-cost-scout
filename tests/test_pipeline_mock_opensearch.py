"""End to end on the OpenSearch mock data: every scenario gets the finding it was built for."""

import json
import runpy
from pathlib import Path

from click.testing import CliRunner

from aws_cost_scout.cli import cli
from aws_cost_scout.engine.runner import run
from aws_cost_scout.report.json_out import build_report

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ["opensearch"]

# resource id -> rule ids kept after de-duplication
EXPECTED = {
    "os-dev-sandbox": ["O1"], "os-search-prod": ["O2", "O3"], "os-logs-prod": ["O6", "O8"],
    "os-staging-app": ["O4", "O5", "O5"], "os-orders-prod": ["O8"], "os-throttled": [], "os-new-domain": [],
    "vectors-poc": ["O7"], "product-search": [], "serverless-ocu (us-east-1)": ["O7"],
}

_RESULT = None


def result():
    """Regenerate the mock CloudWatch data (window ends now) and run the pipeline once."""
    global _RESULT
    if _RESULT is None:
        runpy.run_path(str(ROOT / "scripts" / "make_mock_metrics_opensearch.py"), run_name="__main__")
        _RESULT = run(use_mock=True, services=SERVICES)
    return _RESULT


def by_id(rid):
    return next(r for r in result().results if r.resource.id == rid)


def test_every_resource_gets_the_expected_findings():
    got = {rr.resource.id: sorted(f.rule_id for f in rr.kept) for rr in result().results}
    assert got == EXPECTED


def test_delete_and_rightsizing_supersede_the_rest_and_new_domain_is_not_evaluated():
    assert [f.rule_id for f, _ in by_id("os-dev-sandbox").alternatives] == ["O5"]
    assert [f.rule_id for f, _ in by_id("os-search-prod").alternatives] == ["O5"]      # generation vs O2
    assert {x.rule_id for x in by_id("os-new-domain").insufficient} >= {"O1", "O2"}


def test_key_savings():
    s = lambda rid: by_id(rid).savings_monthly
    assert abs(s("os-dev-sandbox") - 285.01) < 0.05
    assert abs(s("os-search-prod") - 1434.86) < 0.05
    assert abs(s("os-staging-app") - 334.02) < 0.05
    assert abs(s("serverless-ocu (us-east-1)") - 233.60) / 233.60 < 0.02


def test_total_savings_is_stable():
    assert abs(result().total_savings - 3338.93) / 3338.93 < 0.01


def test_report_action_types_and_reserved_instances_summary():
    rep = build_report(result(), region="us-east-1", services=SERVICES, mode="mock")
    types = {(r["id"], f["rule_id"], f["action_type"]) for r in rep["resources"] for f in r["recommendations"]}
    assert ("os-dev-sandbox", "O1", "Delete") in types
    assert ("os-search-prod", "O2", "Rightsize") in types
    assert ("os-staging-app", "O4", "Modify master nodes") in types
    assert ("os-logs-prod", "O6", "Enable tiering") in types
    assert ("vectors-poc", "O7", "Delete") in types
    assert ("serverless-ocu (us-east-1)", "O7", "Modify capacity") in types
    assert ("os-orders-prod", "O8", "Purchase commitment") in types
    os_summary = rep["commitments"]["opensearch"]
    assert os_summary["skipped_for_open_changes"] == {"os-search-prod": "O2"}
    assert os_summary["reserved_unused"] == {}
    json.dumps(rep, default=str)                       # JSON-safe


def test_cli_scan_and_rules():
    result()                                           # mock metrics generated
    runner = CliRunner()
    out = runner.invoke(cli, ["scan", "--mock", "--service", "opensearch", "--json", "--no-history"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.output)["summary"]["estimated_monthly_savings"] > 0
    out = runner.invoke(cli, ["rules", "--service", "opensearch"])
    assert out.exit_code == 0 and "8 of 8" in out.output
