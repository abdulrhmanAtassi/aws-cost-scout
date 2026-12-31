"""
Step-by-step demo of the Aurora pipeline, for presenting the project.

    python scripts/demo_aurora.py                 # mock data, runs straight through
    python scripts/demo_aurora.py --pause         # waits for Enter between steps
    python scripts/demo_aurora.py --live --profile gp --region us-east-1

Steps:
  1. Inventory        collectors/aurora.py   -> cluster Resources + member instance Resources
  2. Metric list      metric_specs()         -> cluster metrics (volume, I/O, backup) + instance metrics
  3. Fetch            metrics/fetch.py       -> MetricSeries
  4. Aggregate        metrics/aggregate.py   -> MetricAggregate per cluster and per member
  5. Rules            rules/aurora.py        -> A1..A8, each sees the whole cluster (ctx)
  6. Findings detail  evidence, action, savings
  7. De-duplicate     engine/dedupe.py       -> one answer per resource
  Summary             Aurora total + RDS + Aurora total
"""

import argparse
from collections import Counter

from aws_cost_scout.collectors.aurora import AuroraCollector
from aws_cost_scout.metrics.fetch import fetch
from aws_cost_scout.metrics.aggregate import aggregate_all
from aws_cost_scout.models import Finding, InsufficientData
from aws_cost_scout.rules.common import classify_env, observed_days
from aws_cost_scout.rules.aurora import evaluate, AURORA_RULES
from aws_cost_scout.engine.dedupe import dedupe_all, total_savings
from aws_cost_scout.engine.runner import pick_prices, run

LINE = "─" * 100
GiB = 1024 ** 3


def step(n, title, what, pause):
    if pause:
        input("\n[Enter] for the next step… ")
    print(f"\n{LINE}\n STEP {n} · {title}\n {what}\n{LINE}")


