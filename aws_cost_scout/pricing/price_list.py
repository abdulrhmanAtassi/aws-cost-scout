"""
pricing/price_list.py
---------------------
Real RDS prices and instance-class hardware facts from the AWS Price List API
(pricing:GetProducts, service code "AmazonRDS").

    pl = PriceList(session=boto3.Session(profile_name="gp"), region="us-east-1")
    pl.instance_monthly("db.m5.large", "mysql", multi_az=False)   # -> 124.83
    pl.hardware("db.m5.large", "mysql")                            # -> {"vcpu": 2, "memory_gib": 8.0, ...}

Same interface as pricing/static.py, so the rules accept either object.

- The Pricing API endpoint only exists in us-east-1 / ap-south-1; we always
  query us-east-1 and filter by the scanned region's regionCode.
- Results are cached in ~/.cache/aws-cost-scout/rds-prices-<region>.json for
  24 hours, and fetched lazily per engine (only engines you actually have).
- Mock mode reads tests/mock_data/rds_price_list.json, a saved real response
  (create it with scripts/save_price_fixture.py).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

HOURS_PER_MONTH = 730
PRICING_ENDPOINT_REGION = "us-east-1"
CACHE_MAX_AGE = timedelta(hours=24)

_CACHE_DIR = Path.home() / ".cache" / "aws-cost-scout"
MOCK_FILE = Path(__file__).resolve().parents[2] / "tests" / "mock_data" / "rds_price_list.json"

# boto3 Engine -> (Price List databaseEngine, databaseEdition or None)
ENGINE_MAP = {
    "mysql":             ("MySQL", None),
    "postgres":          ("PostgreSQL", None),
    "mariadb":           ("MariaDB", None),
    "aurora-mysql":      ("Aurora MySQL", None),
    "aurora-postgresql": ("Aurora PostgreSQL", None),
    "oracle-ee":         ("Oracle", "Enterprise"),
    "oracle-se2":        ("Oracle", "Standard Two"),
    "sqlserver-ee":      ("SQL Server", "Enterprise"),
    "sqlserver-se":      ("SQL Server", "Standard"),
    "sqlserver-web":     ("SQL Server", "Web"),
    "sqlserver-ex":      ("SQL Server", "Express"),
}

# boto3 LicenseModel -> Price List licenseModel (open-source engines: "No license required")
LICENSE_MAP = {
    "license-included":       "License included",
    "bring-your-own-license": "Bring your own license",
}

# usagetype fragment -> our storage type (checked in this order: io2 before io1)
STORAGE_USAGE = [
    ("GP3-Storage",       "gp3"),
    ("GP2-Storage",       "gp2"),
    ("PIOPS-Storage-IO2", "io2"),
    ("IO2-Storage",       "io2"),
    ("PIOPS-Storage",     "io1"),
    ("StorageUsage",      "standard"),     # magnetic
]

_SKIP_USAGE = ("IOOptimized", "ExtendedSupport", "Outposts", "Mirror", "Multi-AZCluster")


def _empty(region: str) -> dict:
    return {"region": region, "retrieved": None, "engines_loaded": [], "storage_loaded": False,
            "instances": {}, "hardware": {}, "storage": {}, "storage_usagetypes": [],
            "iops_loaded": False, "iops": {}, "iops_usagetypes": []}


# usagetype fragment -> price kind (checked in order; io2 before io1)
IOPS_USAGE = [
    ("GP3-Throughput",  "gp3_throughput"),
    ("GP3-PIOPS",       "gp3"),
    ("PIOPS-IO2",       "io2"),
    ("IO2-PIOPS",       "io2"),
    ("PIOPS",           "io1"),
]


class PriceList:

    def __init__(self, session=None, region: str = "us-east-1", use_mock: bool = False,
                 cache_dir: Path = _CACHE_DIR):
        self.session = session
        self.region = region
        self.use_mock = use_mock
        self.cache_file = Path(cache_dir) / f"rds-prices-{region}.json"
        self.used_static_fallback = False     # reset by the rule evaluators before every rule

        if use_mock:
            self._d = json.loads(MOCK_FILE.read_text(encoding="utf-8")) if MOCK_FILE.exists() else _empty(region)
        else:
            self._d = self._read_cache()

    # ------------------------------------------------------------------
    # Interface used by the rules (same as StaticPrices)
    # ------------------------------------------------------------------

    @property
    def basis(self) -> str:
        when = (self._d.get("retrieved") or "")[:10] or "not retrieved"
        src = "saved fixture" if self.use_mock else "AWS Price List"
        return f"On-Demand list price ({src}), {self._d.get('region', self.region)}, retrieved {when}"

    def instance_hourly(self, instance_class: str, engine: str, multi_az: bool,
                        license_model: str | None = None, io_optimized: bool = False) -> float | None:
        aurora = (engine or "").startswith("aurora")
        key = self._instance_key(instance_class, engine, False if aurora else multi_az, license_model)
        if key and io_optimized:
            key += "|IOOpt"
        h = self._d["instances"].get(key) if key else None
        if h is None and aurora:
            m = self._static().instance_monthly(instance_class, engine, False, io_optimized=io_optimized)
            if m is not None:
                self.used_static_fallback = True
                h = m / HOURS_PER_MONTH
        return h

    def instance_monthly(self, instance_class: str, engine: str, multi_az: bool,
                         license_model: str | None = None, io_optimized: bool = False) -> float | None:
        h = self.instance_hourly(instance_class, engine, multi_az, license_model, io_optimized)
        return round(h * HOURS_PER_MONTH, 2) if h is not None else None

    # ---- Aurora storage / I/O / ACU (fetched with the storage set; static fallback) ----
    def aurora_storage_monthly(self, gb: float, storage_type: str = "aurora") -> float | None:
        self._ensure_storage()
        kind = "aurora-iopt1" if storage_type == "aurora-iopt1" else "aurora"
        price = self._d.get("aurora", {}).get(kind)
        if price is None:
            self.used_static_fallback = True
            return self._static().aurora_storage_monthly(gb, kind)
        return round(price * gb, 2)

    def aurora_io_monthly(self, million_requests: float) -> float:
        price = self._d.get("aurora", {}).get("io_per_million")
        if price is None:
            self.used_static_fallback = True
            return self._static().aurora_io_monthly(million_requests)
        return round(price * million_requests, 2)

    def acu_hourly(self, storage_type: str = "aurora") -> float:
        price = self._d.get("aurora", {}).get("acu_iopt" if storage_type == "aurora-iopt1" else "acu")
        if price is None:
            self.used_static_fallback = True
            return self._static().acu_hourly(storage_type)
        return price

    def aurora_backup_monthly(self, gb: float) -> float:
        price = self._d.get("aurora", {}).get("backup_gb_month")
        if price is None:
            self.used_static_fallback = True
            return self._static().aurora_backup_monthly(gb)
        return round(price * gb, 2)

    def backtrack_monthly(self, million_records: float) -> float:
        price = self._d.get("aurora", {}).get("backtrack_per_million_hour")
        if price is None:
            self.used_static_fallback = True
            return self._static().backtrack_monthly(million_records)
        return round(price * million_records * HOURS_PER_MONTH, 2)

    def reserved_hourly(self, instance_class: str, engine: str, multi_az: bool,
                        io_optimized: bool = False) -> float | None:
        """1-year No Upfront standard RI, effective $/hour (None when the fixture has no reserved terms)."""
        aurora = (engine or "").startswith("aurora")
        key = self._instance_key(instance_class, engine, False if aurora else multi_az, None)
        if key and io_optimized:
            key += "|IOOpt"
        return self._d.get("reserved", {}).get(key) if key else None

    def rds_backup_monthly(self, gb: float) -> float:
        price = self._d.get("rds_backup_gb_month")
        if price is None:
            self.used_static_fallback = True
            return self._static().rds_backup_monthly(gb)
        return round(price * gb, 2)

    def extended_support_hourly(self, engine: str, rate_key: str, serverless: bool = False) -> float | None:
        """RDS Extended Support price per vCPU-hour (per ACU-hour when serverless)."""
        mapped = ENGINE_MAP.get(engine or "")
        unit = "acu" if serverless else "vcpu"
        price = None
        if mapped:
            price = self._d.get("extended_support", {}).get(f"{mapped[0]}|{rate_key}|{unit}")
        if price is None:
            price = self._static().extended_support_hourly(engine, rate_key, serverless)
            if price is not None:
                self.used_static_fallback = True
        return price

    def _static(self):
        from aws_cost_scout.pricing.static import StaticPrices
        return StaticPrices()

    def storage_monthly(self, storage_type: str, gb: float, multi_az: bool,
                        engine: str | None = None) -> float | None:
        """GB-month price × size. Multi-AZ uses the Multi-AZ storage price (≈ 2×)."""
        self._ensure_storage()
        st = self._d["storage"]
        m = int(bool(multi_az))
        eng = ENGINE_MAP.get(engine or "", (None, None))[0]
        price = st.get(f"{eng}|{storage_type}|{m}") if eng else None
        if price is None:                       # engine-agnostic record ("Any", ...)
            price = next((p for k, p in st.items()
                          if k.endswith(f"|{storage_type}|{m}")), None)
        return round(price * gb, 2) if price is not None else None

    def iops_monthly(self, storage_type: str, iops: float, multi_az: bool) -> float | None:
        """Provisioned IOPS (io1/io2) or IOPS above the gp3 baseline, per month."""
        price = self._iops_price(storage_type, multi_az)
        return None if price is None else round(price * iops, 2)

    def throughput_monthly(self, mibps: float, multi_az: bool) -> float | None:
        """gp3 throughput above the baseline (MiB/s), per month."""
        price = self._iops_price("gp3_throughput", multi_az)
        return None if price is None else round(price * mibps, 2)

    def _iops_price(self, kind: str, multi_az: bool) -> float | None:
        self._ensure_iops()
        d = self._d.setdefault("iops", {})
        m = int(bool(multi_az))
        price = next((p for k, p in d.items() if k.endswith(f"|{kind}|{m}")), None)
        if price is None:
            # not in this price set (e.g. an older fixture): fall back to the static table
            from aws_cost_scout.pricing.static import StaticPrices
            self.used_static_fallback = True
            st = StaticPrices()
            one = st.throughput_monthly(1, multi_az) if kind == "gp3_throughput" else st.iops_monthly(kind, 1, multi_az)
            return one
        return price

    # ------------------------------------------------------------------
    # Hardware facts (used by pricing/class_specs.py)
    # ------------------------------------------------------------------

    def hardware(self, instance_class: str, engine: str | None = None) -> dict | None:
        if engine:
            self._ensure_engine(engine)
        return self._d["hardware"].get(instance_class)

    def offered_classes(self, engine: str | None = None) -> set[str]:
        """Classes with a price for this engine in this region (all known classes if engine is None)."""
        if engine is None:
            return set(self._d["hardware"])
        pl_engine = ENGINE_MAP.get(engine, (None, None))[0]
        if pl_engine is None:
            return set()
        self._ensure_engine(engine)
        return {k.split("|")[0] for k in self._d["instances"] if k.split("|")[1] == pl_engine}

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def load_engine(self, engine: str) -> None:
        self._ensure_engine(engine)

    def load_storage(self) -> None:
        self._ensure_storage()

    def load_iops(self) -> None:
        self._ensure_iops()

    def save(self, path: Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self._d, indent=1), encoding="utf-8")
        return path

    def _ensure_engine(self, engine: str) -> None:
        mapped = ENGINE_MAP.get(engine)
        if mapped is None or self.use_mock:
            return
        tag = f"{mapped[0]}|{mapped[1] or ''}"
        if tag in self._d["engines_loaded"]:
            return
        self._fetch_instances(*mapped)
        self._d["engines_loaded"].append(tag)
        self._write_cache()

    def _ensure_storage(self) -> None:
        if self.use_mock or self._d["storage_loaded"]:
            return
        self._fetch_storage()
        self._d["storage_loaded"] = True
        self._write_cache()

    def _ensure_iops(self) -> None:
        if self.use_mock or self._d.get("iops_loaded"):
            return
        self._fetch_iops()
        self._d["iops_loaded"] = True
        self._write_cache()

    # ------------------------------------------------------------------
    # AWS calls
    # ------------------------------------------------------------------

    def _products(self, filters: dict):
        if self.session is None:
            raise RuntimeError("PriceList needs a boto3 Session when use_mock=False.")
        if self._d["retrieved"] is None:
            self._d["retrieved"] = datetime.now(timezone.utc).isoformat()
        client = self.session.client("pricing", region_name=PRICING_ENDPOINT_REGION)
        pager = client.get_paginator("get_products")
        for page in pager.paginate(
                ServiceCode="AmazonRDS", FormatVersion="aws_v1",
                Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()]):
            for item in page["PriceList"]:
                yield json.loads(item)

    def _fetch_instances(self, pl_engine: str, edition: str | None) -> None:
        filters = {"productFamily": "Database Instance", "regionCode": self.region,
                   "databaseEngine": pl_engine}
        if edition:
            filters["databaseEdition"] = edition

        for rec in self._products(filters):
            a = rec["product"]["attributes"]
            usage = a.get("usagetype", "")
            if a.get("locationType", "AWS Region") != "AWS Region":
                continue
            iopt = "IOOptimized" in usage or "IO-Optimized" in usage
            if "ExtendedSupport" in usage:
                self._record_extended_support(pl_engine, usage, _on_demand_usd(rec))
                continue
            if any(s in usage for s in _SKIP_USAGE if s != "IOOptimized"):
                continue
            deployment = a.get("deploymentOption")
            if pl_engine.startswith("Aurora"):
                deployment = "Single-AZ"         # Aurora bills per instance; HA comes from readers
            elif iopt or deployment not in ("Single-AZ", "Multi-AZ"):
                continue
            if iopt:
                deployment += "|IOOpt"
            price = _on_demand_usd(rec)
            cls = a.get("instanceType")
            if not price or not cls:
                continue

            key = "|".join([cls, pl_engine, edition or "", a.get("licenseModel", ""), deployment])
            self._d["instances"].setdefault(key, price)
            ri = _ri_1yr_no_upfront(rec)
            if ri:
                self._d.setdefault("reserved", {}).setdefault(key, ri)
            self._d["hardware"].setdefault(cls, {
                "vcpu":        _int(a.get("vcpu")),
                "memory_gib":  _gib(a.get("memory")),
                "graviton":    "graviton" in a.get("physicalProcessor", "").lower(),
                "current_gen": a.get("currentGeneration", "Yes") == "Yes",
                "network":     a.get("networkPerformance"),
                "processor":   a.get("physicalProcessor"),
            })

    def _fetch_storage(self) -> None:
        seen = set()
        for rec in self._products({"productFamily": "Database Storage", "regionCode": self.region}):
            a = rec["product"]["attributes"]
            usage = a.get("usagetype", "")
            seen.add(usage)
            if a.get("locationType", "AWS Region") != "AWS Region":
                continue
            if "Aurora" in usage:
                price = _on_demand_usd(rec)
                au = self._d.setdefault("aurora", {})
                if price and "Limitless" not in usage:
                    if "IO-OptimizedStorageUsage" in usage or "IOOptimizedStorageUsage" in usage:
                        au["aurora-iopt1"] = price
                    elif usage.endswith("StorageUsage"):
                        au["aurora"] = price
                continue
            if any(s in usage for s in _SKIP_USAGE):
                continue
            stype = next((t for frag, t in STORAGE_USAGE if frag in usage), None)
            price = _on_demand_usd(rec)
            if stype is None or not price:
                continue
            multi = int("Multi-AZ" in usage or a.get("deploymentOption") == "Multi-AZ")
            key = f"{a.get('databaseEngine', 'Any')}|{stype}|{multi}"
            old = self._d["storage"].get(key)
            self._d["storage"][key] = price if old is None else min(old, price)
        self._d["storage_usagetypes"] = sorted(seen)

    def _record_extended_support(self, pl_engine: str, usage: str, price) -> None:
        """e.g. 'USE1-ExtendedSupport:Yr1-Yr2:MySQL8.0' -> extended_support['MySQL|yr1-2|vcpu']."""
        self._d.setdefault("extended_support_usagetypes", [])
        if usage not in self._d["extended_support_usagetypes"]:
            self._d["extended_support_usagetypes"].append(usage)
        if not price:
            return
        key = "yr3" if ("Yr3" in usage or "Year3" in usage) else "yr1-2"
        unit = "acu" if ("ACU" in usage or "Serverless" in usage) else "vcpu"
        es = self._d.setdefault("extended_support", {})
        k = f"{pl_engine}|{key}|{unit}"
        es[k] = price if k not in es else min(es[k], price)

    def load_extended_support(self) -> None:
        """Extended Support prices, in case they sit in their own product family."""
        if self.use_mock:
            return
        for family in ("Extended Support", "Database Extended Support"):
            try:
                for rec in self._products({"productFamily": family, "regionCode": self.region}):
                    a = rec["product"]["attributes"]
                    usage = a.get("usagetype", "")
                    self._record_extended_support(a.get("databaseEngine", ""), usage, _on_demand_usd(rec))
            except Exception:                      # unknown family: nothing to load
                continue
        self._write_cache()

    def load_aurora(self) -> None:
        """Aurora I/O request and Serverless v2 ACU prices (product families vary; usagetypes recorded)."""
        if self.use_mock:
            return
        au = self._d.setdefault("aurora", {})
        seen = set()
        for family in ("System Operation", "ServerlessV2", "Aurora Serverless v2", "Storage Snapshot"):
            for rec in self._products({"productFamily": family, "regionCode": self.region}):
                a = rec["product"]["attributes"]
                usage = a.get("usagetype", "")
                seen.add(f"{family}: {usage}")
                price = _on_demand_usd(rec)
                if not price or "Limitless" in usage:
                    continue
                if usage.endswith("Aurora:StorageIOUsage"):
                    au["io_per_million"] = price * (1e6 if price < 1e-3 else 1)   # per request -> per million
                elif usage.endswith("RDS:ChargedBackupUsage") or usage.endswith("ChargedBackupUsage"):
                    self._d["rds_backup_gb_month"] = price
                elif usage.endswith("Aurora:BackupUsage"):
                    au["backup_gb_month"] = price
                elif usage.endswith("Aurora:BacktrackUsage"):
                    au["backtrack_per_million_hour"] = price * (1e6 if price < 1e-4 else 1)
                elif "ServerlessV2" in usage:
                    au["acu_iopt" if "IOOptimized" in usage or "IO-Optimized" in usage else "acu"] = price
        self._d["aurora_usagetypes"] = sorted(seen)
        self._write_cache()

    def _fetch_iops(self) -> None:
        seen = set()
        self._d.setdefault("iops", {})
        for family in ("Provisioned IOPS", "Provisioned Throughput"):
            for rec in self._products({"productFamily": family, "regionCode": self.region}):
                a = rec["product"]["attributes"]
                usage = a.get("usagetype", "")
                seen.add(f"{family}: {usage}")
                if a.get("locationType", "AWS Region") != "AWS Region":
                    continue
                if "Aurora" in usage or any(x in usage for x in _SKIP_USAGE):
                    continue
                kind = next((k for frag, k in IOPS_USAGE if frag in usage), None)
                price = _on_demand_usd(rec)
                if kind is None or not price:
                    continue
                multi = int("Multi-AZ" in usage or a.get("deploymentOption") == "Multi-AZ")
                key = f"{a.get('databaseEngine', 'Any')}|{kind}|{multi}"
                old = self._d["iops"].get(key)
                self._d["iops"][key] = price if old is None else min(old, price)
        self._d["iops_usagetypes"] = sorted(seen)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _instance_key(self, cls, engine, multi_az, license_model) -> str | None:
        mapped = ENGINE_MAP.get(engine or "")
        if mapped is None:
            return None
        self._ensure_engine(engine)
        pl_engine, edition = mapped
        lic = LICENSE_MAP.get(license_model or "") or (
            "No license required" if edition is None else "License included")
        return "|".join([cls, pl_engine, edition or "", lic, "Multi-AZ" if multi_az else "Single-AZ"])

    def _read_cache(self) -> dict:
        try:
            d = json.loads(self.cache_file.read_text(encoding="utf-8"))
            age = datetime.now(timezone.utc) - datetime.fromisoformat(d["retrieved"])
            if age < CACHE_MAX_AGE and d.get("region") == self.region:
                return d
        except (FileNotFoundError, KeyError, ValueError, TypeError):
            pass
        return _empty(self.region)

    def _write_cache(self) -> None:
        self.save(self.cache_file)


def _on_demand_usd(rec: dict) -> float | None:
    for term in rec.get("terms", {}).get("OnDemand", {}).values():
        for dim in term.get("priceDimensions", {}).values():
            usd = dim.get("pricePerUnit", {}).get("USD")
            if usd is not None:
                return float(usd)
    return None


def _int(v) -> int:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return 0


def _gib(v) -> float:
    """'8 GiB' -> 8.0, '0.5 GiB' -> 0.5, 'NA' -> 0.0"""
    try:
        return float(str(v).split()[0].replace(",", ""))
    except (TypeError, ValueError, IndexError):
        return 0.0


def _ri_1yr_no_upfront(rec: dict) -> float | None:
    """Effective hourly price of the 1-year, No Upfront, standard Reserved term (None if absent)."""
    for term in (rec.get("terms", {}).get("Reserved") or {}).values():
        ta = term.get("termAttributes", {})
        if ta.get("LeaseContractLength") != "1yr" or ta.get("PurchaseOption") != "No Upfront":
            continue
        if ta.get("OfferingClass", "standard") != "standard":
            continue
        for dim in term.get("priceDimensions", {}).values():
            if dim.get("unit") in ("Hrs", "Hours"):
                try:
                    v = float(dim["pricePerUnit"]["USD"])
                except (KeyError, ValueError):
                    continue
                if v > 0:
                    return v
    return None
