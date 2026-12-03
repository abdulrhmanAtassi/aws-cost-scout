# DynamoDB and DocumentDB (D1–D9, C1–C6)

DynamoDB and DocumentDB run inside the same pipeline as RDS and Aurora:

    collectors -> metric specs -> fetch -> aggregate -> rules -> de-duplicate -> commitments -> JSON report

The rules, thresholds and windows come from *aws-cost-scout Data Foundations and Rule Catalog*, sections 9 (DynamoDB) and 11 (DocumentDB).

## Run it

```bash
pip install -e .
python scripts/make_mock_metrics_dynamodb_documentdb.py     # mock CloudWatch data (window ends now)
aws-cost-scout scan --mock --service dynamodb --service documentdb --details
aws-cost-scout scan --mock --service rds --service aurora --service dynamodb --service documentdb -o report.json
aws-cost-scout rules --service dynamodb
python scripts/demo_dynamodb.py --pause                     # step-by-step, like demo_aurora.py
python scripts/demo_documentdb.py --pause
pytest                                                      # everything; the new tests end in _dynamodb_documentdb / _dynamodb / _documentdb
```

For a live scan, use `--profile <name> --region <region>`. The read-only permissions are in `iam/dynamodb_documentdb_readonly_policy.json`.

## Files

| File | What it does |
|---|---|
| `collectors/dynamodb.py` | `DynamoDBCollector(BaseCollector)`. Collects tables, GSIs (`parent_arn` = table) and global-table replicas (Region = the replica's Region). Adds tags, TTL, PITR, on-demand backups and auto scaling. Builds the metric list: consumed and provisioned capacity, throttles, stream reads, and hourly provisioned minima over 60 days for D9. |
| `collectors/documentdb.py` | `DocumentDBCollector(BaseCollector)`. Collects clusters and member instances (`parent_arn` = cluster), manual snapshots, global-cluster secondaries, and CloudTrail modify/stop/start events. Builds the cluster and instance metric lists. |
| `pricing/dynamodb_prices.py`, `pricing/documentdb_prices.py`, `pricing/products.py` | Price List API (24 h cache). Falls back to the catalog's us-east-1 static rates; `basis` says which source was used. |
| `rules/windows.py` | Per-rule windows (14 d, 28 d, 60 d), shortened to the last configuration change or to the resource's age (doc 4.1, 5.2). Re-summarizes the raw series with the shared `aggregate.summarize()`. |
| `rules/dynamodb.py`, `rules/documentdb.py` | D1–D8 and C1–C6 in the same style as `rules/aurora.py`: `rule(resource, agg, prices, ctx)` returns a `Finding`, `InsufficientData` or `None`. Each module has a catalog for `aws-cost-scout rules`. |
| `engine/commitments_dynamodb_documentdb.py` | Runs last, account-wide: D9 regional reserved capacity (Cost Explorer first in live mode) and the C6 Database Savings Plans part. |
| `tests/mock_data/*dynamodb*`, `*documentdb*`, `generate_fixtures_dynamodb_documentdb.py` | Mock inventories, one scenario per rule. |
| `scripts/make_mock_metrics_dynamodb_documentdb.py` | Writes `tests/mock_data/metric_series_dynamodb_documentdb.json` (gitignored). |

## Changes to shared files (additive; RDS and Aurora results are unchanged)

| File | Change |
|---|---|
| `engine/runner.py` | `SERVICES` gets `dynamodb` and `documentdb`. New `SERVICE_PRICES` registry: each service can bring its own price loader. `ctx["series"]` passes the raw series to the rules. `ctx["members"]` now also includes GSIs and replicas. `fold_children` runs for these two services. The D9/C6 commitment step runs after R12/A8. The run's pricing basis lists every source used. |
| `engine/dedupe.py` | Adds `D1 D2 D7 C1 C3` to `DELETE_RULES` and adds component entries for D3–D9 and C2–C6. New `fold_children()`: a parent delete (D1 table, C1 cluster) supersedes its children's findings, and D4 supersedes GSI capacity findings. |
| `engine/commitments.py` | R12/A8 only consider `rds` and `aurora` instances. DocumentDB has no RIs; its commitment is C6. |
| `metrics/fetch.py` | Live mode creates one CloudWatch client per Region, because replicas live in another Region. Mock mode also reads `metric_series_*.json`. |
| `report/json_out.py` | New action types: Change capacity mode, Change table class, Enable TTL, Disable stream. C1 stop/delete, C2 Rightsize. Commitment summary gains `dynamodb_documentdb`. |
| `cli.py` | `rules --service dynamodb|documentdb` and help text. |
| `.gitignore` | `tests/mock_data/metric_series_*.json`. |

## Decisions worth knowing

* **Missing counters count as 0 for DynamoDB** (doc 5.1): CloudWatch publishes nothing when a table is idle. D1 lowers its confidence when consumed-capacity coverage is below 90% and says so in the finding.
* **No-saving findings** do not count toward the total. These are D7 streams (billed only when read) and the D8 TTL hint. They show up as warnings.
* **Commitments wait for open changes.** D9 excludes tables with a kept D1/D2/D3/D4/D6. C6 Savings Plans skip instances whose class or cluster storage type is about to change (C2/C4/C6), the same way R12 treats A5.
* **Graviton (C2/C6)**: candidates are r6g (DocumentDB 4.0+) and r8g (5.0+). r8g has no static price, so it is used only when the Price List returns one.
* **Database Savings Plans figure**: C6 uses the catalog's 35%. AWS currently publishes "up to 35%" for serverless and "up to 20%" for provisioned instances. Findings are marked LOW confidence, and their constraint says to check the real rate.
