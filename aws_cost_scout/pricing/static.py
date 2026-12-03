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

# Aurora instances (Standard storage config), USD per hour. I/O-Optimized instances cost ~30% more.
_AURORA_HOURLY = {
    ("db.r6g.large", "aurora-mysql"): 0.26,   ("db.r6g.large", "aurora-postgresql"): 0.26,
    ("db.r6g.xlarge", "aurora-mysql"): 0.519, ("db.r6g.xlarge", "aurora-postgresql"): 0.519,
    ("db.r6g.2xlarge", "aurora-mysql"): 1.038, ("db.r6g.2xlarge", "aurora-postgresql"): 1.038,
    ("db.r5.large", "aurora-mysql"): 0.29,    ("db.r5.large", "aurora-postgresql"): 0.29,
}
# Aurora prices quoted in the Data Foundations doc (US East): Standard vs I/O-Optimized
AURORA = {
    "storage_gb_month": {"aurora": 0.10, "aurora-iopt1": 0.225},
    "io_per_million":   0.20,                       # Standard only; I/O-Optimized has no I/O charge
    "acu_hour":         {"aurora": 0.12, "aurora-iopt1": 0.156},
    "iopt_instance_factor": 1.30,
    "backup_gb_month":  0.021,                      # backup storage beyond the free allowance
    "backtrack_per_million_hour": 0.012,            # change records stored, per million per hour
}

# storage type -> USD per GB-month, Single-AZ. Multi-AZ = 2x.
_STORAGE_GB_MONTH = {"gp2": 0.115, "gp3": 0.115, "io1": 0.125, "io2": 0.125, "standard": 0.10}

HOURS_PER_MONTH = 730

# provisioned IOPS: USD per IOPS-month (io1/io2) or per IOPS above the gp3 baseline. Multi-AZ = 2x.
_IOPS_MONTH = {"io1": 0.10, "io2": 0.10, "gp3": 0.02}
_GP3_THROUGHPUT_MIBPS_MONTH = 0.08   # USD per MiB/s-month above the gp3 baseline


class StaticPrices:
    basis = "Approximate On-Demand list price, us-east-1 (static table, not Price List)"

    def instance_monthly(self, instance_class: str, engine: str, multi_az: bool,
                         license_model: str | None = None, io_optimized: bool = False) -> float | None:
        if (engine or "").startswith("aurora"):
            h = _AURORA_HOURLY.get((instance_class, engine))
            if h is None:
                return None
            return round(h * HOURS_PER_MONTH * (AURORA["iopt_instance_factor"] if io_optimized else 1), 2)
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

    # ---- Aurora ----
    def aurora_storage_monthly(self, gb: float, storage_type: str = "aurora") -> float | None:
        return round(AURORA["storage_gb_month"].get(storage_type, 0.10) * gb, 2)

    def aurora_io_monthly(self, million_requests: float) -> float:
        return round(AURORA["io_per_million"] * million_requests, 2)

    def acu_hourly(self, storage_type: str = "aurora") -> float:
        return AURORA["acu_hour"].get(storage_type, 0.12)

    def aurora_backup_monthly(self, gb: float) -> float:
        return round(AURORA["backup_gb_month"] * gb, 2)

    def backtrack_monthly(self, million_records: float) -> float:
        return round(AURORA["backtrack_per_million_hour"] * million_records * HOURS_PER_MONTH, 2)

    def extended_support_hourly(self, engine: str, rate_key: str, serverless: bool = False) -> float | None:
        """Per vCPU-hour (provisioned). Serverless v2 is billed per ACU-hour: no static price."""
        if serverless:
            return None
        from aws_cost_scout.pricing.engine_support import STATIC_RATE
        return STATIC_RATE[rate_key]

    def rds_backup_monthly(self, gb: float) -> float:
        """RDS backup / manual snapshot storage beyond the free allowance: $0.095 per GB-month (us-east-1)."""
        return round(0.095 * gb, 2)

    def reserved_hourly(self, instance_class, engine, multi_az, io_optimized=False):
        """No static RI table: commitments fall back to the Database Savings Plan figure."""
        return None
