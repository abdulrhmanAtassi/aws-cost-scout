"""
integration/
------------
Glue between the three graduation-project contributions and the canonical
``aws_cost_scout`` pipeline.

===========  ==========================================================
Contributor  What lives here
===========  ==========================================================
Atassi       canonical core: ``models``, ``collectors``, ``metrics``,
             ``engine``, ``rules``, ``report`` (unchanged behaviour).
Yaman        ``analyzers`` + DynamoDB/DocumentDB collectors, pricing and
             standalone CLI. ``integration.dynamo_docdb`` runs his analyzers
             (``include_rds=False``) and converts ``RuleFinding`` objects into
             canonical ``ResourceResult`` entries while preserving his
             root/child de-duplication.
Omar         ``opensearch`` collector + O1-O8 rules. ``integration.opensearch``
             converts review-only findings into canonical findings whose
             savings stay ``None``.
===========  ==========================================================

Nothing in this package changes an existing service's behaviour; the runner
only calls it for the services that were explicitly requested.
"""

from aws_cost_scout.integration import dynamo_docdb, evidence, opensearch

__all__ = ["dynamo_docdb", "evidence", "opensearch"]
