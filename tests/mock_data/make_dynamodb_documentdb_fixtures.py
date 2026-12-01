"""Regenerates dynamodb_scan.json and docdb_scan.json next to this script.

    python tests/mock_data/make_dynamodb_documentdb_fixtures.py
"""
import json, sys
from pathlib import Path

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent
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
daily = lambda b, p, **kw: {"type": "daily", "base": b, "peak": p, "noise": 0.03, **kw}
const = lambda v, noise=0.05, **kw: {"type": "constant", "value": v, "noise": noise, **kw}
ZERO = {"type": "zero"}

ddb = {
    "_comment": "DynamoDB mock scan. orders / user-sessions / product-catalog mirror dynamodb_tables.json + cloudwatch_metrics.json. Raw DescribeTable shapes + enrichment keys; 'metrics' are synthetic "
                "profiles (see collectors/metric_fetcher.py). Relative times like '-5d' are resolved at load.",
    "account_id": ACCT, "region": REGION,
    "extras": {"ce_reserved_capacity": None},
    "tables": [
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
    ],
    "metrics": {
        "orders": {"ConsumedReadCapacityUnits": const(87.0, 0.04), "ConsumedWriteCapacityUnits": const(43.3, 0.04)},
        "orders/index/customer-index": {"ConsumedReadCapacityUnits": const(30, 0.05),
                                        "ConsumedWriteCapacityUnits": const(20, 0.05)},
        "user-sessions": {"ConsumedReadCapacityUnits": const(8.0, 0.1), "ConsumedWriteCapacityUnits": const(3.0, 0.1)},
        "product-catalog": {"ConsumedReadCapacityUnits": const(21.3, 0.05), "ConsumedWriteCapacityUnits": const(7.6, 0.05)},
        "legacy-audit-log": {"ConsumedReadCapacityUnits": ZERO, "ConsumedWriteCapacityUnits": ZERO},
        "order-history": {"ConsumedReadCapacityUnits": daily(10, 80), "ConsumedWriteCapacityUnits": daily(5, 40)},
        "order-history/index/by-customer": {"ConsumedReadCapacityUnits": daily(20, 120),
                                     "ConsumedWriteCapacityUnits": daily(5, 40)},
        "order-history/index/by-status": {"ConsumedReadCapacityUnits": ZERO,
                                   "ConsumedWriteCapacityUnits": daily(5, 40)},
        "realtime-leaderboard": {"ConsumedReadCapacityUnits": const(2000, 0.08),
                     "ConsumedWriteCapacityUnits": const(800, 0.08)},
        "product-archive": {"ConsumedReadCapacityUnits": const(0.5, 0.25),
                            "ConsumedWriteCapacityUnits": const(0.3, 0.25)},
        "dev-feature-flags": {"ConsumedReadCapacityUnits": const(5), "ConsumedWriteCapacityUnits": const(0.5)},
        "user-profiles": {"ConsumedReadCapacityUnits": daily(40, 70), "ConsumedWriteCapacityUnits": daily(40, 70),
                          "ProvisionedReadCapacityUnits": daily(60, 100, noise=0),
                          "ProvisionedWriteCapacityUnits": daily(60, 100, noise=0)},
        "user-profiles@eu-west-1": {"ConsumedReadCapacityUnits": ZERO, "ConsumedWriteCapacityUnits": ZERO},
        "payments": {"ConsumedReadCapacityUnits": {"type": "spiky", "base": 10, "spike": 260,
                                                   "every_hours": 24, "spike_minutes": 10},
                     "ConsumedWriteCapacityUnits": const(15),
                     "ReadThrottleEvents": {"type": "spiky", "base": 0, "spike": 0.05,
                                            "every_hours": 24, "spike_minutes": 10}},
        "new-table": {"ConsumedReadCapacityUnits": ZERO, "ConsumedWriteCapacityUnits": ZERO},
        "metrics-ingest": {"ConsumedReadCapacityUnits": const(20, 0.15),
                           "ConsumedWriteCapacityUnits": const(30, 0.15)},
        "inventory": {"ConsumedReadCapacityUnits": daily(200, 300), "ConsumedWriteCapacityUnits": daily(100, 140),
                    "ProvisionedReadCapacityUnits": daily(350, 450, noise=0),
                    "ProvisionedWriteCapacityUnits": daily(180, 220, noise=0)},
    },
}
# metrics-ingest TTL hint needs > 1 GiB and a hint token in the name — 'metrics' qualifies.

# ---------------------------------------------------------------------------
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

ops_daily = lambda b, p: {m: daily(b, p) for m in ("OpcountersQuery", "OpcountersInsert", "OpcountersUpdate",
                                                   "OpcountersCommand")}
