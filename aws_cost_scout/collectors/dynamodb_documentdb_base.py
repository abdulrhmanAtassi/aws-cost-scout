"""
collectors/dynamodb_documentdb_base.py
------------------------
``TimeSeriesCollector`` — an abstract ``BaseCollector`` for services whose
rules need CloudWatch time series (DynamoDB, DocumentDB, and any later
service built on ``Resource`` / ``MetricSpec``).

It still leaves ``collect()`` and ``metric_specs()`` abstract (the
``BaseCollector`` contract) and adds:

  collect_metrics(resources, end)  every MetricSpec → MetricSeries
  scan()                           collect → metrics → prices → ServiceScan

Live mode uses ``cloudwatch:GetMetricData`` (catalog §1.1): up to 500 queries
per call, ``NextToken`` paging, one client per Region (global-table replicas
live in other Regions).  Requests are grouped by ``(region, window_days)``
because all queries in one call share StartTime/EndTime.  A failed batch is
recorded in ``warnings`` and its series stay empty, so rules report
"insufficient data" instead of a finding.

Mock mode turns small JSON *profiles* from the service's fixture (loaded with
``BaseCollector._load_mock``) into deterministic series, so fixtures stay tiny
even for 30 days of 5-minute data:

    {"type": "zero"}                                    all zeros
    {"type": "absent"}                                  no datapoints
    {"type": "constant", "value": 42, "noise": 0.05}
    {"type": "daily", "base": 5, "peak": 80, "peak_hour": 14,
     "weekend_factor": 0.5, "noise": 0.05}
    {"type": "spiky", "base": 2, "spike": 300, "every_hours": 24, "spike_minutes": 10}
    {"type": "step", "before": 100, "after": 10, "change_days_ago": 5}

Optional keys: ``start_days_ago`` (series starts later), ``gaps``
([[from_days_ago, to_days_ago], ...]), ``max`` (clamp), ``per_second``
(default true: for Sum/SampleCount the value is a per-second rate × period).
"""

from __future__ import annotations

import math
import random
from abc import abstractmethod
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from rich.console import Console

# Must come before collectors.base: it makes aws_cost_scout.models importable (see that module).
from aws_cost_scout.dynamodb_documentdb_models import MetricSeries, MetricSpec, Resource, ServiceScan  # isort: skip
from aws_cost_scout.collectors.base import BaseCollector  # isort: skip

console = Console(stderr=True)

MAX_QUERIES_PER_CALL = 500
# Trailing minutes dropped from every window: CloudWatch delivery lags, so the
# newest interval is usually incomplete (catalog §5.3 a).
TRAILING_EXCLUSION = timedelta(minutes=15)


def spec_key(spec: MetricSpec) -> str:
    """Stable lookup key for a series: ``Metric|Statistic|Period``."""
    return f"{spec.metric}|{spec.statistic}|{spec.period_s}"


def default_window_end(now: Optional[datetime] = None) -> datetime:
    """``now − 15 min`` floored to a 5-minute boundary (UTC); shared by every rule window."""
    t = (now or datetime.now(tz=timezone.utc)) - TRAILING_EXCLUSION
    e = int(t.timestamp())
    return datetime.fromtimestamp(e - e % 300, tz=timezone.utc)

SeriesMap = Dict[str, Dict[str, MetricSeries]]


