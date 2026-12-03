"""Collectors: live path against botocore Stubber (no AWS), mock path, metric shopping list."""

from datetime import datetime, timezone

import boto3
from botocore.stub import ANY, Stubber

from aws_cost_scout.collectors.base import BaseCollector
from aws_cost_scout.collectors.documentdb import DocumentDBCollector
from aws_cost_scout.collectors.dynamodb import DynamoDBCollector

ACCOUNT = "123456789012"
T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


class StubSession:
    """Hands out real boto3 clients wrapped in Stubbers; one client per service."""

    def __init__(self):
        self._s = boto3.Session(aws_access_key_id="x", aws_secret_access_key="x", region_name="us-east-1")
        self.clients, self.stubs = {}, {}

    def client(self, name, region_name=None):
        if name not in self.clients:
            self.clients[name] = self._s.client(name, region_name=region_name or "us-east-1")
            self.stubs[name] = Stubber(self.clients[name])
            self.stubs[name].activate()
        return self.clients[name]

    def stub(self, name):
        self.client(name)
        return self.stubs[name]


def test_collectors_inherit_from_base():
    assert issubclass(DynamoDBCollector, BaseCollector) and issubclass(DocumentDBCollector, BaseCollector)


def test_dynamodb_live_collect():
    s = StubSession()
    arn = f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/orders"
    aas = s.stub("application-autoscaling")
    aas.add_response("describe_scalable_targets", {"ScalableTargets": [{
        "ServiceNamespace": "dynamodb", "ResourceId": "table/orders",
        "ScalableDimension": "dynamodb:table:ReadCapacityUnits", "MinCapacity": 5, "MaxCapacity": 100,
        "RoleARN": f"arn:aws:iam::{ACCOUNT}:role/x", "CreationTime": T0}]}, {"ServiceNamespace": "dynamodb"})
    aas.add_response("describe_scaling_policies", {"ScalingPolicies": [{
        "PolicyARN": f"arn:aws:autoscaling:us-east-1:{ACCOUNT}:scalingPolicy:x", "PolicyName": "p",
        "ServiceNamespace": "dynamodb", "ResourceId": "table/orders",
        "ScalableDimension": "dynamodb:table:ReadCapacityUnits", "PolicyType": "TargetTrackingScaling",
        "TargetTrackingScalingPolicyConfiguration": {"TargetValue": 70.0}, "CreationTime": T0}]},
        {"ServiceNamespace": "dynamodb"})
    ddb = s.stub("dynamodb")
    ddb.add_response("list_tables", {"TableNames": ["orders"]}, {})
    ddb.add_response("describe_table", {"Table": {
        "TableName": "orders", "TableArn": arn, "TableStatus": "ACTIVE", "CreationDateTime": T0,
        "TableSizeBytes": 2048, "ItemCount": 10,
        "ProvisionedThroughput": {"ReadCapacityUnits": 10, "WriteCapacityUnits": 5},
        "BillingModeSummary": {"BillingMode": "PROVISIONED"},
        "GlobalSecondaryIndexes": [{"IndexName": "by-customer", "IndexStatus": "ACTIVE", "IndexSizeBytes": 512,
                                    "ProvisionedThroughput": {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5}}],
        "Replicas": [{"RegionName": "us-east-1"}, {"RegionName": "eu-west-1"}]}}, {"TableName": "orders"})
    ddb.add_response("list_tags_of_resource", {"Tags": [{"Key": "env", "Value": "prod"}]}, {"ResourceArn": arn})
    ddb.add_response("describe_time_to_live", {"TimeToLiveDescription": {"TimeToLiveStatus": "ENABLED"}},
                     {"TableName": "orders"})
    ddb.add_client_error("describe_continuous_backups", "AccessDeniedException", expected_params={"TableName": "orders"})
    ddb.add_response("list_backups", {"BackupSummaries": [{"BackupName": "backup-1", "BackupCreationDateTime": T0,
                                                           "BackupSizeBytes": 100, "BackupType": "USER"}]},
                     {"TableName": "orders", "BackupType": "USER"})

    c = DynamoDBCollector(session=s, region="us-east-1")
    res = {r.resource_type: r for r in c.collect()}
    t, g, rep = res["table"], res["gsi"], res["replica"]
    assert t.tags == {"env": "prod"} and t.config["ttl_status"] == "ENABLED"
    assert t.config["autoscaling"]["read"] == {"min": 5, "max": 100, "target": 70.0}
    assert t.config["pitr_status"] == "DISABLED" and any("ContinuousBackups" in w for w in c.warnings)
    assert t.config["backups"][0]["name"] == "backup-1"
    assert g.parent_arn == arn and g.config["rcu"] == 5
    assert rep.region == "eu-west-1" and rep.arn == f"arn:aws:dynamodb:eu-west-1:{ACCOUNT}:table/orders"
    for stub in s.stubs.values():
        stub.assert_no_pending_responses()

    keys = {(m.metric, m.statistic, m.period_s) for m in c.metric_specs(t)}
    assert ("ProvisionedReadCapacityUnits", "Minimum", 3600) in keys       # D9 hourly minima
    assert ("ConsumedReadCapacityUnits", "Sum", 300) in keys
    assert all(m.metric != "ReadThrottleEvents" for m in c.metric_specs(rep))


