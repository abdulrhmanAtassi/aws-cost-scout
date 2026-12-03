"""
Fetch real RDS prices + class hardware from the AWS Price List API and save
them as the mock fixture tests/mock_data/rds_price_list.json.

    python scripts/save_price_fixture.py --profile gp --region us-east-1

Needs pricing:GetProducts. Takes ~10-60 seconds (several API pages per engine).
"""

import argparse

import boto3

from aws_cost_scout.pricing.price_list import PriceList, MOCK_FILE

ENGINES = ["mysql", "postgres", "mariadb", "aurora-mysql", "aurora-postgresql"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="gp")
    ap.add_argument("--region", default="us-east-1")
    args = ap.parse_args()

    pl = PriceList(session=boto3.Session(profile_name=args.profile), region=args.region)
    for eng in ENGINES:
        pl.load_engine(eng)
        print(f"{eng:10} {len(pl.offered_classes(eng)):4} classes")
    pl.load_storage()
    pl.load_iops()
    pl.load_aurora()
    pl.load_extended_support()

    out = pl.save(MOCK_FILE)
    print(f"\nsaved -> {out}")
    print(f"basis: {pl.basis}\n")

    print("sample instance prices ($/month):")
    for cls, eng in [("db.t3.micro", "mysql"), ("db.t4g.micro", "mysql"),
                     ("db.t3.medium", "postgres"), ("db.t4g.medium", "postgres"),
                     ("db.m5.large", "mysql"), ("db.m6g.large", "mysql"), ("db.m7g.large", "mysql")]:
        s, m = pl.instance_monthly(cls, eng, False), pl.instance_monthly(cls, eng, True)
        print(f"  {cls:15} {eng:9} single {s!s:>8}   multi-AZ {m!s:>8}")

    print("\nsample hardware:")
    for cls in ["db.t3.micro", "db.m5.large", "db.m6g.large", "db.r5.2xlarge", "db.m4.large"]:
        print(f"  {cls:15} {pl.hardware(cls)}")

    print("\nstorage $/GB-month:", {k: v for k, v in pl._d["storage"].items()})
    print("\nAurora storage / I/O / ACU:", pl._d.get("aurora"))
    print("Aurora usagetypes seen:")
    for u in pl._d.get("aurora_usagetypes", []):
        print("  ", u)
    for cls, eng in [("db.r6g.xlarge", "aurora-mysql"), ("db.r5.large", "aurora-postgresql")]:
        print(f"  {cls} {eng}: standard {pl.instance_monthly(cls, eng, False)}  "
              f"I/O-Optimized {pl.instance_monthly(cls, eng, False, io_optimized=True)}")
    print("\nExtended Support $/hour:", pl._d.get("extended_support"))
    print("Extended Support usagetypes seen:")
    for u in pl._d.get("extended_support_usagetypes", []):
        print("  ", u)
    print("\nIOPS / throughput $/unit-month:", pl._d.get("iops"))
    print("\nIOPS usagetypes seen (check IOPS_USAGE):")
    for u in pl._d.get("iops_usagetypes", []):
        print("  ", u)
    print("\nstorage usagetypes seen (check the mapping in STORAGE_USAGE):")
    for u in pl._d["storage_usagetypes"]:
        print("  ", u)


if __name__ == "__main__":
    main()
