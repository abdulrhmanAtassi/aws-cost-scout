"""
collectors/documentdb.py
------------------------
Inventory of Amazon DocumentDB (instance-based clusters) and the CloudWatch
metrics the DocumentDB rules (C1–C6) need.

Like Aurora, a cluster becomes several Resources (doc section 4.4):
  - one Resource(resource_type="cluster")   storage, I/O, backup  -> cluster metrics
  - one Resource(resource_type="instance")  per member, parent_arn = the cluster

DocumentDB shares the RDS control plane (IAM actions are rds:*); the boto3
`docdb` client with an engine=docdb filter keeps Aurora/RDS out:

    rds:DescribeDBClusters, DescribeDBInstances, DescribeDBClusterSnapshots,
    DescribeGlobalClusters, ListTagsForResource
    cloudtrail:LookupEvents   (optional: modify / stop history, doc 1.8)

Elastic clusters (separate docdb-elastic API) are out of scope.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from aws_cost_scout.collectors.base import BaseCollector
from aws_cost_scout.collectors.dynamodb import _parse_time
from aws_cost_scout.models import Resource, MetricSpec

WINDOW_DAYS = 30          # C1 30 d high confidence, C2 28 d, C4/C5 30 d
PERIOD_S = 300
_ENGINE_FILTER = [{"Name": "engine", "Values": ["docdb"]}]
_TRACKED_EVENTS = {"ModifyDBInstance", "ModifyDBCluster", "StopDBCluster", "StartDBCluster"}


def _tags(raw: dict) -> dict:
    return {t["Key"]: t["Value"] for t in raw.get("TagList", raw.get("Tags", []))}


class DocumentDBCollector(BaseCollector):
    service = "documentdb"

    def __init__(self, session=None, use_mock: bool = False, region: str = "us-east-1",
                 use_cloudtrail: bool = True):
        super().__init__(session=session, use_mock=use_mock, region=region)
        self.use_cloudtrail = use_cloudtrail
        self.warnings: list[str] = []

    # ------------------------------------------------------------------
    # Inventory
    # ------------------------------------------------------------------

    def collect(self) -> list[Resource]:
        if self.use_mock:
            data = self._load_mock("documentdb_clusters.json")
            clusters, instances = data["DBClusters"], data["DBInstances"]
            snapshots = data.get("DBClusterSnapshots", [])
            secondaries = {m["DBClusterArn"] for g in data.get("GlobalClusters", [])
                           for m in g.get("GlobalClusterMembers", []) if not m.get("IsWriter")}
            events = data.get("Events", {})
        else:
            clusters, instances, snapshots, secondaries, events = self._describe_live()

        clusters = [c for c in clusters if c.get("Engine", "docdb") == "docdb"]
        inst_by_id = {i["DBInstanceIdentifier"]: i for i in instances if i.get("Engine", "docdb") == "docdb"}
        snaps: dict[str, list] = {}
        for s in snapshots:
            snaps.setdefault(s.get("DBClusterIdentifier", ""), []).append({
                "id": s.get("DBClusterSnapshotIdentifier"),
                "created": _parse_time(s.get("SnapshotCreateTime")),
                "type": s.get("SnapshotType", "manual"),
            })

        out: list[Resource] = []
        for c in clusters:
            cluster = self._cluster_to_resource(c, snaps, secondaries, events)
            out.append(cluster)
            for m in c.get("DBClusterMembers", []):
                i = inst_by_id.get(m["DBInstanceIdentifier"])
                if i is not None:
                    out.append(self._instance_to_resource(i, m, cluster, events))
        return out

    def _cluster_to_resource(self, c: dict, snaps: dict, secondaries: set, events: dict) -> Resource:
        cid = c["DBClusterIdentifier"]
        arn = c.get("DBClusterArn", f"arn:aws:rds:{self.region}:000000000000:cluster:{cid}")
        return Resource(
            arn=arn, id=cid, service="documentdb", resource_type="cluster", region=self.region,
            status=c.get("Status", ""), created_at=_parse_time(c.get("ClusterCreateTime")), tags=_tags(c),
            config={
                "engine_version":        c.get("EngineVersion", ""),                    # C4 (5.0), C6 Graviton
                "storage_type":          c.get("StorageType") or "standard",            # "standard" | "iopt1" (C4)
                "members":               [{"id": m["DBInstanceIdentifier"],
                                           "writer": bool(m.get("IsClusterWriter")),
                                           "promotion_tier": m.get("PromotionTier")}
                                          for m in c.get("DBClusterMembers", [])],      # C1, C3
                "backup_retention_days": c.get("BackupRetentionPeriod", 1),             # C5
                "deletion_protection":   bool(c.get("DeletionProtection")),             # C1 guard
                "multi_az":              bool(c.get("MultiAZ")),
                "serverless":            bool(c.get("ServerlessV2ScalingConfiguration")),
                "global_secondary":      arn in secondaries or bool(c.get("ReplicationSourceIdentifier")),  # C1 guard
                "manual_snapshots":      snaps.get(cid, []),                            # C5
                "events":                [{"name": e["name"], "time": _parse_time(e["time"])}
                                          for e in events.get(cid, [])],               # C1 stopped, C4 window
            },
        )

    def _instance_to_resource(self, i: dict, member: dict, cluster: Resource, events: dict) -> Resource:
        iid = i["DBInstanceIdentifier"]
        cls = i.get("DBInstanceClass", "")
        return Resource(
            arn=i.get("DBInstanceArn", f"arn:aws:rds:{self.region}:000000000000:db:{iid}"),
            id=iid, service="documentdb", resource_type="instance", region=self.region,
            status=i.get("DBInstanceStatus", ""), created_at=_parse_time(i.get("InstanceCreateTime")),
            tags=_tags(i) or cluster.tags,          # members often carry no tags: inherit the cluster's
            parent_arn=cluster.arn,
            config={
                "instance_class":       cls,                                            # C2, C3, C6, pricing
                "serverless":           cls == "db.serverless",
                "cluster_id":           cluster.id,
                "writer":               bool(member.get("IsClusterWriter")),            # C2, C3
                "promotion_tier":       member.get("PromotionTier", i.get("PromotionTier")),
                "engine_version":       cluster.config["engine_version"],
                "storage_type":         cluster.config["storage_type"],
                "performance_insights": bool(i.get("PerformanceInsightsEnabled")),
                "availability_zone":    i.get("AvailabilityZone"),
                "events":               [{"name": e["name"], "time": _parse_time(e["time"])}
                                         for e in events.get(iid, [])],               # C2 window
            },
        )

    # ------------------------------------------------------------------
    # Metrics shopping list
    # ------------------------------------------------------------------

    def metric_specs(self, res: Resource) -> list[MetricSpec]:
        ns, W, P = "AWS/DocDB", WINDOW_DAYS, PERIOD_S
        if res.resource_type == "cluster":
            d = (("DBClusterIdentifier", res.id),)
            return [
                MetricSpec(ns, "VolumeBytesUsed",                  d, "Maximum", P, W),   # C1, C4 storage
                MetricSpec(ns, "VolumeReadIOPs",                   d, "Sum",     P, W),   # C1, C4 billed I/O
                MetricSpec(ns, "VolumeWriteIOPs",                  d, "Sum",     P, W),
                MetricSpec(ns, "TotalBackupStorageBilled",         d, "Maximum", P, W),   # C1, C5
                MetricSpec(ns, "BackupRetentionPeriodStorageUsed", d, "Maximum", P, W),   # C5
                MetricSpec(ns, "SnapshotStorageUsed",              d, "Maximum", P, W),   # C5
            ]
        d = (("DBInstanceIdentifier", res.id),)
        specs = [
            MetricSpec(ns, "DatabaseConnections",      d, "Maximum", P, W),   # C1, C3
            MetricSpec(ns, "CPUUtilization",           d, "Maximum", P, W),   # C2, C6 commitments
            MetricSpec(ns, "FreeableMemory",           d, "Minimum", P, W),   # C2 (guard + projection)
            MetricSpec(ns, "BufferCacheHitRatio",      d, "Minimum", P, W),   # C2
            MetricSpec(ns, "IndexBufferCacheHitRatio", d, "Minimum", P, W),   # C2
            MetricSpec(ns, "SwapUsage",                d, "Maximum", P, W),   # C2
        ]
        specs += [MetricSpec(ns, m, d, "Sum", P, W) for m in                  # C1 activity
                  ("OpcountersQuery", "OpcountersInsert", "OpcountersUpdate",
                   "OpcountersDelete", "OpcountersCommand", "OpcountersGetmore")]
        if not res.config.get("writer"):
            specs.append(MetricSpec(ns, "DBInstanceReplicaLag", d, "Maximum", P, W))   # C2 guard (replicas)
        return specs

    # ------------------------------------------------------------------
    # Live describe
    # ------------------------------------------------------------------

    def _pages(self, client, op: str, key: str, **kw) -> list[dict]:
        out = []
        for page in client.get_paginator(op).paginate(**kw):
            out.extend(page.get(key, []))
        return out

    def _describe_live(self):
        self._require_session()
        docdb = self.session.client("docdb", region_name=self.region)
        clusters = [c for c in self._pages(docdb, "describe_db_clusters", "DBClusters", Filters=_ENGINE_FILTER)
                    if c.get("Engine") == "docdb"]
        instances = [i for i in self._pages(docdb, "describe_db_instances", "DBInstances", Filters=_ENGINE_FILTER)
                     if i.get("Engine") == "docdb"]
        snapshots, secondaries = [], set()
        try:
            snapshots = self._pages(docdb, "describe_db_cluster_snapshots", "DBClusterSnapshots",
                                    SnapshotType="manual", Filters=_ENGINE_FILTER)
        except Exception as exc:
            self.warnings.append(f"DescribeDBClusterSnapshots: {exc}")
        try:
            for g in self._pages(docdb, "describe_global_clusters", "GlobalClusters"):
                secondaries |= {m["DBClusterArn"] for m in g.get("GlobalClusterMembers", []) if not m.get("IsWriter")}
        except Exception as exc:
            self.warnings.append(f"DescribeGlobalClusters: {exc}")
        for obj, key in [(c, "DBClusterArn") for c in clusters] + [(i, "DBInstanceArn") for i in instances]:
            try:
                obj["TagList"] = docdb.list_tags_for_resource(ResourceName=obj[key]).get("TagList", [])
            except Exception as exc:
                self.warnings.append(f"ListTagsForResource {obj.get(key)}: {exc}")
        events = {}
        if self.use_cloudtrail:
            events = self._cloudtrail([c["DBClusterIdentifier"] for c in clusters]
                                      + [i["DBInstanceIdentifier"] for i in instances])
        return clusters, instances, snapshots, secondaries, events

    def _cloudtrail(self, names: list[str]) -> dict[str, list[dict]]:
        """Last 90 days of modify / stop / start events per resource (one attribute filter per call)."""
        now = datetime.now(timezone.utc)
        out: dict[str, list[dict]] = {}
        try:
            ct = self.session.client("cloudtrail", region_name=self.region)
            for name in names:
                pages = ct.get_paginator("lookup_events").paginate(
                    LookupAttributes=[{"AttributeKey": "ResourceName", "AttributeValue": name}],
                    StartTime=now - timedelta(days=90), EndTime=now, PaginationConfig={"MaxItems": 200})
                for page in pages:
                    for e in page.get("Events", []):
                        if e.get("EventName") in _TRACKED_EVENTS:
                            out.setdefault(name, []).append({"name": e["EventName"], "time": e["EventTime"]})
        except Exception as exc:                  # no permission / throttled: rules fall back to CloudWatch only
            self.warnings.append(f"CloudTrail LookupEvents: {exc}")
        return out
