"""
analyzers/dynamodb_documentdb_common.py
-----------------------
Shared machinery for the rule-catalog analyzers (DynamoDB D1–D9, DocumentDB C1–C6).

* ``RuleFinding`` — a ``Finding`` subclass that adds the fields the catalog
  requires on every finding (§12): rule ID, provenance label, window,
  observed evidence vs threshold, confidence, pricing basis, alternatives and
  constraints.  All new fields have defaults, so ``RecommendationEngine``, the
  CLI table and ``Finding.to_dict()`` consumers keep working unchanged.
* Window resolution (too-new resources, truncation at the last config change — §4.1, §5.2).
* Coverage / confidence (§4.3, §5.1) and severity.
* Statistics on ``MetricSeries`` (percentiles of per-interval values, hourly roll-ups).
* De-duplication in the catalog's order (§12): delete/stop beats everything on
  the same resource; mutually exclusive actions keep the larger saving and the
  others are listed as alternatives, so savings are never double counted.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from aws_cost_scout.analyzers.base_analyzer import Finding
from aws_cost_scout.dynamodb_documentdb_models import MetricSeries, Resource

HOURS_PER_MONTH = 730.0               # Cost Optimization Hub convention (365 × 24 ÷ 12)
GIB = 1024 ** 3

AWS = "[AWS]"
CONVENTION = "[Convention]"
AWS_AND_CONVENTION = "[AWS] threshold + [Convention] default"

_NON_PROD = {"dev", "development", "test", "testing", "qa", "sandbox", "staging",
             "stage", "stg", "nonprod", "non-prod", "uat", "demo"}
_PROD = {"prod", "production", "prd", "live"}
_ENV_KEYS = ("env", "environment", "stage", "tier")
IGNORE_TAG = "cost-scout:ignore"


# ---------------------------------------------------------------------------
# Finding with evidence
# ---------------------------------------------------------------------------

@dataclass
class RuleFinding(Finding):
    rule_id: str = ""
    provenance: str = ""
    confidence: str = "MEDIUM"                 # HIGH | MEDIUM | LOW
    evidence: dict = field(default_factory=dict)
    window_days: float = 0.0
    pricing_basis: str = ""
    alternatives: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    resource_arn: str = ""
    region: str = ""
    # routing for de-duplication (not serialised)
    root_arn: str = field(default="", repr=False)
    action_kind: str = field(default="", repr=False)

    def to_dict(self) -> dict:
        d = super().to_dict()
        d.update({
            "rule_id":       self.rule_id,
            "provenance":    self.provenance,
            "confidence":    self.confidence,
            "window_days":   round(self.window_days, 1),
            "evidence":      _round_tree(self.evidence),
            "pricing_basis": self.pricing_basis,
            "alternatives":  self.alternatives,
            "constraints":   self.constraints,
            "resource_arn":  self.resource_arn,
            "region":        self.region,
        })
        return d

    def short(self) -> str:
        action = self.recommended_action.split(". ")[0].rstrip(".")
        return f"{self.rule_id} {self.resource_id}: {action} (est. ${self.monthly_savings:,.2f}/mo)"


def _round_tree(v):
    if isinstance(v, float):
        return round(v, 4) if math.isfinite(v) else None
    if isinstance(v, dict):
        return {k: _round_tree(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_round_tree(x) for x in v]
    if isinstance(v, datetime):
        return v.isoformat()
    return v


# ---------------------------------------------------------------------------
# Tags / classification
# ---------------------------------------------------------------------------

def tag(res: Resource, key: str) -> str | None:
    key_l = key.lower()
    for k, v in (res.tags or {}).items():
        if k.lower() == key_l:
            return str(v)
    return None


def environment(res: Resource) -> str:
    """'prod' | 'nonprod' | 'unknown' — tags first, then name tokens."""
    for k in _ENV_KEYS:
        v = tag(res, k)
        if v:
            v = v.strip().lower()
            if v in _NON_PROD:
                return "nonprod"
            if v in _PROD:
                return "prod"
    tokens = set(res.id.lower().replace("_", "-").replace(".", "-").replace("/", "-").split("-"))
    if tokens & _NON_PROD:
        return "nonprod"
    if tokens & _PROD:
        return "prod"
    return "unknown"


def is_ignored(res: Resource) -> bool:
    return (tag(res, IGNORE_TAG) or "").strip().lower() in {"true", "yes", "1"}


def has_dr_tag(res: Resource) -> bool:
    return (tag(res, "purpose") or "").lower() in {"dr", "disaster-recovery"} or \
        (tag(res, "dr") or "").lower() in {"true", "yes", "1"}


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------

@dataclass
class Window:
    start: datetime
    end: datetime
    requested_days: float
    note: str | None = None          # why the window is shorter than requested

    @property
    def days(self) -> float:
        return (self.end - self.start).total_seconds() / 86400

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600


def resolve_window(
    *,
    end: datetime,
    window_days: float,
    min_days: float,
    created_at: datetime | None = None,
    changed_at: datetime | None = None,
) -> tuple[Window | None, str | None]:
    """
    Requested window ``[end − window_days, end]``, shortened to start at the
    resource's creation or its last significant configuration change.
    Returns ``(None, reason)`` when fewer than ``min_days`` remain.
    """
    start = end - timedelta(days=window_days)
    note = None
    if created_at and created_at > start:
        start, note = created_at, "resource younger than window"
    if changed_at and changed_at > start:
        start, note = changed_at, f"window truncated at config change {changed_at:%Y-%m-%d}"
    w = Window(start=start, end=end, requested_days=window_days, note=note)
    if w.days < min_days:
        why = "too new" if note == "resource younger than window" else "recently modified"
        return None, f"{why}: {max(w.days, 0):.1f} d of usable history < {min_days} d minimum"
    return w, None


# ---------------------------------------------------------------------------
# Series statistics
# ---------------------------------------------------------------------------

def points_in(series: MetricSeries | None, w: Window) -> list[tuple[datetime, float]]:
    if series is None:
        return []
    return [(t, v) for t, v in series.points if w.start <= t < w.end]


def values_in(series: MetricSeries | None, w: Window) -> list[float]:
    return [v for _, v in points_in(series, w)]


def coverage_in(series: MetricSeries | None, w: Window) -> float:
    if series is None:
        return 0.0
    expected = int((w.end - w.start).total_seconds() // series.spec.period_s)
    return min(1.0, len(points_in(series, w)) / expected) if expected else 0.0


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def total(series: MetricSeries | None, w: Window) -> float:
    """Sum of a counter over the window; missing points count as zero (§5.1)."""
    return sum(values_in(series, w))


def hourly(points: list[tuple[datetime, float]], how: str = "sum") -> dict[datetime, float]:
    buckets: dict[datetime, list[float]] = defaultdict(list)
    for t, v in points:
        buckets[t.replace(minute=0, second=0, microsecond=0)].append(v)
    if how == "sum":
        return {h: sum(vs) for h, vs in buckets.items()}
    if how == "max":
        return {h: max(vs) for h, vs in buckets.items()}
    if how == "mean":
        return {h: sum(vs) / len(vs) for h, vs in buckets.items()}
    raise ValueError(how)


def last_active(series_list: list[MetricSeries | None], threshold: float = 0.0) -> datetime | None:
    latest = None
    for s in series_list:
        if s is None:
            continue
        for t, v in s.points:
            if v > threshold and (latest is None or t > latest):
                latest = t
    return latest


def linear_slope(ys: list[float]) -> float:
    n = len(ys)
    if n < 2:
        return 0.0
    mx, my = (n - 1) / 2, sum(ys) / n
    den = sum((i - mx) ** 2 for i in range(n))
    return sum((i - mx) * (y - my) for i, y in enumerate(ys)) / den if den else 0.0


# ---------------------------------------------------------------------------
# Confidence / severity
# ---------------------------------------------------------------------------

_LEVELS = ["LOW", "MEDIUM", "HIGH"]


def confidence_level(
    *,
    coverage: float,
    window_days: float,
    high_days: float = 28,
    medium_days: float = 14,
    margin: float | None = None,
    min_coverage: float = 0.8,
) -> str:
    """
    Catalog §4.3 convention: coverage ≥ 95 % and ≥ 28 d → HIGH; ≥ 14 d → MEDIUM;
    a small margin to the threshold (< 25 % of it) lowers the level by one.
    """
    if coverage < min_coverage:
        return "LOW"
    lvl = 2 if (window_days >= high_days and coverage >= 0.95) else 1 if window_days >= medium_days else 0
    if margin is not None and margin < 0.25:
        lvl = max(0, lvl - 1)
    return _LEVELS[lvl]


def downgrade(conf: str) -> str:
    return _LEVELS[max(0, _LEVELS.index(conf) - 1)]


def severity_for(savings: float, confidence: str, *, high_usd: float = 100.0,
                 informational: bool = False) -> str:
    if informational or savings <= 0 or confidence == "LOW":
        return "LOW"
    if confidence == "HIGH" and savings >= high_usd:
        return "HIGH"
    return "MEDIUM"


def margin_below(value: float | None, threshold: float) -> float | None:
    """Relative distance below a ceiling threshold (1.0 = value is 0)."""
    if value is None or threshold <= 0:
        return None
    return (threshold - value) / threshold


# ---------------------------------------------------------------------------
# De-duplication (catalog §12)
# ---------------------------------------------------------------------------
#   action_kind values:
#     lifecycle_root      delete/stop the whole table or cluster (D1, C1)
#     lifecycle_resource  delete one component (D2 GSI, D7 replica, C3 replica)
#     capacity            per-resource capacity change (D3, D6) — exclusive per resource
#     capacity_root       table-wide mode change (D4) — exclusive with all capacity under root
#     instance_class      class change (C2, C6 Graviton) — exclusive per resource
#     storage / hygiene   independent (D5, D8, C4, C5)
#     commitment          evaluated last by the analyzer itself (D9, C6-SP)

def dedupe(findings: list[RuleFinding]) -> tuple[list[RuleFinding], list[RuleFinding]]:
    suppressed: list[RuleFinding] = []

    def _suppress(loser: RuleFinding, winner: RuleFinding) -> None:
        winner.alternatives.append(loser.short())
        suppressed.append(loser)

    # 1. whole-resource lifecycle wins over everything under the same root
    lifecycle = {}
    for f in findings:
        if f.action_kind == "lifecycle_root":
            cur = lifecycle.get(f.root_arn)
            if cur is None or f.monthly_savings > cur.monthly_savings:
                lifecycle[f.root_arn] = f
    remaining = []
    for f in findings:
        winner = lifecycle.get(f.root_arn)
        if winner is not None and f is not winner:
            _suppress(f, winner)
        else:
            remaining.append(f)

    # 2. component deletion wins over other actions on that component
    comp = {f.resource_arn: f for f in remaining if f.action_kind == "lifecycle_resource"}
    step2 = []
    for f in remaining:
        winner = comp.get(f.resource_arn)
        if winner is not None and f is not winner:
            _suppress(f, winner)
        else:
            step2.append(f)

    # 3. exclusive per-resource groups: keep the larger saving
    step3, best = [], {}
    for f in step2:
        if f.action_kind in ("capacity", "instance_class"):
            key = (f.action_kind, f.resource_arn)
            cur = best.get(key)
            if cur is None:
                best[key] = f
            elif f.monthly_savings > cur.monthly_savings:
                _suppress(cur, f)
                best[key] = f
            else:
                _suppress(f, cur)
        else:
            step3.append(f)
    step3.extend(best.values())

    # 4. table-wide mode change vs the sum of per-resource capacity changes
    final = []
    roots = {f.root_arn: f for f in step3 if f.action_kind == "capacity_root"}
    cap_by_root: dict[str, list[RuleFinding]] = defaultdict(list)
    for f in step3:
        if f.action_kind == "capacity":
            cap_by_root[f.root_arn].append(f)
    for f in step3:
        if f.action_kind == "capacity_root":
            group = cap_by_root.get(f.root_arn, [])
            if sum(g.monthly_savings for g in group) > f.monthly_savings:
                _suppress(f, max(group, key=lambda g: g.monthly_savings))
                continue
            final.append(f)
        elif f.action_kind == "capacity" and f.root_arn in roots:
            mode = roots[f.root_arn]
            if mode.monthly_savings >= sum(g.monthly_savings for g in cap_by_root[f.root_arn]):
                _suppress(f, mode)
                continue
            final.append(f)
        else:
            final.append(f)
    return final, suppressed


def _sentence(text: str) -> str:
    """Upper-case the first letter only (str.capitalize would turn 'RCU' into 'rcu')."""
    text = text.strip()
    return (text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")) if text else text


@dataclass
class Skip:
    """A rule that was evaluated but could not conclude (shown with --verbose / in tests)."""
    resource_id: str
    rule_id: str
    reason: str


def utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)
