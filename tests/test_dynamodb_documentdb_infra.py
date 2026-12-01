"""Shared infrastructure: windows, stats, dedupe, live code paths with stub AWS clients, engine wiring."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from aws_cost_scout.dynamodb_documentdb_models import MetricSpec, Resource  # isort: skip — before collectors.base
from aws_cost_scout.analyzers.dynamodb_documentdb_common import (
    RuleFinding, confidence_level, dedupe, environment, percentile, resolve_window,
)
from aws_cost_scout.collectors.base import BaseCollector
from aws_cost_scout.collectors.dynamodb_documentdb_base import TimeSeriesCollector
from aws_cost_scout.pricing.documentdb_prices import DocumentDBPrices, graviton_equivalent, next_smaller
from aws_cost_scout.pricing.dynamodb_prices import DynamoDBPrices
from aws_cost_scout.pricing.dynamodb_documentdb_price_list import match_usagetype_suffix

UTC = timezone.utc
END = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def res(rid="x", region="us-east-1", **kw):
    return Resource(arn=f"arn:{rid}", id=rid, service="dynamodb", region=region, status="ACTIVE",
                    resource_type="dynamodb:table", created_at=None, **kw)


# ---------------------------------------------------------------- windows / stats
def test_resolve_window_truncation_and_too_new():
    w, why = resolve_window(end=END, window_days=30, min_days=21, changed_at=END - timedelta(days=25))
    assert w and round(w.days) == 25 and "config change" in w.note
    w, why = resolve_window(end=END, window_days=30, min_days=21, created_at=END - timedelta(days=5))
    assert w is None and "too new" in why


def test_percentile_and_confidence():
    assert percentile([1, 2, 3, 4, 5], 50) == 3
    assert percentile([], 99) is None
    assert confidence_level(coverage=0.99, window_days=30) == "HIGH"
    assert confidence_level(coverage=0.99, window_days=30, margin=0.1) == "MEDIUM"
    assert confidence_level(coverage=0.5, window_days=30) == "LOW"


def test_environment_classification():
    assert environment(res("orders", tags={"Env": "Production"})) == "prod"
    assert environment(res("svc-staging-db")) == "nonprod"
    assert environment(res("orders")) == "unknown"


# ---------------------------------------------------------------- dedupe
def _f(rule, rid, savings, kind, root="t", arn=None):
    return RuleFinding(resource_id=rid, resource_type="dynamodb", issue_type="X", severity="MEDIUM",
                       description="", monthly_savings=savings, recommended_action=f"do {rule}.",
                       rule_id=rule, root_arn=root, resource_arn=arn or rid, action_kind=kind)


def test_dedupe_order():
    fs = [_f("D1", "t", 50, "lifecycle_root", arn="t"),
          _f("D3", "t", 30, "capacity", arn="t"),
          _f("D3", "g1", 10, "capacity", arn="g1"),
          _f("D3", "u", 20, "capacity", root="u", arn="u"),
          _f("D6", "u", 25, "capacity", root="u", arn="u"),
          _f("D4", "v", 100, "capacity_root", root="v", arn="v"),
          _f("D3", "v", 40, "capacity", root="v", arn="v"),
          _f("D5", "v", 5, "storage", root="v", arn="v")]
    kept, suppressed = dedupe(fs)
    ids = {(f.rule_id, f.resource_id) for f in kept}
    assert ids == {("D1", "t"), ("D6", "u"), ("D4", "v"), ("D5", "v")}
    assert len(suppressed) == 4
    total = sum(f.monthly_savings for f in kept)
    assert total == 50 + 25 + 100 + 5, "no double counting"


def test_dedupe_rightsizing_beats_weaker_mode_switch():
    fs = [_f("D4", "v", 30, "capacity_root", root="v", arn="v"),
          _f("D3", "v", 20, "capacity", root="v", arn="v"),
          _f("D3", "g", 15, "capacity", root="v", arn="g")]
    kept, _ = dedupe(fs)
    assert {f.rule_id for f in kept} == {"D3"}


# ---------------------------------------------------------------- pricing
def test_usagetype_suffix_matching():
    sfx = ["ReadCapacityUnit-Hrs", "IA-ReadCapacityUnit-Hrs", "ReplWriteCapacityUnit-Hrs"]
    assert match_usagetype_suffix("ReadCapacityUnit-Hrs", sfx) == "ReadCapacityUnit-Hrs"
    assert match_usagetype_suffix("EUW1-IA-ReadCapacityUnit-Hrs", sfx) == "IA-ReadCapacityUnit-Hrs"
    assert match_usagetype_suffix("IA-ReadCapacityUnit-Hrs", sfx) == "IA-ReadCapacityUnit-Hrs"
    assert match_usagetype_suffix("EU-ReadCapacityUnit-Hrs", sfx) == "ReadCapacityUnit-Hrs"
    assert match_usagetype_suffix("USE1-Foo-ReadCapacityUnit-Hrs", sfx) is None


class _Paginator:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self, **_):
        return iter(self.pages)


class _PricingClient:
    def __init__(self, products):
        self.products = products

    def get_paginator(self, _):
        return _Paginator([{"PriceList": [json.dumps(p) for p in self.products]}])


class _Session:
    def __init__(self, clients):
        self.clients = clients

    def client(self, name, region_name=None):
        return self.clients[name]


def _product(usagetype, usd, unit="Hrs", **attrs):
    return {"product": {"attributes": {"usagetype": usagetype, **attrs}},
            "terms": {"OnDemand": {"x": {"priceDimensions": {
                "a": {"pricePerUnit": {"USD": "0"}, "unit": unit},
                "b": {"pricePerUnit": {"USD": str(usd)}, "unit": unit}}}}}}


def test_dynamodb_price_list_live_path():
    s = _Session({"pricing": _PricingClient([
        _product("EUW1-ReadCapacityUnit-Hrs", 0.000147),
        _product("EUW1-WriteCapacityUnit-Hrs", 0.000735),
        _product("EUW1-IA-WriteCapacityUnit-Hrs", 0.00092),
        _product("EUW1-TimedStorage-ByteHrs", 0.283, unit="GB-Mo"),
        _product("EUW1-WriteRequestUnits", 0.000000705, unit="WriteRequestUnits"),
    ])})
    p = DynamoDBPrices.load(session=s, region="eu-west-1")
    assert p.rcu_hour == 0.000147 and p.wcu_hour_ia == 0.00092
    assert p.wru_million == pytest.approx(0.705)
    assert "Price List API" in p.basis and "eu-west-1" in p.basis
    assert p.pitr_gb_month == 0.20, "unmatched rates keep defaults"


def test_documentdb_price_list_live_path():
    s = _Session({"pricing": _PricingClient([
        _product("EU-InstanceUsage:db.r6g.large", 0.27, instanceType="db.r6g.large"),
        _product("EU-InstanceUsageIOOptimized:db.r6g.large", 0.297, instanceType="db.r6g.large"),
        _product("EU-StorageIOUsage", 0.00000022, unit="IOs"),
    ])})
    p = DocumentDBPrices.load(session=s, region="eu-west-1")
    assert p.instance("db.r6g.large") == 0.27 and p.instance("db.r6g.large", iopt=True) == 0.297
    assert p.io_million == pytest.approx(0.22)


def test_pricing_failure_falls_back():
    class Boom:
        def client(self, *a, **k):
            raise RuntimeError("no network")
    p = DynamoDBPrices.load(session=Boom(), region="eu-west-1")
    assert p.rcu_hour == 0.00013 and "static defaults" in p.basis


def test_class_ladders():
    assert next_smaller("db.r5.2xlarge") == "db.r5.xlarge"
    assert next_smaller("db.r5.large") is None
    assert next_smaller("db.r5.24xlarge") == "db.r5.16xlarge"
    assert graviton_equivalent("db.r5.24xlarge") is None
    assert graviton_equivalent("db.t3.medium") == "db.t4g.medium"


# ---------------------------------------------------------------- GetMetricData path
class _CW:
    """Stub CloudWatch: returns each query's data in two pages to exercise NextToken."""
    def __init__(self):
        self.calls = []

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, ScanBy, NextToken=None):
        self.calls.append((len(MetricDataQueries), StartTime, NextToken))
        page = 0 if NextToken is None else 1
        t0 = StartTime + timedelta(minutes=5 * page)
        results = [{"Id": q["Id"], "Timestamps": [t0], "Values": [float(page + 1)]} for q in MetricDataQueries]
        return {"MetricDataResults": results, **({"NextToken": "p2"} if page == 0 else {})}


