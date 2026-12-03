"""Builders for the DynamoDB / DocumentDB rule tests: resources (through the collectors' own
mapping, so config keys never drift) and a rule context built from hand-made series."""

from __future__ import annotations

from datetime import timedelta

from aws_cost_scout.collectors.documentdb import DocumentDBCollector
from aws_cost_scout.collectors.dynamodb import DynamoDBCollector
from aws_cost_scout.metrics.aggregate import aggregate_resource
from tests.helpers import NOW, series

GiB = 1024 ** 3
ACCOUNT = "123456789012"
DAY = 288                       # 5-minute points per day

_ddb = DynamoDBCollector(use_mock=True)
_ddb.account_id = ACCOUNT
_docdb = DocumentDBCollector(use_mock=True)


# ---------------------------------------------------------------- DynamoDB

def table(name="t", *, rcu=None, wcu=None, size_gib=1.0, table_class="STANDARD", age_days=365, tags=None,
          pitr=False, ttl="DISABLED", stream=False, gsis=(), replicas=(), autoscaling=None, backups=(),
          deletion_protection=False):
    """DescribeTable-shaped dict -> [table Resource, GSI Resources..., replica Resources...]."""
    prov = rcu is not None
    t = {
        "TableName": name, "TableArn": f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/{name}",
        "TableStatus": "ACTIVE", "CreationDateTime": NOW - timedelta(days=age_days),
        "TableSizeBytes": int(size_gib * GiB), "ItemCount": 1000,
        "BillingModeSummary": {"BillingMode": "PROVISIONED" if prov else "PAY_PER_REQUEST"},
        "TableClassSummary": {"TableClass": table_class},
        "Tags": [{"Key": k, "Value": v} for k, v in (tags or {}).items()],
        "TimeToLiveDescription": {"TimeToLiveStatus": ttl},
        "ContinuousBackupsDescription": {"PointInTimeRecoveryDescription":
                                         {"PointInTimeRecoveryStatus": "ENABLED" if pitr else "DISABLED"}},
        "DeletionProtectionEnabled": deletion_protection,
        "AutoScaling": autoscaling,
        "Backups": [{"BackupName": n, "BackupCreationDateTime": NOW - timedelta(days=d),
                     "BackupSizeBytes": int(g * GiB), "BackupType": "USER"} for n, d, g in backups],
        "Replicas": [{"RegionName": "us-east-1"}] + [{"RegionName": r} for r in replicas] if replicas else [],
    }
    if prov:
        t["ProvisionedThroughput"] = {"ReadCapacityUnits": rcu, "WriteCapacityUnits": wcu}
    if stream:
        t["StreamSpecification"] = {"StreamEnabled": True}
        t["LatestStreamLabel"] = "2026-01-01T00:00:00.000"
    t["GlobalSecondaryIndexes"] = [
        {"IndexName": g, "IndexStatus": "ACTIVE", "IndexSizeBytes": int(gsize * GiB),
         "Projection": {"ProjectionType": "ALL"},
         **({"ProvisionedThroughput": {"ReadCapacityUnits": grcu, "WriteCapacityUnits": gwcu}} if prov else {})}
        for g, gsize, grcu, gwcu in gsis]
    return _ddb._table_to_resources(t)


# ---------------------------------------------------------------- DocumentDB

def docdb_cluster(name="c", *, members=(("w", "db.r5.large", True, 0),), engine="5.0.0", storage="standard",
                  status="available", age_days=365, tags=None, retention=1, snapshots=(), events=None):
    """members: (id, class, writer, promotion_tier). Returns [cluster, instances...]."""
    raw = {"DBClusterIdentifier": name, "DBClusterArn": f"arn:aws:rds:us-east-1:{ACCOUNT}:cluster:{name}",
           "Status": status, "ClusterCreateTime": NOW - timedelta(days=age_days), "EngineVersion": engine,
           "StorageType": storage, "BackupRetentionPeriod": retention,
           "TagList": [{"Key": k, "Value": v} for k, v in (tags or {}).items()],
           "DBClusterMembers": [{"DBInstanceIdentifier": m, "IsClusterWriter": w, "PromotionTier": tier}
                                for m, _, w, tier in members]}
    snaps = {name: [{"id": s, "created": NOW - timedelta(days=d), "type": "manual"} for s, d in snapshots]}
    ev = {name: [{"name": n, "time": NOW - timedelta(days=d)} for n, d in (events or [])]}
    cluster = _docdb._cluster_to_resource(raw, snaps, set(), ev)
    out = [cluster]
    for (m, cls, w, tier), member in zip(members, raw["DBClusterMembers"]):
        inst = {"DBInstanceIdentifier": m, "DBInstanceClass": cls,
                "DBInstanceArn": f"arn:aws:rds:us-east-1:{ACCOUNT}:db:{m}",
                "DBInstanceStatus": "available" if status == "available" else status,
                "InstanceCreateTime": NOW - timedelta(days=age_days)}
        out.append(_docdb._instance_to_resource(inst, member, cluster, {}))
    return out


# ---------------------------------------------------------------- context

def ctx_for(resources, data: dict) -> dict:
    """
    data: {resource ARN: {"Metric:Statistic": values}} where values is a number, a list (cycled), or
    (values, days, period). Returns the runner's rule context.
    """
    by_series: dict = {}
    for arn, metrics in data.items():
        res = next(r for r in resources if r.arn == arn)
        for k, spec in metrics.items():
            metric, stat = k.split(":")
            vals, days, period = spec if isinstance(spec, tuple) else (spec, 30, 300)
            by_series.setdefault(res.arn, []).append(
                series(vals, metric=metric, stat=stat, days=days, period=period, arn=res.arn))
    aggs = {arn: aggregate_resource(lst) for arn, lst in by_series.items()}
    ctx = {"by_arn": {r.arn: r for r in resources}, "aggs": aggs, "members": {}, "series": by_series}
    for r in resources:
        if r.parent_arn and r.resource_type in ("instance", "gsi", "replica"):
            ctx["members"].setdefault(r.parent_arn, []).append(r)
    return ctx


def agg_of(ctx, res) -> dict:
    return ctx["aggs"].get(res.arn, {})


def spike(value, per_day=1) -> list:
    """One day of 5-minute values: `value` in the first `per_day` intervals, 0 elsewhere."""
    return [value] * per_day + [0.0] * (DAY - per_day)
