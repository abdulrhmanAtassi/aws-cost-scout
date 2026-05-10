"""
tests/test_collectors.py
------------------------
Unit tests for DatabaseCollector and CloudWatchCollector in mock mode.

Run with:
    pytest tests/test_collectors.py -v
"""

import pytest
from rich.console import Console

from aws_cost_scout.collectors.databases import DatabaseCollector
from aws_cost_scout.collectors.cloudwatch import CloudWatchCollector

console = Console()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def db_data():
    """Return the result of DatabaseCollector.collect() in mock mode."""
    collector = DatabaseCollector(use_mock=True)
    return collector.collect()


@pytest.fixture
def rds_ids(db_data):
    return [inst["id"] for inst in db_data["rds"]]


@pytest.fixture
def dynamo_ids(db_data):
    return [table["id"] for table in db_data["dynamodb"]]


@pytest.fixture
def all_resource_ids(rds_ids, dynamo_ids):
    return rds_ids + dynamo_ids


@pytest.fixture
def cw_data(all_resource_ids):
    """Return CloudWatch metrics for all collected resources in mock mode."""
    collector = CloudWatchCollector(use_mock=True)
    return collector.collect(all_resource_ids)


# ---------------------------------------------------------------------------
# DatabaseCollector — structure tests
# ---------------------------------------------------------------------------

class TestDatabaseCollectorStructure:

    def test_collect_returns_dict_with_rds_and_dynamodb_keys(self, db_data):
        assert "rds" in db_data
        assert "dynamodb" in db_data

    def test_rds_is_a_list(self, db_data):
        assert isinstance(db_data["rds"], list)

    def test_dynamodb_is_a_list(self, db_data):
        assert isinstance(db_data["dynamodb"], list)

    def test_rds_has_three_instances(self, db_data):
        assert len(db_data["rds"]) == 3

    def test_dynamodb_has_three_tables(self, db_data):
        assert len(db_data["dynamodb"]) == 3


# ---------------------------------------------------------------------------
# DatabaseCollector — RDS field tests
# ---------------------------------------------------------------------------

class TestRDSFields:

    REQUIRED_FIELDS = {
        "id", "class", "engine", "engine_version",
        "status", "multi_az", "storage_gb", "storage_type",
        "endpoint", "port", "tags",
    }

    def test_rds_instances_have_required_fields(self, db_data):
        for inst in db_data["rds"]:
            missing = self.REQUIRED_FIELDS - inst.keys()
            assert not missing, f"Instance {inst.get('id')} missing fields: {missing}"

    def test_rds_ids_are_non_empty_strings(self, db_data):
        for inst in db_data["rds"]:
            assert isinstance(inst["id"], str) and inst["id"]

    def test_rds_engines_are_valid(self, db_data):
        valid_engines = {"mysql", "postgres", "aurora", "aurora-mysql",
                         "aurora-postgresql", "mariadb", "oracle-ee", "sqlserver-ex"}
        for inst in db_data["rds"]:
            assert inst["engine"] in valid_engines, (
                f"Unexpected engine: {inst['engine']}"
            )

    def test_rds_storage_gb_is_positive_int(self, db_data):
        for inst in db_data["rds"]:
            assert isinstance(inst["storage_gb"], int)
            assert inst["storage_gb"] > 0

    def test_rds_multi_az_is_bool(self, db_data):
        for inst in db_data["rds"]:
            assert isinstance(inst["multi_az"], bool)

    def test_rds_tags_is_dict(self, db_data):
        for inst in db_data["rds"]:
            assert isinstance(inst["tags"], dict)

    def test_rds_contains_expected_instance_ids(self, db_data):
        ids = {inst["id"] for inst in db_data["rds"]}
        assert "prod-mysql-large" in ids
        assert "staging-postgres-medium" in ids
        assert "dev-mysql-small" in ids


# ---------------------------------------------------------------------------
# DatabaseCollector — DynamoDB field tests
# ---------------------------------------------------------------------------

