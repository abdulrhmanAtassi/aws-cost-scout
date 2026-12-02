"""
integration/opensearch.py
-------------------------
Adapter for Omar's OpenSearch contribution (``aws_cost_scout.opensearch``).

The contribution is deliberately conservative:

* ``collect(session, regions, days)`` produces a snapshot dictionary; API
  failures become evidence gaps in ``errors``, never zeros.
* ``evaluate(snapshot, options)`` returns ``{"findings": [...], "diagnostics": [...]}``.
  Findings are review prompts: ``status="review_required"`` and
  ``estimated_monthly_savings`` is always ``None``.

Nothing here invents savings. Findings become canonical ``review_only``
findings so the shared report shows them, never counts them as money and never
labels them "performance".
"""

from __future__ import annotations

import json
from pathlib import Path

from aws_cost_scout.engine.dedupe import ResourceResult
from aws_cost_scout.integration.evidence import normalize
from aws_cost_scout.models import Finding, InsufficientData, Resource
from aws_cost_scout.opensearch.rules import evaluate as evaluate_snapshot

#: Offline snapshot shipped with the contribution, used by `scan --mock`.
EXAMPLE_SNAPSHOT = Path(__file__).resolve().parents[2] / "examples" / "opensearch" / "example-snapshot.json"

PRICING_BASIS = "OpenSearch: static catalog thresholds; savings intentionally null (review prompts only)"


def _short_id(arn: str) -> str:
    """Last ARN segment (or the string itself) for compact display."""
    if not arn:
        return "unknown"
    if arn.startswith("arn:"):
        tail = arn.split(":", 5)[-1]
        return tail.rsplit("/", 1)[-1] or arn
    return arn.rsplit("/", 1)[-1]


def adapt_finding(raw: dict) -> Finding:
    """One OpenSearch finding dict -> canonical review-only ``Finding``."""
    evidence = raw.get("evidence") or {}
    lookback = evidence.get("lookback_days")
    missing = list(raw.get("missing_data") or [])
    constraints = [f"missing data: {item}" for item in missing]
    status = raw.get("status")
    if status:
        constraints.insert(0, f"status: {status}")
    resource = str(raw.get("resource") or "unknown")
    return Finding(
        rule_id=str(raw.get("rule_id") or ""),
        arn=resource,
        resource_id=_short_id(resource),
        title=str(raw.get("title") or ""),
        severity="INFO",
        confidence="LOW",
        evidence=normalize(evidence),
        window_days=int(lookback) if isinstance(lookback, (int, float)) else 28,
        provenance=str(raw.get("provenance") or ""),
        action=str(raw.get("recommendation") or ""),
        savings_monthly=None,
        pricing_basis=PRICING_BASIS,
        constraints=constraints,
        review_only=True,
    )


def build_resources(snapshot: dict) -> list[Resource]:
    """Canonical ``Resource`` list for every domain and collection in a snapshot."""
    region = snapshot.get("region") or "unknown"
    resources: list[Resource] = []

    for domain in snapshot.get("domains", []) or []:
        config = domain.get("config", {}) or {}
        arn = str(config.get("ARN") or config.get("DomainName") or "unknown-domain")
        status = "ACTIVE"
        if config.get("Deleted"):
            status = "DELETED"
        elif config.get("Processing"):
            status = "PROCESSING"
        resources.append(Resource(
            arn=arn,
            id=str(config.get("DomainName") or _short_id(arn)),
            service="opensearch",
            region=str(config.get("Region") or region),
            status=status,
            resource_type="opensearch-domain",
            created_at=None,
            config=config,
            tags=domain.get("tags", {}) or {},
        ))

    for collection in snapshot.get("collections", []) or []:
        config = collection.get("config", collection) or {}
        arn = str(config.get("arn") or config.get("id") or config.get("name") or "unknown-collection")
        resources.append(Resource(
            arn=arn,
            id=str(config.get("name") or config.get("id") or _short_id(arn)),
            service="opensearch",
            region=str(config.get("region") or region),
            status=str(config.get("status") or "ACTIVE"),
            resource_type="opensearch-collection",
            created_at=None,
            config=config,
            tags=collection.get("tags", {}) or {},
        ))
    return resources


