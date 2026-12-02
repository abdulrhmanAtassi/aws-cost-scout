"""
analyzers/dynamodb_documentdb_engine.py
---------------------------------------
``DynamoDBDocumentDBEngine`` — the project's ``RecommendationEngine`` with the
DynamoDB and DocumentDB analyzers registered.  It reuses the engine's ``run()``
unchanged (sorting, counts, ``RecommendationReport``), so the output is the same
report type the CLI already prints.

    engine = DynamoDBDocumentDBEngine()                    # DynamoDB + DocumentDB only
    engine = DynamoDBDocumentDBEngine(include_rds=True)    # + the existing RDS analyzers
    report = engine.run(db_data, metrics)

The analyzers read ``db_data["dynamodb_scan"]`` / ``db_data["docdb_scan"]``
(``ServiceScan`` objects from ``scan_dynamodb()`` / ``scan_documentdb()``) and
ignore everything else, so ``include_rds=True`` is safe with the existing
``db_data`` / ``metrics`` dicts.
"""

from __future__ import annotations

from aws_cost_scout.analyzers.documentdb_analyzer import DocumentDBAnalyzer, DocumentDBRuleConfig
from aws_cost_scout.analyzers.dynamodb_analyzer import DynamoDBAnalyzer, DynamoDBRuleConfig
from aws_cost_scout.analyzers.recommendations import RecommendationEngine


class DynamoDBDocumentDBEngine(RecommendationEngine):
    def __init__(
        self,
        include_rds: bool = False,
        dynamodb_config: DynamoDBRuleConfig | None = None,
        documentdb_config: DocumentDBRuleConfig | None = None,
    ) -> None:
        super().__init__()
        ours = [DynamoDBAnalyzer(dynamodb_config), DocumentDBAnalyzer(documentdb_config)]
        # RecommendationEngine keeps its analyzer list in _analyzers and run() iterates it.
        self._analyzers = (list(self._analyzers) + ours) if include_rds else ours

    @property
    def analyzers(self) -> list:
        """Registered analyzers (read-only view, used by the verbose trace)."""
        return list(self._analyzers)
