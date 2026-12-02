"""
engine/runner.py
----------------
The whole pipeline in one call:

    collectors -> resources -> metric specs -> fetch -> aggregate -> rules -> dedupe

    results = run(session=None, use_mock=True, region="us-east-1")

Each service registers its collector and its rule evaluator in SERVICES.
Aurora, DynamoDB, OpenSearch and DocumentDB plug in the same way.
"""

from __future__ import annotations

from dataclasses import dataclass

from aws_cost_scout.collectors.rds import RDSCollector
from aws_cost_scout.collectors.aurora import AuroraCollector
from aws_cost_scout.collectors.commitments import collect_commitments
from aws_cost_scout.engine.commitments import apply_commitments
from aws_cost_scout.engine.dedupe import ResourceResult, dedupe_all
from aws_cost_scout.metrics.aggregate import aggregate_all
from aws_cost_scout.metrics.fetch import fetch
from aws_cost_scout.pricing.price_list import PriceList, MOCK_FILE as PRICE_FIXTURE
from aws_cost_scout.pricing.static import StaticPrices
from aws_cost_scout.rules import rds as rds_rules
from aws_cost_scout.rules import aurora as aurora_rules

# service name -> (collector class, evaluate function, needs cluster context?)
#   RDS rules look at one instance:        evaluate(resource, agg, prices)
#   Aurora rules look at the whole cluster: evaluate(resource, agg, prices, ctx)
SERVICES = {
    "rds":    (RDSCollector, rds_rules.evaluate, False),
    "aurora": (AuroraCollector, aurora_rules.evaluate, True),
}

# Services contributed by the other branches. They keep their own pipeline and
# are adapted through aws_cost_scout.integration, so the canonical triples above
# never grow a special case.
#   dynamodb / documentdb : Yaman's analyzers (include_rds=False)
#   opensearch            : Omar's O1-O8 review rules
EXTRA_SERVICES = ("dynamodb", "documentdb", "opensearch")
ALL_SERVICES = tuple(SERVICES) + EXTRA_SERVICES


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
        services: list[str] | None = None, prices=None, commitments: bool = True,
        opensearch_snapshot: dict | None = None, opensearch_days: int = 35) -> RunResult:
    requested = list(services) if services else list(SERVICES)
    unknown = [s for s in requested if s not in SERVICES and s not in EXTRA_SERVICES]
    if unknown:
        raise ValueError(f"Unknown service(s): {', '.join(unknown)}. "
                         f"Implemented: {', '.join(ALL_SERVICES)}")

    core = [s for s in requested if s in SERVICES]
    extra_databases = [s for s in requested if s in ("dynamodb", "documentdb")]
    want_opensearch = "opensearch" in requested

    prices = prices or pick_prices(session, use_mock, region)
    all_results: list[ResourceResult] = []
    series_count = 0
    all_aggs: dict = {}
    by_arn: dict = {}
    bases: list[str] = [prices.basis]

    for name in core:
        collector_cls, evaluate, needs_ctx = SERVICES[name]
        c = collector_cls(session=session, use_mock=use_mock, region=region)
        resources = c.collect()
        requests = [(r.arn, s) for r in resources for s in c.metric_specs(r)]
        series = fetch(requests, session=session, use_mock=use_mock)
        series_count += len(series)
        aggs = aggregate_all(series)
        all_aggs.update(aggs)
        by_arn.update({r.arn: r for r in resources})
        if needs_ctx:
            ctx = {"by_arn": {r.arn: r for r in resources}, "aggs": aggs, "members": {}}
            for r in resources:
                if r.parent_arn and r.resource_type == "instance":
                    ctx["members"].setdefault(r.parent_arn, []).append(r)
            raw = {r.arn: evaluate(r, aggs.get(r.arn, {}), prices, ctx) for r in resources}
        else:
            raw = {r.arn: evaluate(r, aggs.get(r.arn, {}), prices) for r in resources}
        all_results += dedupe_all(resources, raw)

    # DynamoDB / DocumentDB: Yaman's analyzers keep their own de-duplication, so
    # their results are adapted, not re-de-duplicated.
    if extra_databases:
        from aws_cost_scout.integration import dynamo_docdb
        extra_results, extra_series, extra_bases = dynamo_docdb.run(
            extra_databases, region=region, use_mock=use_mock, session=session)
        all_results += extra_results
        series_count += extra_series
        bases += extra_bases

    # OpenSearch: review-only findings, savings always null.
    if want_opensearch:
        from aws_cost_scout.integration import opensearch as opensearch_integration
        snapshot = opensearch_snapshot
        if snapshot is None:
            snapshot = (opensearch_integration.load_example_snapshot() if use_mock
                        else opensearch_integration.collect([region], opensearch_days, session))
        os_results, _diagnostics = opensearch_integration.run(snapshot)
        all_results += os_results
        bases.append(opensearch_integration.PRICING_BASIS)

    # account-level step: R12 / A8 commitments, after every service is de-duplicated
    summary = None
    if commitments and core:
        owned = collect_commitments(session=session, use_mock=use_mock, region=region)
        summary = apply_commitments(all_results, all_aggs, prices, owned, by_arn)

    pricing_basis = " | ".join(dict.fromkeys(b for b in bases if b))
    return RunResult(results=all_results, pricing_basis=pricing_basis, series_count=series_count,
                     commitments=summary)
