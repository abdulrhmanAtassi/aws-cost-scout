"""
collectors/aurora.py
--------------------
Inventory of Amazon Aurora (MySQL- and PostgreSQL-compatible), provisioned and
Serverless v2, and the CloudWatch metrics the Aurora rules (A1–A8) need.

An Aurora cluster becomes several Resources (doc section 4.4):
  - one Resource(resource_type="cluster")   storage, I/O, backup  -> cluster metrics
  - one Resource(resource_type="instance")  per member (writer / readers),
    with parent_arn = the cluster's ARN    CPU, connections, ACU -> instance metrics

    rds:DescribeDBClusters   -> clusters (engine aurora-mysql / aurora-postgresql only)
    rds:DescribeDBInstances  -> member instances (engine aurora*)
"""

from __future__ import annotations

from datetime import datetime

from aws_cost_scout.collectors.base import BaseCollector
from aws_cost_scout.models import Resource, MetricSpec

AURORA_ENGINES = ("aurora-mysql", "aurora-postgresql", "aurora")
WINDOW_DAYS = 30          # A1 HIGH confidence 30 d, A2/A4 28 d, A5 30 d preferred, A7 30 d
PERIOD_S = 300


def _parse_time(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _tags(raw: dict) -> dict:
    return {t["Key"]: t["Value"] for t in raw.get("TagList", raw.get("Tags", []))}


class AuroraCollector(BaseCollector):
    service = "aurora"

    # ------------------------------------------------------------------
    # Inventory
    # ------------------------------------------------------------------

    def collect(self) -> list[Resource]:
        if self.use_mock:
            data = self._load_mock("aurora_clusters.json")
            clusters, instances = data["DBClusters"], data["DBInstances"]
            snapshots = data.get("DBClusterSnapshots", [])
        else:
            self._require_session()
            rds = self.session.client("rds")
            clusters, instances = [], []
            for page in rds.get_paginator("describe_db_clusters").paginate():
                clusters.extend(page["DBClusters"])
            for page in rds.get_paginator("describe_db_instances").paginate():
                instances.extend(page["DBInstances"])
            snapshots = []
            for page in rds.get_paginator("describe_db_cluster_snapshots").paginate(SnapshotType="manual"):
                snapshots.extend(page["DBClusterSnapshots"])

        clusters = [c for c in clusters if c.get("Engine", "").startswith(AURORA_ENGINES)]
        by_id = {c["DBClusterIdentifier"]: c for c in clusters}
        out: list[Resource] = []
        cluster_res: dict[str, Resource] = {}
        for c in clusters:
            r = self._cluster_to_resource(c)
            cluster_res[c["DBClusterIdentifier"]] = r
            out.append(r)
        for i in instances:
            cid = i.get("DBClusterIdentifier")
            if cid in by_id and i.get("Engine", "").startswith(AURORA_ENGINES):
                out.append(self._instance_to_resource(i, by_id[cid], cluster_res[cid]))
        for x in snapshots:
            if x.get("Engine", "").startswith(AURORA_ENGINES):
                out.append(self._snapshot_to_resource(x, cluster_res))
        return out

    def _snapshot_to_resource(self, x: dict, cluster_res: dict) -> Resource:
        """Manual cluster snapshot (A7). No parent_arn: it is not a cluster member."""
        sid = x["DBClusterSnapshotIdentifier"]
        cl = cluster_res.get(x.get("DBClusterIdentifier"))
        return Resource(
            arn=x.get("DBClusterSnapshotArn", f"arn:aws:rds:{self.region}:000000000000:cluster-snapshot:{sid}"),
            id=sid, service="aurora", resource_type="cluster-snapshot", region=self.region,
            status=x.get("Status", "available"),
            created_at=_parse_time(x.get("SnapshotCreateTime")),
            config={
                "snapshot_type":        x.get("SnapshotType", "manual"),
                "source_cluster":       x.get("DBClusterIdentifier"),
                "source_exists":        cl is not None,
                "source_arn":           cl.arn if cl else None,
                "source_retention_days": cl.config.get("backup_retention_days") if cl else None,
                "engine":               x.get("Engine"),
                "engine_version":       x.get("EngineVersion"),
                "allocated_storage_gb": x.get("AllocatedStorage", 0),   # cluster volume when taken (= billed size)
            },
            tags=_tags(x),
        )

    def _cluster_to_resource(self, c: dict) -> Resource:
        cid = c["DBClusterIdentifier"]
        sv2 = c.get("ServerlessV2ScalingConfiguration") or {}
        members = [{"id": m["DBInstanceIdentifier"],
                    "writer": bool(m.get("IsClusterWriter")),
                    "promotion_tier": m.get("PromotionTier")}
                   for m in c.get("DBClusterMembers", [])]
        return Resource(
            arn=c.get("DBClusterArn", f"arn:aws:rds:{self.region}:000000000000:cluster:{cid}"),
            id=cid,
            service="aurora",
            resource_type="cluster",
            region=self.region,
            status=c.get("Status", ""),
            created_at=_parse_time(c.get("ClusterCreateTime")),
            config={
                "engine":                 c.get("Engine"),                     # pricing, A8
                "engine_version":         c.get("EngineVersion"),              # A4 auto-pause support, A8
                "engine_mode":            c.get("EngineMode", "provisioned"),
                "storage_type":           c.get("StorageType") or "aurora",    # "aurora" = Standard, "aurora-iopt1" = I/O-Optimized (A5)
                "io_optimized_next_change": c.get("IOOptimizedNextAllowedModificationTime"),   # A5 30-day limit
                "serverless_min_acu":     sv2.get("MinCapacity"),              # A4
                "serverless_max_acu":     sv2.get("MaxCapacity"),              # A4
                "seconds_until_auto_pause": sv2.get("SecondsUntilAutoPause"),  # A4
                "members":                members,                             # A1, A3
                "backup_retention_days":  c.get("BackupRetentionPeriod", 0),   # A7
                "backtrack_window_s":     c.get("BacktrackWindow", 0),         # A7
                "global_cluster_id":      c.get("GlobalClusterIdentifier"),    # A1 guard
                "replication_source":     c.get("ReplicationSourceIdentifier"),# A1 guard (secondary)
                "multi_az":               c.get("MultiAZ", False),
                "deletion_protection":    c.get("DeletionProtection", False),
                "engine_lifecycle_support": c.get("EngineLifecycleSupport"),   # A8 (Extended Support)
            },
            tags=_tags(c),
        )

    def _instance_to_resource(self, i: dict, c: dict, cluster: Resource) -> Resource:
        iid = i["DBInstanceIdentifier"]
        member = next((m for m in cluster.config["members"] if m["id"] == iid), {})
        cls = i.get("DBInstanceClass")
        return Resource(
            arn=i.get("DBInstanceArn", f"arn:aws:rds:{self.region}:000000000000:db:{iid}"),
            id=iid,
            service="aurora",
            resource_type="instance",
            region=self.region,
            status=i.get("DBInstanceStatus", ""),
            created_at=_parse_time(i.get("InstanceCreateTime")),
            config={
                "instance_class":       cls,                                   # A2, pricing
                "serverless":           cls == "db.serverless",                # A4 (billed per ACU-hour)
                "engine":               i.get("Engine"),
                "engine_version":       i.get("EngineVersion"),
                "cluster_id":           c["DBClusterIdentifier"],
                "writer":               member.get("writer", False),           # A2 guard, A3
                "promotion_tier":       member.get("promotion_tier", i.get("PromotionTier")),   # A2, A4
                "performance_insights": i.get("PerformanceInsightsEnabled", False),
                "availability_zone":    i.get("AvailabilityZone"),
                "publicly_accessible":  i.get("PubliclyAccessible", False),
            },
            tags=_tags(i) or cluster.tags,      # members often carry no tags: inherit the cluster's
            parent_arn=cluster.arn,
        )

    # ------------------------------------------------------------------
    # Metrics shopping list
    # ------------------------------------------------------------------

    def metric_specs(self, res: Resource) -> list[MetricSpec]:
        ns, W, P = "AWS/RDS", WINDOW_DAYS, PERIOD_S
        if res.resource_type not in ("cluster", "instance"):
            return []                          # snapshots: configuration only

        if res.resource_type == "cluster":
            d = (("DBClusterIdentifier", res.id),)
            specs = [
                MetricSpec(ns, "VolumeBytesUsed",                   d, "Maximum", P, W),   # A1, A5 storage
                MetricSpec(ns, "VolumeReadIOPs",                    d, "Sum",     P, W),   # A1, A5 billed I/O (count per 5 min)
                MetricSpec(ns, "VolumeWriteIOPs",                   d, "Sum",     P, W),
                MetricSpec(ns, "TotalBackupStorageBilled",          d, "Maximum", P, W),   # A7
                MetricSpec(ns, "BackupRetentionPeriodStorageUsed",  d, "Maximum", P, W),   # A7
                MetricSpec(ns, "SnapshotStorageUsed",               d, "Maximum", P, W),   # A7
            ]
            if res.config.get("backtrack_window_s"):
                specs.append(MetricSpec(ns, "BacktrackChangeRecordsStored", d, "Maximum", P, W))  # A7
            return specs

        d = (("DBInstanceIdentifier", res.id),)
        specs = [
            MetricSpec(ns, "DatabaseConnections",      d, "Maximum", P, W),   # A1, A3, A4
            MetricSpec(ns, "CPUUtilization",           d, "Maximum", P, W),   # A1, A2, A3
            MetricSpec(ns, "FreeableMemory",           d, "Minimum", P, W),   # A2
            MetricSpec(ns, "SwapUsage",                d, "Maximum", P, W),   # A2 guard
            MetricSpec(ns, "NetworkThroughput",        d, "Maximum", P, W),   # A2
            MetricSpec(ns, "StorageNetworkThroughput", d, "Maximum", P, W),   # A2
            MetricSpec(ns, "BufferCacheHitRatio",      d, "Minimum", P, W),   # A2 guard
            MetricSpec(ns, "ReadIOPS",                 d, "Average", P, W),   # A2 (instance level, not billed)
            MetricSpec(ns, "WriteIOPS",                d, "Average", P, W),
            MetricSpec(ns, "ReadLatency",              d, "Maximum", P, W),   # A2 guard
            MetricSpec(ns, "WriteLatency",             d, "Maximum", P, W),
            MetricSpec(ns, "Queries",                  d, "Average", P, W),   # A3 (rate per second)
            MetricSpec(ns, "SelectThroughput",         d, "Average", P, W),   # A3
        ]
        if not res.config.get("writer"):
            specs.append(MetricSpec(ns, "AuroraReplicaLag", d, "Maximum", P, W))          # A2, A3 (readers)
        if res.config.get("serverless"):
            specs += [                                                                     # A1, A4
                MetricSpec(ns, "ServerlessDatabaseCapacity", d, "Average", P, W),
                MetricSpec(ns, "ServerlessDatabaseCapacity", d, "Maximum", P, W),
                MetricSpec(ns, "ServerlessDatabaseCapacity", d, "Minimum", P, W),
                MetricSpec(ns, "ACUUtilization",             d, "Maximum", P, W),
            ]
        if res.config.get("performance_insights"):
            specs.append(MetricSpec(ns, "DBLoad", d, "Maximum", P, W))                    # A2 guard
        return specs
