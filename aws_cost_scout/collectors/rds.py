"""
collectors/rds.py
-----------------
Collects the inventory of Amazon RDS DB instances (MySQL, PostgreSQL,
MariaDB, Oracle, SQL Server, Db2) and declares the CloudWatch metrics
the RDS rules (R1–R12) need.

Aurora, DocumentDB and Neptune instances are returned by the same API
but skipped here: Aurora and DocumentDB have their own collectors.
"""
from __future__ import annotations

from datetime import datetime

from aws_cost_scout.collectors.base import BaseCollector
from aws_cost_scout.models import Resource, MetricSpec

_SKIP_ENGINES = ("aurora", "docdb", "neptune")   # handled by their own collectors

# From the mock JSON file, the time is text like "2025-03-01T10:00:00Z", so it gets converted into a datetime
def _parse_time(value):
    """boto3 gives datetime objects; mock JSON gives ISO strings."""
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class RDSCollector(BaseCollector):
    service = "rds"

    def _to_resource(self, r: dict) -> Resource:
            db_id = r["DBInstanceIdentifier"]
            return Resource(
                arn=r.get("DBInstanceArn", f"arn:aws:rds:{self.region}:000000000000:db:{db_id}"),
                id=db_id,
                service="rds",
                resource_type="instance",
                region=self.region,
                status=r.get("DBInstanceStatus", ""),
                created_at=_parse_time(r.get("InstanceCreateTime")),
                config={
                    "instance_class": r.get("DBInstanceClass"),
                    "engine": r.get("Engine"),
                    "engine_version": r.get("EngineVersion"),
                    "multi_az": r.get("MultiAZ", False),
                    "allocated_storage_gb": r.get("AllocatedStorage", 0),
                    "storage_type": r.get("StorageType"),
                    "iops": r.get("Iops"),
                    "replica_source": r.get("ReadReplicaSourceDBInstanceIdentifier"),
                    "deletion_protection": r.get("DeletionProtection", False),
                    
                    # --- new ---
                    "max_allocated_storage_gb": r.get("MaxAllocatedStorage"),              # R4 storage autoscaling ceiling
                    "storage_throughput":       r.get("StorageThroughput"),                # R5 gp3 extra throughput (MiB/s)
                    "backup_retention_days":    r.get("BackupRetentionPeriod", 0),         # R11 backup waste
                    "engine_lifecycle_support": r.get("EngineLifecycleSupport"),           # R9 Extended Support
                    "performance_insights":     r.get("PerformanceInsightsEnabled", False),# R2 memory signals available?
                    "replicas":                 r.get("ReadReplicaDBInstanceIdentifiers", []),  # R6 / R1 guard (can't stop if it has replicas)
                    "cluster_id":               r.get("DBClusterIdentifier"),              # non-null = Multi-AZ DB cluster member
                    "publicly_accessible":      r.get("PubliclyAccessible", False),        # public IPv4 charge
                    "license_model":            r.get("LicenseModel"),                     # pricing lookup (Oracle/SQL Server)
                    "availability_zone":        r.get("AvailabilityZone"),
                },
                tags={t["Key"]: t["Value"] for t in r.get("TagList", r.get("Tags", []))},
            )
            
    def collect(self) -> list[Resource]:
        if self.use_mock:
            raw = self._load_mock("rds_instances.json")["DBInstances"]
        else:
            self._require_session()
            raw = []
            pager = self.session.client("rds").get_paginator("describe_db_instances")
            for page in pager.paginate():
                raw.extend(page["DBInstances"])
        return [self._to_resource(r) for r in raw
                if not r.get("Engine", "").startswith(_SKIP_ENGINES)]

    

    def metric_specs(self, res: Resource) -> list[MetricSpec]:
        d = (("DBInstanceIdentifier", res.id),)
        W = 30  # R1 HIGH needs 30 d; R2/R4/R5 need 28 d; R10 needs 30 d
        specs = [
            # activity / idle (R1, R6)
            MetricSpec("AWS/RDS", "DatabaseConnections", d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "CPUUtilization",      d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "ReadIOPS",            d, "Average", 300, W),
            MetricSpec("AWS/RDS", "WriteIOPS",           d, "Average", 300, W),
            MetricSpec("AWS/RDS", "ReadIOPS",            d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "WriteIOPS",           d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "EBSIOBalance%",       d, "Minimum", 300, W),
            MetricSpec("AWS/RDS", "EBSByteBalance%",     d, "Minimum", 300, W),
            # sizing (R2)
            MetricSpec("AWS/RDS", "FreeableMemory",            d, "Minimum", 300, W),
            MetricSpec("AWS/RDS", "SwapUsage",                 d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "NetworkReceiveThroughput",  d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "NetworkTransmitThroughput", d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "DiskQueueDepth",            d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "ReadLatency",               d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "WriteLatency",              d, "Maximum", 300, W),
            # storage (R4, R5)
            MetricSpec("AWS/RDS", "FreeStorageSpace", d, "Minimum", 300, W),
            MetricSpec("AWS/RDS", "ReadThroughput",   d, "Maximum", 300, W),
            MetricSpec("AWS/RDS", "WriteThroughput",  d, "Maximum", 300, W),
        ]
        if res.config.get("storage_type") == "gp2":
            specs.append(MetricSpec("AWS/RDS", "BurstBalance", d, "Minimum", 300, W))
        if (res.config.get("instance_class") or "").startswith("db.t"):
            specs.append(MetricSpec("AWS/RDS", "CPUCreditBalance", d, "Minimum", 300, W))  # R2 guard, R3; 5-min only
            specs.append(MetricSpec("AWS/RDS", "CPUCreditUsage",   d, "Average", 300, W))  # R3          ← new
        if res.config.get("replica_source"):
            specs.append(MetricSpec("AWS/RDS", "ReplicaLag", d, "Maximum", 300, W))
        if res.config.get("performance_insights"):                                         #             ← new
            specs.append(MetricSpec("AWS/RDS", "DBLoad", d, "Maximum", 300, W))            # R1, R2 guard
        return specs