def fmt(v, nd=1):
    return "—" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="call AWS instead of mock data")
    ap.add_argument("--profile", default="gp")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--pause", action="store_true", help="wait for Enter between steps")
    args = ap.parse_args()

    session = None
    if args.live:
        import boto3
        session = boto3.Session(profile_name=args.profile, region_name=args.region)
    mock = not args.live
    print(f"\naws-cost-scout · Aurora pipeline demo · mode: {'LIVE (' + args.profile + ', ' + args.region + ')' if args.live else 'MOCK'}")

    # ------------------------------------------------------------------
    step(1, "Inventory", "rds:DescribeDBClusters + DescribeDBInstances → a cluster Resource and one Resource per member", args.pause)
    c = AuroraCollector(session=session, use_mock=mock, region=args.region)
    everything = c.collect()
    resources = [r for r in everything if r.resource_type in ("cluster", "instance")]
    snapshots = [r for r in everything if r.resource_type == "cluster-snapshot"]
    clusters = [r for r in resources if r.resource_type == "cluster"]
    members = {}
    for r in resources:
        if r.parent_arn:
            members.setdefault(r.parent_arn, []).append(r)
    for cl in clusters:
        cf = cl.config
        extra = []
        if cf.get("serverless_min_acu") is not None:
            extra.append(f"ACU {cf['serverless_min_acu']}–{cf['serverless_max_acu']}")
        if cf.get("backtrack_window_s"):
            extra.append(f"backtrack {cf['backtrack_window_s'] // 3600} h")
        extra.append(f"retention {cf.get('backup_retention_days')} d")
        print(f"\n ■ {cl.id}  ·  {cf['engine']} {cf['engine_version']}  ·  storage {cf.get('storage_type')}  ·  env {classify_env(cl)}  ·  {', '.join(extra)}")
        for m in members.get(cl.arn, []):
            mc = m.config
            role = "writer" if mc.get("writer") else f"reader (tier {mc.get('promotion_tier')})"
            print(f"     └ {m.id:24}{mc['instance_class']:18}{role}")
    print("\n Manual cluster snapshots (rds:DescribeDBClusterSnapshots):")
    for r in snapshots:
        cf = r.config
        print(f"   {r.id:36}{str(cf['allocated_storage_gb']) + ' GiB':10} taken {r.created_at.date()}   "
              f"source {cf['source_cluster']} ({'exists' if cf['source_exists'] else 'deleted'})")
    print(f"\n → {len(clusters)} clusters, {len(resources) - len(clusters)} member instances, {len(snapshots)} snapshots")

    # ------------------------------------------------------------------
    step(2, "Metric shopping list", "cluster metrics (volume, I/O, backup) + instance metrics (CPU, memory, cache, ACU…)", args.pause)
    requests = [(r.arn, s) for r in resources for s in c.metric_specs(r)]
    for r in resources:
        specs = c.metric_specs(r)
        print(f" {r.resource_type:8} {r.id:24}{len(specs):3} metrics   e.g. {', '.join(s.metric for s in specs[:4])}")
    print(f"\n → {len(requests)} metric requests in total")

    # ------------------------------------------------------------------
    step(3, "Fetch", "CloudWatch GetMetricData → MetricSeries; missing data stays missing, never 0", args.pause)
    series = fetch(requests, session=session, use_mock=mock)
    print(f" {'Resource':33}{'Series':>7}{'Points':>9}{'Avg coverage':>14}")
    for r in resources:
        mine = [s for s in series if s.arn == r.arn]
        cov = sum(s.coverage for s in mine) / len(mine) if mine else 0
        print(f" {r.resource_type:8} {r.id:24}{len(mine):7}{sum(len(s.points) for s in mine):9}{cov:13.0%}")
    print(f"\n → {len(series)} series, {sum(len(s.points) for s in series):,} data points")

    # ------------------------------------------------------------------
    step(4, "Aggregate", "one summary per metric; clusters and members side by side", args.pause)
    aggs = aggregate_all(series)
    print(f" {'Cluster':24}{'Volume GiB':>11}{'I/O M/month':>13}{'Backup billed GiB':>19}")
    for cl in clusters:
        a = aggs.get(cl.arn, {})
        vol, rd, wr = a.get("VolumeBytesUsed:Maximum"), a.get("VolumeReadIOPs:Sum"), a.get("VolumeWriteIOPs:Sum")
        bk = a.get("TotalBackupStorageBilled:Maximum")
        io = None
        if rd and wr and rd.has_data and wr.has_data:
            io = (rd.sum + wr.sum) / max(observed_days(rd), 1) * 30.4 / 1e6
        print(f" {cl.id:24}{fmt(vol.max / GiB if vol and vol.has_data else None):>11}{fmt(io):>13}"
              f"{fmt(bk.max / GiB if bk and bk.has_data else None):>19}")
    print(f"\n {'Member':24}{'Conn max':>9}{'No-conn %':>10}{'CPU p99 %':>11}{'Cache hit p1':>13}{'ACU max':>9}{'Days':>7}")
    for r in resources:
        if r.resource_type != "instance":
            continue
        a = aggs.get(r.arn, {})
        cn, cp = a.get("DatabaseConnections:Maximum"), a.get("CPUUtilization:Maximum")
        ch, acu = a.get("BufferCacheHitRatio:Minimum"), a.get("ServerlessDatabaseCapacity:Maximum")
        print(f" {r.id:24}{fmt(cn.max if cn else None, 0):>9}{fmt((cn.zero_share or 0) * 100 if cn else None, 0):>10}"
              f"{fmt(cp.p99 if cp else None):>11}{fmt(ch.p1 if ch and ch.has_data else None):>13}"
              f"{fmt(acu.max if acu and acu.has_data else None):>9}{(observed_days(cp) if cp else 0):7.1f}")

    # ------------------------------------------------------------------
    prices = pick_prices(session, mock, args.region)
    names = ", ".join(f.__name__.split("_")[0].upper() for f in AURORA_RULES)
    step(5, "Rules", f"each rule sees the resource AND its cluster (ctx)   ·   rules: {names}\n pricing: {prices.basis}", args.pause)
    ctx = {"by_arn": {r.arn: r for r in resources}, "aggs": aggs, "members": members}
    results = {r.arn: evaluate(r, aggs.get(r.arn, {}), prices, ctx) for r in resources + snapshots}
    for r in resources + snapshots:
        out = results[r.arn]
        if not out:
            print(f" {r.resource_type:8} {r.id:24} OK — no waste found")
        for x in out:
            if isinstance(x, Finding):
                print(f" {r.resource_type:8} {r.id:24} {x.rule_id:3} {x.title:50} sev {x.severity:6} conf {x.confidence:6} "
                      + (f"${x.savings_monthly:.2f}/mo" if x.savings_monthly is not None else "performance fix"))
            else:
                print(f" {r.resource_type:8} {r.id:24} {x.rule_id:3} not evaluated: {x.reason}")

    # ------------------------------------------------------------------
    step(6, "Findings in detail", "evidence (observed vs limit), action, savings, constraints", args.pause)
    findings = [x for out in results.values() for x in out if isinstance(x, Finding)]
    for f in findings:
        print(f"\n ▶ {f.rule_id} · {f.title} · {f.resource_id}")
        print(f"   severity {f.severity} · confidence {f.confidence} · window {f.window_days} d")
        for k, (v, lim) in f.evidence.items():
            print(f"   {k:31}{str(v):60}{lim}")
        print(f"   Action : {f.action}")
        print("   Savings: " + (f"${f.savings_monthly:.2f}/month" if f.savings_monthly is not None else "none: performance fix"))
        for cst in f.constraints:
            print(f"   ⚠ {cst}")

    # ------------------------------------------------------------------
    step(7, "De-duplicate", "delete beats everything; then one instance, one storage and one backup change per resource", args.pause)
    deduped = dedupe_all(resources + snapshots, results)
    for rr in deduped:
        line = f" {rr.resource.resource_type:8} {rr.resource.id:24}"
        if not (rr.kept or rr.performance or rr.alternatives):
            print(line + "OK")
            continue
        kept = ", ".join(f"{f.rule_id} ${f.savings_monthly:.2f}" for f in rr.kept) or "—"
        print(line + f"keep: {kept:34} → ${rr.savings_monthly:,.2f}/mo")
        for f, why in rr.alternatives:
            print(f" {'':33}  alt: {f.rule_id} ${f.savings_monthly:.2f}  ({why})")

    # ------------------------------------------------------------------
    print(f"\n{LINE}\n SUMMARY\n{LINE}")
    total = total_savings(deduped)
    by_rule = Counter(f.rule_id for f in findings)
    both = run(session=session, use_mock=mock, region=args.region, services=["rds", "aurora"], prices=prices)
    print(f" Clusters / members  : {len(clusters)} / {len(resources) - len(clusters)}")
    print(f" Findings            : {len(findings)}  ({', '.join(f'{k}×{v}' for k, v in sorted(by_rule.items())) or '—'})")
    print(f" Aurora savings      : ${total:,.2f}/month  (${total * 12:,.2f}/year)")
    print(f" RDS + Aurora        : ${both.total_savings:,.2f}/month  (${both.total_savings * 12:,.2f}/year)"
          "  incl. account-wide commitments (R12 / A8)")
    if both.commitments:
        cm = both.commitments
        print(f" Commitments         : {cm['findings']} steady instances uncovered · suggested Database Savings Plan "
              f"~${cm['suggested_commitment_per_hour']:.3f}/hour · waiting on open changes: "
              f"{', '.join(cm['skipped_for_open_changes']) or '—'}")
    print()


if __name__ == "__main__":
    main()