def test_documentdb_live_collect():
    s = StubSession()
    carn = f"arn:aws:rds:us-east-1:{ACCOUNT}:cluster:docs"
    iarn = f"arn:aws:rds:us-east-1:{ACCOUNT}:db:docs-1"
    d = s.stub("docdb")
    d.add_response("describe_db_clusters", {"DBClusters": [{
        "DBClusterIdentifier": "docs", "DBClusterArn": carn, "Engine": "docdb", "EngineVersion": "5.0.0",
        "Status": "available", "ClusterCreateTime": T0, "BackupRetentionPeriod": 7, "StorageType": "standard",
        "DBClusterMembers": [{"DBInstanceIdentifier": "docs-1", "IsClusterWriter": True, "PromotionTier": 1}]}]},
        {"Filters": ANY})
    d.add_response("describe_db_instances", {"DBInstances": [{
        "DBInstanceIdentifier": "docs-1", "DBInstanceArn": iarn, "DBInstanceClass": "db.r6g.large",
        "Engine": "docdb", "DBInstanceStatus": "available", "InstanceCreateTime": T0}]}, {"Filters": ANY})
    d.add_response("describe_db_cluster_snapshots", {"DBClusterSnapshots": [{
        "DBClusterIdentifier": "docs", "DBClusterSnapshotIdentifier": "manual-1", "SnapshotCreateTime": T0,
        "SnapshotType": "manual"}]}, {"SnapshotType": "manual", "Filters": ANY})
    d.add_client_error("describe_global_clusters", "AccessDenied")
    d.add_response("list_tags_for_resource", {"TagList": [{"Key": "env", "Value": "prod"}]}, {"ResourceName": carn})
    d.add_response("list_tags_for_resource", {"TagList": []}, {"ResourceName": iarn})
    ct = s.stub("cloudtrail")
    ct.add_response("lookup_events", {"Events": [{"EventName": "ModifyDBInstance", "EventTime": T0}]})
    ct.add_response("lookup_events", {"Events": []})

    c = DocumentDBCollector(session=s, region="us-east-1")
    cl, inst = c.collect()
    assert cl.resource_type == "cluster" and cl.config["manual_snapshots"][0]["id"] == "manual-1"
    assert any("DescribeGlobalClusters" in w for w in c.warnings)
    assert inst.parent_arn == carn and inst.config["writer"] and inst.tags == {"env": "prod"}   # inherits tags
    assert cl.config["events"] == [{"name": "ModifyDBInstance", "time": T0}]          # CloudTrail, per resource
    for stub in s.stubs.values():
        stub.assert_no_pending_responses()
    assert any(m.metric == "VolumeBytesUsed" for m in c.metric_specs(cl))
    assert all(m.metric != "DBInstanceReplicaLag" for m in c.metric_specs(inst))              # writer: no lag


def test_mock_inventories_load():
    ddb = DynamoDBCollector(use_mock=True).collect()
    doc = DocumentDBCollector(use_mock=True).collect()
    assert {r.resource_type for r in ddb} == {"table", "gsi", "replica"}
    assert {r.resource_type for r in doc} == {"cluster", "instance"}
