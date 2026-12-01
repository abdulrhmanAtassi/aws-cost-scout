"""
collectors/cloudwatch.py
-------------------------
Fetches CloudWatch metrics for database resources.

In mock mode no AWS credentials are needed — data is loaded from
``tests/mock_data/cloudwatch_metrics.json``.

In live mode the collector calls ``cloudwatch.get_metric_statistics`` for each
resource ID and metric combination, covering the last 7 days with daily
(86 400-second) granularity.

Metrics collected
-----------------
For RDS instances:
  - CPUUtilization          (Percent)
  - DatabaseConnections     (Count)
  - FreeStorageSpace        (Bytes)

For DynamoDB tables:
  - ConsumedReadCapacityUnits  (Count)
  - ConsumedWriteCapacityUnits (Count)

Returned schema (``collect(resource_ids)``)
-------------------------------------------
{
    "<resource-id>": {
        "<MetricName>": [
            {
                "timestamp": str,   # ISO-8601 string
                "average":   float,
                "unit":      str,
            },
            ...
        ],
        ...
    },
    ...
}
"""

from datetime import datetime, timedelta, timezone
from typing import Any

from rich.console import Console

from aws_cost_scout.collectors.base_collector import BaseCollector

console = Console(stderr=True)

# Metrics fetched per resource type
_RDS_METRICS = ["CPUUtilization", "DatabaseConnections", "FreeStorageSpace"]
_DYNAMO_METRICS = ["ConsumedReadCapacityUnits", "ConsumedWriteCapacityUnits"]

# Look-back window and granularity
_LOOKBACK_DAYS = 7
_PERIOD_SECONDS = 86_400  # 1 day


class CloudWatchCollector(BaseCollector):
    """Collects CloudWatch metrics for a given set of resource IDs."""

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def collect(self, resource_ids: list[str] | None = None) -> dict[str, dict]:
        """
        Fetch metrics for the supplied resource IDs.

        In mock mode ``resource_ids`` is ignored — all resources in the
        fixture file are returned.

        Parameters
        ----------
        resource_ids : list[str] | None
            Identifiers of resources to fetch metrics for.
            For RDS this is the DBInstanceIdentifier;
            for DynamoDB this is the TableName.
            Pass *None* to return all available mock data.

        Returns
        -------
        dict
            Metrics keyed by resource ID then by metric name.
        """
        console.print("[bold cyan][*][/bold cyan] Collecting CloudWatch metrics…")

        if self.use_mock:
            result = self._collect_mock(resource_ids)
        else:
            result = self._collect_live(resource_ids or [])

        total_series = sum(len(v) for v in result.values())
        console.print(
            f"[green][+][/green] Retrieved metrics for [bold]{len(result)}[/bold] "
            f"resource(s) ([bold]{total_series}[/bold] metric series total)."
        )
        return result

    # ------------------------------------------------------------------
    # Mock path
    # ------------------------------------------------------------------

    def _collect_mock(self, resource_ids: list[str] | None) -> dict[str, dict]:
        """Load pre-baked metrics from the JSON fixture, filtering by resource_ids."""
        raw: dict[str, Any] = self._load_mock("cloudwatch_metrics.json")

        # Strip the internal comment key if present
        raw.pop("_comment", None)

        if resource_ids is not None:
            raw = {rid: raw[rid] for rid in resource_ids if rid in raw}

        # Normalise each datapoint to the project schema
        normalised: dict[str, dict] = {}
        for resource_id, metrics in raw.items():
            normalised[resource_id] = {
                metric_name: [
                    {
                        "timestamp": dp.get("Timestamp", ""),
                        "average":   dp.get("Average", 0.0),
                        "unit":      dp.get("Unit", ""),
                    }
                    for dp in datapoints
                ]
                for metric_name, datapoints in metrics.items()
            }

        return normalised

    # ------------------------------------------------------------------
    # Live path
    # ------------------------------------------------------------------

    def _collect_live(self, resource_ids: list[str]) -> dict[str, dict]:
        """Call CloudWatch APIs for real metrics."""
        self._require_session()
        client = self.session.client("cloudwatch")

        end_time = datetime.now(tz=timezone.utc)
        start_time = end_time - timedelta(days=_LOOKBACK_DAYS)

        result: dict[str, dict] = {}

        for resource_id in resource_ids:
            # Determine metric set: DynamoDB tables use capacity metrics;
            # everything else is assumed to be an RDS instance.
            metrics = (
                _DYNAMO_METRICS
                if self._is_dynamodb_resource(resource_id, client)
                else _RDS_METRICS
            )

            result[resource_id] = {}
            for metric_name in metrics:
                namespace, dimension = self._resolve_namespace_and_dimension(
                    resource_id, metric_name
                )
                response = client.get_metric_statistics(
                    Namespace=namespace,
                    MetricName=metric_name,
                    Dimensions=[dimension],
                    StartTime=start_time,
                    EndTime=end_time,
                    Period=_PERIOD_SECONDS,
                    Statistics=["Average"],
                )
                datapoints = sorted(
                    response.get("Datapoints", []),
                    key=lambda dp: dp["Timestamp"],
                )
                result[resource_id][metric_name] = [
                    {
                        "timestamp": dp["Timestamp"].isoformat(),
                        "average":   dp.get("Average", 0.0),
                        "unit":      dp.get("Unit", ""),
                    }
                    for dp in datapoints
                ]

        return result

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_dynamodb_resource(self, resource_id: str, client) -> bool:
        """
        Heuristically decide if a resource ID belongs to DynamoDB by checking
        whether CloudWatch has ConsumedReadCapacityUnits for it.
        """
        try:
            response = client.list_metrics(
                Namespace="AWS/DynamoDB",
                MetricName="ConsumedReadCapacityUnits",
                Dimensions=[{"Name": "TableName", "Value": resource_id}],
            )
            return len(response.get("Metrics", [])) > 0
        except Exception:
            return False

    def _resolve_namespace_and_dimension(
        self, resource_id: str, metric_name: str
    ) -> tuple[str, dict]:
        """Return the CloudWatch namespace and dimension dict for a metric."""
        if metric_name in _DYNAMO_METRICS:
            return (
                "AWS/DynamoDB",
                {"Name": "TableName", "Value": resource_id},
            )
        # Default: RDS
        return (
            "AWS/RDS",
            {"Name": "DBInstanceIdentifier", "Value": resource_id},
        )