class TimeSeriesCollector(BaseCollector):
    """BaseCollector + CloudWatch time series + one-call ``scan()``."""

    service: str = ""                 # "dynamodb" | "docdb"
    top_level_type: str = ""          # resource_type counted as "resources scanned"

    def __init__(self, session=None, use_mock: bool = False, region: str = "us-east-1"):
        super().__init__(session=session, use_mock=use_mock, region=region)
        self.account_id = "unknown"
        self.warnings: List[str] = []
        self.mock_profiles: dict = {}
        self.mock_extras: dict = {}
        self._now = datetime.now(tz=timezone.utc)
        self._cw_clients: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Hooks for subclasses
    # ------------------------------------------------------------------
    @abstractmethod
    def load_prices(self):
        """Return the service price book for ``self.region``."""

    def collect_extras(self) -> dict:
        """Account-level extras for the analyzer (e.g. CE recommendations). Live mode only."""
        return {}

    def mock_default_profile(self, res: Resource, spec: MetricSpec) -> Optional[dict]:
        """Fallback mock profile for metrics a fixture does not list."""
        return None

    # ------------------------------------------------------------------
    # Template: inventory → metrics → prices
    # ------------------------------------------------------------------
    def scan(self, end: Optional[datetime] = None) -> ServiceScan:
        resources = self.collect()
        end = end or default_window_end()
        series = self.collect_metrics(resources, end)
        extras = dict(self.mock_extras) if self.use_mock else self.collect_extras()
        return ServiceScan(
            service=self.service, region=self.region, account_id=self.account_id,
            collected_at=datetime.now(tz=timezone.utc), window_end=end,
            resources=resources, series=series, pricing=self.load_prices(),
            extras=extras, warnings=list(self.warnings),
        )

    def collect_metrics(self, resources: List[Resource], end: datetime) -> SeriesMap:
        requests = [(r, s) for r in resources for s in self.metric_specs(r)]
        result: SeriesMap = defaultdict(dict)
        if self.use_mock:
            for res, spec in requests:
                result[res.arn][spec_key(spec)] = self._mock_series(res, spec, end)
        else:
            self._require_session()
            self._fetch_live(requests, end, result)
        return dict(result)

    def _safe(self, fn, default, what: str):
        """Run an optional enrichment call; record failures instead of aborting the scan."""
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"{what}: {exc}")
            return default

    # ------------------------------------------------------------------
    # Live: GetMetricData
    # ------------------------------------------------------------------
    def _cw(self, region: str):
        if region not in self._cw_clients:
            self._cw_clients[region] = self.session.client("cloudwatch", region_name=region)
        return self._cw_clients[region]

    def _fetch_live(self, requests: List[Tuple[Resource, MetricSpec]], end: datetime,
                    result: SeriesMap) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        groups: Dict[Tuple[str, int], List[Tuple[Resource, MetricSpec]]] = defaultdict(list)
        for res, spec in requests:
            groups[(res.region, spec.window_days)].append((res, spec))

        for (region, window_days), items in groups.items():
            client = self._cw(region)
            start = _floor(end - timedelta(days=window_days), 3600)
            for offset in range(0, len(items), MAX_QUERIES_PER_CALL):
                chunk = items[offset: offset + MAX_QUERIES_PER_CALL]
                queries, id_map = [], {}
                for i, (res, spec) in enumerate(chunk):
                    qid = f"q{i}"
                    id_map[qid] = (res, spec)
                    result[res.arn][spec_key(spec)] = MetricSeries(arn=res.arn, spec=spec, start=start, end=end)
                    queries.append({
                        "Id": qid,
                        "MetricStat": {
                            "Metric": {
                                "Namespace": spec.namespace,
                                "MetricName": spec.metric,
                                "Dimensions": [{"Name": n, "Value": v} for n, v in spec.dimensions],
                            },
                            "Period": spec.period_s,
                            "Stat": spec.statistic,
                        },
                        "ReturnData": True,
                    })
                token = None
                while True:
                    kwargs = dict(MetricDataQueries=queries, StartTime=start, EndTime=end,
                                  ScanBy="TimestampAscending")
                    if token:
                        kwargs["NextToken"] = token
                    try:
                        resp = client.get_metric_data(**kwargs)
                    except (ClientError, BotoCoreError) as exc:
                        msg = f"GetMetricData failed in {region} ({len(chunk)} queries): {exc}"
                        self.warnings.append(msg)
                        console.print(f"[yellow][!][/yellow] {msg}")
                        break
                    for r in resp.get("MetricDataResults", []):
                        res, spec = id_map[r["Id"]]
                        result[res.arn][spec_key(spec)].points.extend(
                            zip(r.get("Timestamps", []), r.get("Values", [])))
                    token = resp.get("NextToken")
                    if not token:
                        break
                for res, spec in chunk:
                    result[res.arn][spec_key(spec)].points.sort(key=lambda p: p[0])

    # ------------------------------------------------------------------
    # Mock: profiles → series
    # ------------------------------------------------------------------
    def _profile_for(self, res: Resource, spec: MetricSpec) -> Optional[dict]:
        per_res = self.mock_profiles.get(res.id, {})
        prof = per_res.get(f"{spec.metric}|{spec.statistic}") or per_res.get(spec.metric)
        return prof if prof is not None else self.mock_default_profile(res, spec)

    def _mock_series(self, res: Resource, spec: MetricSpec, end: datetime) -> MetricSeries:
        start = end - timedelta(days=spec.window_days)
        series = MetricSeries(arn=res.arn, spec=spec, start=start, end=end)
        prof = self._profile_for(res, spec)
        if not prof or prof.get("type") == "absent":
            return series
        first = start
        if "start_days_ago" in prof:
            first = max(start, end - timedelta(days=float(prof["start_days_ago"])))
        gaps = [(end - timedelta(days=a), end - timedelta(days=b)) for a, b in prof.get("gaps", [])]
        rng = random.Random(f"{res.arn}|{spec_key(spec)}")
        period = timedelta(seconds=spec.period_s)
        scale = (spec.period_s if spec.statistic in ("Sum", "SampleCount") and prof.get("per_second", True)
                 else 1)
        t = _ceil(first, spec.period_s)
        while t + period <= end:
            if not any(g0 <= t < g1 for g0, g1 in gaps):
                series.points.append((t, _profile_value(prof, t, end, rng) * scale))
            t += period
        return series


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _floor(t: datetime, seconds: int) -> datetime:
    e = int(t.timestamp())
    return datetime.fromtimestamp(e - e % seconds, tz=timezone.utc)


def _ceil(t: datetime, seconds: int) -> datetime:
    f = _floor(t, seconds)
    return f if f == t else f + timedelta(seconds=seconds)


def _profile_value(prof: dict, t: datetime, end: datetime, rng: random.Random) -> float:
    kind = prof.get("type", "constant")
    noise = float(prof.get("noise", 0.0))
    hour = t.hour + t.minute / 60.0
    if kind == "zero":
        return 0.0
    if kind == "constant":
        v = float(prof["value"])
    elif kind == "daily":
        base, peak = float(prof["base"]), float(prof["peak"])
        shape = (1 + math.cos(2 * math.pi * (hour - float(prof.get("peak_hour", 14))) / 24)) / 2
        v = base + (peak - base) * shape
        if t.weekday() >= 5:
            v *= float(prof.get("weekend_factor", 1.0))
    elif kind == "spiky":
        every = float(prof.get("every_hours", 24))
        minutes_into_cycle = (t.timestamp() / 60.0) % (every * 60)
        v = float(prof["spike"]) if minutes_into_cycle < float(prof.get("spike_minutes", 10)) else float(prof["base"])
    elif kind == "step":
        change = end - timedelta(days=float(prof["change_days_ago"]))
        v = float(prof["before"] if t < change else prof["after"])
    else:
        raise ValueError(f"unknown mock profile type: {kind}")
    if noise:
        v *= 1 + rng.gauss(0, noise)
    v = max(0.0, v)
    if "max" in prof:
        v = min(v, float(prof["max"]))
    return v
