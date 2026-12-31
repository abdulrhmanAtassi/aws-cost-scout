"""
pricing/products.py
-------------------
Generic AWS Price List reader used by the DynamoDB and DocumentDB price books
(pricing/dynamodb_prices.py, pricing/documentdb_prices.py).

- pricing:GetProducts is only served from us-east-1 (and ap-south-1); we query
  us-east-1 and filter by the scanned Region's `regionCode`.
- Only On-Demand USD rates are read: the Price List has no Savings Plans or
  negotiated prices, so every figure built on it is a *list price* (doc 1.4).
- Results are cached in ~/.cache/aws-cost-scout/<name>-<region>.json for 24 hours,
  the same policy as pricing/price_list.py.
- Any failure returns an empty list: callers keep their static defaults and say so
  in the pricing basis.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

PRICING_ENDPOINT_REGION = "us-east-1"
CACHE_MAX_AGE = timedelta(hours=24)
_CACHE_DIR = Path.home() / ".cache" / "aws-cost-scout"


def on_demand_products(session, service_code: str, region: str, cache_name: str | None = None) -> list[dict]:
    """
    [{"attributes": {...}, "usd": float, "unit": str}, ...] for every On-Demand price
    dimension of `service_code` in `region` (tiered SKUs give one entry per non-zero tier).
    """
    cache = _CACHE_DIR / f"{cache_name}-{region}.json" if cache_name else None
    if cache and cache.exists():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if datetime.now(timezone.utc) - datetime.fromisoformat(data["fetched_at"]) < CACHE_MAX_AGE:
                return data["products"]
        except (ValueError, KeyError):
            pass
    if session is None:
        return []
    try:
        client = session.client("pricing", region_name=PRICING_ENDPOINT_REGION)
        out: list[dict] = []
        for page in client.get_paginator("get_products").paginate(
                ServiceCode=service_code, FormatVersion="aws_v1",
                Filters=[{"Type": "TERM_MATCH", "Field": "regionCode", "Value": region}]):
            for raw in page.get("PriceList", []):
                item = json.loads(raw) if isinstance(raw, str) else raw
                attrs = item.get("product", {}).get("attributes", {})
                for term in item.get("terms", {}).get("OnDemand", {}).values():
                    for dim in term.get("priceDimensions", {}).values():
                        usd = float(dim.get("pricePerUnit", {}).get("USD", "0") or 0)
                        if usd > 0:
                            out.append({"attributes": attrs, "usd": usd, "unit": dim.get("unit", "")})
    except Exception:                    # no permission / no network: keep static prices
        return []
    if cache and out:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(),
                                         "products": out}), encoding="utf-8")
        except OSError:
            pass
    return out


def match_usagetype_suffix(usagetype: str, suffixes: list[str]) -> str | None:
    """
    `EUW1-IA-ReadCapacityUnit-Hrs` -> `IA-ReadCapacityUnit-Hrs`: the longest known suffix
    wins, so IA- and Repl variants are never mistaken for the plain rate. The part in
    front must be empty or a Region prefix (`USE2-`, `EU-`).
    """
    for sfx in sorted(suffixes, key=len, reverse=True):
        if usagetype.endswith(sfx):
            prefix = usagetype[: -len(sfx)]
            if prefix == "" or (prefix.endswith("-") and prefix[:-1].isalnum() and prefix[:-1].isupper()):
                return sfx
    return None


def basis(region: str, live: bool) -> str:
    if live:
        return f"On-Demand list price, {region}, AWS Price List API ({datetime.now(timezone.utc):%Y-%m-%d})"
    note = "" if region == "us-east-1" else f"; applied to {region}, real prices differ"
    return f"Approximate On-Demand list price, us-east-1 (static table, not Price List{note})"
