"""
collectors/dynamodb.py
----------------------
DynamoDB inventory + metric specs (catalog §1.2, §2.3) on the new
``BaseCollector`` / ``Resource`` / ``MetricSpec`` model.

Resources produced
------------------
  dynamodb:table    one per table
  dynamodb:gsi      one per global secondary index   (parent_arn = table ARN)
  dynamodb:replica  one per global-table replica in another Region
                    (parent_arn = table ARN, region = replica Region)

GSIs and replicas are separate resources because they are billed and
evaluated independently (§4.4).

Read-only API calls (live mode)
-------------------------------
  dynamodb:ListTables, DescribeTable, ListTagsOfResource, DescribeTimeToLive,
  DescribeContinuousBackups, ListBackups
  application-autoscaling:DescribeScalableTargets, DescribeScalingPolicies
  sts:GetCallerIdentity
  ce:GetReservationPurchaseRecommendation   (optional, for D9)

Every per-table enrichment call is wrapped: an AccessDenied on, say, ListBackups
records a warning and the scan continues with that field empty.

``scan_dynamodb()`` at the bottom is the one call the CLI needs.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rich.console import Console

from aws_cost_scout.collectors.dynamodb_documentdb_base import TimeSeriesCollector
from aws_cost_scout.dynamodb_documentdb_models import MetricSpec, Resource, ServiceScan
from aws_cost_scout.pricing.dynamodb_prices import DynamoDBPrices

console = Console(stderr=True)

NS = "AWS/DynamoDB"
MOCK_FILE = "dynamodb_scan.json"

_REGION_NAMES = {
    "us-east-1": "US East (N. Virginia)", "us-east-2": "US East (Ohio)",
    "us-west-1": "US West (N. California)", "us-west-2": "US West (Oregon)",
    "eu-west-1": "EU (Ireland)", "eu-west-2": "EU (London)", "eu-central-1": "EU (Frankfurt)",
    "ap-south-1": "Asia Pacific (Mumbai)", "ap-southeast-1": "Asia Pacific (Singapore)",
    "ap-southeast-2": "Asia Pacific (Sydney)", "ap-northeast-1": "Asia Pacific (Tokyo)",
    "me-south-1": "Middle East (Bahrain)", "me-central-1": "Middle East (UAE)",
}


def parse_ts(value, now: datetime | None = None) -> datetime | None:
    """datetime | ISO string | relative '-5d' / '-12h' (mock fixtures) → aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value)
    if s.startswith("-") and s[-1] in "dh":
        now = now or datetime.now(tz=timezone.utc)
        n = float(s[1:-1])
        return now - (timedelta(days=n) if s[-1] == "d" else timedelta(hours=n))
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class DynamoDBCollector(TimeSeriesCollector):
    """Collects DynamoDB tables, GSIs and global-table replicas (BaseCollector via TimeSeriesCollector)."""

    service = "dynamodb"
    top_level_type = "dynamodb:table"

    def __init__(self, session=None, use_mock: bool = False, region: str = "us-east-1",
                 window_days: int = 30, commitment_window_days: int = 60):
        super().__init__(session=session, use_mock=use_mock, region=region)
        self.window_days = window_days
        self.commitment_window_days = commitment_window_days

    # ------------------------------------------------------------------
    # BaseCollector interface
    # ------------------------------------------------------------------
    def collect(self) -> list[Resource]:
        if self.use_mock:
            raw = self._load_mock(MOCK_FILE)
            self.account_id = raw.get("account_id", "111122223333")
            self.region = raw.get("region", self.region)
            self.mock_profiles = raw.get("metrics", {})
            self.mock_extras = raw.get("extras", {})
            tables = raw.get("tables", [])
        else:
            tables = self._describe_all_live()

        resources: list[Resource] = []
        for t in tables:
            resources.extend(self._normalise(t))
        console.print(
            f"[green][+][/green] DynamoDB: [bold]{sum(r.resource_type == 'dynamodb:table' for r in resources)}"
            f"[/bold] table(s), {sum(r.resource_type == 'dynamodb:gsi' for r in resources)} GSI(s), "
            f"{sum(r.resource_type == 'dynamodb:replica' for r in resources)} replica(s) in {self.region}."
        )
        return resources

    def metric_specs(self, res: Resource) -> list[MetricSpec]:
        c, W = res.config, self.window_days
        dims: tuple = (("TableName", c["table_name"]),)
        if res.resource_type == "dynamodb:gsi":
            dims = dims + (("GlobalSecondaryIndexName", c["index_name"]),)

        def spec(metric, stat, period=300, window=W, d=dims):
            return MetricSpec(NS, metric, d, stat, period, window)

        specs = [spec("ConsumedReadCapacityUnits", "Sum"),
                 spec("ConsumedWriteCapacityUnits", "Sum")]
        if res.resource_type == "dynamodb:replica":
            return specs

        specs += [spec("ReadThrottleEvents", "Sum"), spec("WriteThrottleEvents", "Sum")]
        if c["billing_mode"] == "PROVISIONED":
            specs += [spec("ProvisionedReadCapacityUnits", "Average"),
                      spec("ProvisionedWriteCapacityUnits", "Average")]
            if c.get("table_class", "STANDARD") == "STANDARD":
                # D9 needs 60 days of hourly provisioned levels
                specs += [spec("ProvisionedReadCapacityUnits", "Average", 3600, self.commitment_window_days),
                          spec("ProvisionedWriteCapacityUnits", "Average", 3600, self.commitment_window_days)]
        if res.resource_type == "dynamodb:table" and c.get("stream_enabled") and c.get("stream_label"):
            specs.append(spec(
                "SuccessfulRequestLatency", "SampleCount",
                d=(("TableName", c["table_name"]), ("StreamLabel", c["stream_label"]),
                   ("Operation", "GetRecords")),
            ))
        return specs

    def load_prices(self) -> DynamoDBPrices:
        return DynamoDBPrices.load(session=self.session, region=self.region, use_mock=self.use_mock)

    def collect_extras(self) -> dict:
        return {"ce_reserved_capacity": ce_reserved_capacity_recommendation(self.session, self.region)}

    def mock_default_profile(self, res: Resource, spec: MetricSpec) -> dict | None:
        """Fixture shortcuts: provisioned metrics follow config, throttles default to zero."""
        if spec.metric == "ProvisionedReadCapacityUnits":
            return {"type": "constant", "value": res.config.get("rcu", 0)}
        if spec.metric == "ProvisionedWriteCapacityUnits":
            return {"type": "constant", "value": res.config.get("wcu", 0)}
        if spec.metric.endswith("ThrottleEvents"):
            return {"type": "zero"}
        return None

    # ------------------------------------------------------------------
    # Normalisation (raw DescribeTable dict + enrichment keys → Resources)
    # ------------------------------------------------------------------
    def _normalise(self, t: dict) -> list[Resource]:
        name = t["TableName"]
        arn = t.get("TableArn") or f"arn:aws:dynamodb:{self.region}:{self.account_id}:table/{name}"
        partition = arn.split(":")[1] if arn.startswith("arn:") else "aws"
        pt = t.get("ProvisionedThroughput") or {}
        bms = t.get("BillingModeSummary") or {}
        billing = bms.get("BillingMode") or ("PROVISIONED" if pt.get("ReadCapacityUnits") else "PAY_PER_REQUEST")
        table_class = (t.get("TableClassSummary") or {}).get("TableClass", "STANDARD")
        created = parse_ts(t.get("CreationDateTime"), self._now)
        tags = {x["Key"]: x["Value"] for x in t.get("Tags", [])}
        ttl = (t.get("TimeToLiveDescription") or {}).get("TimeToLiveStatus", "DISABLED")
        pitr = ((t.get("ContinuousBackupsDescription") or {})
                .get("PointInTimeRecoveryDescription") or {}).get("PointInTimeRecoveryStatus", "DISABLED")
        gsis = t.get("GlobalSecondaryIndexes") or []
        stream = t.get("StreamSpecification") or {}

        table = Resource(
            arn=arn, id=name, service="dynamodb", region=self.region,
            status=t.get("TableStatus", "ACTIVE"), resource_type="dynamodb:table",
            created_at=created, tags=tags,
            config={
                "table_name": name,
                "billing_mode": billing,
                "rcu": pt.get("ReadCapacityUnits", 0) if billing == "PROVISIONED" else 0,
                "wcu": pt.get("WriteCapacityUnits", 0) if billing == "PROVISIONED" else 0,
                "last_increase": parse_ts(pt.get("LastIncreaseDateTime"), self._now),
                "last_decrease": parse_ts(pt.get("LastDecreaseDateTime"), self._now),
                "decreases_today": pt.get("NumberOfDecreasesToday", 0),
                "last_update_to_ppr": parse_ts(bms.get("LastUpdateToPayPerRequestDateTime"), self._now),
                "size_bytes": t.get("TableSizeBytes", 0),
                "item_count": t.get("ItemCount", 0),
                "table_class": table_class,
                "gsi_names": [g["IndexName"] for g in gsis],
                "gsi_size_bytes": sum(g.get("IndexSizeBytes", 0) for g in gsis),
                "lsi_count": len(t.get("LocalSecondaryIndexes") or []),
                "stream_enabled": bool(stream.get("StreamEnabled")),
                "stream_label": t.get("LatestStreamLabel"),
                "replica_regions": [r["RegionName"] for r in t.get("Replicas", [])],
                "global_table_version": t.get("GlobalTableVersion"),
                "deletion_protection": bool(t.get("DeletionProtectionEnabled")),
                "ttl_status": ttl,
                "pitr_status": pitr,
                "backups": [
                    {"arn": b.get("BackupArn"), "name": b.get("BackupName"),
                     "created": parse_ts(b.get("BackupCreationDateTime"), self._now),
                     "size_bytes": b.get("BackupSizeBytes", 0), "type": b.get("BackupType", "USER")}
                    for b in t.get("Backups", [])
                ],
                "autoscaling": t.get("AutoScaling"),
            },
        )
        out = [table]

        for g in gsis:
            gname = g["IndexName"]
            gpt = g.get("ProvisionedThroughput") or {}
            out.append(Resource(
                arn=g.get("IndexArn") or f"{arn}/index/{gname}",
                id=f"{name}/index/{gname}", service="dynamodb", region=self.region,
                status=g.get("IndexStatus", "ACTIVE"), resource_type="dynamodb:gsi",
                created_at=created, tags=tags, parent_arn=arn,
                config={
                    "table_name": name, "index_name": gname,
                    "billing_mode": billing, "table_class": table_class,
                    "rcu": gpt.get("ReadCapacityUnits", 0) if billing == "PROVISIONED" else 0,
                    "wcu": gpt.get("WriteCapacityUnits", 0) if billing == "PROVISIONED" else 0,
                    "last_increase": parse_ts(gpt.get("LastIncreaseDateTime"), self._now),
                    "last_decrease": parse_ts(gpt.get("LastDecreaseDateTime"), self._now),
                    "size_bytes": g.get("IndexSizeBytes", 0),
                    "item_count": g.get("ItemCount", 0),
                    "backfilling": bool(g.get("Backfilling")),
                    "projection": (g.get("Projection") or {}).get("ProjectionType"),
                    "autoscaling": g.get("AutoScaling"),
                },
            ))

        for r in t.get("Replicas", []):
            rregion = r.get("RegionName")
            if not rregion or rregion == self.region:
                continue
            override = r.get("ProvisionedThroughputOverride") or {}
            out.append(Resource(
                arn=f"arn:{partition}:dynamodb:{rregion}:{self.account_id}:table/{name}",
                id=f"{name}@{rregion}", service="dynamodb", region=rregion,
                status=r.get("ReplicaStatus", "ACTIVE"), resource_type="dynamodb:replica",
                created_at=created, tags=tags, parent_arn=arn,
                config={
                    "table_name": name, "billing_mode": billing,
                    "table_class": (r.get("ReplicaTableClassSummary") or {}).get("TableClass", table_class),
                    "rcu": override.get("ReadCapacityUnits", table.config["rcu"]),
                    "wcu": table.config["wcu"],          # replicated writes mirror the table's WCU
                    "size_bytes": table.config["size_bytes"],
                },
            ))
        return out

    # ------------------------------------------------------------------
    # Live describe
    # ------------------------------------------------------------------
    def _describe_all_live(self) -> list[dict]:
        self._require_session()
        ddb = self.session.client("dynamodb", region_name=self.region)
        self.account_id = self._safe(
            lambda: self.session.client("sts").get_caller_identity()["Account"], "unknown", "sts")
        scaling = self._safe(self._load_autoscaling, {}, "application-autoscaling")

        names: list[str] = []
        for page in ddb.get_paginator("list_tables").paginate():
            names.extend(page.get("TableNames", []))

        tables = []
        for name in names:
            try:
                t = ddb.describe_table(TableName=name)["Table"]
            except Exception as exc:  # noqa: BLE001
                self.warnings.append(f"DescribeTable {name}: {exc}")
                continue
            if self.account_id == "unknown" and t.get("TableArn"):
                self.account_id = t["TableArn"].split(":")[4]
            t["Tags"] = self._safe(lambda: self._list_tags(ddb, t["TableArn"]), [], f"tags {name}")
            t["TimeToLiveDescription"] = self._safe(
                lambda: ddb.describe_time_to_live(TableName=name).get("TimeToLiveDescription", {}),
                {}, f"DescribeTimeToLive {name}")
            t["ContinuousBackupsDescription"] = self._safe(
                lambda: ddb.describe_continuous_backups(TableName=name).get("ContinuousBackupsDescription", {}),
                {}, f"DescribeContinuousBackups {name}")
            t["Backups"] = self._safe(lambda: self._list_user_backups(ddb, name), [], f"ListBackups {name}")
            t["AutoScaling"] = scaling.get(f"table/{name}")
            for g in t.get("GlobalSecondaryIndexes") or []:
                g["AutoScaling"] = scaling.get(f"table/{name}/index/{g['IndexName']}")
            tables.append(t)
        for w in self.warnings:
            console.print(f"[yellow][!][/yellow] DynamoDB: {w}")
        return tables

    @staticmethod
    def _list_tags(ddb, arn: str) -> list[dict]:
        tags, token = [], None
        while True:
            kw = {"ResourceArn": arn, **({"NextToken": token} if token else {})}
            resp = ddb.list_tags_of_resource(**kw)
            tags.extend(resp.get("Tags", []))
            token = resp.get("NextToken")
            if not token:
                return tags

    @staticmethod
    def _list_user_backups(ddb, name: str) -> list[dict]:
        out, start = [], None
        while True:
            kw = {"TableName": name, "BackupType": "USER",
                  **({"ExclusiveStartBackupArn": start} if start else {})}
            resp = ddb.list_backups(**kw)
            out.extend(resp.get("BackupSummaries", []))
            start = resp.get("LastEvaluatedBackupArn")
            if not start:
                return out

    def _load_autoscaling(self) -> dict:
        aas = self.session.client("application-autoscaling", region_name=self.region)
        targets: dict[tuple[str, str], dict] = {}
        for page in aas.get_paginator("describe_scalable_targets").paginate(ServiceNamespace="dynamodb"):
            for t in page.get("ScalableTargets", []):
                targets[(t["ResourceId"], t["ScalableDimension"])] = {
                    "min": t.get("MinCapacity"), "max": t.get("MaxCapacity"), "target": None}
        for page in aas.get_paginator("describe_scaling_policies").paginate(ServiceNamespace="dynamodb"):
            for p in page.get("ScalingPolicies", []):
                key = (p["ResourceId"], p["ScalableDimension"])
                cfg = p.get("TargetTrackingScalingPolicyConfiguration") or {}
                if key in targets and "TargetValue" in cfg:
                    targets[key]["target"] = cfg["TargetValue"]
        out: dict[str, dict] = {}
        for (rid, dim), v in targets.items():
            side = "read" if dim.endswith("ReadCapacityUnits") else "write"
            out.setdefault(rid, {})[side] = v
        return out