class TestDynamoDBFields:

    REQUIRED_FIELDS = {
        "id", "status", "size_bytes", "item_count",
        "billing_mode", "read_capacity", "write_capacity", "tags",
    }

    def test_dynamodb_tables_have_required_fields(self, db_data):
        for table in db_data["dynamodb"]:
            missing = self.REQUIRED_FIELDS - table.keys()
            assert not missing, f"Table {table.get('id')} missing fields: {missing}"

    def test_dynamodb_ids_are_non_empty_strings(self, db_data):
        for table in db_data["dynamodb"]:
            assert isinstance(table["id"], str) and table["id"]

    def test_dynamodb_capacities_are_non_negative(self, db_data):
        for table in db_data["dynamodb"]:
            assert table["read_capacity"] >= 0
            assert table["write_capacity"] >= 0

    def test_dynamodb_contains_expected_table_names(self, db_data):
        ids = {t["id"] for t in db_data["dynamodb"]}
        assert "orders" in ids
        assert "user-sessions" in ids
        assert "product-catalog" in ids


# ---------------------------------------------------------------------------
# CloudWatchCollector — structure tests
# ---------------------------------------------------------------------------

class TestCloudWatchCollectorStructure:

    def test_collect_returns_dict(self, cw_data):
        assert isinstance(cw_data, dict)

    def test_metrics_exist_for_every_resource(self, cw_data, all_resource_ids):
        for rid in all_resource_ids:
            assert rid in cw_data, f"No metrics returned for resource: {rid}"

    def test_each_resource_has_at_least_one_metric_series(self, cw_data):
        for rid, metrics in cw_data.items():
            assert len(metrics) > 0, f"No metric series for resource: {rid}"


# ---------------------------------------------------------------------------
# CloudWatchCollector — RDS metric tests
# ---------------------------------------------------------------------------

class TestCloudWatchRDSMetrics:

    def test_rds_resources_have_cpu_utilization(self, cw_data, rds_ids):
        for rid in rds_ids:
            assert "CPUUtilization" in cw_data[rid], (
                f"CPUUtilization missing for {rid}"
            )

    def test_rds_resources_have_database_connections(self, cw_data, rds_ids):
        for rid in rds_ids:
            assert "DatabaseConnections" in cw_data[rid]

    def test_rds_resources_have_free_storage(self, cw_data, rds_ids):
        for rid in rds_ids:
            assert "FreeStorageSpace" in cw_data[rid]

    def test_cpu_datapoints_have_required_keys(self, cw_data, rds_ids):
        for rid in rds_ids:
            for dp in cw_data[rid]["CPUUtilization"]:
                assert "timestamp" in dp
                assert "average" in dp
                assert "unit" in dp

    def test_cpu_averages_are_floats(self, cw_data, rds_ids):
        for rid in rds_ids:
            for dp in cw_data[rid]["CPUUtilization"]:
                assert isinstance(dp["average"], float)

    def test_cpu_unit_is_percent(self, cw_data, rds_ids):
        for rid in rds_ids:
            for dp in cw_data[rid]["CPUUtilization"]:
                assert dp["unit"] == "Percent"

    def test_each_rds_resource_has_seven_cpu_datapoints(self, cw_data, rds_ids):
        for rid in rds_ids:
            assert len(cw_data[rid]["CPUUtilization"]) == 7, (
                f"Expected 7 datapoints for {rid}"
            )

    # Scenario assertions: verify the CPU patterns match the mock intent
    def test_prod_mysql_large_is_idle(self, cw_data):
        """prod-mysql-large should have very low CPU (idle scenario)."""
        datapoints = cw_data["prod-mysql-large"]["CPUUtilization"]
        avg_cpu = sum(dp["average"] for dp in datapoints) / len(datapoints)
        assert avg_cpu < 10, f"Expected idle CPU (<10%), got {avg_cpu:.1f}%"

    def test_staging_postgres_is_over_provisioned(self, cw_data):
        """staging-postgres-medium should have moderate CPU (over-provisioned)."""
        datapoints = cw_data["staging-postgres-medium"]["CPUUtilization"]
        avg_cpu = sum(dp["average"] for dp in datapoints) / len(datapoints)
        assert 25 < avg_cpu < 55, (
            f"Expected over-provisioned CPU (25-55%), got {avg_cpu:.1f}%"
        )

    def test_dev_mysql_small_is_normally_utilised(self, cw_data):
        """dev-mysql-small should have high CPU (normal/healthy utilisation)."""
        datapoints = cw_data["dev-mysql-small"]["CPUUtilization"]
        avg_cpu = sum(dp["average"] for dp in datapoints) / len(datapoints)
        assert avg_cpu >= 60, (
            f"Expected normal CPU (>=60%), got {avg_cpu:.1f}%"
        )


