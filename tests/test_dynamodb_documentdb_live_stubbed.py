"""
Live collector paths against botocore Stubber.

Stubber validates every request against the real AWS service models, so these
tests catch wrong operation names, parameter names and enum values without
network access or credentials.
"""

from datetime import datetime, timezone

import boto3
from botocore.stub import ANY, Stubber

from aws_cost_scout.collectors.documentdb import DocumentDBCollector
from aws_cost_scout.collectors.dynamodb import DynamoDBCollector, ce_reserved_capacity_recommendation

UTC = timezone.utc
REGION = "us-east-1"


class StubSession:
    def __init__(self):
        self._clients, self.stubbers = {}, {}

    def add(self, name, region=REGION):
        c = boto3.client(name, region_name=region, aws_access_key_id="x", aws_secret_access_key="y")
        st = Stubber(c)
        self._clients[(name, region)] = c
        self.stubbers[(name, region)] = st
        return st

    def client(self, name, region_name=None):
        return self._clients[(name, region_name or REGION)]

    def activate(self):
        for s in self.stubbers.values():
            s.activate()

    def verify(self):
        for s in self.stubbers.values():
            s.assert_no_pending_responses()


def test_dynamodb_live_describe():
    s = StubSession()
    sts, ddb, aas = s.add("sts"), s.add("dynamodb"), s.add("application-autoscaling")
    arn = "arn:aws:dynamodb:us-east-1:123456789012:table/orders"
    sts.add_response("get_caller_identity", {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/scout", "UserId": "AIDAEXAMPLEUSERID"})
    aas.add_response("describe_scalable_targets", {"ScalableTargets": [{
        "ServiceNamespace": "dynamodb", "ResourceId": "table/orders",
        "ScalableDimension": "dynamodb:table:ReadCapacityUnits", "MinCapacity": 5, "MaxCapacity": 100,
        "RoleARN": "arn:aws:iam::123456789012:role/aas", "CreationTime": datetime(2024, 1, 1, tzinfo=UTC)}]},
        {"ServiceNamespace": "dynamodb"})
    aas.add_response("describe_scaling_policies", {"ScalingPolicies": [{
        "PolicyARN": "arn:aws:autoscaling:us-east-1:123456789012:scalingPolicy:x", "PolicyName": "read-policy", "ServiceNamespace": "dynamodb", "ResourceId": "table/orders",
        "ScalableDimension": "dynamodb:table:ReadCapacityUnits", "PolicyType": "TargetTrackingScaling",
        "TargetTrackingScalingPolicyConfiguration": {"TargetValue": 70.0},
        "CreationTime": datetime(2024, 1, 1, tzinfo=UTC)}]}, {"ServiceNamespace": "dynamodb"})
    ddb.add_response("list_tables", {"TableNames": ["orders"]}, {})
    ddb.add_response("describe_table", {"Table": {
        "TableName": "orders", "TableArn": arn, "TableStatus": "ACTIVE",
        "CreationDateTime": datetime(2023, 1, 1, tzinfo=UTC), "TableSizeBytes": 10, "ItemCount": 1,
        "ProvisionedThroughput": {"ReadCapacityUnits": 50, "WriteCapacityUnits": 10},
        "BillingModeSummary": {"BillingMode": "PROVISIONED"},
        "GlobalSecondaryIndexes": [{"IndexName": "by-day", "IndexArn": arn + "/index/by-day", "IndexStatus": "ACTIVE",
                                    "ProvisionedThroughput": {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5},
                                    "IndexSizeBytes": 1, "ItemCount": 1}],
        "Replicas": [{"RegionName": "us-east-1"}, {"RegionName": "eu-west-1"}],
        "StreamSpecification": {"StreamEnabled": True, "StreamViewType": "KEYS_ONLY"},
        "LatestStreamLabel": "2024-01-01T00:00:00.000"}}, {"TableName": "orders"})
    ddb.add_response("list_tags_of_resource", {"Tags": [{"Key": "env", "Value": "prod"}], "NextToken": "n"},
                     {"ResourceArn": arn})
    ddb.add_response("list_tags_of_resource", {"Tags": [{"Key": "team", "Value": "a"}]},
                     {"ResourceArn": arn, "NextToken": "n"})
    ddb.add_response("describe_time_to_live", {"TimeToLiveDescription": {"TimeToLiveStatus": "ENABLED"}},
                     {"TableName": "orders"})
    ddb.add_response("describe_continuous_backups", {"ContinuousBackupsDescription": {
        "ContinuousBackupsStatus": "ENABLED",
        "PointInTimeRecoveryDescription": {"PointInTimeRecoveryStatus": "ENABLED"}}}, {"TableName": "orders"})
    ddb.add_client_error("list_backups", "AccessDeniedException", "no",
                         expected_params={"TableName": "orders", "BackupType": "USER"})
    s.activate()

    col = DynamoDBCollector(session=s, use_mock=False, region=REGION)
    resources = col.collect()
    s.verify()

    t = next(r for r in resources if r.resource_type == "dynamodb:table")
    assert t.tags == {"env": "prod", "team": "a"}
    assert t.config["pitr_status"] == "ENABLED" and t.config["ttl_status"] == "ENABLED"
    assert t.config["autoscaling"]["read"] == {"min": 5, "max": 100, "target": 70.0}
    assert t.config["backups"] == [] and any("ListBackups" in w for w in col.warnings)
    assert {r.resource_type for r in resources} == {"dynamodb:table", "dynamodb:gsi", "dynamodb:replica"}
    specs = col.metric_specs(t)
    assert any(sp.metric == "SuccessfulRequestLatency" and ("Operation", "GetRecords") in sp.dimensions
               for sp in specs)


def test_ce_reserved_capacity_request_is_valid():
    s = StubSession()
    ce = s.add("ce")
    ce.add_response("get_reservation_purchase_recommendation", {"Recommendations": [{
        "RecommendationDetails": [{"EstimatedMonthlySavingsAmount": "12.5",
                                   "InstanceDetails": {}}]}]},
        {"Service": "Amazon DynamoDB Service", "LookbackPeriodInDays": "SIXTY_DAYS",
         "TermInYears": "ONE_YEAR", "PaymentOption": "PARTIAL_UPFRONT"})
    s.activate()
    rec = ce_reserved_capacity_recommendation(s, REGION)
    assert rec == {"monthly_savings": 12.5, "scope": "account", "details": 0}


def test_documentdb_live_describe():
    s = StubSession()
    docdb, ct = s.add("docdb"), s.add("cloudtrail")
    carn = "arn:aws:rds:us-east-1:123456789012:cluster:c1"
    iarn = "arn:aws:rds:us-east-1:123456789012:db:i1"
    flt = [{"Name": "engine", "Values": ["docdb"]}]
    docdb.add_response("describe_db_clusters", {"DBClusters": [{
        "DBClusterIdentifier": "c1", "DBClusterArn": carn, "Engine": "docdb", "EngineVersion": "5.0.0",
        "Status": "available", "BackupRetentionPeriod": 3, "StorageType": "iopt1",
        "ClusterCreateTime": datetime(2023, 1, 1, tzinfo=UTC),
        "DBClusterMembers": [{"DBInstanceIdentifier": "i1", "IsClusterWriter": True, "PromotionTier": 1}]}]},
        {"Filters": flt})
    docdb.add_response("describe_db_instances", {"DBInstances": [{
        "DBInstanceIdentifier": "i1", "DBInstanceArn": iarn, "DBInstanceClass": "db.r6g.large",
        "Engine": "docdb", "DBInstanceStatus": "available",
        "InstanceCreateTime": datetime(2023, 1, 1, tzinfo=UTC)}]}, {"Filters": flt})
    docdb.add_response("describe_db_cluster_snapshots", {"DBClusterSnapshots": [{
        "DBClusterSnapshotIdentifier": "s1", "DBClusterIdentifier": "c1",
        "SnapshotCreateTime": datetime(2024, 1, 1, tzinfo=UTC), "SnapshotType": "manual"}]},
        {"SnapshotType": "manual", "Filters": flt})
    docdb.add_response("describe_global_clusters", {"GlobalClusters": []}, {})
    docdb.add_response("list_tags_for_resource", {"TagList": [{"Key": "env", "Value": "dev"}]},
                       {"ResourceName": carn})
    docdb.add_response("list_tags_for_resource", {"TagList": []}, {"ResourceName": iarn})
    ct.add_response("lookup_events", {"Events": [
        {"EventName": "ModifyDBInstance", "EventTime": datetime(2026, 11, 1, tzinfo=UTC)},
        {"EventName": "DescribeDBInstances", "EventTime": datetime(2026, 11, 2, tzinfo=UTC)}]},
        {"LookupAttributes": [{"AttributeKey": "ResourceName", "AttributeValue": "c1"}],
         "StartTime": ANY, "EndTime": ANY})
    ct.add_response("lookup_events", {"Events": []},
                    {"LookupAttributes": [{"AttributeKey": "ResourceName", "AttributeValue": "i1"}],
                     "StartTime": ANY, "EndTime": ANY})
    s.activate()

    col = DocumentDBCollector(session=s, use_mock=False, region=REGION)
    resources = col.collect()
    s.verify()
    cl = next(r for r in resources if r.resource_type == "docdb:cluster")
    inst = next(r for r in resources if r.resource_type == "docdb:instance")
    assert cl.tags == {"env": "dev"} and cl.config["storage_type"] == "iopt1"
    assert cl.config["manual_snapshots"][0]["id"] == "s1"
    assert [e["name"] for e in cl.config["events"]] == ["ModifyDBInstance"]
    assert inst.tags == {"env": "dev"}, "instances inherit cluster tags when they have none"
    assert inst.config["is_writer"] and inst.parent_arn == carn
    assert len(col.metric_specs(inst)) == 13 and len(col.metric_specs(cl)) == 6
