"""
engine/runner.py
----------------
The whole pipeline in one call:

    collectors -> resources -> metric specs -> fetch -> aggregate -> rules -> dedupe

    results = run(session=None, use_mock=True, region="us-east-1")

Each service registers its collector and its rule evaluator in SERVICES.
Aurora, DynamoDB, OpenSearch and DocumentDB plug in the same way. A service with
its own price source registers a loader in SERVICE_PRICES (DynamoDB, DocumentDB, OpenSearch);
the others use the shared RDS/Aurora prices.
"""

from __future__ import annotations

from dataclasses import dataclass

from aws_cost_scout.collectors.rds import RDSCollector
from aws_cost_scout.collectors.aurora import AuroraCollector
from aws_cost_scout.collectors.commitments import collect_commitments
from aws_cost_scout.collectors.dynamodb import DynamoDBCollector
from aws_cost_scout.collectors.documentdb import DocumentDBCollector
from aws_cost_scout.collectors.opensearch import OpenSearchCollector, collect_reserved_instances
from aws_cost_scout.engine.commitments import apply_commitments
from aws_cost_scout.engine.commitments_dynamodb_documentdb import apply_dynamodb_documentdb_commitments
from aws_cost_scout.engine.commitments_opensearch import o8_reserved_instances
from aws_cost_scout.engine.dedupe import ResourceResult, dedupe_all, fold_children
from aws_cost_scout.metrics.aggregate import aggregate_all
from aws_cost_scout.metrics.fetch import fetch
from aws_cost_scout.pricing.price_list import PriceList, MOCK_FILE as PRICE_FIXTURE
from aws_cost_scout.pricing.static import StaticPrices
from aws_cost_scout.pricing.dynamodb_prices import DynamoDBPrices
from aws_cost_scout.pricing.documentdb_prices import DocumentDBPrices
from aws_cost_scout.pricing.opensearch_prices import OpenSearchPrices
from aws_cost_scout.rules import rds as rds_rules
from aws_cost_scout.rules import aurora as aurora_rules
from aws_cost_scout.rules import dynamodb as dynamodb_rules
from aws_cost_scout.rules import documentdb as documentdb_rules
from aws_cost_scout.rules import opensearch as opensearch_rules

# service name -> (collector class, evaluate function, needs cluster context?)
#   RDS rules look at one instance:        evaluate(resource, agg, prices)
#   Aurora rules look at the whole cluster: evaluate(resource, agg, prices, ctx)
#   DynamoDB (table + GSIs + replicas) and DocumentDB (cluster + instances) use the same context
#   OpenSearch (domains, Serverless collections, OCU pool) too: O7 looks across collections
SERVICES = {
    "rds":        (RDSCollector, rds_rules.evaluate, False),
    "aurora":     (AuroraCollector, aurora_rules.evaluate, True),
    "dynamodb":   (DynamoDBCollector, dynamodb_rules.evaluate, True),
    "documentdb": (DocumentDBCollector, documentdb_rules.evaluate, True),
    "opensearch": (OpenSearchCollector, opensearch_rules.evaluate, True),
}

# services with their own price source: name -> loader(session, region, use_mock)
SERVICE_PRICES = {
    "dynamodb":   DynamoDBPrices.load,
    "documentdb": DocumentDBPrices.load,
    "opensearch": OpenSearchPrices.load,
}

# child resource types that belong to a parent's context (Aurora / DocumentDB members, DynamoDB GSIs, replicas)
MEMBER_TYPES = {"instance", "gsi", "replica"}

# services whose findings are folded parent -> child after de-duplication (engine/dedupe.fold_children)
FOLD_SERVICES = {"dynamodb", "documentdb"}


@dataclass
class RunResult:
    results: list[ResourceResult]
    pricing_basis: str
    series_count: int
    commitments: dict | None = None      # account summary from engine/commitments.py

    @property
    def total_savings(self) -> float:
        return round(sum(r.savings_monthly for r in self.results), 2)


def pick_prices(session, use_mock: bool, region: str):
    if not use_mock:
        return PriceList(session=session, region=region)
    return PriceList(use_mock=True) if PRICE_FIXTURE.exists() else StaticPrices()


def run(session=None, use_mock: bool = False, region: str = "us-east-1",
        services: list[str] | None = None, prices=None, commitments: bool = True) -> RunResult:
    prices = prices or pick_prices(session, use_mock, region)
    all_results: list[ResourceResult] = []
    series_count = 0
    all_aggs: dict = {}
    all_series: dict = {}
    by_arn: dict = {}
    service_prices: dict = {}
    bases = [prices.basis] if any(n not in SERVICE_PRICES for n in services or SERVICES) else []

    for name in services or list(SERVICES):
        collector_cls, evaluate, needs_ctx = SERVICES[name]
        svc_prices = prices
        if name in SERVICE_PRICES:
            svc_prices = service_prices[name] = SERVICE_PRICES[name](session=session, region=region, use_mock=use_mock)
            bases.append(f"{name}: {svc_prices.basis}")
        c = collector_cls(session=session, use_mock=use_mock, region=region)
        resources = c.collect()
        requests = [(r.arn, s) for r in resources for s in c.metric_specs(r)]
        series = fetch(requests, session=session, use_mock=use_mock)
        series_count += len(series)
        aggs = aggregate_all(series)
        all_aggs.update(aggs)
        by_arn.update({r.arn: r for r in resources})
        by_series: dict = {}
        for s in series:
            by_series.setdefault(s.arn, []).append(s)
        all_series.update(by_series)
        if needs_ctx:
            ctx = {"by_arn": {r.arn: r for r in resources}, "aggs": aggs, "members": {},
                   "series": by_series}            # raw series: per-rule windows (rules/windows.py)
            for r in resources:
                if r.parent_arn and r.resource_type in MEMBER_TYPES:
                    ctx["members"].setdefault(r.parent_arn, []).append(r)
            raw = {r.arn: evaluate(r, aggs.get(r.arn, {}), svc_prices, ctx) for r in resources}
        else:
            raw = {r.arn: evaluate(r, aggs.get(r.arn, {}), svc_prices) for r in resources}
        results = dedupe_all(resources, raw)
        if name in FOLD_SERVICES:
            fold_children(results)
        all_results += results

    # account-level step: R12 / A8 commitments, after every service is de-duplicated
    summary = None
    if commitments:
        owned = collect_commitments(session=session, use_mock=use_mock, region=region)
        summary = apply_commitments(all_results, all_aggs, prices, owned, by_arn)
        if service_prices.keys() & {"dynamodb", "documentdb"}:   # D9 / C6 commitments
            summary["dynamodb_documentdb"] = apply_dynamodb_documentdb_commitments(
                all_results, all_aggs, all_series, service_prices, owned, by_arn, region,
                session=session, use_mock=use_mock)
        if "opensearch" in service_prices:       # O8 Reserved Instances
            summary["opensearch"] = o8_reserved_instances(
                all_results, all_aggs, service_prices["opensearch"],
                collect_reserved_instances(session=session, use_mock=use_mock, region=region))

    return RunResult(results=all_results, pricing_basis="; ".join(bases), series_count=series_count,
                     commitments=summary)
