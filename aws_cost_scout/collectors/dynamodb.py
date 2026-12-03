"""
collectors/dynamodb.py
----------------------
Inventory of Amazon DynamoDB and the CloudWatch metrics the DynamoDB rules
(D1–D9) need.

A table becomes several Resources (doc section 4.4), because each part is billed
and judged on its own:
  - one Resource(resource_type="table")
  - one Resource(resource_type="gsi")      per global secondary index, parent_arn = the table
  - one Resource(resource_type="replica")  per global-table replica in another Region,
                                           parent_arn = the table, region = the replica's Region

    dynamodb:ListTables, DescribeTable, ListTagsOfResource, DescribeTimeToLive,
    DescribeContinuousBackups, ListBackups
    application-autoscaling:DescribeScalableTargets, DescribeScalingPolicies

Enrichment calls that fail (no permission) leave their field empty and the scan
goes on; `self.warnings` lists what was skipped.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from aws_cost_scout.collectors.base import BaseCollector
from aws_cost_scout.models import Resource, MetricSpec

WINDOW_DAYS = 30           # D1/D2/D7 30 d (AWS), D3–D6 30 d (21 d minimum)
COMMITMENT_DAYS = 60       # D9: hourly provisioned minima over 60 days
PERIOD_S = 300


def _parse_time(value, now: datetime | None = None):
    """datetime | ISO string | relative '-5d' / '-12h' (mock fixtures) -> aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value)
    if s.startswith("-") and s[-1] in "dh":
        n = float(s[1:-1])
        return (now or datetime.now(timezone.utc)) - (timedelta(days=n) if s[-1] == "d" else timedelta(hours=n))
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class DynamoDBCollector(BaseCollector):
    service = "dynamodb"

    def __init__(self, session=None, use_mock: bool = False, region: str = "us-east-1"):
        super().__init__(session=session, use_mock=use_mock, region=region)
        self.account_id = "000000000000"
        self.warnings: list[str] = []

    # ------------------------------------------------------------------
    # Inventory
    # ------------------------------------------------------------------

    def collect(self) -> list[Resource]:
        if self.use_mock:
            data = self._load_mock("dynamodb_tables.json")
            tables = [data["Tables"][n] for n in data.get("TableNames", data["Tables"].keys())]
        else:
            tables = self._describe_live()
        out: list[Resource] = []
        for t in tables:
            out.extend(self._table_to_resources(t))
        return out

    def _table_to_resources(self, t: dict) -> list[Resource]:
        name = t["TableName"]
        arn = t.get("TableArn") or f"arn:aws:dynamodb:{self.region}:{self.account_id}:table/{name}"
        partition, account = (arn.split(":")[1], arn.split(":")[4]) if arn.startswith("arn:") else ("aws", self.account_id)
        pt = t.get("ProvisionedThroughput") or {}
        bms = t.get("BillingModeSummary") or {}
        billing = bms.get("BillingMode") or ("PROVISIONED" if pt.get("ReadCapacityUnits") else "PAY_PER_REQUEST")
        prov = billing == "PROVISIONED"
        table_class = (t.get("TableClassSummary") or {}).get("TableClass", "STANDARD")
        created = _parse_time(t.get("CreationDateTime"))
        tags = {x["Key"]: x["Value"] for x in t.get("Tags", [])}
        gsis = t.get("GlobalSecondaryIndexes") or []
        stream = t.get("StreamSpecification") or {}

        table = Resource(
            arn=arn, id=name, service="dynamodb", resource_type="table", region=self.region,
            status=t.get("TableStatus", "ACTIVE"), created_at=created, tags=tags,
            config={
                "billing_mode":        billing,                                     # D3, D4, D6
                "rcu":                 pt.get("ReadCapacityUnits", 0) if prov else 0,
                "wcu":                 pt.get("WriteCapacityUnits", 0) if prov else 0,
                "last_increase":       _parse_time(pt.get("LastIncreaseDateTime")),  # window truncation (doc 4.1)
                "last_decrease":       _parse_time(pt.get("LastDecreaseDateTime")),
                "decreases_today":     pt.get("NumberOfDecreasesToday", 0),
                "last_update_to_ppr":  _parse_time(bms.get("LastUpdateToPayPerRequestDateTime")),  # D4
                "size_bytes":          t.get("TableSizeBytes", 0),                   # D1, D5, D8
                "item_count":          t.get("ItemCount", 0),
                "table_class":         table_class,                                  # D5, D9
                "gsi_names":           [g["IndexName"] for g in gsis],
                "gsi_size_bytes":      sum(g.get("IndexSizeBytes", 0) for g in gsis),
                "lsi_count":           len(t.get("LocalSecondaryIndexes") or []),
                "stream_enabled":      bool(stream.get("StreamEnabled")),            # D1 guard, D7
                "stream_label":        t.get("LatestStreamLabel"),
                "replica_regions":     [r["RegionName"] for r in t.get("Replicas", [])],
                "global_table_version": t.get("GlobalTableVersion"),
                "deletion_protection": bool(t.get("DeletionProtectionEnabled")),     # D1 guard
                "ttl_status":          (t.get("TimeToLiveDescription") or {}).get("TimeToLiveStatus", "DISABLED"),  # D8
                "pitr_status":         ((t.get("ContinuousBackupsDescription") or {})
                                        .get("PointInTimeRecoveryDescription") or {})
                                        .get("PointInTimeRecoveryStatus", "DISABLED"),  # D1, D8
                "backups":             [{"name": b.get("BackupName"),
                                         "created": _parse_time(b.get("BackupCreationDateTime")),
                                         "size_bytes": b.get("BackupSizeBytes", 0),
                                         "type": b.get("BackupType", "USER")}
                                        for b in t.get("Backups", [])],              # D8
                "autoscaling":         t.get("AutoScaling"),                         # D3, D6
            },
        )
        out = [table]

        for g in gsis:
            gname = g["IndexName"]
            gpt = g.get("ProvisionedThroughput") or {}
            out.append(Resource(
                arn=g.get("IndexArn") or f"{arn}/index/{gname}", id=f"{name}/index/{gname}",
                service="dynamodb", resource_type="gsi", region=self.region,
                status=g.get("IndexStatus", "ACTIVE"), created_at=created, tags=tags, parent_arn=arn,
                config={
                    "table_name":    name,
                    "index_name":    gname,
                    "billing_mode":  billing,
                    "table_class":   table_class,
                    "rcu":           gpt.get("ReadCapacityUnits", 0) if prov else 0,
                    "wcu":           gpt.get("WriteCapacityUnits", 0) if prov else 0,
                    "last_increase": _parse_time(gpt.get("LastIncreaseDateTime")),
                    "last_decrease": _parse_time(gpt.get("LastDecreaseDateTime")),
                    "size_bytes":    g.get("IndexSizeBytes", 0),
                    "item_count":    g.get("ItemCount", 0),
                    "backfilling":   bool(g.get("Backfilling")),                     # D2/D3 guard
                    "projection":    (g.get("Projection") or {}).get("ProjectionType"),
                    "autoscaling":   g.get("AutoScaling"),
                },
            ))

        for r in t.get("Replicas", []):
            rregion = r.get("RegionName")
            if not rregion or rregion == self.region:
                continue
            override = r.get("ProvisionedThroughputOverride") or {}
            out.append(Resource(
                arn=f"arn:{partition}:dynamodb:{rregion}:{account}:table/{name}", id=f"{name}@{rregion}",
                service="dynamodb", resource_type="replica", region=rregion,
                status=r.get("ReplicaStatus", "ACTIVE"), created_at=created, tags=tags, parent_arn=arn,
                config={
                    "table_name":   name,
                    "billing_mode": billing,
                    "table_class":  (r.get("ReplicaTableClassSummary") or {}).get("TableClass", table_class),
                    "rcu":          override.get("ReadCapacityUnits", table.config["rcu"]),
                    "wcu":          table.config["wcu"],         # replicated writes mirror the table's WCU
                    "size_bytes":   table.config["size_bytes"],
                },
            ))
        return out

    # ------------------------------------------------------------------
    # Metrics shopping list
    # ------------------------------------------------------------------

    def metric_specs(self, res: Resource) -> list[MetricSpec]:
        ns, W, P = "AWS/DynamoDB", WINDOW_DAYS, PERIOD_S
        c = res.config
        name = c.get("table_name", res.id)
        d = (("TableName", name),)
        if res.resource_type == "gsi":
            d = d + (("GlobalSecondaryIndexName", c["index_name"]),)

        specs = [
            MetricSpec(ns, "ConsumedReadCapacityUnits",  d, "Sum", P, W),     # D1, D2, D3, D4, D5, D7
            MetricSpec(ns, "ConsumedWriteCapacityUnits", d, "Sum", P, W),     # D1, D3, D4, D5
        ]
        if res.resource_type == "replica":
            return specs

        specs += [
            MetricSpec(ns, "ReadThrottleEvents",  d, "Sum", P, W),            # D3, D6 guard
            MetricSpec(ns, "WriteThrottleEvents", d, "Sum", P, W),
        ]
        if c.get("billing_mode") == "PROVISIONED":
            specs += [
                MetricSpec(ns, "ProvisionedReadCapacityUnits",  d, "Average", P, W),   # D3, D4, D5, D6
                MetricSpec(ns, "ProvisionedWriteCapacityUnits", d, "Average", P, W),
            ]
            if c.get("table_class", "STANDARD") == "STANDARD":
                specs += [                                                            # D9 hourly minima, 60 d
                    MetricSpec(ns, "ProvisionedReadCapacityUnits",  d, "Minimum", 3600, COMMITMENT_DAYS),
                    MetricSpec(ns, "ProvisionedWriteCapacityUnits", d, "Minimum", 3600, COMMITMENT_DAYS),
                ]
        if res.resource_type == "table" and c.get("stream_enabled") and c.get("stream_label"):
            specs.append(MetricSpec(ns, "SuccessfulRequestLatency",                   # D1 guard, D7 stream readers
                                    (("TableName", name), ("StreamLabel", c["stream_label"]),
                                     ("Operation", "GetRecords")), "SampleCount", P, W))
        return specs

    # ------------------------------------------------------------------
    # Live describe
    # ------------------------------------------------------------------

    def _safe(self, fn, default, what: str):
        try:
            return fn()
        except Exception as exc:              # enrichment is optional: record and go on
            self.warnings.append(f"{what}: {exc}")
            return default

    def _describe_live(self) -> list[dict]:
        self._require_session()
        ddb = self.session.client("dynamodb", region_name=self.region)
        scaling = self._safe(self._autoscaling, {}, "application-autoscaling")
        names: list[str] = []
        for page in ddb.get_paginator("list_tables").paginate():
            names.extend(page.get("TableNames", []))
        tables = []
        for name in names:
            try:
                t = ddb.describe_table(TableName=name)["Table"]
            except Exception as exc:
                self.warnings.append(f"DescribeTable {name}: {exc}")
                continue
            if t.get("TableArn"):
                self.account_id = t["TableArn"].split(":")[4]
            t["Tags"] = self._safe(lambda: self._tags(ddb, t["TableArn"]), [], f"tags {name}")
            t["TimeToLiveDescription"] = self._safe(
                lambda: ddb.describe_time_to_live(TableName=name).get("TimeToLiveDescription", {}),
                {}, f"DescribeTimeToLive {name}")
            t["ContinuousBackupsDescription"] = self._safe(
                lambda: ddb.describe_continuous_backups(TableName=name).get("ContinuousBackupsDescription", {}),
                {}, f"DescribeContinuousBackups {name}")
            t["Backups"] = self._safe(lambda: self._user_backups(ddb, name), [], f"ListBackups {name}")
            t["AutoScaling"] = scaling.get(f"table/{name}")
            for g in t.get("GlobalSecondaryIndexes") or []:
                g["AutoScaling"] = scaling.get(f"table/{name}/index/{g['IndexName']}")
            tables.append(t)
        return tables

    @staticmethod
    def _tags(ddb, arn: str) -> list[dict]:
        tags, token = [], None
        while True:
            resp = ddb.list_tags_of_resource(ResourceArn=arn, **({"NextToken": token} if token else {}))
            tags.extend(resp.get("Tags", []))
            token = resp.get("NextToken")
            if not token:
                return tags

    @staticmethod
    def _user_backups(ddb, name: str) -> list[dict]:
        out, start = [], None
        while True:
            resp = ddb.list_backups(TableName=name, BackupType="USER",
                                    **({"ExclusiveStartBackupArn": start} if start else {}))
            out.extend(resp.get("BackupSummaries", []))
            start = resp.get("LastEvaluatedBackupArn")
            if not start:
                return out

    def _autoscaling(self) -> dict:
        aas = self.session.client("application-autoscaling", region_name=self.region)
        targets: dict[tuple, dict] = {}
        for page in aas.get_paginator("describe_scalable_targets").paginate(ServiceNamespace="dynamodb"):
            for t in page.get("ScalableTargets", []):
                targets[(t["ResourceId"], t["ScalableDimension"])] = {
                    "min": t.get("MinCapacity"), "max": t.get("MaxCapacity"), "target": None}
        for page in aas.get_paginator("describe_scaling_policies").paginate(ServiceNamespace="dynamodb"):
            for p in page.get("ScalingPolicies", []):
                k = (p["ResourceId"], p["ScalableDimension"])
                cfg = p.get("TargetTrackingScalingPolicyConfiguration") or {}
                if k in targets and "TargetValue" in cfg:
                    targets[k]["target"] = cfg["TargetValue"]
        out: dict[str, dict] = {}
        for (rid, dim), v in targets.items():
            out.setdefault(rid, {})["read" if dim.endswith("ReadCapacityUnits") else "write"] = v
        return out
