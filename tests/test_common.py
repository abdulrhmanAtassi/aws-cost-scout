"""rules/common.py: environment, ignore tag, confidence by days."""

from aws_cost_scout.rules.common import (classify_env, confidence_by_days, is_ignored, observed_days)
from tests.helpers import agg, resource


def test_env_from_tag_wins_over_name():
    assert classify_env(resource("prod-db", tags={"Environment": "dev"})) == "nonprod"
    assert classify_env(resource("dev-db", tags={"env": "production"})) == "prod"


def test_env_from_name_and_unknown():
    assert classify_env(resource("staging-api")) == "nonprod"
    assert classify_env(resource("prod-orders")) == "prod"
    assert classify_env(resource("orders")) == "unknown"


def test_ignore_tag():
    assert is_ignored(resource(tags={"cost-scout:ignore": "true"}))
    assert not is_ignored(resource(tags={"cost-scout:ignore": "false"}))
    assert not is_ignored(resource())


def test_observed_days():
    assert observed_days(agg(window=30, coverage=0.5)) == 15


def test_confidence_by_days_uses_95_percent_tolerance():
    assert confidence_by_days(29.9, 7, 14, 30) == "HIGH"
    assert confidence_by_days(14, 7, 14, 30) == "MEDIUM"
    assert confidence_by_days(7, 7, 14, 30) == "LOW"
    assert confidence_by_days(5, 7, 14, 30) is None