class _SpecCollector(TimeSeriesCollector):
    """Minimal TimeSeriesCollector: one ConsumedReadCapacityUnits spec per resource."""
    def collect(self):
        return []

    def metric_specs(self, r):
        return [MetricSpec("AWS/DynamoDB", "ConsumedReadCapacityUnits",
                           (("TableName", r.id.split("@")[0]),), "Sum", 300, 30)]

    def load_prices(self):
        return None


def test_all_collectors_inherit_base_collector():
    """Project rule: every collector class derives from collectors/base.py."""
    import inspect, pkgutil, importlib
    import aws_cost_scout.collectors as pkg
    for mod in pkgutil.iter_modules(pkg.__path__):
        if mod.name in ("base", "databases", "cloudwatch", "base_collector"):
            continue   # base itself; databases/cloudwatch import a missing base_collector module
        m = importlib.import_module(f"aws_cost_scout.collectors.{mod.name}")
        for name, cls in inspect.getmembers(m, inspect.isclass):
            if cls.__module__ == m.__name__:
                assert issubclass(cls, BaseCollector), f"{m.__name__}.{name} must inherit BaseCollector"


def test_timeseries_collector_live_batching_and_regions():
    cw_use1, cw_euw1 = _CW(), _CW()
    session = type("S", (), {"client": lambda self, n, region_name=None:
                             cw_use1 if region_name == "us-east-1" else cw_euw1})()
    resources = [res(f"t{i}") for i in range(501)] + [res("t0@eu-west-1", region="eu-west-1")]
    out = _SpecCollector(session=session, use_mock=False).collect_metrics(resources, END)
    assert [c[0] for c in cw_use1.calls] == [500, 500, 1, 1], "500-query batches, 2 pages each"
    assert len(cw_euw1.calls) == 2, "replica Region uses its own client"
    s = out["arn:t0"]["ConsumedReadCapacityUnits|Sum|300"]
    assert [v for _, v in s.points] == [1.0, 2.0] and s.points[0][0] < s.points[1][0]


