"""
pricing/dynamodb_documentdb_price_list.py
---------------------
Thin, defensive reader for the AWS Price List Query API (catalog §1.4).

* Endpoint is only in us-east-1 / eu-central-1 / ap-south-1 — we use us-east-1.
* Returns On-Demand USD unit prices; the Price List has no Savings Plans or
  private (negotiated) rates, so every figure built on it is a *list price*.
* Any failure returns an empty list: callers fall back to their static tables
  and say so in the pricing basis.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from rich.console import Console

console = Console(stderr=True)

PRICING_ENDPOINT_REGION = "us-east-1"


def get_on_demand_products(session, service_code: str, filters: dict[str, str]) -> list[dict]:
    """
    Return ``[{"attributes": {...}, "usd": float, "unit": str}, ...]`` for the
    On-Demand terms of every product matching ``filters`` (TERM_MATCH).
    Tiered dimensions yield one entry per non-zero tier.
    """
    if session is None:
        return []
    try:
        client = session.client("pricing", region_name=PRICING_ENDPOINT_REGION)
        paginator = client.get_paginator("get_products")
        out: list[dict] = []
        pages = paginator.paginate(
            ServiceCode=service_code,
            Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()],
            FormatVersion="aws_v1",
        )
        for page in pages:
            for raw in page.get("PriceList", []):
                item = json.loads(raw) if isinstance(raw, str) else raw
                attrs = item.get("product", {}).get("attributes", {})
                for term in item.get("terms", {}).get("OnDemand", {}).values():
                    for dim in term.get("priceDimensions", {}).values():
                        usd = float(dim.get("pricePerUnit", {}).get("USD", "0") or 0)
                        if usd > 0:
                            out.append({"attributes": attrs, "usd": usd, "unit": dim.get("unit", "")})
        return out
    except Exception as exc:  # noqa: BLE001 — pricing is best-effort by design
        console.print(f"[yellow][!][/yellow] Price List lookup for {service_code} failed: {exc}")
        return []


def match_usagetype_suffix(usagetype: str, suffixes: list[str]) -> str | None:
    """
    Map a usage type such as ``EUW1-IA-ReadCapacityUnit-Hrs`` to the longest
    known suffix it ends with (``IA-ReadCapacityUnit-Hrs``), so ``IA-`` and
    ``Repl`` variants are never confused with the plain rate.  The part before
    the suffix must be empty or a Region prefix (``USE2-``, ``EU-``).
    """
    best = None
    for sfx in sorted(suffixes, key=len, reverse=True):
        if usagetype.endswith(sfx):
            prefix = usagetype[: -len(sfx)]
            if prefix == "" or (prefix.endswith("-") and prefix[:-1].isalnum() and prefix[:-1].isupper()):
                best = sfx
                break
    return best


def basis_string(region: str, live: bool, retrieved_at: datetime | None = None) -> str:
    if live:
        ts = (retrieved_at or datetime.now(tz=timezone.utc)).strftime("%Y-%m-%d")
        return f"On-Demand list price, {region}, Price List API retrieved {ts}"
    note = "" if region == "us-east-1" else f" (applied to {region}; real {region} prices differ)"
    return f"On-Demand list price, us-east-1 static defaults (Nov 2026){note}"
