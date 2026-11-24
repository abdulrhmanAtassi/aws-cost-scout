"""
collectors/dynamodb.py
----------------------
Collects DynamoDB tables and turns them into Resource objects.

Mock mode : reads tests/mock_data/dynamodb_tables.json
Live mode : dynamodb.list_tables -> dynamodb.describe_table (+ tags)
"""

from datetime import datetime

from aws_cost_scout.collectors.base_collector import BaseCollector
from aws_cost_scout.models import Resource, MetricSpec


def _parse_time(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class DynamoDBCollector(BaseCollector):
    service = "dynamodb"

    def __init__(self, session=None, use_mock=False, region="us-east-1"):
        super().__init__(session, use_mock)
        self.region = region

    # ------------------------------------------------------------------
    # 1. Inventory
    # ------------------------------------------------------------------

    def collect(self) -> list[Resource]:
        if self.use_mock:
            tables = self._load_mock("dynamodb_tables.json")["Tables"].values()
            return [self._to_resource(t, t.get("Tags", [])) for t in tables]

        self._require_session()
        client = self.session.client("dynamodb")

        # Step 1: list_tables only returns names, page by page.
        names = []
        for page in client.get_paginator("list_tables").paginate():
            names.extend(page["TableNames"])

        # Step 2: describe each table to get its details.
        resources = []
        for name in names:
            table = client.describe_table(TableName=name)["Table"]
            tags = self._get_tags(client, table.get("TableArn"))
            resources.append(self._to_resource(table, tags))
        return resources

    def _get_tags(self, client, arn) -> list:
        """Tags need a separate call; don't fail the scan if it's not allowed."""
        if not arn:
            return []
        try:
            return client.list_tags_of_resource(ResourceArn=arn).get("Tags", [])
        except Exception:
            return []

    # ------------------------------------------------------------------
    # 2. Translation: raw AWS dict -> Resource
    # ------------------------------------------------------------------

    def _to_resource(self, t: dict, raw_tags: list) -> Resource:
        name = t["TableName"]
        throughput = t.get("ProvisionedThroughput", {})

        return Resource(
            arn=t.get("TableArn", f"arn:aws:dynamodb:{self.region}:000000000000:table/{name}"),
            id=name,
            service="dynamodb",
            region=self.region,
            status=t.get("TableStatus", ""),
            created_at=_parse_time(t.get("CreationDateTime")),
            config={
                # Old provisioned tables often have no BillingModeSummary at all.
                "billing_mode": t.get("BillingModeSummary", {}).get("BillingMode", "PROVISIONED"),
                "rcu": throughput.get("ReadCapacityUnits", 0),
                "wcu": throughput.get("WriteCapacityUnits", 0),
                "size_bytes": t.get("TableSizeBytes", 0),
                "item_count": t.get("ItemCount", 0),
                "table_class": t.get("TableClassSummary", {}).get("TableClass", "STANDARD"),
                "deletion_protection": t.get("DeletionProtectionEnabled", False),
                "gsis": [
                    {
                        "name": g.get("IndexName"),
                        "rcu": g.get("ProvisionedThroughput", {}).get("ReadCapacityUnits", 0),
                        "wcu": g.get("ProvisionedThroughput", {}).get("WriteCapacityUnits", 0),
                        "size_bytes": g.get("IndexSizeBytes", 0),
                    }
                    for g in t.get("GlobalSecondaryIndexes", [])
                ],
            },
            tags={tag["Key"]: tag["Value"] for tag in raw_tags},
        )

    # ------------------------------------------------------------------
    # 3. Which metrics this table needs (for D1)
    # ------------------------------------------------------------------

    def metric_specs(self, res: Resource) -> list[MetricSpec]:
        dims = (("TableName", res.id),)
        return [
            MetricSpec("AWS/DynamoDB", "ConsumedReadCapacityUnits",  dims, "Sum", 86400, 30),
            MetricSpec("AWS/DynamoDB", "ConsumedWriteCapacityUnits", dims, "Sum", 86400, 30),
        ]