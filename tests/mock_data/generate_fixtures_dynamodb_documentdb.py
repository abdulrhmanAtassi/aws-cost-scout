"""
Writes the DynamoDB and DocumentDB inventory fixtures (raw boto3 response shapes):

    tests/mock_data/dynamodb_tables.json      ListTables + DescribeTable (+ tags, TTL, PITR, backups, auto scaling)
    tests/mock_data/documentdb_clusters.json  DescribeDBClusters + DescribeDBInstances (+ snapshots, CloudTrail events)

    python tests/mock_data/generate_fixtures_dynamodb_documentdb.py

orders / user-sessions / product-catalog keep the team's original configuration.
Relative times such as "-5d" are resolved when the collector loads the file, so
"new" resources stay new. The CloudWatch data for these resources comes from
scripts/make_mock_metrics_dynamodb_documentdb.py (one scenario per rule).
"""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent
GIB = 1024 ** 3
ACCT, REGION = "111122223333", "us-east-1"
arn = lambda n: f"arn:aws:dynamodb:{REGION}:{ACCT}:table/{n}"

def table(name, mode, rcu=0, wcu=0, size_gib=1.0, items=1000, created="2023-01-15T00:00:00Z",
          tags=None, pitr=False, ttl=False, gsis=(), replicas=(), stream=None, backups=(),
          autoscaling=None, table_class="STANDARD"):
    t = {
        "TableName": name, "TableArn": arn(name), "TableStatus": "ACTIVE",
        "CreationDateTime": created,
        "BillingModeSummary": {"BillingMode": mode},
        "ProvisionedThroughput": {"ReadCapacityUnits": rcu, "WriteCapacityUnits": wcu,
                                  "NumberOfDecreasesToday": 0},
        "TableSizeBytes": int(size_gib * GIB), "ItemCount": items,
        "TableClassSummary": {"TableClass": table_class},
        "Tags": [{"Key": k, "Value": v} for k, v in (tags or {}).items()],
        "TimeToLiveDescription": {"TimeToLiveStatus": "ENABLED" if ttl else "DISABLED"},
        "ContinuousBackupsDescription": {"PointInTimeRecoveryDescription":
                                         {"PointInTimeRecoveryStatus": "ENABLED" if pitr else "DISABLED"}},
        "Backups": list(backups),
        "AutoScaling": autoscaling,
        "GlobalSecondaryIndexes": list(gsis),
    }
    if replicas:
        t["Replicas"] = [{"RegionName": r, "ReplicaStatus": "ACTIVE"} for r in replicas]
        t["GlobalTableVersion"] = "2019.11.21"
    if stream:
        t["StreamSpecification"] = {"StreamEnabled": True, "StreamViewType": "NEW_AND_OLD_IMAGES"}
        t["LatestStreamLabel"] = stream
    return t

def gsi(table_name, name, rcu, wcu, size_gib):
    return {"IndexName": name, "IndexArn": f"{arn(table_name)}/index/{name}", "IndexStatus": "ACTIVE",
            "ProvisionedThroughput": {"ReadCapacityUnits": rcu, "WriteCapacityUnits": wcu},
            "IndexSizeBytes": int(size_gib * GIB), "ItemCount": 100000,
            "Projection": {"ProjectionType": "ALL"}}

auto = lambda mn, mx, tgt: {"read": {"min": mn, "max": mx, "target": tgt},
                            "write": {"min": mn, "max": mx, "target": tgt}}


TABLES = [

        # --- same three tables as the team's dynamodb_tables.json / cloudwatch_metrics.json ---
        table("orders", "PROVISIONED", 100, 50, size_gib=10 / 1024, items=250_000,
              created="2023-04-10T09:00:00Z", tags={"Environment": "production"},
              gsis=[gsi("orders", "customer-index", 50, 25, 2 / 1024)]),          # healthy (~87 % reads)
        table("user-sessions", "PROVISIONED", 500, 200, size_gib=0.5 / 1024, items=8_500,
              created="2024-02-01T11:00:00Z", ttl=True,
              tags={"Environment": "production", "TTL": "enabled"}),              # D3 (~1.6 % reads)
        table("product-catalog", "PROVISIONED", 25, 10, size_gib=2 / 1024, items=15_000,
              created="2023-09-18T16:30:00Z",
              tags={"Environment": "production", "Team": "ecommerce"}),           # healthy
        # --- additional scenarios, one per rule ---
        # D1 — unused provisioned table with PITR (TTL hint + PITR must be folded into D1)
        table("legacy-audit-log", "PROVISIONED", 50, 50, size_gib=12, items=4_000_000,
              created="2023-02-01T00:00:00Z", pitr=True),
        # D3 table + D2 (by-status) + D3 on GSI write side
        table("order-history", "PROVISIONED", 1000, 500, size_gib=40, items=9_000_000, tags={"env": "prod"},
              created="2022-06-01T00:00:00Z", pitr=True,
              gsis=[gsi("order-history", "by-customer", 400, 500, 8), gsi("order-history", "by-status", 100, 500, 5)]),
        # D4 on-demand → provisioned
        table("realtime-leaderboard", "PAY_PER_REQUEST", size_gib=30, items=20_000_000, ttl=True),
        # D5 Standard → Standard-IA (plus a small D3)
        table("product-archive", "PROVISIONED", 5, 5, size_gib=800, items=300_000_000),
        # D8 PITR on dev + old on-demand backup
        table("dev-feature-flags", "PAY_PER_REQUEST", size_gib=3, tags={"env": "dev"}, pitr=True,
              backups=[{"BackupArn": "arn:aws:dynamodb:us-east-1:111122223333:table/dev-feature-flags/backup/01",
                        "BackupName": "before-refactor", "BackupCreationDateTime": "-150d",
                        "BackupSizeBytes": 2 * GIB, "BackupType": "USER"},
                       {"BackupArn": "arn:aws:dynamodb:us-east-1:111122223333:table/dev-feature-flags/backup/02",
                        "BackupName": "weekly", "BackupCreationDateTime": "-10d",
                        "BackupSizeBytes": 3 * GIB, "BackupType": "USER"}]),
        # D7 idle replica + unread stream; healthy auto scaling (control for D3/D6)
        table("user-profiles", "PROVISIONED", 100, 100, size_gib=20, tags={"env": "prod"},
              replicas=["us-east-1", "eu-west-1"], stream="2024-01-01T00:00:00.000",
              autoscaling=auto(20, 400, 70)),
        # Control: throttled → D3 guard
        table("payments", "PROVISIONED", 200, 200, size_gib=10, tags={"env": "prod"}),
        # Control: too new for D1
        table("new-table", "PROVISIONED", 10, 10, size_gib=0.01, created="-5d"),
        # D3 auto scaling floor binds + TTL hint
        table("metrics-ingest", "PROVISIONED", 500, 500, size_gib=5, autoscaling=auto(500, 2000, 70)),
        # Control: healthy, contributes to D9
        table("inventory", "PROVISIONED", 400, 200, size_gib=15, tags={"env": "prod"},
              autoscaling=auto(100, 1000, 70)),
    ]

