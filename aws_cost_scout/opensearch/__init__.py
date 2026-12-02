"""
aws_cost_scout.opensearch
------------------------
OpenSearch contribution (Omar): read-only inventory + CloudWatch collection and
the conservative O1-O8 review rules.

Public interface used by the integration layer:

    collect(session, regions, days=28) -> snapshot dict
    evaluate(snapshot, options=None)   -> {"findings": [...], "diagnostics": [...]}

Missing telemetry stays unknown (never zero) and every finding is a review
prompt: savings are intentionally ``None``.
"""

from aws_cost_scout.opensearch.collector import collect
from aws_cost_scout.opensearch.rules import evaluate

__all__ = ["collect", "evaluate"]
