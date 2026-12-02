"""
pricing/dynamodb_prices.py
--------------------------
DynamoDB unit prices.  Defaults are the US East (N. Virginia) examples quoted
in the rule catalog (§2.3, D-rules).  In live mode ``DynamoDBPrices.load``
overwrites them with Price List values for the scanned Region where it can
match a usage type; anything it cannot match keeps the default, and the
``basis`` string records which source was used.

Reserved-capacity effective rates are derived from the long-standing
1-year us-east-1 offering (100 WCU: $150 upfront + $0.0128/h;
100 RCU: $30 upfront + $0.0025/h).  They are approximations — D9 prefers the
Cost Explorer recommendation when one is available.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from aws_cost_scout.pricing.dynamodb_documentdb_price_list import (
    basis_string,
    get_on_demand_products,
    match_usagetype_suffix,
)

_HOURS_PER_YEAR = 8760.0

# usage-type suffix → (attribute name, multiplier to our unit)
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
    # provisioned capacity, per unit-hour
    rcu_hour: float = 0.00013
    wcu_hour: float = 0.00065
    rcu_hour_ia: float = 0.00016
    wcu_hour_ia: float = 0.00081
    # on-demand, per million request units
    rru_million: float = 0.125
    wru_million: float = 0.625
    rru_million_ia: float = 0.155
    wru_million_ia: float = 0.78
    # storage and backups, per GB-month
    storage_gb_month: float = 0.25
    storage_gb_month_ia: float = 0.10
    free_storage_gb: float = 25.0          # Standard class, per account per Region
    pitr_gb_month: float = 0.20
    backup_gb_month: float = 0.10
    # global tables (since the Nov-2024 price cut replicated writes cost the same as writes)
    replicated_wcu_hour: float = 0.00065
    replicated_wru_million: float = 0.625
    # reserved capacity (Standard class, provisioned), effective per unit-hour
    reserved_rcu_hour: float = (30.0 / _HOURS_PER_YEAR + 0.0025) / 100
    reserved_wcu_hour: float = (150.0 / _HOURS_PER_YEAR + 0.0128) / 100
    basis: str = field(default_factory=lambda: basis_string("us-east-1", live=False))

    # ------------------------------------------------------------------
    @staticmethod
    def _ia(table_class: str) -> bool:
        return (table_class or "STANDARD").upper() == "STANDARD_INFREQUENT_ACCESS"

    def rcu(self, table_class: str) -> float:
        return self.rcu_hour_ia if self._ia(table_class) else self.rcu_hour

    def wcu(self, table_class: str) -> float:
        return self.wcu_hour_ia if self._ia(table_class) else self.wcu_hour

    def rru(self, table_class: str) -> float:
        return self.rru_million_ia if self._ia(table_class) else self.rru_million

    def wru(self, table_class: str) -> float:
        return self.wru_million_ia if self._ia(table_class) else self.wru_million

    def storage(self, table_class: str) -> float:
        return self.storage_gb_month_ia if self._ia(table_class) else self.storage_gb_month

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, session=None, region: str = "us-east-1", use_mock: bool = False) -> "DynamoDBPrices":
        prices = cls(region=region, basis=basis_string(region, live=False))
        if use_mock or session is None:
            return prices
        products = get_on_demand_products(session, "AmazonDynamoDB", {"regionCode": region})
        found: dict[str, float] = {}
        for p in products:
            sfx = match_usagetype_suffix(p["attributes"].get("usagetype", ""), list(_SUFFIX_MAP))
            if not sfx:
                continue
            attr, mult = _SUFFIX_MAP[sfx]
            # tiered SKUs (free tier first) — keep the highest non-zero tier rate
            found[attr] = max(found.get(attr, 0.0), p["usd"] * mult)
        for attr, value in found.items():
            setattr(prices, attr, value)
        if {"rcu_hour", "wcu_hour", "storage_gb_month"} <= found.keys():
            prices.basis = basis_string(region, live=True) + (
                f"; {len(_SUFFIX_MAP) - len(found)} rate(s) from static defaults"
                if len(found) < len(_SUFFIX_MAP) else ""
            )
        return prices
