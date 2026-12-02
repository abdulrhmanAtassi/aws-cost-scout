"""
integration/dynamo_docdb.py
---------------------------
Adapter between Yaman's DynamoDB/DocumentDB analysis subsystem and the
canonical pipeline.

Yaman's modules keep their own shapes:

* ``collectors.dynamodb.scan_dynamodb`` / ``collectors.documentdb.scan_documentdb``
  return a ``ServiceScan`` (inventory + CloudWatch series + price book).
* ``analyzers.dynamodb_analyzer.DynamoDBAnalyzer`` / ``DocumentDBAnalyzer``
  evaluate one ``ServiceScan`` and return ``RuleFinding`` objects, already
  de-duplicated by ``analyzers.dynamodb_documentdb_common.dedupe``. The winners
  are returned, the losers live in ``analyzer.suppressed`` (and their text is
  folded into ``winner.alternatives``), and rules that could not conclude are
  recorded in ``analyzer.skipped``.

This adapter:

* runs those analyzers directly (``include_rds=False`` semantics: Atassi's RDS
  rules must never run twice), and
* converts the results into canonical ``ResourceResult`` objects without
  re-running the canonical de-duplication, so Yaman's root/child decisions are
  preserved and suppressed alternatives are never counted again.
"""

from __future__ import annotations

from typing import Iterable

from aws_cost_scout.analyzers.documentdb_analyzer import DocumentDBAnalyzer
from aws_cost_scout.analyzers.dynamodb_analyzer import DynamoDBAnalyzer
from aws_cost_scout.collectors.documentdb import scan_documentdb
from aws_cost_scout.collectors.dynamodb import scan_dynamodb
from aws_cost_scout.engine.dedupe import ResourceResult
from aws_cost_scout.integration.evidence import normalize
from aws_cost_scout.models import Finding, InsufficientData

#: service name -> (scan function, analyzer factory, ServiceScan key)
SERVICES: dict[str, tuple] = {
    "dynamodb": (scan_dynamodb, DynamoDBAnalyzer),
    "documentdb": (scan_documentdb, DocumentDBAnalyzer),
}


def adapt_finding(rule_finding) -> Finding:
    """``RuleFinding`` (Yaman) -> canonical ``Finding``.

    Field mapping required by the integration brief:
    ``resource_arn -> arn``, ``description -> title``,
    ``recommended_action -> action``, ``monthly_savings -> savings_monthly``.
    Evidence is normalised into ``(observed, limit)`` pairs.
    """
    savings = getattr(rule_finding, "monthly_savings", None)
    window = getattr(rule_finding, "window_days", 0) or 0
    return Finding(
        rule_id=getattr(rule_finding, "rule_id", "") or "",
        arn=getattr(rule_finding, "resource_arn", "") or getattr(rule_finding, "resource_id", ""),
        resource_id=getattr(rule_finding, "resource_id", ""),
        title=getattr(rule_finding, "description", ""),
        severity=(getattr(rule_finding, "severity", "") or "LOW").upper(),
        confidence=(getattr(rule_finding, "confidence", "") or "LOW").upper(),
        evidence=normalize(getattr(rule_finding, "evidence", None)),
        window_days=int(round(float(window))),
        provenance=getattr(rule_finding, "provenance", "") or "",
        action=getattr(rule_finding, "recommended_action", "") or "",
        savings_monthly=None if savings is None else float(savings),
        pricing_basis=getattr(rule_finding, "pricing_basis", "") or "",
        constraints=list(getattr(rule_finding, "constraints", []) or []),
        alternatives=list(getattr(rule_finding, "alternatives", []) or []),
    )


def _resource_results(scan, analyzer) -> list[ResourceResult]:
    """One ``ResourceResult`` per scanned resource, carrying its kept findings."""
    kept_by_arn: dict[str, list[Finding]] = {}
    for rule_finding in getattr(analyzer, "findings", []) or []:
        adapted = adapt_finding(rule_finding)
        target = getattr(rule_finding, "root_arn", "") or adapted.arn
        kept_by_arn.setdefault(target, []).append(adapted)

    skipped_by_id: dict[str, list[InsufficientData]] = {}
    for skip in getattr(analyzer, "skipped", []) or []:
        rule_id = getattr(skip, "rule_id", "") or ""
        resource_id = getattr(skip, "resource_id", "") or ""
        skipped_by_id.setdefault(resource_id, []).append(
            InsufficientData(rule_id=rule_id, arn=resource_id, resource_id=resource_id,
                             reason=getattr(skip, "reason", "") or "")
        )

    results: list[ResourceResult] = []
    for resource in scan.resources:
        result = ResourceResult(resource=resource)
        for finding in kept_by_arn.get(resource.arn, []):
            if finding.savings_monthly is None:
                result.performance.append(finding)
            else:
                result.kept.append(finding)
        result.insufficient.extend(skipped_by_id.get(resource.id, []))
        results.append(result)
    return results


def run_service(name: str, region: str, use_mock: bool, session=None) -> tuple[list[ResourceResult], int, str]:
    """Scan one service and adapt it. Returns ``(results, series_count, pricing_basis)``."""
    scan_fn, analyzer_cls = SERVICES[name]
    scan = scan_fn(session=session, use_mock=use_mock, region=region)
    analyzer = analyzer_cls()
    analyzer.evaluate(scan)
    results = _resource_results(scan, analyzer)
    series_count = sum(len(by_metric) for by_metric in (scan.series or {}).values())
    basis = getattr(scan.pricing, "basis", "") or ""
    return results, series_count, basis


def run(services: Iterable[str], region: str, use_mock: bool, session=None) -> tuple[list[ResourceResult], int, list[str]]:
    """Run each requested DynamoDB/DocumentDB service.

    Returns ``(results, series_count, pricing_bases)``.
    """
    results: list[ResourceResult] = []
    series_count = 0
    bases: list[str] = []
    for name in services:
        service_results, count, basis = run_service(name, region=region, use_mock=use_mock, session=session)
        results.extend(service_results)
        series_count += count
        if basis and basis not in bases:
            bases.append(basis)
    return results, series_count, bases
