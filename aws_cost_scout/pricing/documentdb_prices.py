"""
pricing/documentdb_prices.py
----------------------------
DocumentDB unit prices and instance-class facts for the C-rules (doc section 11).

Static defaults: storage, I/O and backup rates and the db.r5.large rate are the US
East examples quoted in the rule catalog (section 2.5); the other instance rates are
approximate us-east-1 list prices. db.r8g (Graviton4, DocumentDB 5.0+) has hardware
specs but no static price: it is only suggested once the live Price List
(service code "AmazonDocDB") supplies its rate. `basis` says which source was used.

I/O-Optimized instance rate = Standard x 1.10 (catalog: $0.3047 vs $0.277) unless the
Price List has the I/O-Optimized SKU.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from aws_cost_scout.pricing.products import basis, on_demand_products

IOPT_INSTANCE_MULTIPLIER = 0.3047 / 0.277          # ~1.10

# class -> (vCPU, memory GiB)
CLASS_SPECS: dict[str, tuple[int, float]] = {
    "db.t3.medium": (2, 4), "db.t4g.medium": (2, 4),
    "db.r4.large": (2, 15.25), "db.r4.xlarge": (4, 30.5), "db.r4.2xlarge": (8, 61),
    "db.r4.4xlarge": (16, 122), "db.r4.8xlarge": (32, 244), "db.r4.16xlarge": (64, 488),
    "db.r5.large": (2, 16), "db.r5.xlarge": (4, 32), "db.r5.2xlarge": (8, 64),
    "db.r5.4xlarge": (16, 128), "db.r5.8xlarge": (32, 256), "db.r5.12xlarge": (48, 384),
    "db.r5.16xlarge": (64, 512), "db.r5.24xlarge": (96, 768),
    "db.r6g.large": (2, 16), "db.r6g.xlarge": (4, 32), "db.r6g.2xlarge": (8, 64),
    "db.r6g.4xlarge": (16, 128), "db.r6g.8xlarge": (32, 256), "db.r6g.12xlarge": (48, 384),
    "db.r6g.16xlarge": (64, 512),
    "db.r8g.large": (2, 16), "db.r8g.xlarge": (4, 32), "db.r8g.2xlarge": (8, 64),
    "db.r8g.4xlarge": (16, 128), "db.r8g.8xlarge": (32, 256), "db.r8g.12xlarge": (48, 384),
    "db.r8g.16xlarge": (64, 512), "db.r8g.24xlarge": (96, 768), "db.r8g.48xlarge": (192, 1536),
}

# Standard-storage On-Demand $/hour, us-east-1 (db.r5.large from the catalog; others approximate)
_DEFAULT_HOURLY: dict[str, float] = {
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

SIZE_ORDER = ["medium", "large", "xlarge", "2xlarge", "4xlarge", "8xlarge",
              "12xlarge", "16xlarge", "24xlarge", "48xlarge"]
# family -> Graviton families to consider, with the minimum DocumentDB major version
GRAVITON_TARGETS = {"r4": [("r6g", 4), ("r8g", 5)], "r5": [("r6g", 4), ("r8g", 5)],
                    "r6g": [("r8g", 5)], "t3": [("t4g", 4)]}


def split_class(instance_class: str) -> tuple[str, str]:
    """`db.r5.xlarge` -> (`r5`, `xlarge`)."""
    parts = (instance_class or "").split(".")
    return (parts[1], parts[2]) if len(parts) == 3 else ("", "")


def next_smaller(instance_class: str) -> str | None:
    """One size down inside the same family (never r -> t)."""
    family, size = split_class(instance_class)
    if size not in SIZE_ORDER:
        return None
    for smaller in reversed(SIZE_ORDER[: SIZE_ORDER.index(size)]):
        if f"db.{family}.{smaller}" in CLASS_SPECS:
            return f"db.{family}.{smaller}"
    return None


def graviton_equivalents(instance_class: str, engine_major: int) -> list[str]:
    """Same-size Graviton classes the engine version supports (doc C6: 'where supported')."""
    family, size = split_class(instance_class)
    return [f"db.{fam}.{size}" for fam, min_major in GRAVITON_TARGETS.get(family, [])
            if engine_major >= min_major and f"db.{fam}.{size}" in CLASS_SPECS]


@dataclass
class DocumentDBPrices:
    region: str = "us-east-1"
    instance_hourly: dict[str, float] = field(default_factory=lambda: dict(_DEFAULT_HOURLY))
    instance_hourly_iopt: dict[str, float] = field(default_factory=dict)   # live I/O-Optimized SKUs
    storage_gb_month: float = 0.10
    storage_gb_month_iopt: float = 0.30
    io_million: float = 0.20
    backup_gb_month: float = 0.02
    basis: str = field(default_factory=lambda: basis("us-east-1", live=False))

    def instance(self, instance_class: str, iopt: bool = False) -> float | None:
        """$/hour, or None when the class has no known price."""
        if iopt and instance_class in self.instance_hourly_iopt:
            return self.instance_hourly_iopt[instance_class]
        std = self.instance_hourly.get(instance_class)
        if std is None:
            return None
        return std * IOPT_INSTANCE_MULTIPLIER if iopt else std

    def storage(self, iopt: bool) -> float:
        return self.storage_gb_month_iopt if iopt else self.storage_gb_month

    @classmethod
    def load(cls, session=None, region: str = "us-east-1", use_mock: bool = False) -> "DocumentDBPrices":
        prices = cls(region=region, basis=basis(region, live=False))
        if use_mock:
            return prices
        std: dict[str, float] = {}
        iopt: dict[str, float] = {}
        for p in on_demand_products(session, "AmazonDocDB", region, cache_name="documentdb-prices"):
            attrs = p["attributes"]
            usage = attrs.get("usagetype", "")
            is_iopt = "iooptimized" in usage.lower().replace("-", "") or any(
                "i/o-optimized" in str(v).lower() or "io-optimized" in str(v).lower() for v in attrs.values())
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
            prices.basis = basis(region, live=True)
        return prices
