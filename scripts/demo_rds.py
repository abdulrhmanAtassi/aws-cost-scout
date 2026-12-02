"""
Step-by-step demo of the RDS pipeline, for presenting the project.

    python scripts/demo_rds.py                 # mock data, runs straight through
    python scripts/demo_rds.py --pause         # waits for Enter between steps
    python scripts/demo_rds.py --live --profile gp --region us-east-1

Steps:
  1. Inventory        collectors/rds.py      -> Resource objects
  2. Metric list      metric_specs()         -> MetricSpec "shopping list"
  3. Fetch            metrics/fetch.py       -> MetricSeries (CloudWatch data)
  4. Aggregate        metrics/aggregate.py   -> MetricAggregate (p99, max, coverage...)
  5. Rules            rules/rds.py           -> Finding / InsufficientData / OK
  6. Findings detail  evidence, action, savings
  7. De-duplicate      engine/dedupe.py       -> one answer per resource, honest total
  8. Commitments       engine/commitments.py  -> R12, account-wide, after de-duplication
"""

import argparse
from collections import Counter

from aws_cost_scout.collectors.rds import RDSCollector
from aws_cost_scout.metrics.fetch import fetch
from aws_cost_scout.metrics.aggregate import aggregate_all
from aws_cost_scout.models import Finding, InsufficientData
from aws_cost_scout.pricing.price_list import PriceList, MOCK_FILE as PRICE_FIXTURE
from aws_cost_scout.pricing.static import StaticPrices
from aws_cost_scout.rules.common import classify_env, observed_days
from aws_cost_scout.rules.rds import evaluate, RDS_RULES
from aws_cost_scout.engine.dedupe import dedupe_all, total_savings
from aws_cost_scout.collectors.commitments import collect_commitments
from aws_cost_scout.engine.commitments import apply_commitments

LINE = "─" * 100


