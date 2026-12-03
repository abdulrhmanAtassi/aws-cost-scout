"""pricing/dynamodb_prices.py and pricing/documentdb_prices.py: static defaults and Price List parsing."""

from aws_cost_scout.pricing import documentdb_prices, dynamodb_prices
from aws_cost_scout.pricing.documentdb_prices import DocumentDBPrices
from aws_cost_scout.pricing.dynamodb_prices import DynamoDBPrices
from aws_cost_scout.pricing.products import match_usagetype_suffix


def product(usagetype, usd, **attrs):
    return {"attributes": {"usagetype": usagetype, **attrs}, "usd": usd}


def test_dynamodb_static_defaults_are_the_catalog_rates():
    p = DynamoDBPrices.load(use_mock=True)
    assert (p.rcu("STANDARD"), p.wcu("STANDARD"), p.storage("STANDARD")) == (0.00013, 0.00065, 0.25)
    assert p.storage("STANDARD_INFREQUENT_ACCESS") == 0.10
    assert p.reserved_rcu_hour < p.rcu_hour and p.reserved_wcu_hour < p.wcu_hour
    assert "static" in p.basis


def test_dynamodb_live_rates_replace_defaults(monkeypatch):
    rows = [product("EU-ReadCapacityUnit-Hrs", 0.000147), product("EU-WriteCapacityUnit-Hrs", 0.000735),
            product("EU-TimedStorage-ByteHrs", 0.283), product("EU-IA-TimedStorage-ByteHrs", 0.113),
            product("EU-ReadRequestUnits", 0.000000141)]
    monkeypatch.setattr(dynamodb_prices, "on_demand_products", lambda *a, **k: rows)
    p = DynamoDBPrices.load(session=object(), region="eu-west-1")
    assert p.rcu("STANDARD") == 0.000147 and p.storage("STANDARD_INFREQUENT_ACCESS") == 0.113
    assert abs(p.rru("STANDARD") - 0.141) < 1e-9                    # per million
    assert p.rcu("STANDARD_INFREQUENT_ACCESS") == DynamoDBPrices().rcu_hour_ia   # not in the rows: default kept
    assert "static defaults" in p.basis


def test_dynamodb_price_list_failure_keeps_static(monkeypatch):
    monkeypatch.setattr(dynamodb_prices, "on_demand_products", lambda *a, **k: [])
    assert "static" in DynamoDBPrices.load(session=object()).basis


def test_usagetype_suffix_prefers_the_longest_match():
    sfx = ["TimedStorage-ByteHrs", "IA-TimedStorage-ByteHrs"]
    assert match_usagetype_suffix("USE1-IA-TimedStorage-ByteHrs", sfx) == "IA-TimedStorage-ByteHrs"
    assert match_usagetype_suffix("TimedStorage-ByteHrs", sfx) == "TimedStorage-ByteHrs"


def test_documentdb_live_instance_and_storage_rates(monkeypatch):
    rows = [product("InstanceUsage:db.r6g.large", 0.26, instanceType="db.r6g.large"),
            product("InstanceUsageIOOptimized:db.r6g.large", 0.29, instanceType="db.r6g.large"),
            product("StorageUsage", 0.11), product("StorageIOUsage", 0.00000022), product("BackupUsage", 0.021)]
    monkeypatch.setattr(documentdb_prices, "on_demand_products", lambda *a, **k: rows)
    p = DocumentDBPrices.load(session=object())
    assert p.instance("db.r6g.large") == 0.26 and p.instance("db.r6g.large", iopt=True) == 0.29
    assert p.storage(False) == 0.11 and abs(p.io_million - 0.22) < 1e-9 and p.backup_gb_month == 0.021
    assert p.instance("db.r5.large") == DocumentDBPrices().instance("db.r5.large")   # static for the rest
    assert "AWS Price List API" in p.basis