def _unique_diagnostics(entries: list[InsufficientData]) -> list[InsufficientData]:
    """Drop duplicates that matched through both the ARN and the short id."""
    seen: set[tuple[str, str, str]] = set()
    out: list[InsufficientData] = []
    for entry in entries:
        key = (entry.rule_id, entry.resource_id, entry.reason)
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


def run(snapshot: dict, options: dict | None = None) -> tuple[list[ResourceResult], int]:
    """Evaluate a snapshot and adapt it. Returns ``(results, diagnostics_count)``."""
    outcome = evaluate_snapshot(snapshot, options)
    raw_findings = outcome.get("findings", []) or []
    diagnostics = outcome.get("diagnostics", []) or []

    by_resource: dict[str, list[Finding]] = {}
    for raw in raw_findings:
        finding = adapt_finding(raw)
        by_resource.setdefault(finding.arn, []).append(finding)
        # Findings can name a domain by ARN while the resource list uses the
        # domain name (or vice versa); index the short id too so matching works.
        by_resource.setdefault(finding.resource_id, []).append(finding)

    diagnostics_by_resource: dict[str, list[InsufficientData]] = {}
    for diag in diagnostics:
        resource = str(diag.get("resource") or "")
        entry = InsufficientData(
            rule_id=str(diag.get("rule_id") or ""),
            arn=resource,
            resource_id=_short_id(resource) if resource else "opensearch",
            reason=str(diag.get("reason") or "") + (
                f" ({diag.get('detail')})" if diag.get("detail") else ""),
        )
        diagnostics_by_resource.setdefault(resource, []).append(entry)

    results: list[ResourceResult] = []
    seen: set[str] = set()
    for resource in build_resources(snapshot):
        result = ResourceResult(resource=resource)
        matched = by_resource.get(resource.arn) or by_resource.get(resource.id) or []
        # De-duplicate findings that matched through both the ARN and the id.
        unique: list[Finding] = []
        for finding in matched:
            key = (finding.rule_id, finding.title, finding.arn)
            if key in seen:
                continue
            seen.add(key)
            unique.append(finding)
        result.reviews.extend(unique)
        result.insufficient.extend(_unique_diagnostics(
            diagnostics_by_resource.get(resource.arn, [])
            + (diagnostics_by_resource.get(resource.id, []) if resource.id != resource.arn else [])))
        results.append(result)

    # Diagnostics that belong to no listed resource (account-wide notes, collector
    # errors) still have to surface; attach them to a synthetic account entry.
    matched_keys = {r.resource.arn for r in results} | {r.resource.id for r in results}
    orphans = [d for key, items in diagnostics_by_resource.items() if key not in matched_keys for d in items]
    if orphans:
        account = Resource(arn="opensearch:account", id="opensearch-account", service="opensearch",
                           region=str(snapshot.get("region") or "unknown"), status="UNKNOWN",
                           resource_type="opensearch-account", created_at=None, config={}, tags={})
        account_result = ResourceResult(resource=account)
        account_result.insufficient.extend(orphans)
        results.append(account_result)

    return results, len(diagnostics)


def load_example_snapshot() -> dict:
    """Load the offline example snapshot that ships with the contribution."""
    return json.loads(EXAMPLE_SNAPSHOT.read_text(encoding="utf-8-sig"))


def collect(regions: list[str], days: int, session=None) -> dict:
    """Live collection (requires AWS). Missing telemetry stays unknown."""
    from aws_cost_scout.opensearch.collector import collect as collect_snapshot
    return collect_snapshot(session, regions, days)