def step(n: int, title: str, what: str, pause: bool):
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

    print(f"\naws-cost-scout · RDS pipeline demo · mode: {'LIVE (' + args.profile + ', ' + args.region + ')' if args.live else 'MOCK'}")

    # ------------------------------------------------------------------
    step(1, "Inventory", "rds:DescribeDBInstances → one Resource per DB instance (Aurora/DocDB skipped)", args.pause)
    c = RDSCollector(session=session, use_mock=not args.live, region=args.region)
    everything = c.collect()
    resources = [r for r in everything if r.resource_type == "instance"]
    snapshots = [r for r in everything if r.resource_type == "snapshot"]
    print(f" {'Instance':26}{'Class':15}{'Engine':10}{'Status':11}{'Multi-AZ':9}{'Storage':14}{'Env':8}{'Replica of'}")
    for r in resources:
        cf = r.config
        print(f" {r.id:26}{cf['instance_class']:15}{cf['engine']:10}{r.status:11}{str(cf['multi_az']):9}"
              f"{str(cf['allocated_storage_gb']) + ' GiB ' + str(cf['storage_type']):14}{classify_env(r):8}{cf.get('replica_source') or '—'}")
    print(f"\n Manual snapshots (rds:DescribeDBSnapshots, SnapshotType=manual):")
    for r in snapshots:
        cf = r.config
        print(f"   {r.id:36}{str(cf['allocated_storage_gb']) + ' GiB':10} taken {r.created_at.date()}   "
              f"source {cf['source_instance']} ({'exists' if cf['source_exists'] else 'deleted'})"
              + (f"   tags {r.tags}" if r.tags else ""))
    print(f"\n → {len(resources)} instances, {len(snapshots)} manual snapshots")

    # ------------------------------------------------------------------
    step(2, "Metric shopping list", "metric_specs() → which CloudWatch metrics to fetch, statistic, period, window", args.pause)
    requests = [(r.arn, s) for r in resources for s in c.metric_specs(r)]
    for r in resources:
        specs = c.metric_specs(r)
        extra = [s.metric for s in specs[18:]]
        print(f" {r.id:26}{len(specs):3} metrics   extra: {', '.join(extra) or '—'}")
    ex = resources[0]
    print(f"\n Example — first 5 specs for {ex.id}:")
    for s in c.metric_specs(ex)[:5]:
        print(f"   {s.namespace}  {s.metric:22} {s.statistic:8} every {s.period_s}s  last {s.window_days} days")
    print(f"\n → {len(requests)} metric requests in total")

    # ------------------------------------------------------------------
    step(3, "Fetch", "CloudWatch GetMetricData (batches of 500) → MetricSeries; missing data stays missing, never 0", args.pause)
    series = fetch(requests, session=session, use_mock=not args.live)
    print(f" {'Instance':26}{'Series':>7}{'Points':>9}{'Avg coverage':>14}   Empty series")
    for r in resources:
        mine = [s for s in series if s.arn == r.arn]
        pts = sum(len(s.points) for s in mine)
        cov = sum(s.coverage for s in mine) / len(mine) if mine else 0
        empty = [s.spec.metric for s in mine if not s.points]
        print(f" {r.id:26}{len(mine):7}{pts:9}{cov:13.0%}   {', '.join(empty) or '—'}")
    print(f"\n → {len(series)} series, {sum(len(s.points) for s in series):,} data points")

    # ------------------------------------------------------------------
    step(4, "Aggregate", "thousands of points → one summary per metric (what the rules read)", args.pause)
    aggs = aggregate_all(series)
    print(f" {'Instance':26}{'Conn max':>9}{'CPU p99 %':>11}{'IOPS mean':>11}{'Free mem min GiB':>18}{'Days of data':>14}")
    for r in resources:
        a = aggs.get(r.arn, {})
        conn, cpu = a.get("DatabaseConnections:Maximum"), a.get("CPUUtilization:Maximum")
        iops, mem = a.get("ReadIOPS+WriteIOPS:Average"), a.get("FreeableMemory:Minimum")
        days = observed_days(cpu) if cpu else 0
        print(f" {r.id:26}{fmt(conn.max if conn else None, 0):>9}{fmt(cpu.p99 if cpu else None):>11}"
              f"{fmt(iops.mean if iops else None):>11}{fmt(mem.min / 1024**3 if mem and mem.min is not None else None, 2):>18}{days:14.1f}")

    # ------------------------------------------------------------------
    if args.live:
        prices = PriceList(session=session, region=args.region)
    elif PRICE_FIXTURE.exists():
        prices = PriceList(use_mock=True)
    else:
        prices = StaticPrices()
    names = ", ".join(f.__name__.split("_")[0].upper() for f in RDS_RULES)
    step(5, "Rules", f"each rule → None (OK) | InsufficientData | Finding   ·   rules: {names}\n pricing: {prices.basis}", args.pause)
    results = {r.arn: evaluate(r, aggs.get(r.arn, {}), prices) for r in resources + snapshots}
    for r in resources + snapshots:
        out = results[r.arn]
        if not out:
            print(f" {r.id:26} OK — no waste found")
        for x in out:
            if isinstance(x, Finding):
                print(f" {r.id:26} {x.rule_id:4} {x.title:46} sev {x.severity:6} conf {x.confidence:6} " + (f"${x.savings_monthly:.2f}/mo" if x.savings_monthly is not None else "performance fix"))
            else:
                print(f" {r.id:26} {x.rule_id:4} not evaluated: {x.reason}")

    # ------------------------------------------------------------------
    step(6, "Findings in detail", "every finding carries its evidence (observed value vs limit), action and savings", args.pause)
    findings = [x for out in results.values() for x in out if isinstance(x, Finding)]  # before R12
    for f in findings:
        print(f"\n ▶ {f.rule_id} · {f.title} · {f.resource_id}")
        print(f"   severity {f.severity} · confidence {f.confidence} · window {f.window_days} d · {f.provenance}")
        print(f"   {'Signal':31}{'Observed':38}Limit")
        for k, (v, lim) in f.evidence.items():
            print(f"   {k:31}{str(v):38}{lim}")
        print(f"   Action : {f.action}")
        print(f"   Savings: " + (f"${f.savings_monthly:.2f}/month  ({f.pricing_basis})" if f.savings_monthly is not None
                                     else "none: performance fix (see constraints for the cost)"))
        for cst in f.constraints:
            print(f"   ⚠ {cst}")

    # ------------------------------------------------------------------
    step(7, "De-duplicate", "one answer per resource: delete beats everything; one instance change + one storage change", args.pause)
    deduped = dedupe_all(resources + snapshots, results)
    for rr in deduped:
        line = f" {rr.resource.id:26}"
        if not (rr.kept or rr.performance or rr.alternatives):
            print(line + "OK")
            continue
        kept = ", ".join(f"{f.rule_id} ${f.savings_monthly:.2f}" for f in rr.kept) or "—"
        print(line + f"keep: {kept:34} → ${rr.savings_monthly:,.2f}/mo")
        for f, why in rr.alternatives:
            print(f" {'':26}  alt: {f.rule_id} ${f.savings_monthly:.2f}  ({why})")
        for f in rr.performance:
            print(f" {'':26}  perf: {f.rule_id} {f.title}")

    # ------------------------------------------------------------------
    step(8, "Commitments (R12)", "account-wide, after de-duplication: steady prod instances with no open change, "
         "minus existing Reserved Instances (size-flexible)", args.pause)
    owned = collect_commitments(session=session, use_mock=not args.live, region=args.region)
    print(f" Reserved Instances owned: " + (", ".join(f"{x['count']}x {x['instance_class']} {x['engine']}"
          f"{' Multi-AZ' if x['multi_az'] else ''}" for x in owned['reserved']) or "none"))
    cm = apply_commitments(deduped, aggs, prices, owned, {r.arn: r for r in resources})
    for rr in deduped:
        for f in rr.kept:
            if f.component == "commitment":
                print(f" {rr.resource.id:26} R12 ${f.savings_monthly:.2f}/mo · covered {f.evidence['Covered by RIs'][0]}")
                print(f" {'':26} {f.action}")
    print(f" Waiting for open changes first: " + (", ".join(f"{k} ({v})" for k, v in cm['skipped_for_open_changes'].items()) or "—"))
    print(f" Suggested Database Savings Plan: ~${cm['suggested_commitment_per_hour']:.3f}/hour (1 year, no upfront)")

    print(f"\n{LINE}\n SUMMARY\n{LINE}")
    raw_total = sum(f.savings_monthly or 0 for f in findings)
    total = total_savings(deduped)
    by_rule = Counter(f.rule_id for f in findings)
    insufficient = sum(1 for out in results.values() for x in out if isinstance(x, InsufficientData))
    print(f" Resources scanned   : {len(resources)} instances + {len(snapshots)} snapshots")
    print(f" Findings            : {len(findings)}  ({', '.join(f'{k}×{v}' for k, v in sorted(by_rule.items())) or '—'})")
    print(f" Not evaluated       : {insufficient}")
    print(f" Sum of all findings : ${raw_total:,.2f}/month  (double-counts overlapping findings)")
    print(f" Est. savings        : ${total:,.2f}/month  (${total * 12:,.2f}/year, after de-duplication)")
    print()


if __name__ == "__main__":
    main()