ops_zero = {m: ZERO for m in ("OpcountersQuery", "OpcountersInsert", "OpcountersUpdate", "OpcountersDelete",
                              "OpcountersCommand", "OpcountersGetmore")}
busy = lambda cpu_b, cpu_p, conn=(20, 120): {"CPUUtilization": daily(cpu_b, cpu_p, max=100),
                                             "DatabaseConnections": daily(*conn), **ops_daily(50, 400)}
idle_inst = {"CPUUtilization": const(2.5, 0.1), "DatabaseConnections": ZERO, **ops_zero}

stop_start = []
for d in (45, 38, 31, 24, 17, 10, 3):
    stop_start.append({"name": "StopDBCluster", "time": f"-{d}d"})
    if d != 45:
        stop_start.append({"name": "StartDBCluster", "time": f"-{d + 0.01}d"})

docdb = {
    "_comment": "DocumentDB mock scan. Raw docdb Describe* shapes; 'events' stand in for CloudTrail; "
                "'metrics' are synthetic profiles. Unlisted instance metrics use healthy defaults.",
    "account_id": ACCT, "region": REGION,
    "clusters": [
        cluster("docdb-legacy-reports", legacy, version="4.0.0"),                       # C1 delete
        cluster("docdb-catalog-prod", catalog, tags={"env": "prod"}),                    # C2 writer, C3 ×2, C6 reader
        cluster("docdb-events-ingest", events_m, tags={"env": "prod"}),                  # C4 → iopt1, SP
        cluster("docdb-staging-api", staging, retention=21, tags={"env": "staging"}),    # C5, C6 t3→t4g
        cluster("docdb-archive", archive, version="4.0.0", status="stopped"),           # C1 stopped
        cluster("docdb-new-svc", newsvc, created="-3d"),                                 # control: too new
    ],
    "instances": (instances(legacy) + instances(catalog) + instances(events_m) + instances(staging)
                  + instances(archive, status="stopped") + instances(newsvc, created="-3d")),
    "snapshots": [
        {"DBClusterSnapshotIdentifier": "staging-api-pre-migration", "DBClusterIdentifier": "docdb-staging-api",
         "SnapshotCreateTime": "-200d", "SnapshotType": "manual"},
        {"DBClusterSnapshotIdentifier": "staging-api-weekly", "DBClusterIdentifier": "docdb-staging-api",
         "SnapshotCreateTime": "-20d", "SnapshotType": "manual"},
    ],
    "global_secondaries": [],
    "events": {"docdb-archive": stop_start},
    "metrics": {
        "docdb-legacy-reports": {"VolumeBytesUsed": const(50 * GIB, 0), "VolumeReadIOPs": ZERO,
                                 "VolumeWriteIOPs": ZERO},
        "legacy-reports-1": idle_inst,
        "docdb-catalog-prod": {"VolumeBytesUsed": const(15 * GIB, 0), "VolumeReadIOPs": const(200),
                               "VolumeWriteIOPs": const(100)},
        "catalog-prod-1": {**busy(8, 20, (50, 200)), "FreeableMemory": const(45 * GIB, 0.01)},
        "catalog-prod-2": busy(20, 55),
        "catalog-prod-3": idle_inst,
        "catalog-prod-4": idle_inst,
        "docdb-events-ingest": {"VolumeBytesUsed": const(500 * GIB, 0), "VolumeReadIOPs": const(2000),
                                "VolumeWriteIOPs": const(1000)},
        "events-1": busy(40, 70), "events-2": busy(35, 65),
        "docdb-staging-api": {"VolumeBytesUsed": const(60 * GIB, 0), "VolumeReadIOPs": const(20),
                              "VolumeWriteIOPs": const(10),
                              "TotalBackupStorageBilled": const(120 * GIB, 0),
                              "SnapshotStorageUsed": const(60 * GIB, 0),
                              "BackupRetentionPeriodStorageUsed": const(180 * GIB, 0)},
        "staging-api-1": busy(20, 50, (5, 30)),
        "docdb-archive": {"VolumeBytesUsed": const(200 * GIB, 0)},
        "archive-1": {"DatabaseConnections": ZERO},
        "docdb-new-svc": {"VolumeBytesUsed": const(1 * GIB, 0, start_days_ago=3)},
        "new-svc-1": {"CPUUtilization": const(3, 0.1, start_days_ago=3),
                      "DatabaseConnections": {"type": "zero", "start_days_ago": 3}},
    },
}

OUT.mkdir(parents=True, exist_ok=True)
(OUT / "dynamodb_scan.json").write_text(json.dumps(ddb, indent=2))
(OUT / "docdb_scan.json").write_text(json.dumps(docdb, indent=2))
print("wrote", OUT / "dynamodb_scan.json", OUT / "docdb_scan.json")
