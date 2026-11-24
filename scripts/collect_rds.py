"""
Collect RDS inventory + metrics and save a snapshot.

    python scripts/collect_rds.py --profile default --region us-east-1
    python scripts/collect_rds.py --mock
"""

import argparse
from datetime import date

import boto3

from aws_cost_scout.collectors.rds import RDSCollector
from aws_cost_scout.metrics.fetch import fetch
from aws_cost_scout.snapshot import save_snapshot


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--profile", default=None)
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--mock", action="store_true")
    args = p.parse_args()

    session = None if args.mock else boto3.Session(profile_name=args.profile, region_name=args.region)
    c = RDSCollector(session=session, use_mock=args.mock, region=args.region)

    resources = c.collect() # + c.collect_snapshots()
    requests = [(r.arn, spec) for r in resources for spec in c.metric_specs(r)]
    series = fetch(requests, session=session, use_mock=args.mock)

    out = save_snapshot(f"snapshots/{date.today()}-{args.region}-rds.json", resources, series)

    # quick summary
    print(f"{len(resources)} resources, {len(series)} series → {out}")
    for r in resources:
        mine = [s for s in series if s.arn == r.arn]
        empty = [s.spec.metric for s in mine if not s.points]
        avg_cov = sum(s.coverage for s in mine) / len(mine) if mine else 0
        print(f"  {r.resource_type:8} {r.id:30} {r.status:10} "
              f"{len(mine):2} metrics  avg coverage {avg_cov:.0%}  empty: {empty or '-'}")


if __name__ == "__main__":
    main()