def cluster(cid, members, version="5.0.0", storage=None, status="available", retention=1,
            created="2022-03-01T00:00:00Z", tags=None, deletion_protection=False):
    c = {"DBClusterIdentifier": cid, "DBClusterArn": f"arn:aws:rds:{REGION}:{ACCT}:cluster:{cid}",
         "Engine": "docdb", "EngineVersion": version, "Status": status, "BackupRetentionPeriod": retention,
         "ClusterCreateTime": created, "DeletionProtection": deletion_protection, "MultiAZ": len(members) > 1,
         "DBClusterMembers": [{"DBInstanceIdentifier": m, "IsClusterWriter": w, "PromotionTier": t}
                              for m, w, t, _ in members],
         "TagList": [{"Key": k, "Value": v} for k, v in (tags or {}).items()]}
    if storage:
        c["StorageType"] = storage
    return c

def instances(cid_members, created="2022-03-01T00:00:00Z", status="available"):
    return [{"DBInstanceIdentifier": m, "DBInstanceArn": f"arn:aws:rds:{REGION}:{ACCT}:db:{m}",
             "DBInstanceClass": cls, "Engine": "docdb", "DBInstanceStatus": status,
             "InstanceCreateTime": created, "PromotionTier": t}
            for m, _, t, cls in cid_members]

legacy = [("legacy-reports-1", True, 1, "db.r5.large")]
catalog = [("catalog-prod-1", True, 0, "db.r5.2xlarge"), ("catalog-prod-2", False, 1, "db.r5.2xlarge"),
           ("catalog-prod-3", False, 2, "db.r5.2xlarge"), ("catalog-prod-4", False, 2, "db.r5.2xlarge")]
events_m = [("events-1", True, 0, "db.r6g.xlarge"), ("events-2", False, 1, "db.r6g.xlarge")]
staging = [("staging-api-1", True, 1, "db.t3.medium")]
archive = [("archive-1", True, 1, "db.r5.large")]
newsvc = [("new-svc-1", True, 1, "db.r6g.large")]


stop_start = []
for d in (45, 38, 31, 24, 17, 10, 3):
    stop_start.append({"name": "StopDBCluster", "time": f"-{d}d"})
    if d != 45:
        stop_start.append({"name": "StartDBCluster", "time": f"-{d + 0.01}d"})


DOCDB = {
    "DBClusters": [
        cluster("docdb-legacy-reports", legacy, version="4.0.0"),                       # C1 delete
        cluster("docdb-catalog-prod", catalog, tags={"env": "prod"}),                    # C2 writer, C3 ×2, C6 reader
        cluster("docdb-events-ingest", events_m, tags={"env": "prod"}),                  # C4 → iopt1, SP
        cluster("docdb-staging-api", staging, retention=21, tags={"env": "staging"}),    # C5, C6 t3→t4g
        cluster("docdb-archive", archive, version="4.0.0", status="stopped"),           # C1 stopped
        cluster("docdb-new-svc", newsvc, created="-3d"),                                 # control: too new
    ],
    "DBInstances": (instances(legacy) + instances(catalog) + instances(events_m) + instances(staging)
                  + instances(archive, status="stopped") + instances(newsvc, created="-3d")),
    "DBClusterSnapshots": [
        {"DBClusterSnapshotIdentifier": "staging-api-pre-migration", "DBClusterIdentifier": "docdb-staging-api",
         "SnapshotCreateTime": "-200d", "SnapshotType": "manual"},
        {"DBClusterSnapshotIdentifier": "staging-api-weekly", "DBClusterIdentifier": "docdb-staging-api",
         "SnapshotCreateTime": "-20d", "SnapshotType": "manual"},
    ],
    "GlobalClusters": [],
    "Events": {"docdb-archive": stop_start},
}


def main():
    (OUT / "dynamodb_tables.json").write_text(json.dumps(
        {"TableNames": [t["TableName"] for t in TABLES], "Tables": {t["TableName"]: t for t in TABLES}},
        indent=2), encoding="utf-8")
    (OUT / "documentdb_clusters.json").write_text(json.dumps(DOCDB, indent=2), encoding="utf-8")
    print(f"wrote {len(TABLES)} tables and {len(DOCDB['DBClusters'])} DocumentDB clusters -> {OUT}")


if __name__ == "__main__":
    main()
