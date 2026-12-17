"""
collectors/opensearch.py
------------------------
Inventory of Amazon OpenSearch Service and the CloudWatch metrics the
OpenSearch rules (O1–O8) need.

Three kinds of Resource:
  - resource_type="domain"      one per managed domain (data nodes, dedicated
                                masters, UltraWarm, EBS)          -> AWS/ES metrics
  - resource_type="collection"  one per OpenSearch Serverless collection
                                                                  -> AWS/AOSS metrics
  - resource_type="ocu"         one pseudo resource per Region for the Serverless
                                OCU pool (OCUs are billed per account, not per
                                collection); only when collections exist (O7)

Reserved Instances (O8) are account-level: collect_reserved_instances() reads them
for engine/commitments_opensearch.py.

IAM (read-only):
    es:ListDomainNames, es:DescribeDomains, es:ListTags, es:DescribeReservedInstances
    aoss:ListCollections, aoss:BatchGetCollection, aoss:GetAccountSettings,
    aoss:ListTagsForResource
    cloudwatch:GetMetricData

DescribeDomains has no creation time (only a `Created` flag); in live mode the
rules fall back to the age of the metric data. The mock fixture carries
`_CreatedAt` so the "too new" control can be tested.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from aws_cost_scout.collectors.base import BaseCollector
from aws_cost_scout.collectors.dynamodb import _parse_time
from aws_cost_scout.models import Resource, MetricSpec

WINDOW_DAYS = 30          # O1 30 d HIGH, O2/O3/O4 28 d, O6 28 d + trend, O7 30 d
PERIOD_S = 300
MOCK_FILE = "opensearch_domains.json"
DEFAULT_MIN_OCU = {True: 2, False: 1}   # [AWS] account minimum with / without standby replicas


def _tags(raw: list | None) -> dict:
    return {(t.get("Key") or t.get("key")): (t.get("Value") or t.get("value")) for t in raw or []}


def _account(arn: str) -> str:
    parts = arn.split(":")
    return parts[4] if len(parts) > 4 else ""


class OpenSearchCollector(BaseCollector):
    service = "opensearch"

    def __init__(self, session=None, use_mock: bool = False, region: str = "us-east-1"):
        super().__init__(session=session, use_mock=use_mock, region=region)
        self.warnings: list[str] = []

    # ------------------------------------------------------------------
    # Inventory
    # ------------------------------------------------------------------

    def collect(self) -> list[Resource]:
        if self.use_mock:
            data = self._load_mock(MOCK_FILE)
            domains, tags = data.get("DomainStatusList", []), data.get("Tags", {})
            collections, settings = data.get("Collections", []), data.get("AccountSettings", {})
        else:
            domains, tags = self._describe_domains_live()
            collections, settings = self._describe_serverless_live()

        out = [self._domain_to_resource(d, _tags(tags.get(d["ARN"], d.get("TagList")))) for d in domains
               if not d.get("Deleted")]
        cols = [self._collection_to_resource(c) for c in collections if c.get("status", "ACTIVE") != "DELETING"]
        out += cols
        if cols:
            out.append(self._ocu_resource(cols, settings))
        return out

    def _domain_to_resource(self, d: dict, tags: dict) -> Resource:
        cc, ebs = d.get("ClusterConfig", {}), d.get("EBSOptions", {})
        name, arn = d["DomainName"], d["ARN"]
        zone = cc.get("ZoneAwarenessEnabled", False)
        return Resource(
            arn=arn, id=name, service="opensearch", resource_type="domain", region=self.region,
            status="processing" if d.get("Processing") else ("active" if d.get("Created", True) else "creating"),
            created_at=_parse_time(d.get("_CreatedAt")), tags=tags,
            config={
                "account_id":        _account(arn),                                   # ClientId dimension
                "engine_version":    d.get("EngineVersion", ""),                      # O5 Graviton support
                "instance_type":     cc.get("InstanceType", ""),                      # O2, O5, O8, pricing
                "instance_count":    int(cc.get("InstanceCount", 1)),
                "dedicated_master":  bool(cc.get("DedicatedMasterEnabled")),          # O4
                "master_type":       cc.get("DedicatedMasterType"),
                "master_count":      int(cc.get("DedicatedMasterCount") or 0),
                "zone_awareness":    bool(zone),
                "az_count":          int((cc.get("ZoneAwarenessConfig") or {}).get("AvailabilityZoneCount", 2))
                                     if zone else 1,                                  # O2 node count floor
                "warm_enabled":      bool(cc.get("WarmEnabled")),                     # O6
                "warm_type":         cc.get("WarmType"),
                "warm_count":        int(cc.get("WarmCount") or 0),
                "cold_enabled":      bool((cc.get("ColdStorageOptions") or {}).get("Enabled")),
                "ebs_enabled":       bool(ebs.get("EBSEnabled", True)),
                "volume_type":       (ebs.get("VolumeType") or "gp2").lower(),         # O3, O5
                "volume_size_gb":    float(ebs.get("VolumeSize") or 0),               # per data node
                "iops":              ebs.get("Iops"),
                "throughput":        ebs.get("Throughput"),
                "processing":        bool(d.get("Processing")),
            },
        )

    def _collection_to_resource(self, c: dict) -> Resource:
        arn = c["arn"]
        created = c.get("createdDate")
        if isinstance(created, (int, float)):
            created = datetime.fromtimestamp(created / 1000, tz=timezone.utc)
        return Resource(
            arn=arn, id=c["name"], service="opensearch", resource_type="collection", region=self.region,
            status=(c.get("status") or "ACTIVE").lower(), created_at=_parse_time(created),
            tags=_tags(c.get("tags")),
            config={
                "account_id":       _account(arn),
                "collection_id":    c.get("id", ""),
                "collection_type":  c.get("type", ""),                                # SEARCH | TIMESERIES | VECTORSEARCH
                "standby_replicas": (c.get("standbyReplicas") or "ENABLED") == "ENABLED",
            },
        )

    def _ocu_resource(self, cols: list[Resource], settings: dict) -> Resource:
        acct = cols[0].config["account_id"]
        standby = any(c.config["standby_replicas"] for c in cols)
        limits = settings.get("capacityLimits", {})
        default_min = DEFAULT_MIN_OCU[standby]
        return Resource(
            arn=f"arn:aws:aoss:{self.region}:{acct}:ocu-pool", id=f"serverless-ocu ({self.region})",
            service="opensearch", resource_type="ocu", region=self.region, status="active", created_at=None,
            config={
                "account_id":        acct,
                "collections":       [c.id for c in cols],
                "standby_replicas":  standby,
                # a configured floor (collection groups); else the AWS default floor
                "min_indexing_ocu":  float(limits.get("minIndexingCapacityInOCU", default_min / 2)),
                "min_search_ocu":    float(limits.get("minSearchCapacityInOCU", default_min / 2)),
                "max_indexing_ocu":  limits.get("maxIndexingCapacityInOCU"),
                "max_search_ocu":    limits.get("maxSearchCapacityInOCU"),
                "default_min_ocu":   default_min,
            },
        )

    # ------------------------------------------------------------------
    # Metrics shopping list
    # ------------------------------------------------------------------

    def metric_specs(self, res: Resource) -> list[MetricSpec]:
        W, P, acct = WINDOW_DAYS, PERIOD_S, res.config.get("account_id", "")
        if res.resource_type == "collection":
            ns = "AWS/AOSS"
            d = (("CollectionId", res.config["collection_id"]), ("CollectionName", res.id), ("ClientId", acct))
            return [MetricSpec(ns, "SearchRequestRate",    d, "Sum",     P, W),          # O7
                    MetricSpec(ns, "IngestionRequestRate", d, "Sum",     P, W),          # O7
                    MetricSpec(ns, "StorageUsedInS3",      d, "Maximum", P, W)]          # O7 saving
        if res.resource_type == "ocu":
            d = (("ClientId", acct),)
            return [MetricSpec("AWS/AOSS", "IndexingOCU", d, "Maximum", P, W),          # O7 floor
                    MetricSpec("AWS/AOSS", "SearchOCU",   d, "Maximum", P, W)]

        ns, d = "AWS/ES", (("DomainName", res.id), ("ClientId", acct))
        specs = [
            MetricSpec(ns, "SearchRate",               d, "Sum",     P, W),   # O1, O2
            MetricSpec(ns, "IndexingRate",             d, "Sum",     P, W),   # O1, O2
            MetricSpec(ns, "CPUUtilization",           d, "Maximum", P, W),   # O1 guard, O2, O8 running share
            MetricSpec(ns, "JVMMemoryPressure",        d, "Maximum", P, W),   # O2
            MetricSpec(ns, "FreeStorageSpace",         d, "Minimum", P, W),   # O2 / O3 (smallest node, MiB)
            MetricSpec(ns, "ClusterUsedSpace",         d, "Maximum", P, W),   # O3, O6 (domain total, MiB)
            MetricSpec(ns, "Nodes",                    d, "Maximum", P, W),   # O2
            MetricSpec(ns, "SearchLatency",            d, "Maximum", P, W),   # O2 guard
            MetricSpec(ns, "IndexingLatency",          d, "Maximum", P, W),   # O2 guard
            MetricSpec(ns, "ThreadpoolSearchRejected", d, "Sum",     P, W),   # O2 guard
            MetricSpec(ns, "ThreadpoolWriteRejected",  d, "Sum",     P, W),   # O2 guard
            MetricSpec(ns, "ClusterIndexWritesBlocked", d, "Maximum", P, W),  # O2 guard
            MetricSpec(ns, "ClusterStatus.red",        d, "Maximum", P, W),   # O2 guard
            MetricSpec(ns, "ClusterStatus.yellow",     d, "Maximum", P, W),   # O2 guard
            MetricSpec(ns, "ReadIOPS",                 d, "Maximum", P, W),   # O5 gp3 baseline check
            MetricSpec(ns, "WriteIOPS",                d, "Maximum", P, W),
        ]
        if res.config.get("dedicated_master"):
            specs += [MetricSpec(ns, "MasterCPUUtilization",    d, "Maximum", P, W),   # O4
                      MetricSpec(ns, "MasterJVMMemoryPressure", d, "Maximum", P, W)]
        return specs

    # ------------------------------------------------------------------
    # Live describe
    # ------------------------------------------------------------------

    def _describe_domains_live(self) -> tuple[list[dict], dict]:
        self._require_session()
        es = self.session.client("opensearch", region_name=self.region)
        names = [d["DomainName"] for d in es.list_domain_names().get("DomainNames", [])]
        domains: list[dict] = []
        for i in range(0, len(names), 5):                       # DescribeDomains takes up to 5 names
            domains += es.describe_domains(DomainNames=names[i:i + 5]).get("DomainStatusList", [])
        tags = {}
        for d in domains:
            try:
                tags[d["ARN"]] = es.list_tags(ARN=d["ARN"]).get("TagList", [])
            except Exception as exc:
                self.warnings.append(f"ListTags {d['DomainName']}: {exc}")
        return domains, tags

    def _describe_serverless_live(self) -> tuple[list[dict], dict]:
        try:
            aoss = self.session.client("opensearchserverless", region_name=self.region)
            ids = [c["id"] for c in aoss.list_collections().get("collectionSummaries", [])]
            details = aoss.batch_get_collection(ids=ids).get("collectionDetails", []) if ids else []
            for c in details:
                try:
                    c["tags"] = aoss.list_tags_for_resource(resourceArn=c["arn"]).get("tags", [])
                except Exception as exc:
                    self.warnings.append(f"aoss ListTagsForResource {c.get('name')}: {exc}")
            settings = aoss.get_account_settings().get("accountSettingsDetail", {}) if details else {}
            return details, settings
        except Exception as exc:                   # Serverless not used / no permission: domains only
            self.warnings.append(f"OpenSearch Serverless: {exc}")
            return [], {}


def collect_reserved_instances(session=None, use_mock: bool = False, region: str = "us-east-1") -> list[dict] | None:
    """Active OpenSearch Reserved Instances: [{"id", "instance_type", "count", "payment"}]. None = unknown."""
    if use_mock:
        path = Path(__file__).resolve().parents[2] / "tests" / "mock_data" / MOCK_FILE
        raw = json.loads(path.read_text(encoding="utf-8")).get("ReservedInstances", []) if path.exists() else []
    else:
        try:
            es = session.client("opensearch", region_name=region)
            raw = es.describe_reserved_instances().get("ReservedInstances", [])
        except Exception:                          # no permission: unknown, not none
            return None
    return [{"id": r.get("ReservationName") or r.get("ReservedInstanceId"), "instance_type": r.get("InstanceType"),
             "count": int(r.get("InstanceCount", 1)), "payment": r.get("PaymentOption")}
            for r in raw if (r.get("State") or "active").lower() in ("active", "payment-pending")]
