"""
Step-by-step demo of the OpenSearch pipeline, for presenting the project.

    python scripts/demo_opensearch.py                 # mock data, runs straight through
    python scripts/demo_opensearch.py --pause         # waits for Enter between steps
    python scripts/demo_opensearch.py --live --profile gp --region us-east-1

Steps:
  1. Inventory        collectors/opensearch.py -> domain, Serverless collection and OCU-pool Resources
  2. Metric list      metric_specs()           -> AWS/ES domain metrics, AWS/AOSS collection and OCU metrics
  3. Fetch            metrics/fetch.py         -> MetricSeries
  4. Aggregate        metrics/aggregate.py     -> MetricAggregate per resource
  5. Rules            rules/opensearch.py      -> O1..O7
  6. Findings detail  evidence, action, savings
  7. De-duplicate     engine/dedupe.py         -> one answer per resource
  Summary             OpenSearch total, incl. O8 Reserved Instances
"""

from _demo_steps_dynamodb_documentdb import args_and_session, fmt, metric_list_and_fetch, rules_findings_dedupe, step

from aws_cost_scout.collectors.opensearch import OpenSearchCollector
from aws_cost_scout.rules.common import classify_env
from aws_cost_scout.rules.opensearch import OPENSEARCH_RULES, evaluate


def main():
    args, session = args_and_session("OpenSearch")
    mock = not args.live

    step(1, "Inventory", "es:ListDomainNames + DescribeDomains (+ tags); aoss:ListCollections + BatchGetCollection",
         args.pause)
    c = OpenSearchCollector(session=session, use_mock=mock, region=args.region)
    resources = c.collect()
    for r in resources:
        cf = r.config
        if r.resource_type == "domain":
            masters = f" + {cf['master_count']} x {cf['master_type']} masters" if cf["dedicated_master"] else ""
            print(f" ■ {r.id:18}{cf['engine_version']:20}{cf['instance_count']} x {cf['instance_type']}{masters}"
                  f"  · {cf['instance_count']} x {cf['volume_size_gb']:g} GiB {cf['volume_type']}"
                  f"  · env {classify_env(r)}")
        elif r.resource_type == "collection":
            print(f" ◆ {r.id:18}Serverless {cf['collection_type']:14}standby {'on' if cf['standby_replicas'] else 'off'}"
                  f"  · env {classify_env(r)}")
        else:
            print(f" ◇ {r.id:18}OCU pool: minimum {cf['min_indexing_ocu']:g} indexing + {cf['min_search_ocu']:g} search "
                  f"(AWS default {cf['default_min_ocu']})")
    for w in c.warnings:
        print(f" ⚠ {w}")

    series, aggs = metric_list_and_fetch(c, resources, session, mock, args.pause)

    step(4, "Aggregate", "what the rules read, per domain", args.pause)
    print(f" {'Domain':20}{'Searches':>12}{'CPU p99 %':>11}{'JVM p99 %':>11}{'Used GiB':>10}{'Allocated':>11}")
    for r in resources:
        if r.resource_type != "domain":
            continue
        a = aggs.get(r.arn, {})
        ok = lambda k: a.get(k) is not None and a[k].has_data
        used = a["ClusterUsedSpace:Maximum"].max / 1024 if ok("ClusterUsedSpace:Maximum") else None
        print(f" {r.id:20}{fmt(a['SearchRate:Sum'].sum if ok('SearchRate:Sum') else None, 0):>12}"
              f"{fmt(a['CPUUtilization:Maximum'].p99 if ok('CPUUtilization:Maximum') else None):>11}"
              f"{fmt(a['JVMMemoryPressure:Maximum'].p99 if ok('JVMMemoryPressure:Maximum') else None):>11}"
              f"{fmt(used, 0):>10}{r.config['instance_count'] * r.config['volume_size_gb']:>11,.0f}")

    rules_findings_dedupe("opensearch", evaluate, OPENSEARCH_RULES, resources, series, aggs, session, mock,
                          args.region, args.pause)


if __name__ == "__main__":
    main()