# ---------------------------------------------------------------------------
# CloudWatchCollector — DynamoDB metric tests
# ---------------------------------------------------------------------------

class TestCloudWatchDynamoDBMetrics:

    def test_dynamodb_resources_have_read_capacity_metrics(self, cw_data, dynamo_ids):
        for tid in dynamo_ids:
            assert "ConsumedReadCapacityUnits" in cw_data[tid], (
                f"ConsumedReadCapacityUnits missing for {tid}"
            )

    def test_dynamodb_resources_have_write_capacity_metrics(self, cw_data, dynamo_ids):
        for tid in dynamo_ids:
            assert "ConsumedWriteCapacityUnits" in cw_data[tid]

    def test_dynamodb_metric_datapoints_have_required_keys(self, cw_data, dynamo_ids):
        for tid in dynamo_ids:
            for dp in cw_data[tid]["ConsumedReadCapacityUnits"]:
                assert "timestamp" in dp
                assert "average" in dp
                assert "unit" in dp


# ---------------------------------------------------------------------------
# Sample output printer (not a test — run manually or with -s flag)
# ---------------------------------------------------------------------------

def print_sample_output():
    """Pretty-print a snapshot of collected data for visual inspection."""
    from rich.table import Table
    from rich import box

    db = DatabaseCollector(use_mock=True)
    data = db.collect()

    # RDS table
    rds_table = Table(title="RDS Instances (mock)", box=box.ROUNDED)
    for col in ["ID", "Class", "Engine", "Status", "Storage GB", "Multi-AZ"]:
        rds_table.add_column(col, style="cyan" if col == "ID" else "white")
    for inst in data["rds"]:
        rds_table.add_row(
            inst["id"], inst["class"], inst["engine"],
            inst["status"], str(inst["storage_gb"]), str(inst["multi_az"]),
        )
    console.print(rds_table)

    # DynamoDB table
    dyn_table = Table(title="DynamoDB Tables (mock)", box=box.ROUNDED)
    for col in ["ID", "Status", "Items", "Read CU", "Write CU"]:
        dyn_table.add_column(col, style="cyan" if col == "ID" else "white")
    for t in data["dynamodb"]:
        dyn_table.add_row(
            t["id"], t["status"], str(t["item_count"]),
            str(t["read_capacity"]), str(t["write_capacity"]),
        )
    console.print(dyn_table)

    # CloudWatch CPU summary
    all_ids = [i["id"] for i in data["rds"]] + [t["id"] for t in data["dynamodb"]]
    cw = CloudWatchCollector(use_mock=True)
    metrics = cw.collect(all_ids)

    cw_table = Table(title="CloudWatch CPU Utilization — 7-day avg (mock)", box=box.ROUNDED)
    cw_table.add_column("Resource ID", style="cyan")
    cw_table.add_column("Avg CPU %", style="white")
    cw_table.add_column("Scenario", style="yellow")

    for rid in [i["id"] for i in data["rds"]]:
        dps = metrics[rid]["CPUUtilization"]
        avg = sum(d["average"] for d in dps) / len(dps)
        if avg < 10:
            scenario = "[red]IDLE[/red]"
        elif avg < 55:
            scenario = "[yellow]OVER-PROVISIONED[/yellow]"
        else:
            scenario = "[green]NORMAL[/green]"
        cw_table.add_row(rid, f"{avg:.1f}", scenario)

    console.print(cw_table)


if __name__ == "__main__":
    print_sample_output()