# ---------------------------------------------------------------------------
# Cost Explorer reserved-capacity recommendation (D9, optional)
# ---------------------------------------------------------------------------

def _find_regions(obj) -> list[str]:
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "Region" and isinstance(v, str):
                found.append(v)
            else:
                found.extend(_find_regions(v))
    elif isinstance(obj, list):
        for x in obj:
            found.extend(_find_regions(x))
    return found


def ce_reserved_capacity_recommendation(session, region: str) -> dict | None:
    """Returns {"monthly_savings": float, "scope": "region"|"account", "details": int} or None."""
    try:
        ce = session.client("ce", region_name="us-east-1")
        resp = ce.get_reservation_purchase_recommendation(
            Service="Amazon DynamoDB Service",
            LookbackPeriodInDays="SIXTY_DAYS",
            TermInYears="ONE_YEAR",
            PaymentOption="PARTIAL_UPFRONT",
        )
    except Exception as exc:  # noqa: BLE001
        console.print(f"[yellow][!][/yellow] Cost Explorer DynamoDB recommendation unavailable: {exc}")
        return None
    names = {region, _REGION_NAMES.get(region, region)}
    regional, account_total, n = 0.0, 0.0, 0
    for rec in resp.get("Recommendations", []):
        for d in rec.get("RecommendationDetails", []):
            amt = float(d.get("EstimatedMonthlySavingsAmount", 0) or 0)
            account_total += amt
            if names & set(_find_regions(d.get("InstanceDetails", {}))):
                regional += amt
                n += 1
    if account_total <= 0:
        return {"monthly_savings": 0.0, "scope": "account", "details": 0}
    if n:
        return {"monthly_savings": regional, "scope": "region", "details": n}
    return {"monthly_savings": account_total, "scope": "account", "details": 0}


# ---------------------------------------------------------------------------
# One-call scan (what the CLI uses)
# ---------------------------------------------------------------------------

def scan_dynamodb(session=None, use_mock: bool = False, region: str = "us-east-1",
                  window_days: int = 30, end: datetime | None = None) -> ServiceScan:
    """Inventory → metrics → prices for DynamoDB in one Region."""
    return DynamoDBCollector(session=session, use_mock=use_mock, region=region,
                             window_days=window_days).scan(end=end)
