"""
Shared steps of scripts/demo_dynamodb.py, demo_documentdb.py and demo_opensearch.py (same layout as demo_aurora.py).
The demos print the service-specific inventory and aggregates themselves and call these for the rest.
"""

from __future__ import annotations

import argparse
from collections import Counter

from aws_cost_scout.engine.dedupe import dedupe_all, fold_children, total_savings
from aws_cost_scout.engine.runner import MEMBER_TYPES, SERVICE_PRICES, run
from aws_cost_scout.metrics.aggregate import aggregate_all
from aws_cost_scout.metrics.fetch import fetch
from aws_cost_scout.models import Finding

LINE = "─" * 100
COMMITMENT_LABEL = {"dynamodb": "D9 reserved capacity", "documentdb": "C6 Database Savings Plans",
                    "opensearch": "O8 Reserved Instances"}
GiB = 1024 ** 3


def args_and_session(name: str):
    ap = argparse.ArgumentParser(description=f"Step-by-step {name} pipeline demo")
    ap.add_argument("--live", action="store_true", help="call AWS instead of mock data")
    ap.add_argument("--profile", default="gp")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--pause", action="store_true", help="wait for Enter between steps")
    args = ap.parse_args()
    session = None
    if args.live:
        import boto3
        session = boto3.Session(profile_name=args.profile, region_name=args.region)
    mode = f"LIVE ({args.profile}, {args.region})" if args.live else "MOCK"
    print(f"\naws-cost-scout · {name} pipeline demo · mode: {mode}")
    return args, session


def step(n, title, what, pause):
    if pause:
        input("\n[Enter] for the next step… ")
    print(f"\n{LINE}\n STEP {n} · {title}\n {what}\n{LINE}")


def fmt(v, nd=1):
    return "—" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def metric_list_and_fetch(collector, resources, session, mock, pause):
    step(2, "Metric shopping list", "per-resource CloudWatch metrics (windows and statistics per rule)", pause)
    requests = [(r.arn, s) for r in resources for s in collector.metric_specs(r)]
    for r in resources:
        specs = collector.metric_specs(r)
        print(f" {r.resource_type:8} {r.id:34}{len(specs):3} metrics   e.g. "
              f"{', '.join(dict.fromkeys(s.metric for s in specs[:5]))}")
    print(f"\n → {len(requests)} metric requests in total")

    step(3, "Fetch", "CloudWatch GetMetricData (per Region) → MetricSeries; missing data stays missing", pause)
    series = fetch(requests, session=session, use_mock=mock)
    print(f" {'Resource':43}{'Series':>7}{'Points':>10}{'Avg coverage':>14}")
    for r in resources:
        mine = [s for s in series if s.arn == r.arn]
        cov = sum(s.coverage for s in mine) / len(mine) if mine else 0
        print(f" {r.resource_type:8} {r.id:34}{len(mine):7}{sum(len(s.points) for s in mine):10,}{cov:13.0%}")
    print(f"\n → {len(series)} series, {sum(len(s.points) for s in series):,} data points")
    return series, aggregate_all(series)


def rules_findings_dedupe(service, evaluate, rule_funcs, resources, series, aggs, session, mock, region, pause):
    prices = SERVICE_PRICES[service](session=session, region=region, use_mock=mock)
    names = ", ".join(dict.fromkeys(f.__name__.split("_")[0].upper() for f in rule_funcs))
    step(5, "Rules", f"each rule sees the resource AND its family (ctx)   ·   rules: {names}\n pricing: {prices.basis}",
         pause)
    by_series = {}
    for s in series:
        by_series.setdefault(s.arn, []).append(s)
    ctx = {"by_arn": {r.arn: r for r in resources}, "aggs": aggs, "members": {}, "series": by_series}
    for r in resources:
        if r.parent_arn and r.resource_type in MEMBER_TYPES:
            ctx["members"].setdefault(r.parent_arn, []).append(r)
    results = {r.arn: evaluate(r, aggs.get(r.arn, {}), prices, ctx) for r in resources}
    for r in resources:
        out = results[r.arn]
        if not out:
            print(f" {r.resource_type:8} {r.id:34} OK — no waste found")
        for x in out:
            if isinstance(x, Finding):
                print(f" {r.resource_type:8} {r.id:34} {x.rule_id:3} {x.title:44} sev {x.severity:6} conf {x.confidence:6} "
                      + (f"${x.savings_monthly:.2f}/mo" if x.savings_monthly is not None else "no saving"))
            else:
                print(f" {r.resource_type:8} {r.id:34} {x.rule_id:3} not evaluated: {x.reason}")

    step(6, "Findings in detail", "evidence (observed vs limit), action, savings, constraints", pause)
    findings = [x for out in results.values() for x in out if isinstance(x, Finding)]
    for f in findings:
        print(f"\n ▶ {f.rule_id} · {f.title} · {f.resource_id}")
        print(f"   severity {f.severity} · confidence {f.confidence} · window {f.window_days} d")
        for k, (v, lim) in f.evidence.items():
            print(f"   {k:34}{str(v):60}{lim}")
        print(f"   Action : {f.action}")
        print("   Savings: " + (f"${f.savings_monthly:.2f}/month" if f.savings_monthly is not None else "none"))
        for cst in f.constraints:
            print(f"   ⚠ {cst}")

    step(7, "De-duplicate", "delete beats everything; one change per cost component; parent delete covers children",
         pause)
    deduped = fold_children(dedupe_all(resources, results))
    for rr in deduped:
        line = f" {rr.resource.resource_type:8} {rr.resource.id:34}"
        if not (rr.kept or rr.performance or rr.alternatives):
            print(line + "OK")
            continue
        kept = ", ".join(f"{f.rule_id} ${f.savings_monthly:.2f}" for f in rr.kept) or "—"
        print(line + f"keep: {kept:30} → ${rr.savings_monthly:,.2f}/mo")
        for f, why in rr.alternatives:
            print(f" {'':43}  alt: {f.rule_id} ${f.savings_monthly:.2f}  ({why})")
        for f in rr.performance:
            print(f" {'':43}  info: {f.rule_id} {f.title}")

    print(f"\n{LINE}\n SUMMARY\n{LINE}")
    total = total_savings(deduped)
    by_rule = Counter(f.rule_id for f in findings)
    full = run(session=session, use_mock=mock, region=region, services=[service])
    print(f" Resources           : {len(resources)}")
    print(f" Findings            : {len(findings)}  ({', '.join(f'{k}×{v}' for k, v in sorted(by_rule.items())) or '—'})")
    print(f" Per-resource savings: ${total:,.2f}/month  (${total * 12:,.2f}/year)")
    print(f" With commitments    : ${full.total_savings:,.2f}/month  (${full.total_savings * 12:,.2f}/year)"
          f"  incl. account-wide {COMMITMENT_LABEL[service]}")
    extra = (full.commitments or {}).get("opensearch" if service == "opensearch" else "dynamodb_documentdb", {})
    for k, v in extra.items():
        print(f" {k:20}: {v}")
    print()
