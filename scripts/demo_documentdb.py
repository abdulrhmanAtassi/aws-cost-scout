"""
Step-by-step demo of the DocumentDB pipeline, for presenting the project.

    python scripts/demo_documentdb.py                 # mock data, runs straight through
    python scripts/demo_documentdb.py --pause         # waits for Enter between steps
    python scripts/demo_documentdb.py --live --profile gp --region us-east-1

Steps:
  1. Inventory        collectors/documentdb.py -> cluster Resources + member instance Resources
  2. Metric list      metric_specs()           -> cluster (volume, I/O, backup) + instance metrics
  3. Fetch            metrics/fetch.py         -> MetricSeries
  4. Aggregate        metrics/aggregate.py     -> MetricAggregate per cluster and per member
  5. Rules            rules/documentdb.py      -> C1..C6, each sees the whole cluster (ctx)
  6. Findings detail  evidence, action, savings
  7. De-duplicate     engine/dedupe.py         -> one answer per resource, cluster delete covers members
  Summary             DocumentDB total, incl. C6 Database Savings Plans
"""

from _demo_steps_dynamodb_documentdb import GiB, args_and_session, fmt, metric_list_and_fetch, \
    rules_findings_dedupe, step

from aws_cost_scout.collectors.documentdb import DocumentDBCollector
from aws_cost_scout.rules.common import classify_env
from aws_cost_scout.rules.documentdb import DOCUMENTDB_RULES, evaluate


def main():
    args, session = args_and_session("DocumentDB")
    mock = not args.live

    step(1, "Inventory", "docdb:DescribeDBClusters + DescribeDBInstances (+ snapshots, global clusters, CloudTrail)",
         args.pause)
    c = DocumentDBCollector(session=session, use_mock=mock, region=args.region)
    resources = c.collect()
    clusters = [r for r in resources if r.resource_type == "cluster"]
    for cl in clusters:
        cf = cl.config
        print(f"\n ■ {cl.id:24}DocumentDB {cf['engine_version']:8} storage {cf['storage_type']:9} status {cl.status:10}"
              f"env {classify_env(cl):8} retention {cf['backup_retention_days']} d, "
              f"{len(cf['manual_snapshots'])} manual snapshot(s)")
        for m in (r for r in resources if r.parent_arn == cl.arn):
            role = "writer" if m.config.get("writer") else f"reader (tier {m.config.get('promotion_tier')})"
            print(f"     └ {m.id:24}{m.config['instance_class']:18}{role}")
    for w in c.warnings:
        print(f" ⚠ {w}")
    print(f"\n → {len(clusters)} clusters, {len(resources) - len(clusters)} member instances")

    series, aggs = metric_list_and_fetch(c, resources, session, mock, args.pause)

    step(4, "Aggregate", "clusters and members side by side", args.pause)
    print(f" {'Cluster':24}{'Volume GiB':>11}{'I/O M (30 d)':>14}{'Backup billed GiB':>19}")
    for cl in clusters:
        a = aggs.get(cl.arn, {})
        vol, bk = a.get("VolumeBytesUsed:Maximum"), a.get("TotalBackupStorageBilled:Maximum")
        io = sum((a[k].sum or 0) for k in ("VolumeReadIOPs:Sum", "VolumeWriteIOPs:Sum") if a.get(k)) / 1e6
        print(f" {cl.id:24}{fmt(vol.max / GiB if vol and vol.has_data else None):>11}{io:14.1f}"
              f"{fmt(bk.max / GiB if bk and bk.has_data else None):>19}")
    print(f"\n {'Member':24}{'Conn max':>9}{'CPU p99 %':>11}{'Cache hit p1':>13}{'Freeable min GiB':>18}")
    for r in resources:
        if r.resource_type != "instance":
            continue
        a = aggs.get(r.arn, {})
        cn, cp = a.get("DatabaseConnections:Maximum"), a.get("CPUUtilization:Maximum")
        ch, fr = a.get("BufferCacheHitRatio:Minimum"), a.get("FreeableMemory:Minimum")
        ok = lambda x: x is not None and x.has_data
        print(f" {r.id:24}{fmt(cn.max if ok(cn) else None, 0):>9}{fmt(cp.p99 if ok(cp) else None):>11}"
              f"{fmt(ch.p1 if ok(ch) else None):>13}{fmt(fr.min / GiB if ok(fr) else None):>18}")

    rules_findings_dedupe("documentdb", evaluate, DOCUMENTDB_RULES, resources, series, aggs, session, mock,
                          args.region, args.pause)


if __name__ == "__main__":
    main()
