"""
collectors/commitments.py
-------------------------
Existing commitments for R12 / A8: active RDS/Aurora Reserved Instances
(rds:DescribeReservedDBInstances) and active Database Savings Plans
(savingsplans:DescribeSavingsPlans). Account-level, not per resource.

    collect_commitments(session, use_mock=True)
    -> {"reserved": [{"id", "instance_class", "engine", "multi_az", "count", "end"}],
        "savings_plans": [{"id", "type", "commitment_per_hour", "end"}]}
"""

from __future__ import annotations

import json
from pathlib import Path

MOCK = Path(__file__).resolve().parents[2] / "tests" / "mock_data" / "commitments.json"

# RI ProductDescription -> boto3 Engine
RI_ENGINE = {"mysql": "mysql", "postgresql": "postgres", "mariadb": "mariadb",
             "aurora-mysql": "aurora-mysql", "aurora-postgresql": "aurora-postgresql",
             "aurora": "aurora-mysql"}


def collect_commitments(session=None, use_mock: bool = False, region: str = "us-east-1") -> dict:
    if use_mock:
        raw = json.loads(MOCK.read_text(encoding="utf-8")) if MOCK.exists() else {}
        ris, sps = raw.get("ReservedDBInstances", []), raw.get("savingsPlans", [])
    else:
        if session is None:
            raise RuntimeError("collect_commitments needs a boto3 Session when use_mock=False.")
        ris = []
        pager = session.client("rds", region_name=region).get_paginator("describe_reserved_db_instances")
        for page in pager.paginate():
            ris.extend(page["ReservedDBInstances"])
        try:
            sps = session.client("savingsplans").describe_savings_plans(states=["active"]).get("savingsPlans", [])
        except Exception:                          # no permission: treat as unknown, not as none
            sps = None

    reserved = [{
        "id": r.get("ReservedDBInstanceId"),
        "instance_class": r.get("DBInstanceClass"),
        "engine": RI_ENGINE.get((r.get("ProductDescription") or "").lower(), (r.get("ProductDescription") or "").lower()),
        "multi_az": bool(r.get("MultiAZ")),
        "count": int(r.get("DBInstanceCount", 1)),
        "end": r.get("EndTime") or r.get("StartTime"),
        "offering": r.get("OfferingType"),
    } for r in ris if r.get("State", "active") == "active"]

    plans = None if sps is None else [{
        "id": p.get("savingsPlanId"),
        "type": p.get("savingsPlanType"),
        "commitment_per_hour": float(p.get("commitment", 0) or 0),
        "end": p.get("end"),
    } for p in sps if p.get("state", "active") == "active" and "database" in (p.get("savingsPlanType") or "").lower()]
    return {"reserved": reserved, "savings_plans": plans}
