"""
rules/common.py
---------------
Small helpers every rule uses: data checks, environment classification,
ignore tags, confidence.
"""

from __future__ import annotations

from datetime import datetime, timezone

from aws_cost_scout.models import Resource, MetricAggregate, InsufficientData

MIN_COVERAGE = 0.8          # doc 5.1: below this, don't judge
ENV_TAG_KEYS = ("env", "environment", "stage")
PROD_VALUES = ("prod", "production", "prd", "live")
NONPROD_VALUES = ("dev", "development", "test", "testing", "qa", "sandbox", "staging", "stage", "uat")


def missing_data(rule_id: str, res: Resource, agg: dict[str, MetricAggregate],
                 keys: list[str], min_coverage: float = MIN_COVERAGE) -> InsufficientData | None:
    """InsufficientData if any required aggregate is absent or has low coverage, else None."""
    for k in keys:
        a = agg.get(k)
        if a is None or not a.has_data:
            return InsufficientData(rule_id, res.arn, res.id, f"no data for {k}")
        if a.coverage < min_coverage:
            return InsufficientData(rule_id, res.arn, res.id,
                                    f"{k} coverage {a.coverage:.0%} (needs {min_coverage:.0%})")
    return None


def too_new(rule_id: str, res: Resource, window_days: int,
            now: datetime | None = None) -> InsufficientData | None:
    """InsufficientData if the resource is younger than the rule's window (doc 5.2)."""
    if res.created_at is None:
        return None
    now = now or datetime.now(timezone.utc)
    created = res.created_at if res.created_at.tzinfo else res.created_at.replace(tzinfo=timezone.utc)
    age_days = (now - created).total_seconds() / 86400
    if age_days < window_days:
        return InsufficientData(rule_id, res.arn, res.id,
                                f"created {age_days:.0f} days ago (needs {window_days})")
    return None


def classify_env(res: Resource) -> str:
    """'prod', 'nonprod' or 'unknown', from tags first, then the resource name."""
    tags = {k.lower(): str(v).lower() for k, v in res.tags.items()}
    for key in ENV_TAG_KEYS:
        if key in tags:
            v = tags[key]
            if v in PROD_VALUES:
                return "prod"
            if v in NONPROD_VALUES:
                return "nonprod"
    name = res.id.lower()
    if any(p in name for p in PROD_VALUES):
        return "prod"
    if any(n in name for n in NONPROD_VALUES):
        return "nonprod"
    return "unknown"


def is_ignored(res: Resource) -> bool:
    """`cost-scout:ignore` tag set to anything except false/no/0."""
    v = res.tags.get("cost-scout:ignore")
    return v is not None and str(v).lower() not in ("false", "no", "0")


def confidence(coverage: float, window_days: int) -> str:
    """Doc 4.3 (convention): HIGH needs ≥95% coverage and ≥28 days; MEDIUM ≥80% and ≥14 days."""
    if coverage >= 0.95 and window_days >= 28:
        return "HIGH"
    if coverage >= 0.8 and window_days >= 14:
        return "MEDIUM"
    return "LOW"

def observed_days(a: MetricAggregate) -> float:
    """Days of data actually present = coverage × window."""
    return a.coverage * a.window_days


DAYS_TOLERANCE = 0.95   # doc 4.3: >= 95% coverage counts as a full window


def confidence_by_days(days: float, minimum: int, default: int, high: int) -> str | None:
    """
    Per-rule confidence from the doc's 'minimum / default / high' periods.
    A period counts as reached at 95% of its length (doc 4.3), so a 30-day
    window with 99% coverage (29.7 days) still reaches HIGH.
    None = below the minimum (caller returns InsufficientData).
    """
    t = DAYS_TOLERANCE
    if days >= high * t:
        return "HIGH"
    if days >= default * t:
        return "MEDIUM"
    if days >= minimum * t:
        return "LOW"
    return None
