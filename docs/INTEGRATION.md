# Merged application — contributions, commands, limitations

This document describes how the three graduation-project contributions were
combined into one runnable CLI and one report, and what is still limited.

* Branch: `integrate/all-contributions` (local; not pushed)
* Base: `feature/atassi/data-models` `2a026ee` (canonical core)
* Merged: `feature/yaman` `c5355ed`
* Imported: Omar's local OpenSearch contribution (`Desktop\aws-cost-scout`)

```
* 7beb94e build: core-only deps, extras, packaging-aware mock data
* 40c19dd feat(integration): one report and one CLI for all five services
* f2f735f fix(cli): shared _emit_json/_emit_rich; import Omar's OpenSearch modules
* afe9601 merge: Yaman's DynamoDB/DocumentDB subsystem onto the Atassi core
```

## 1. Division of responsibility

| Contribution | Kept as | Notes |
|---|---|---|
| **Atassi** | canonical core: `models`, `collectors` (RDS/Aurora), `metrics`, `engine`, `rules`, `pricing`, `report`, `snapshot`, `cli` | The pipeline (`run()`), de-duplication and JSON report stay authoritative. |
| **Yaman** | `analyzers/` (DynamoDB D1–D9, DocumentDB C1–C6), `collectors/dynamodb.py`, `collectors/documentdb.py`, `pricing/dynamodb_prices.py`, `pricing/documentdb_prices.py`, `pricing/dynamodb_documentdb_price_list.py`, `dynamodb_documentdb_*.py`, `verbose_log.py`, his tests and fixtures | Runs through `integration/dynamo_docdb.py` with `include_rds=False`. |
| **Omar** | `opensearch/collector.py`, `opensearch/rules.py` (O1–O8), `opensearch/cli.py`, `examples/opensearch/`, `docs/opensearch-*-catalog.md` | Review-only findings; savings intentionally `null`. |

### Conflict resolution (merge commit `afe9601`)

| Path | Decision | Why |
|---|---|---|
| `aws_cost_scout/models.py` | **Atassi** | Canonical `Resource`/`Finding`/`MetricSeries`; Yaman's shim is unnecessary now. |
| `aws_cost_scout/cli.py` | **Atassi** | Extended with Yaman's rendering helpers and Omar's subcommands instead of replacing. |
| `aws_cost_scout/collectors/dynamodb.py` | **Yaman** | Returns `Resource.resource_type`; Atassi's older copy omitted it. |
| `tests/mock_data/cloudwatch_metrics.json`, `rds_instances.json` | **Atassi** | Generated/curated fixtures for the canonical tests; Yaman's own fixtures kept alongside. |
| `collectors/cloudwatch.py`, `collectors/databases.py`, `tests/test_collectors.py`, `tests/test_analyzers.py` | **dropped** | They target the removed legacy collector API. |
| `PROPOSED_*.diff` | **not applied** | Superseded by the real integration. |

## 2. Commands

One entry point: `aws-cost-scout` (`aws_cost_scout.cli:cli`).

```bash
# every service on bundled mock data, one combined report
aws-cost-scout scan --mock --service all -o report.json

# per service
aws-cost-scout scan --mock --service rds
aws-cost-scout scan --mock --service dynamodb --service documentdb
aws-cost-scout scan --mock --service opensearch

# richer output
aws-cost-scout scan --mock --service all --details      # evidence per finding
aws-cost-scout scan --mock --service all --json         # JSON to stdout

# offline demo (same as scan --mock --service all, writes demo-report.json)
aws-cost-scout demo

# OpenSearch contribution, offline analysis / live read-only collection
aws-cost-scout opensearch analyze examples/opensearch/example-snapshot.json -o os.json
aws-cost-scout opensearch collect --regions us-east-1 --days 35 -o snapshot.json

# Yaman's dedicated DynamoDB/DocumentDB command is still available
python -m aws_cost_scout.dynamodb_documentdb_cli analyze --mock --json
python -m aws_cost_scout.dynamodb_documentdb_cli summary --mock

aws-cost-scout rules        # RDS/Aurora catalogs
aws-cost-scout version
```

`--service` accepts `rds`, `aurora`, `dynamodb`, `documentdb`, `opensearch`,
`all`. Unknown names fail fast with the implemented list.

## 3. Report contract

`report/json_out.build_report` produces one document for every service:

