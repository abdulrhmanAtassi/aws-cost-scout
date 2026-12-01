"""
collectors/documentdb.py
------------------------
Amazon DocumentDB inventory + metric specs (catalog §1.2, §2.5) on the new
``BaseCollector`` / ``Resource`` / ``MetricSpec`` model.

Resources produced
------------------
  docdb:cluster    one per instance-based cluster
  docdb:instance   one per member instance (parent_arn = cluster ARN)

Elastic clusters (separate ``docdb-elastic`` API) are out of scope.

Read-only API calls (live mode) — DocumentDB shares the RDS control plane, so
IAM actions are ``rds:*``; we use the boto3 ``docdb`` client with an
``engine=docdb`` filter so Aurora/RDS clusters are never picked up:
  rds:DescribeDBClusters, DescribeDBInstances, DescribeDBClusterSnapshots,
  DescribeGlobalClusters, ListTagsForResource
  cloudtrail:LookupEvents   (optional: last modification / stop history)

``scan_documentdb()`` at the bottom is the one call the CLI needs.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from rich.console import Console

from aws_cost_scout.collectors.dynamodb import parse_ts
from aws_cost_scout.collectors.dynamodb_documentdb_base import TimeSeriesCollector
from aws_cost_scout.dynamodb_documentdb_models import MetricSpec, Resource, ServiceScan
from aws_cost_scout.pricing.documentdb_prices import DOCDB_CLASS_SPECS, DocumentDBPrices

console = Console(stderr=True)

NS = "AWS/DocDB"
MOCK_FILE = "docdb_scan.json"
_ENGINE_FILTER = [{"Name": "engine", "Values": ["docdb"]}]

_INSTANCE_METRICS = [
    ("CPUUtilization", "Maximum"),
    ("DatabaseConnections", "Maximum"),
    ("FreeableMemory", "Minimum"),
    ("BufferCacheHitRatio", "Minimum"),
    ("IndexBufferCacheHitRatio", "Minimum"),
    ("SwapUsage", "Maximum"),
    ("DBInstanceReplicaLag", "Maximum"),
    ("OpcountersQuery", "Sum"),
    ("OpcountersInsert", "Sum"),
    ("OpcountersUpdate", "Sum"),
    ("OpcountersDelete", "Sum"),
    ("OpcountersCommand", "Sum"),
    ("OpcountersGetmore", "Sum"),
]
_CLUSTER_METRICS = [
    ("VolumeBytesUsed", "Maximum"),
    ("VolumeReadIOPs", "Sum"),
    ("VolumeWriteIOPs", "Sum"),
    ("TotalBackupStorageBilled", "Maximum"),
    ("BackupRetentionPeriodStorageUsed", "Maximum"),
    ("SnapshotStorageUsed", "Maximum"),
]
_TRACKED_EVENTS = {"ModifyDBInstance", "ModifyDBCluster", "StopDBCluster", "StartDBCluster"}


class DocumentDBCollector(TimeSeriesCollector):
    """Collects DocumentDB clusters and their instances (BaseCollector via TimeSeriesCollector)."""

    service = "docdb"
    top_level_type = "docdb:cluster"

    def __init__(self, session=None, use_mock: bool = False, region: str = "us-east-1",
                 window_days: int = 30, use_cloudtrail: bool = True):
        super().__init__(session=session, use_mock=use_mock, region=region)
        self.window_days = window_days
        self.use_cloudtrail = use_cloudtrail

    # ------------------------------------------------------------------
    # BaseCollector interface
    # ------------------------------------------------------------------
    def collect(self) -> list[Resource]:
        if self.use_mock:
            raw = self._load_mock(MOCK_FILE)
            self.account_id = raw.get("account_id", "111122223333")
            self.region = raw.get("region", self.region)
            self.mock_profiles = raw.get("metrics", {})
            clusters, instances = raw.get("clusters", []), raw.get("instances", [])
            snapshots, secondaries = raw.get("snapshots", []), set(raw.get("global_secondaries", []))
            events = raw.get("events", {})
        else:
            clusters, instances, snapshots, secondaries, events = self._describe_all_live()

        resources = self._normalise(clusters, instances, snapshots, secondaries, events)
        console.print(
            f"[green][+][/green] DocumentDB: [bold]{sum(r.resource_type == 'docdb:cluster' for r in resources)}"
            f"[/bold] cluster(s), {sum(r.resource_type == 'docdb:instance' for r in resources)} "
            f"instance(s) in {self.region}."
        )
        return resources

    def metric_specs(self, res: Resource) -> list[MetricSpec]:
        if res.resource_type == "docdb:cluster":
            dims = (("DBClusterIdentifier", res.id),)
            return [MetricSpec(NS, m, dims, s, 300, self.window_days) for m, s in _CLUSTER_METRICS]
        dims = (("DBInstanceIdentifier", res.id),)
        return [MetricSpec(NS, m, dims, s, 300, self.window_days) for m, s in _INSTANCE_METRICS]

    def load_prices(self) -> DocumentDBPrices:
        return DocumentDBPrices.load(session=self.session, region=self.region, use_mock=self.use_mock)

    def mock_default_profile(self, res: Resource, spec: MetricSpec) -> dict | None:
        """Healthy defaults so fixtures only describe what is interesting."""
        if res.resource_type == "docdb:instance":
            ram = DOCDB_CLASS_SPECS.get(res.config.get("instance_class"), (2, 16))[1] * 1024 ** 3
            return {
                "BufferCacheHitRatio": {"type": "constant", "value": 99.9, "max": 100},
                "IndexBufferCacheHitRatio": {"type": "constant", "value": 99.95, "max": 100},
                "SwapUsage": {"type": "zero"},
                "FreeableMemory": {"type": "constant", "value": ram * 0.6},
                "DBInstanceReplicaLag": {"type": "constant", "value": 15 if not res.config.get("is_writer") else 0},
            }.get(spec.metric)
        if spec.metric in ("TotalBackupStorageBilled", "SnapshotStorageUsed",
                           "BackupRetentionPeriodStorageUsed"):
            return {"type": "zero"}
        return None

    # ------------------------------------------------------------------
    # Normalisation
    # ------------------------------------------------------------------
    def _normalise(self, clusters, instances, snapshots, secondaries, events) -> list[Resource]:
        inst_by_id = {i["DBInstanceIdentifier"]: i for i in instances}
        snaps_by_cluster: dict[str, list[dict]] = {}
        for s in snapshots:
            snaps_by_cluster.setdefault(s.get("DBClusterIdentifier", ""), []).append({
                "id": s.get("DBClusterSnapshotIdentifier"),
                "created": parse_ts(s.get("SnapshotCreateTime"), self._now),
                "type": s.get("SnapshotType", "manual"),
            })

        out: list[Resource] = []
        for c in clusters:
            cid = c["DBClusterIdentifier"]
            carn = c.get("DBClusterArn") or f"arn:aws:rds:{self.region}:{self.account_id}:cluster:{cid}"
            members = c.get("DBClusterMembers", [])
            serverless = bool(c.get("ServerlessV2ScalingConfiguration"))
            cluster_events = events.get(cid, [])
            out.append(Resource(
                arn=carn, id=cid, service="docdb", region=self.region,
                status=c.get("Status", "available"), resource_type="docdb:cluster",
                created_at=parse_ts(c.get("ClusterCreateTime"), self._now),
                tags={t["Key"]: t["Value"] for t in c.get("TagList", [])},
                config={
                    "engine_version": c.get("EngineVersion", ""),
                    "storage_type": c.get("StorageType") or "standard",
                    "members": [{"id": m["DBInstanceIdentifier"], "is_writer": m.get("IsClusterWriter", False),
                                 "promotion_tier": m.get("PromotionTier", 1)} for m in members],
                    "backup_retention": c.get("BackupRetentionPeriod", 1),
                    "deletion_protection": bool(c.get("DeletionProtection")),
                    "multi_az": bool(c.get("MultiAZ")),
                    "serverless": serverless,
                    "global_secondary": carn in secondaries or bool(c.get("ReplicationSourceIdentifier")),
                    "manual_snapshots": snaps_by_cluster.get(cid, []),
                    "events": [{"name": e["name"], "time": parse_ts(e["time"], self._now)} for e in cluster_events],
                },
            ))
            for m in members:
                iid = m["DBInstanceIdentifier"]
                i = inst_by_id.get(iid, {})
                iev = events.get(iid, [])
                out.append(Resource(
                    arn=i.get("DBInstanceArn") or f"arn:aws:rds:{self.region}:{self.account_id}:db:{iid}",
                    id=iid, service="docdb", region=self.region,
                    status=i.get("DBInstanceStatus", "available"), resource_type="docdb:instance",
                    created_at=parse_ts(i.get("InstanceCreateTime"), self._now),
                    tags={t["Key"]: t["Value"] for t in i.get("TagList", [])} or
                         {t["Key"]: t["Value"] for t in c.get("TagList", [])},
                    parent_arn=carn,
                    config={
                        "instance_class": i.get("DBInstanceClass", ""),
                        "is_writer": m.get("IsClusterWriter", False),
                        "promotion_tier": m.get("PromotionTier", i.get("PromotionTier", 1)),
                        "availability_zone": i.get("AvailabilityZone"),
                        "pi_enabled": bool(i.get("PerformanceInsightsEnabled")),
                        "serverless": i.get("DBInstanceClass") == "db.serverless",
                        "engine_version": c.get("EngineVersion", ""),
                        "storage_type": c.get("StorageType") or "standard",
                        "events": [{"name": e["name"], "time": parse_ts(e["time"], self._now)} for e in iev],
                    },
                ))
        return out

    # ------------------------------------------------------------------
    # Live describe
    # ------------------------------------------------------------------
    def _paginate(self, client, op: str, key: str, **kw) -> list[dict]:
        out = []
        for page in client.get_paginator(op).paginate(**kw):
            out.extend(page.get(key, []))
        return out

    def _describe_all_live(self):
        self._require_session()
        docdb = self.session.client("docdb", region_name=self.region)
        clusters = self._paginate(docdb, "describe_db_clusters", "DBClusters", Filters=_ENGINE_FILTER)
        instances = self._paginate(docdb, "describe_db_instances", "DBInstances", Filters=_ENGINE_FILTER)
        clusters = [c for c in clusters if c.get("Engine") == "docdb"]
        instances = [i for i in instances if i.get("Engine") == "docdb"]
        if clusters:
            self.account_id = clusters[0]["DBClusterArn"].split(":")[4]

        snapshots: list[dict] = []
        try:
            snapshots = self._paginate(docdb, "describe_db_cluster_snapshots", "DBClusterSnapshots",
                                       SnapshotType="manual", Filters=_ENGINE_FILTER)
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"DescribeDBClusterSnapshots: {exc}")

        secondaries: set[str] = set()
        try:
            for g in self._paginate(docdb, "describe_global_clusters", "GlobalClusters"):
                for m in g.get("GlobalClusterMembers", []):
                    if not m.get("IsWriter"):
                        secondaries.add(m["DBClusterArn"])
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"DescribeGlobalClusters: {exc}")

        for obj, arn_key in [(c, "DBClusterArn") for c in clusters] + [(i, "DBInstanceArn") for i in instances]:
            try:
                obj["TagList"] = docdb.list_tags_for_resource(ResourceName=obj[arn_key]).get("TagList", [])
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"ListTagsForResource {obj.get(arn_key)}: {exc}")

        events: dict[str, list[dict]] = {}
        if self.use_cloudtrail:
            ids = [c["DBClusterIdentifier"] for c in clusters] + [i["DBInstanceIdentifier"] for i in instances]
            events = self._cloudtrail_events(ids)

        for w in self.warnings:
            console.print(f"[yellow][!][/yellow] DocumentDB: {w}")
        return clusters, instances, snapshots, secondaries, events

    def _cloudtrail_events(self, names: list[str]) -> dict[str, list[dict]]:
        """Last 90 days of modify/stop/start events per resource (one attribute filter per call)."""
        try:
            ct = self.session.client("cloudtrail", region_name=self.region)
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"CloudTrail: {exc}")
            return {}
        start = self._now - timedelta(days=90)
        out: dict[str, list[dict]] = {}
        for name in names:
            try:
                pages = ct.get_paginator("lookup_events").paginate(
                    LookupAttributes=[{"AttributeKey": "ResourceName", "AttributeValue": name}],
                    StartTime=start, EndTime=self._now, PaginationConfig={"MaxItems": 200},
                )
                for page in pages:
                    for e in page.get("Events", []):
                        if e.get("EventName") in _TRACKED_EVENTS:
                            out.setdefault(name, []).append({"name": e["EventName"], "time": e["EventTime"]})
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"CloudTrail LookupEvents {name}: {exc}")
                break                     # access denied / throttled → stop trying
        return out


# ---------------------------------------------------------------------------
# One-call scan (what the CLI uses)
# ---------------------------------------------------------------------------

def scan_documentdb(session=None, use_mock: bool = False, region: str = "us-east-1",
                    window_days: int = 30, end: datetime | None = None,
                    use_cloudtrail: bool = True) -> ServiceScan:
    """Inventory → metrics → prices for DocumentDB in one Region."""
    return DocumentDBCollector(session=session, use_mock=use_mock, region=region,
                               window_days=window_days, use_cloudtrail=use_cloudtrail).scan(end=end)
