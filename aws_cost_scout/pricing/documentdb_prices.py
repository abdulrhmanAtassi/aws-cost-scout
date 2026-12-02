"""
pricing/documentdb_prices.py
----------------------------
DocumentDB unit prices and instance-class specifications.

Static defaults: storage/I-O/backup rates and the db.r5.large rate are the
US East examples quoted in the rule catalog (§2.5).  The other instance rates
are approximate us-east-1 list prices — in live mode they are replaced from
the Price List (``AmazonDocDB``) and the pricing basis on each finding says
which source was used.

I/O-Optimized instance rate = Standard × 1.10 (catalog: $0.3047 vs $0.277).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from aws_cost_scout.pricing.dynamodb_documentdb_price_list import basis_string, get_on_demand_products

IOPT_INSTANCE_MULTIPLIER = 0.3047 / 0.277      # ≈ 1.10

# class → (vCPU, memory GiB)
DOCDB_CLASS_SPECS: dict[str, tuple[int, float]] = {
    "db.t3.medium": (2, 4), "db.t4g.medium": (2, 4),
    "db.r4.large": (2, 15.25), "db.r4.xlarge": (4, 30.5), "db.r4.2xlarge": (8, 61),
    "db.r4.4xlarge": (16, 122), "db.r4.8xlarge": (32, 244), "db.r4.16xlarge": (64, 488),
    "db.r5.large": (2, 16), "db.r5.xlarge": (4, 32), "db.r5.2xlarge": (8, 64),
    "db.r5.4xlarge": (16, 128), "db.r5.8xlarge": (32, 256), "db.r5.12xlarge": (48, 384),
    "db.r5.16xlarge": (64, 512), "db.r5.24xlarge": (96, 768),
    "db.r6g.large": (2, 16), "db.r6g.xlarge": (4, 32), "db.r6g.2xlarge": (8, 64),
    "db.r6g.4xlarge": (16, 128), "db.r6g.8xlarge": (32, 256), "db.r6g.12xlarge": (48, 384),
    "db.r6g.16xlarge": (64, 512),
}

# Standard-storage On-Demand hourly rates, us-east-1 (approximate except db.r5.large)
_DEFAULT_INSTANCE_HOURLY: dict[str, float] = {
    "db.t3.medium": 0.078, "db.t4g.medium": 0.075,
    "db.r4.large": 0.277, "db.r4.xlarge": 0.554, "db.r4.2xlarge": 1.108,
    "db.r4.4xlarge": 2.216, "db.r4.8xlarge": 4.432, "db.r4.16xlarge": 8.864,
    "db.r5.large": 0.277, "db.r5.xlarge": 0.554, "db.r5.2xlarge": 1.108,
    "db.r5.4xlarge": 2.216, "db.r5.8xlarge": 4.432, "db.r5.12xlarge": 6.648,
    "db.r5.16xlarge": 8.864, "db.r5.24xlarge": 13.296,
    "db.r6g.large": 0.249, "db.r6g.xlarge": 0.498, "db.r6g.2xlarge": 0.997,
    "db.r6g.4xlarge": 1.994, "db.r6g.8xlarge": 3.988, "db.r6g.12xlarge": 5.982,
    "db.r6g.16xlarge": 7.976,
}

SIZE_ORDER = ["medium", "large", "xlarge", "2xlarge", "4xlarge",
              "8xlarge", "12xlarge", "16xlarge", "24xlarge"]

GRAVITON_FAMILY = {"r4": "r6g", "r5": "r6g", "t3": "t4g"}


def split_class(instance_class: str) -> tuple[str, str]:
    """``db.r5.xlarge`` → (``r5``, ``xlarge``)."""
    parts = instance_class.split(".")
    return (parts[1], parts[2]) if len(parts) == 3 else ("", "")


def next_smaller(instance_class: str) -> str | None:
    """One size step down inside the same family (never crosses r → t)."""
    family, size = split_class(instance_class)
    if size not in SIZE_ORDER:
        return None
    for smaller in reversed(SIZE_ORDER[: SIZE_ORDER.index(size)]):
        candidate = f"db.{family}.{smaller}"
        if candidate in DOCDB_CLASS_SPECS:
            return candidate
    return None


def graviton_equivalent(instance_class: str) -> str | None:
    family, size = split_class(instance_class)
    target = GRAVITON_FAMILY.get(family)
    if not target:
        return None
    candidate = f"db.{target}.{size}"
    return candidate if candidate in DOCDB_CLASS_SPECS else None


@dataclass
class DocumentDBPrices:
    region: str = "us-east-1"
    instance_hourly: dict[str, float] = field(default_factory=lambda: dict(_DEFAULT_INSTANCE_HOURLY))
    instance_hourly_iopt: dict[str, float] = field(default_factory=dict)  # live overrides only
    storage_gb_month: float = 0.10
    storage_gb_month_iopt: float = 0.30
    io_million: float = 0.20
    backup_gb_month: float = 0.02
    basis: str = field(default_factory=lambda: basis_string("us-east-1", live=False))

    def instance(self, instance_class: str, iopt: bool = False) -> float | None:
        if iopt and instance_class in self.instance_hourly_iopt:
            return self.instance_hourly_iopt[instance_class]
        std = self.instance_hourly.get(instance_class)
        if std is None:
            return None
        return std * IOPT_INSTANCE_MULTIPLIER if iopt else std

    def storage(self, iopt: bool) -> float:
        return self.storage_gb_month_iopt if iopt else self.storage_gb_month

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, session=None, region: str = "us-east-1", use_mock: bool = False) -> "DocumentDBPrices":
        prices = cls(region=region, basis=basis_string(region, live=False))
        if use_mock or session is None:
            return prices
        products = get_on_demand_products(session, "AmazonDocDB", {"regionCode": region})
        std: dict[str, float] = {}
        iopt: dict[str, float] = {}
        for p in products:
            attrs = p["attributes"]
            usage = attrs.get("usagetype", "")
            is_iopt = "iooptimized" in usage.lower().replace("-", "") or any(
                "i/o-optimized" in str(v).lower() or "io-optimized" in str(v).lower()
                for v in attrs.values()
            )
            itype = attrs.get("instanceType", "")
            if itype.startswith("db.") and "InstanceUsage" in usage:
                bucket = iopt if is_iopt else std
                bucket[itype] = min(bucket.get(itype, p["usd"]), p["usd"])
            elif usage.endswith("StorageIOUsage") and not is_iopt:
                prices.io_million = p["usd"] * 1e6
            elif usage.endswith("BackupUsage"):
                prices.backup_gb_month = p["usd"]
            elif "StorageUsage" in usage and "IOUsage" not in usage:
                if is_iopt:
                    prices.storage_gb_month_iopt = p["usd"]
                else:
                    prices.storage_gb_month = p["usd"]
        if std:
            prices.instance_hourly.update(std)
            prices.instance_hourly_iopt.update(iopt)
            prices.basis = basis_string(region, live=True)
        return prices
