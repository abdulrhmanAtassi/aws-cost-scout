# DynamoDB + DocumentDB module

Implements rules **D1–D9** (DynamoDB) and **C1–C6** (DocumentDB) from
*aws-cost-scout: Data Foundations and Rule Catalog*.

**No existing project file is modified.** Everything is in new files whose names say they
belong to DynamoDB / DocumentDB; installing is copying them in (none overwrites an existing file).

## New files

| Path | What it is |
|---|---|
| `aws_cost_scout/dynamodb_documentdb_models.py` | Re-exports `Resource` / `MetricSpec` / `MetricSeries` from `models.py` (see *models.py note*) and defines `ServiceScan` |
| `aws_cost_scout/collectors/dynamodb_documentdb_base.py` | `TimeSeriesCollector(BaseCollector)` — abstract; adds `collect_metrics()` (GetMetricData: 500-query batches, paging, per-Region clients; mock profiles in mock mode) and `scan()` |
| `aws_cost_scout/collectors/dynamodb.py` | `DynamoDBCollector(TimeSeriesCollector)` — tables, GSIs, global-table replicas; `scan_dynamodb()` |
| `aws_cost_scout/collectors/documentdb.py` | `DocumentDBCollector(TimeSeriesCollector)` — clusters, instances, snapshots, CloudTrail events; `scan_documentdb()` |
| `aws_cost_scout/pricing/` | `dynamodb_prices.py`, `documentdb_prices.py`, `dynamodb_documentdb_price_list.py` (Price List API reader) |
| `aws_cost_scout/analyzers/dynamodb_documentdb_common.py` | `RuleFinding` (subclass of `Finding`), windows, confidence, statistics, de-duplication |
| `aws_cost_scout/analyzers/dynamodb_analyzer.py` | D1–D9 (`BaseAnalyzer` subclass) |
| `aws_cost_scout/analyzers/documentdb_analyzer.py` | C1–C6 (`BaseAnalyzer` subclass) |
| `aws_cost_scout/analyzers/dynamodb_documentdb_engine.py` | `DynamoDBDocumentDBEngine(RecommendationEngine)` — registers the two analyzers (`include_rds=True` keeps the RDS ones too) |
| `aws_cost_scout/dynamodb_documentdb_cli.py` | Command line for these services; reuses `cli.py`'s report renderers |
| `aws_cost_scout/dynamodb_documentdb_verbose.py` | `--verbose` three-layer trace for these services |
| `tests/test_dynamodb_rules.py`, `tests/test_documentdb_rules.py` | One mock scenario per rule + controls |
| `tests/test_dynamodb_documentdb_infra.py` | Windows, dedupe, pricing, GetMetricData batching, engine, CLI, collector-inheritance rule |
| `tests/test_dynamodb_documentdb_live_stubbed.py` | Live collector paths against botocore `Stubber` (validates calls against real AWS API models) |
| `tests/mock_data/dynamodb_scan.json`, `docdb_scan.json` | Mock scans; regenerate with `tests/mock_data/make_dynamodb_documentdb_fixtures.py` |
| `iam/dynamodb_docdb_readonly_policy.json` | Least-privilege read-only policy for these two services |

## Running

```bash
python -m aws_cost_scout.dynamodb_documentdb_cli analyze --mock
python -m aws_cost_scout.dynamodb_documentdb_cli analyze --mock --verbose
python -m aws_cost_scout.dynamodb_documentdb_cli analyze --service dynamodb --json
python -m aws_cost_scout.dynamodb_documentdb_cli analyze --no-mock --profile prod --region eu-west-1
python -m aws_cost_scout.dynamodb_documentdb_cli summary --mock

pytest tests/test_dynamodb_rules.py tests/test_documentdb_rules.py \
       tests/test_dynamodb_documentdb_infra.py tests/test_dynamodb_documentdb_live_stubbed.py
```

`aws-cost-scout analyze` (the existing `cli.py`) is unchanged and still reports RDS only.

## Collector rule

`DynamoDBCollector` and `DocumentDBCollector` → `TimeSeriesCollector` → `collectors/base.py: BaseCollector`.
Both implement `collect() -> list[Resource]` and `metric_specs(res)`, read fixtures only through
`_load_mock()` and check credentials through `_require_session()`.
`test_all_collectors_inherit_base_collector` enforces this for every class in `collectors/`
(it skips `databases.py` / `cloudwatch.py`, which import `collectors.base_collector` — a module that
does not exist; `collectors/base.py` is the project's base collector).

## models.py note

`models.py` has `from __future__ import annotations` after other imports, which Python rejects
(`SyntaxError`), so `collectors/base.py` cannot be imported as-is. Without editing it,
`dynamodb_documentdb_models.py` loads it in memory with that line moved first and registers it as
`aws_cost_scout.models`. The file on disk is untouched; once the owner applies
`PROPOSED_models_fix.diff` (one line moved) the normal import succeeds and the fallback is never used.

## Joining the main `aws-cost-scout analyze` (optional, for the cli.py owner)

`PROPOSED_main_cli_integration.diff` (not applied) adds the two services to the main command:
one call to `run_scans(...)` and the engine swapped for `DynamoDBDocumentDBEngine(include_rds=True)`.
Tested: with it applied the main command reports RDS + DynamoDB + DocumentDB and all tests pass.

## Mock data

`orders`, `user-sessions` and `product-catalog` in `dynamodb_scan.json` mirror the team's
`dynamodb_tables.json` (same capacity, items, GSI, tags) with consumption at the levels in
`cloudwatch_metrics.json`; a test keeps them in sync. The other tables each exercise one rule.
The rules need 14–30 days of 5-minute data, which the 7 daily points in `cloudwatch_metrics.json`
cannot provide, so metrics come from compact profiles instead of literal datapoints.

## Known limits

* **Prices**: static defaults are us-east-1 (DocDB `db.r5.large` and the DynamoDB rates come from the catalog;
  other DocDB instance rates are approximate). Live Price List parsing is tested against stubbed responses,
  not real ones — check `pricing_basis` on findings after the first live run.
* DocumentDB **serverless** and **elastic** clusters are skipped (DCU pricing not modelled).
* DynamoDB **reserved capacity** has no public describe API: D9 uses Cost Explorer when available and
  otherwise says existing reservations were not netted out. Legacy (2017) global tables are not handled.
* CloudTrail lookups are per resource (≈ 2 TPS); pass `use_cloudtrail=False` for very large fleets.
* Python: these files run on 3.9+; the existing `config.py` / `idle_detector.py` need 3.10+.