```jsonc
{
  "schema_version": "1.0",
  "tool": {"name": "aws-cost-scout", "version": "0.2.0"},
  "mode": "mock", "region": "us-east-1",
  "services": ["rds", "aurora", "dynamodb", "documentdb", "opensearch"],
  "pricing_basis": "... (per service, joined)",
  "summary": {
    "resources_scanned": 65, "metric_series": 607,
    "kept": 52, "alternatives": 6, "performance": 3, "review": 2, "not_evaluated": 28,
    "sum_of_all_findings_monthly": 12350.34,
    "estimated_monthly_savings": 11305.81, "estimated_yearly_savings": 135669.72
  },
  "commitments": { ... },
  "resources": [
    {
      "arn": "...", "id": "...", "service": "dynamodb", "resource_type": "dynamodb:table",
      "estimated_monthly_savings": 12.0,
      "recommendations": [ { "rule_id": "D1", "kind": "saving", "...": "..." } ],
      "alternatives":     [ { "not_counted_because": "same capacity cost as D3: savings are not additive" } ],
      "performance_findings": [ { "kind": "performance" } ],
      "review_findings":      [ { "kind": "review", "estimated_monthly_savings": null } ],
      "not_evaluated":        [ { "rule_id": "D6", "reason": "..." } ]
    }
  ]
}
```

Finding kinds:

| `kind` | Meaning | Counted in savings |
|---|---|---|
| `saving` | has a monetary estimate | yes (after de-duplication) |
| `warning` | upcoming charge (e.g. Extended Support) | no |
| `performance` | defect with no saving (e.g. CPU credit exhaustion) | no |
| `review` | OpenSearch O1–O8 review prompt | **never** (`savings` is `null`) |

Every finding carries `evidence: [{signal, observed, limit}]`, `provenance`,
`pricing_basis`, `constraints` and `suppressed_alternatives`.

## 4. What was validated

```
python -m pytest tests -q      ->  157 passed
  Atassi suite + Yaman suite + 27 integration tests
```

Integration tests (`tests/test_integration_services.py`) cover:

* service routing — each `--service` returns only its own resources
* `combined run == sum of per-service runs` (no double counting)
* DynamoDB/DocumentDB `resource_type` present; evidence always `(observed, limit)`
* Yaman's suppressed alternatives preserved as text, never counted again
* inconclusive rules surface as `not_evaluated`
* OpenSearch findings are `review` + `null` savings; 12 diagnostics kept once
* report contract: `null` savings excluded from totals; `review` count correct
* CLI: `scan --mock --service all --json`, `opensearch analyze` offline

Cross-checked against Atassi's untouched commit (`2a026ee`) on the same generated
fixture: RDS mock results are identical (14 resources, `$2030.67`).

The demo numbers above come from `aws-cost-scout demo` with the fixture generated
by the test run of 2026-12-02 (`COST_SCOUT_TODAY=2026-12-02`). Regenerating
`metric_series.json` changes them slightly; the structure and counts do not.

## 5. Known limitations

1. **OpenSearch claims no money.** O1–O8 are review prompts; `savings` stays
   `null` and is excluded from every total. O7 needs a 30-day window, so
   `opensearch collect` defaults to `--days 35`; `scan --mock` uses the bundled
   example snapshot.
2. **Mock fixtures are large and generated.** `tests/mock_data/metric_series.json`
   (~98 MB) is produced by `python scripts/make_mock_metrics.py`, is gitignored,
   and is not shipped in the wheel. Resolution order is
   `$COST_SCOUT_MOCK_DIR` → `aws_cost_scout/data/mock` → `<checkout>/tests/mock_data`.
   **Running the test suite regenerates that fixture**, which changes mock
   savings numbers between runs; pin `COST_SCOUT_TODAY=2026-12-02` to reproduce.
3. **DocumentDB resources are tagged `docdb`** (Yaman's `ServiceScan.service`);
   `documentdb` is only the CLI service name.
4. **Evidence limits can be `null`.** Yaman's free-form evidence is normalised to
   `(observed, limit)`; when his finding has no threshold the limit is `None`
   rather than an invented number.
5. **No web UI.** All three contributions are CLI tools; the merge exposes them
   through one CLI, not a service.
6. **Optional extras are unused by current code.** `[pdf]`, `[ai]` exist for the
   planned report/AI layers; nothing imports them yet.
7. **Nothing was pushed.** The branch, merge and commits are local. `main` and
   `origin/main` are untouched, and the original
   `C:\Users\omarm\Desktop\aws-cost-scout` project was not modified.
8. **Live mode was not exercised** against AWS (no credentials needed for this
   integration); only mock/offline paths were run.
