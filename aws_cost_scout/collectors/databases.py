"""
collectors/databases.py
------------------------
Collects RDS instance and DynamoDB table metadata.

In mock mode no AWS credentials are needed — data is loaded from
``tests/mock_data/rds_instances.json`` and ``tests/mock_data/dynamodb_tables.json``.

In live mode the collector calls:
  - ``rds.describe_db_instances``       → RDS instances
  - ``dynamodb.list_tables``            → table names
  - ``dynamodb.describe_table``         → per-table detail

Returned schema (``collect()``)
--------------------------------
{
    "rds": [
        {
            "id":               str,   # DBInstanceIdentifier
            "class":            str,   # e.g. "db.m5.large"
            "engine":           str,   # e.g. "mysql"
            "engine_version":   str,
            "status":           str,
            "multi_az":         bool,
            "storage_gb":       int,
            "storage_type":     str,
            "endpoint":         str,
            "port":             int,
            "tags":             dict,  # {key: value}
        },
        ...
    ],
    "dynamodb": [
        {
            "id":               str,   # TableName
            "status":           str,
            "size_bytes":       int,
            "item_count":       int,
            "billing_mode":     str,
            "read_capacity":    int,
            "write_capacity":   int,
            "tags":             dict,
        },
        ...
    ],
}
"""

from rich.console import Console

from aws_cost_scout.collectors.base_collector import BaseCollector

console = Console(stderr=True)


class DatabaseCollector(BaseCollector):
    """Collects RDS and DynamoDB resource metadata."""

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def collect(self) -> dict:
        """
        Return normalised metadata for all RDS instances and DynamoDB tables.

        Returns
        -------
        dict
            Keys: ``"rds"`` (list) and ``"dynamodb"`` (list).
        """
        console.print("[bold cyan][*][/bold cyan] Collecting database resources…")

        rds_data = self._collect_rds()
        dynamo_data = self._collect_dynamodb()

        console.print(
            f"[green][+][/green] Found [bold]{len(rds_data)}[/bold] RDS instance(s) "
            f"and [bold]{len(dynamo_data)}[/bold] DynamoDB table(s)."
        )

        return {"rds": rds_data, "dynamodb": dynamo_data}

    # ------------------------------------------------------------------
    # RDS
    # ------------------------------------------------------------------

    def _collect_rds(self) -> list[dict]:
        """Return a list of normalised RDS instance records."""
        if self.use_mock:
            raw = self._load_mock("rds_instances.json")
            instances = raw.get("DBInstances", [])
        else:
            self._require_session()
            client = self.session.client("rds")
            paginator = client.get_paginator("describe_db_instances")
            instances = []
            for page in paginator.paginate():
                instances.extend(page.get("DBInstances", []))

        return [self._normalise_rds(inst) for inst in instances]

    def _normalise_rds(self, raw: dict) -> dict:
        """Map a raw boto3 DBInstance dict to the project's clean schema."""
        endpoint = raw.get("Endpoint", {})
        tags = {t["Key"]: t["Value"] for t in raw.get("Tags", [])}

        return {
            "id":             raw.get("DBInstanceIdentifier", ""),
            "class":          raw.get("DBInstanceClass", ""),
            "engine":         raw.get("Engine", ""),
            "engine_version": raw.get("EngineVersion", ""),
            "status":         raw.get("DBInstanceStatus", ""),
            "multi_az":       raw.get("MultiAZ", False),
            "storage_gb":     raw.get("AllocatedStorage", 0),
            "storage_type":   raw.get("StorageType", ""),
            "endpoint":       endpoint.get("Address", ""),
            "port":           endpoint.get("Port", 0),
            "tags":           tags,
        }

    # ------------------------------------------------------------------
    # DynamoDB
    # ------------------------------------------------------------------

    def _collect_dynamodb(self) -> list[dict]:
        """Return a list of normalised DynamoDB table records."""
        if self.use_mock:
            raw = self._load_mock("dynamodb_tables.json")
            table_details = raw.get("Tables", {})
            return [self._normalise_dynamodb(t) for t in table_details.values()]

        self._require_session()
        client = self.session.client("dynamodb")

        # Paginate through all table names then describe each one
        paginator = client.get_paginator("list_tables")
        table_names: list[str] = []
        for page in paginator.paginate():
            table_names.extend(page.get("TableNames", []))

        tables = []
        for name in table_names:
            response = client.describe_table(TableName=name)
            tables.append(self._normalise_dynamodb(response.get("Table", {})))

        return tables

    def _normalise_dynamodb(self, raw: dict) -> dict:
        """Map a raw boto3 Table dict to the project's clean schema."""
        throughput = raw.get("ProvisionedThroughput", {})
        billing = raw.get("BillingModeSummary", {})
        tags = {t["Key"]: t["Value"] for t in raw.get("Tags", [])}

        return {
            "id":             raw.get("TableName", ""),
            "status":         raw.get("TableStatus", ""),
            "size_bytes":     raw.get("TableSizeBytes", 0),
            "item_count":     raw.get("ItemCount", 0),
            "billing_mode":   billing.get("BillingMode", "PROVISIONED"),
            "read_capacity":  throughput.get("ReadCapacityUnits", 0),
            "write_capacity": throughput.get("WriteCapacityUnits", 0),
            "tags":           tags,
        }
