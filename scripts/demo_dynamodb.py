"""
Step-by-step demo of the DynamoDB pipeline, for presenting the project.

    python scripts/demo_dynamodb.py                 # mock data, runs straight through
    python scripts/demo_dynamodb.py --pause         # waits for Enter between steps
    python scripts/demo_dynamodb.py --live --profile gp --region us-east-1

Steps:
  1. Inventory        collectors/dynamodb.py  -> table, GSI and replica Resources
  2. Metric list      metric_specs()          -> consumed / provisioned capacity, throttles, stream reads
  3. Fetch            metrics/fetch.py        -> MetricSeries (replicas fetched in their own Region)
  4. Aggregate        metrics/aggregate.py    -> utilization per table / GSI / replica
  5. Rules            rules/dynamodb.py       -> D1..D8, each sees the table family (ctx)
  6. Findings detail  evidence, action, savings
  7. De-duplicate     engine/dedupe.py        -> one answer per resource, parent delete covers children
  Summary             DynamoDB total, incl. D9 reserved capacity
"""

from _demo_steps_dynamodb_documentdb import GiB, args_and_session, fmt, metric_list_and_fetch, \
    rules_findings_dedupe, step

from aws_cost_scout.collectors.dynamodb import DynamoDBCollector
from aws_cost_scout.rules.common import classify_env
from aws_cost_scout.rules.dynamodb import DYNAMODB_RULES, evaluate


def main():
    args, session = args_and_session("DynamoDB")
    mock = not args.live

    step(1, "Inventory", "dynamodb:ListTables + DescribeTable (+ tags, TTL, PITR, backups, auto scaling)", args.pause)
    c = DynamoDBCollector(session=session, use_mock=mock, region=args.region)
    resources = c.collect()
    for t in (r for r in resources if r.resource_type == "table"):
        cf = t.config
        cap = f"{cf['rcu']} RCU / {cf['wcu']} WCU" if cf["billing_mode"] == "PROVISIONED" else "on-demand"
        flags = [cf["table_class"].replace("STANDARD_INFREQUENT_ACCESS", "Standard-IA").title(),
                 f"PITR {cf['pitr_status'].lower()}", f"TTL {cf['ttl_status'].lower()}"]
        if cf.get("autoscaling"):
            flags.append("auto scaling")
        if cf.get("stream_enabled"):
            flags.append("stream")
        print(f"\n ■ {t.id:24}{cap:22}{cf['size_bytes'] / GiB:8.1f} GiB  env {classify_env(t):8} {', '.join(flags)}")
        for m in (r for r in resources if r.parent_arn == t.arn):
            extra = m.region if m.resource_type == "replica" else f"{m.config['rcu']} RCU / {m.config['wcu']} WCU"
            print(f"     └ {m.resource_type:8}{m.id:40}{extra}")
    for w in getattr(c, "warnings", []):
        print(f" ⚠ {w}")
    kinds = {k: sum(r.resource_type == k for r in resources) for k in ("table", "gsi", "replica")}
    print(f"\n → {kinds['table']} tables, {kinds['gsi']} GSIs, {kinds['replica']} replicas")

    series, aggs = metric_list_and_fetch(c, resources, session, mock, args.pause)

    step(4, "Aggregate", "consumed vs provisioned units, throttles (30 days)", args.pause)
    print(f" {'Resource':43}{'Read/s mean':>12}{'Write/s mean':>13}{'RCU prov':>10}{'WCU prov':>10}{'Throttles':>10}")
    for r in resources:
        a = aggs.get(r.arn, {})
        rate = lambda k: a[k].mean / 300 if a.get(k) and a[k].has_data else None
        prov = lambda k: a[k].mean if a.get(k) and a[k].has_data else None
        thr = sum((a[k].sum or 0) for k in ("ReadThrottleEvents:Sum", "WriteThrottleEvents:Sum") if a.get(k))
        print(f" {r.resource_type:8} {r.id:34}{fmt(rate('ConsumedReadCapacityUnits:Sum')):>12}"
              f"{fmt(rate('ConsumedWriteCapacityUnits:Sum')):>13}"
              f"{fmt(prov('ProvisionedReadCapacityUnits:Average'), 0):>10}"
              f"{fmt(prov('ProvisionedWriteCapacityUnits:Average'), 0):>10}{thr:10.0f}")

    rules_findings_dedupe("dynamodb", evaluate, DYNAMODB_RULES, resources, series, aggs, session, mock,
                          args.region, args.pause)


if __name__ == "__main__":
    main()