def test_live_mode_requires_session():
    with pytest.raises(RuntimeError, match="requires a boto3 Session"):
        _SpecCollector(session=None, use_mock=False).collect_metrics([res("t")], END)


# ---------------------------------------------------------------- engine + CLI wiring
@pytest.fixture(scope="module")
def scans():
    from aws_cost_scout.collectors.documentdb import scan_documentdb
    from aws_cost_scout.collectors.dynamodb import scan_dynamodb
    return {"dynamodb_scan": scan_dynamodb(use_mock=True), "docdb_scan": scan_documentdb(use_mock=True)}


def test_models_compat_makes_base_importable():
    """collectors/base.py imports models.py; the compat loader must make that work unmodified."""
    import aws_cost_scout.dynamodb_documentdb_models as m
    import aws_cost_scout.models as project_models
    from aws_cost_scout.collectors import base
    assert m.Resource is project_models.Resource and base.BaseCollector


def test_original_engine_is_untouched():
    from aws_cost_scout.analyzers.recommendations import RecommendationEngine
    names = [type(a).__name__ for a in RecommendationEngine()._analyzers]
    assert names == ["IdleDetector", "OverprovisionedDetector"]


def test_dynamodb_documentdb_engine(scans):
    from aws_cost_scout.analyzers.dynamodb_documentdb_engine import DynamoDBDocumentDBEngine
    report = DynamoDBDocumentDBEngine().run({"rds": [], "dynamodb": [], **scans}, {})
    assert {f.resource_type for f in report.findings} == {"dynamodb", "docdb"}
    assert report.total_monthly_savings == pytest.approx(sum(f.monthly_savings for f in report.findings))
    with_rds = DynamoDBDocumentDBEngine(include_rds=True)
    assert [type(a).__name__ for a in with_rds.analyzers] == [
        "IdleDetector", "OverprovisionedDetector", "DynamoDBAnalyzer", "DocumentDBAnalyzer"]
    assert len(with_rds.run({"rds": [], "dynamodb": [], **scans}, {}).findings) == len(report.findings)


def test_engine_without_scans_is_noop():
    from aws_cost_scout.analyzers.dynamodb_documentdb_engine import DynamoDBDocumentDBEngine
    assert DynamoDBDocumentDBEngine().run({"rds": [], "dynamodb": []}, {}).findings == []


def test_cli_json_and_verbose():
    from click.testing import CliRunner
    from aws_cost_scout.dynamodb_documentdb_cli import ddb_docdb_cli
    try:
        runner = CliRunner(mix_stderr=False)       # click 8.1
    except TypeError:
        runner = CliRunner()                       # click >= 8.2 always separates stderr
    res = runner.invoke(ddb_docdb_cli, ["analyze", "--mock", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["summary"]["total_findings"] == len(payload["findings"]) > 0
    assert all("rule_id" in f for f in payload["findings"])

    only_ddb = json.loads(runner.invoke(ddb_docdb_cli, ["analyze", "--mock", "--json",
                                                        "--service", "dynamodb"]).stdout)
    assert {f["resource_type"] for f in only_ddb["findings"]} == {"dynamodb"}

    verbose = runner.invoke(ddb_docdb_cli, ["analyze", "--mock", "--verbose", "--json"])
    assert verbose.exit_code == 0
    json.loads(verbose.stdout)                     # trace went to stderr; stdout is clean JSON
    assert "DynamoDB rules" in verbose.stderr and "Total before sort" in verbose.stderr

    summary = runner.invoke(ddb_docdb_cli, ["summary", "--mock"])
    assert summary.exit_code == 0 and "Monthly savings" in summary.stdout
