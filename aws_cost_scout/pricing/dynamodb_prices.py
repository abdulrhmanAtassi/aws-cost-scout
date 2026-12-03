"""
pricing/dynamodb_prices.py
--------------------------
DynamoDB unit prices for the D-rules (doc section 9).

Static defaults are the US East (N. Virginia) examples quoted in the rule catalog
(section 2.3). In live mode `DynamoDBPrices.load()` overwrites every rate it can
match in the Price List (service code "AmazonDynamoDB") for the scanned Region;
rates it cannot match keep the default, and `basis` says which source was used.

Reserved capacity (D9) effective rates come from the 1-year us-east-1 offering
(100 WCU: $150 upfront + $0.0128/h; 100 RCU: $30 upfront + $0.0025/h); D9 prefers
the Cost Explorer recommendation when one is available.

    p = DynamoDBPrices.load(session, "eu-west-1")
    p.rcu("STANDARD")            # per RCU-hour
    p.storage("STANDARD_INFREQUENT_ACCESS")   # per GB-month
"""

from __future__ import annotations

from dataclasses import dataclass, field

from aws_cost_scout.pricing.products import basis, match_usagetype_suffix, on_demand_products

_HOURS_PER_YEAR = 8760.0

# usage-type suffix -> (attribute, multiplier to our unit)
_SUFFIX_MAP: dict[str, tuple[str, float]] = {
    "ReadCapacityUnit-Hrs":        ("rcu_hour", 1.0),
    "WriteCapacityUnit-Hrs":       ("wcu_hour", 1.0),
    "IA-ReadCapacityUnit-Hrs":     ("rcu_hour_ia", 1.0),
    "IA-WriteCapacityUnit-Hrs":    ("wcu_hour_ia", 1.0),
    "ReadRequestUnits":            ("rru_million", 1e6),
    "WriteRequestUnits":           ("wru_million", 1e6),
    "IA-ReadRequestUnits":         ("rru_million_ia", 1e6),
    "IA-WriteRequestUnits":        ("wru_million_ia", 1e6),
    "TimedStorage-ByteHrs":        ("storage_gb_month", 1.0),
    "IA-TimedStorage-ByteHrs":     ("storage_gb_month_ia", 1.0),
    "TimedPITRStorage-ByteHrs":    ("pitr_gb_month", 1.0),
    "TimedBackupStorage-ByteHrs":  ("backup_gb_month", 1.0),
    "ReplWriteCapacityUnit-Hrs":   ("replicated_wcu_hour", 1.0),
    "ReplWriteRequestUnits":       ("replicated_wru_million", 1e6),
}


@dataclass
class DynamoDBPrices:
    region: str = "us-east-1"
    rcu_hour: float = 0.00013              # provisioned, per unit-hour
    wcu_hour: float = 0.00065
    rcu_hour_ia: float = 0.00016
    wcu_hour_ia: float = 0.00081
    rru_million: float = 0.125             # on-demand, per million request units
    wru_million: float = 0.625
    rru_million_ia: float = 0.155
    wru_million_ia: float = 0.78
    storage_gb_month: float = 0.25
    storage_gb_month_ia: float = 0.10
    free_storage_gb: float = 25.0          # Standard class, per account per Region
    pitr_gb_month: float = 0.20
    backup_gb_month: float = 0.10
    replicated_wcu_hour: float = 0.00065   # global tables
    replicated_wru_million: float = 0.625
    reserved_rcu_hour: float = (30.0 / _HOURS_PER_YEAR + 0.0025) / 100
    reserved_wcu_hour: float = (150.0 / _HOURS_PER_YEAR + 0.0128) / 100
    basis: str = field(default_factory=lambda: basis("us-east-1", live=False))

    @staticmethod
    def _ia(table_class: str | None) -> bool:
        return (table_class or "STANDARD").upper() == "STANDARD_INFREQUENT_ACCESS"

    def rcu(self, table_class: str | None) -> float:
        return self.rcu_hour_ia if self._ia(table_class) else self.rcu_hour

    def wcu(self, table_class: str | None) -> float:
        return self.wcu_hour_ia if self._ia(table_class) else self.wcu_hour

    def rru(self, table_class: str | None) -> float:
        return self.rru_million_ia if self._ia(table_class) else self.rru_million

    def wru(self, table_class: str | None) -> float:
        return self.wru_million_ia if self._ia(table_class) else self.wru_million

    def storage(self, table_class: str | None) -> float:
        return self.storage_gb_month_ia if self._ia(table_class) else self.storage_gb_month

    @classmethod
    def load(cls, session=None, region: str = "us-east-1", use_mock: bool = False) -> "DynamoDBPrices":
        prices = cls(region=region, basis=basis(region, live=False))
        if use_mock:
            return prices
        found: dict[str, float] = {}
        for p in on_demand_products(session, "AmazonDynamoDB", region, cache_name="dynamodb-prices"):
            sfx = match_usagetype_suffix(p["attributes"].get("usagetype", ""), list(_SUFFIX_MAP))
            if sfx:
                attr, mult = _SUFFIX_MAP[sfx]
                found[attr] = max(found.get(attr, 0.0), p["usd"] * mult)   # tiered: highest non-zero tier
        for attr, value in found.items():
            setattr(prices, attr, value)
        if {"rcu_hour", "wcu_hour", "storage_gb_month"} <= found.keys():
            missing = len(_SUFFIX_MAP) - len(found)
            prices.basis = basis(region, live=True) + (f"; {missing} rate(s) from static defaults" if missing else "")
        return prices
