"""
pricing/opensearch_prices.py
----------------------------
Amazon OpenSearch Service unit prices and instance facts for the O-rules
(Data and Rules per Service: OpenSearch).

Static defaults are approximate us-east-1 On-Demand list prices. In live mode
`OpenSearchPrices.load()` overwrites every rate it can match in the Price List
(service code "AmazonES") for the scanned Region; rates it cannot match keep the
default, and `basis` says which source was used.

    p = OpenSearchPrices.load(session, "eu-west-1")
    p.instance("r6g.large.search")     # $/hour per node
    p.ebs("gp3")                       # $/GB-month

Reserved Instances (O8): the static 1-year No Upfront discount below is an
approximation (labelled LOW confidence in the finding); Cost Explorer's
recommendation is preferred when the live scan can read it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from aws_cost_scout.pricing.products import basis, on_demand_products

# instance type -> (vCPU, memory GiB). OpenSearch types end in ".search".
INSTANCE_SPECS: dict[str, tuple[int, float]] = {
    "t3.small.search": (2, 2), "t3.medium.search": (2, 4),
    "m4.large.search": (2, 8), "m4.xlarge.search": (4, 16), "m4.2xlarge.search": (8, 32),
    "m5.large.search": (2, 8), "m5.xlarge.search": (4, 16), "m5.2xlarge.search": (8, 32),
    "m5.4xlarge.search": (16, 64),
    "m6g.large.search": (2, 8), "m6g.xlarge.search": (4, 16), "m6g.2xlarge.search": (8, 32),
    "m6g.4xlarge.search": (16, 64),
    "c5.large.search": (2, 4), "c5.xlarge.search": (4, 8), "c5.2xlarge.search": (8, 16),
    "c5.4xlarge.search": (16, 32),
    "c6g.large.search": (2, 4), "c6g.xlarge.search": (4, 8), "c6g.2xlarge.search": (8, 16),
    "c6g.4xlarge.search": (16, 32),
    "r4.large.search": (2, 15.25), "r4.xlarge.search": (4, 30.5), "r4.2xlarge.search": (8, 61),
    "r5.large.search": (2, 16), "r5.xlarge.search": (4, 32), "r5.2xlarge.search": (8, 64),
    "r5.4xlarge.search": (16, 128),
    "r6g.large.search": (2, 16), "r6g.xlarge.search": (4, 32), "r6g.2xlarge.search": (8, 64),
    "r6g.4xlarge.search": (16, 128),
}

# On-Demand $/hour per node, us-east-1 (approximate list prices)
_DEFAULT_HOURLY: dict[str, float] = {
    "t3.small.search": 0.036, "t3.medium.search": 0.073,
    "m4.large.search": 0.151, "m4.xlarge.search": 0.302, "m4.2xlarge.search": 0.604,
    "m5.large.search": 0.142, "m5.xlarge.search": 0.283, "m5.2xlarge.search": 0.566,
    "m5.4xlarge.search": 1.132,
    "m6g.large.search": 0.128, "m6g.xlarge.search": 0.256, "m6g.2xlarge.search": 0.511,
    "m6g.4xlarge.search": 1.022,
    "c5.large.search": 0.125, "c5.xlarge.search": 0.250, "c5.2xlarge.search": 0.500,
    "c5.4xlarge.search": 1.000,
    "c6g.large.search": 0.113, "c6g.xlarge.search": 0.226, "c6g.2xlarge.search": 0.452,
    "c6g.4xlarge.search": 0.904,
    "r4.large.search": 0.196, "r4.xlarge.search": 0.392, "r4.2xlarge.search": 0.784,
    "r5.large.search": 0.186, "r5.xlarge.search": 0.372, "r5.2xlarge.search": 0.744,
    "r5.4xlarge.search": 1.488,
    "r6g.large.search": 0.167, "r6g.xlarge.search": 0.335, "r6g.2xlarge.search": 0.669,
    "r6g.4xlarge.search": 1.339,
}

SIZE_ORDER = ["small", "medium", "large", "xlarge", "2xlarge", "4xlarge", "8xlarge", "12xlarge", "16xlarge"]
# previous generation family -> current Graviton family (same size). Graviton needs OpenSearch or ES 7.9+.
GRAVITON_TARGETS = {"m4": "m6g", "m5": "m6g", "r4": "r6g", "r5": "r6g", "c5": "c6g"}
MAX_HEAP_GIB = 32.0           # [AWS] the JVM heap is half the RAM, capped near 32 GiB
WARM_NODE_MIN = 2             # [AWS] UltraWarm needs at least two warm nodes


def split_type(instance_type: str) -> tuple[str, str]:
    """`r6g.large.search` -> (`r6g`, `large`)."""
    parts = (instance_type or "").split(".")
    return (parts[0], parts[1]) if len(parts) == 3 and parts[2] == "search" else ("", "")


def next_smaller(instance_type: str) -> str | None:
    """One size down inside the same family."""
    family, size = split_type(instance_type)
    if size not in SIZE_ORDER:
        return None
    for smaller in reversed(SIZE_ORDER[: SIZE_ORDER.index(size)]):
        if f"{family}.{smaller}.search" in INSTANCE_SPECS:
            return f"{family}.{smaller}.search"
    return None


def graviton_equivalent(instance_type: str) -> str | None:
    family, size = split_type(instance_type)
    target = GRAVITON_TARGETS.get(family)
    cand = f"{target}.{size}.search" if target else None
    return cand if cand in INSTANCE_SPECS else None


def heap_gib(instance_type: str) -> float | None:
    spec = INSTANCE_SPECS.get(instance_type)
    return min(spec[1] / 2, MAX_HEAP_GIB) if spec else None


def engine_supports_graviton(engine_version: str) -> bool:
    """Graviton instance types need OpenSearch 1.x+ or Elasticsearch 7.9+."""
    v = engine_version or ""
    if v.startswith("OpenSearch_"):
        return True
    try:
        major, minor = (int(x) for x in v.split("_", 1)[1].split(".")[:2])
    except (IndexError, ValueError):
        return False
    return (major, minor) >= (7, 9)


@dataclass
class OpenSearchPrices:
    region: str = "us-east-1"
    instance_hourly: dict[str, float] = field(default_factory=lambda: dict(_DEFAULT_HOURLY))
    ebs_gb_month: dict[str, float] = field(default_factory=lambda: {"gp2": 0.135, "gp3": 0.122,
                                                                    "io1": 0.169, "standard": 0.067})
    gp3_iops_month: float = 0.008          # per IOPS-month above the 3,000 baseline
    gp3_throughput_month: float = 0.064    # per MiB/s-month above the 125 MiB/s baseline
    ultrawarm_hourly: float = 0.238        # ultrawarm1.medium.search
    managed_storage_gb_month: float = 0.024  # UltraWarm / cold / Serverless storage
    ocu_hour: float = 0.24                 # Serverless OCU (indexing or search)
    s3_snapshot_gb_month: float = 0.023    # manual snapshot kept in the customer's S3 bucket
    ri_discount: float = 0.31              # 1-year No Upfront RI vs On-Demand (approximate)
    basis: str = field(default_factory=lambda: basis("us-east-1", live=False))

    def instance(self, instance_type: str | None) -> float | None:
        """$/hour per node, or None when the type has no known price."""
        return self.instance_hourly.get(instance_type or "")

    def ebs(self, volume_type: str | None) -> float:
        return self.ebs_gb_month.get((volume_type or "gp2").lower(), self.ebs_gb_month["gp2"])

    @classmethod
    def load(cls, session=None, region: str = "us-east-1", use_mock: bool = False) -> "OpenSearchPrices":
        prices = cls(region=region, basis=basis(region, live=False))
        if use_mock:
            return prices
        nodes: dict[str, float] = {}
        for p in on_demand_products(session, "AmazonES", region, cache_name="opensearch-prices"):
            attrs = p["attributes"]
            usage = attrs.get("usagetype", "")
            itype = attrs.get("instanceType", "")
            if itype.endswith(".search") and "ESInstance" in usage:
                if itype.startswith("ultrawarm1.medium"):
                    prices.ultrawarm_hourly = p["usd"]
                else:
                    nodes[itype] = min(nodes.get(itype, p["usd"]), p["usd"])
            elif "GP3-Storage" in usage:
                prices.ebs_gb_month["gp3"] = p["usd"]
            elif "GP2-Storage" in usage or usage.endswith("ES:GP2-Storage"):
                prices.ebs_gb_month["gp2"] = p["usd"]
            elif "PIOPS-Storage" in usage:
                prices.ebs_gb_month["io1"] = p["usd"]
            elif "ManagedStorage" in usage:
                prices.managed_storage_gb_month = p["usd"]
            elif usage.endswith("OCU") or "OCU-Hours" in usage:
                prices.ocu_hour = p["usd"]
        if nodes:
            prices.instance_hourly.update(nodes)
            prices.basis = basis(region, live=True)
        return prices
