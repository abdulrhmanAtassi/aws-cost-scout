"""
pricing/static.py
-----------------
TEMPORARY approximate On-Demand prices (us-east-1) so rules can show
savings before pricing/price_list.py (AWS Price List API) exists.
Replace with real Price List lookups; never present these as exact.
"""

from __future__ import annotations

# (instance_class, engine) -> USD per hour, Single-AZ. Multi-AZ = 2x.
_INSTANCE_HOURLY = {
    ("db.t3.micro", "mysql"): 0.017,   ("db.t3.micro", "postgres"): 0.018,
    ("db.t3.small", "mysql"): 0.034,   ("db.t3.small", "postgres"): 0.036,
    ("db.t3.medium", "mysql"): 0.068,  ("db.t3.medium", "postgres"): 0.072,
    ("db.m5.large", "mysql"): 0.171,   ("db.m5.large", "postgres"): 0.178,
    ("db.m5.xlarge", "mysql"): 0.342,  ("db.m5.xlarge", "postgres"): 0.356,
    ("db.r5.large", "mysql"): 0.240,   ("db.r5.large", "postgres"): 0.250,
}

# storage type -> USD per GB-month, Single-AZ. Multi-AZ = 2x.
_STORAGE_GB_MONTH = {"gp2": 0.115, "gp3": 0.115, "io1": 0.125, "io2": 0.125, "standard": 0.10}

HOURS_PER_MONTH = 730

# provisioned IOPS: USD per IOPS-month (io1/io2) or per IOPS above the gp3 baseline. Multi-AZ = 2x.
_IOPS_MONTH = {"io1": 0.10, "io2": 0.10, "gp3": 0.02}
_GP3_THROUGHPUT_MIBPS_MONTH = 0.08   # USD per MiB/s-month above the gp3 baseline


class StaticPrices:
    basis = "Approximate On-Demand list price, us-east-1 (static table, not Price List)"

    def instance_monthly(self, instance_class: str, engine: str, multi_az: bool) -> float | None:
        hourly = _INSTANCE_HOURLY.get((instance_class, engine))
        if hourly is None:
            return None
        return hourly * HOURS_PER_MONTH * (2 if multi_az else 1)

    def storage_monthly(self, storage_type: str, gb: float, multi_az: bool) -> float | None:
        price = _STORAGE_GB_MONTH.get(storage_type)
        if price is None:
            return None
        return price * gb * (2 if multi_az else 1)

    def iops_monthly(self, storage_type: str, iops: float, multi_az: bool) -> float | None:
        price = _IOPS_MONTH.get(storage_type)
        return None if price is None else round(price * iops * (2 if multi_az else 1), 2)

    def throughput_monthly(self, mibps: float, multi_az: bool) -> float | None:
        return round(_GP3_THROUGHPUT_MIBPS_MONTH * mibps * (2 if multi_az else 1), 2)
