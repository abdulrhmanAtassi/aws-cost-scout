"""engine/commitments.py: normalized units, RI matching, eligibility."""

from aws_cost_scout.engine.commitments import apply_commitments, family, normalized_units
from aws_cost_scout.engine.dedupe import ResourceResult
from aws_cost_scout.pricing.static import StaticPrices
from tests.helpers import agg, finding, resource

PRICES = StaticPrices()


def test_normalized_units():
    assert normalized_units("db.t3.micro") == 0.5
    assert normalized_units("db.m6g.large") == 4
    assert normalized_units("db.m6g.large", multi_az=True) == 8
    assert normalized_units("db.r6g.4xlarge") == 32
    assert family("db.r6g.xlarge") == "r6g"


def _rr(rid, *, env="production", cls="db.m5.large", engine="mysql", multi_az=False, kept=(), coverage=1.0):
    res = resource(rid, config={"instance_class": cls, "engine": engine, "multi_az": multi_az},
                   tags={"Environment": env})
    return ResourceResult(resource=res, kept=list(kept)), {res.arn: {"CPUUtilization:Maximum": agg(coverage=coverage)}}


def _run(rrs_aggs, reserved=()):
    rrs = [x[0] for x in rrs_aggs]
    aggs = {k: v for _, a in rrs_aggs for k, v in a.items()}
    summary = apply_commitments(rrs, aggs, PRICES, {"reserved": list(reserved), "savings_plans": []},
                                {r.resource.arn: r.resource for r in rrs})
    return rrs, summary


def test_steady_prod_instance_gets_r12_at_the_db_sp_rate():
    (rr,), cm = _run([_rr("prod-a")])
    f = rr.kept[-1]
    od = PRICES.instance_monthly("db.m5.large", "mysql", False)
    assert f.rule_id == "R12" and f.component == "commitment"
    assert abs(f.savings_monthly - round(od * 0.20, 2)) < 0.01
    assert cm["findings"] == 1


def test_size_flexible_ri_covers_half_of_a_multi_az_instance():
    ri = {"instance_class": "db.m5.large", "engine": "mysql", "multi_az": False, "count": 1}
    (rr,), _ = _run([_rr("prod-a", multi_az=True)], reserved=[ri])
    assert rr.kept[-1].evidence["Covered by RIs"][0].startswith("50%")


def test_fully_covered_instance_gets_nothing():
    ri = {"instance_class": "db.m5.xlarge", "engine": "mysql", "multi_az": False, "count": 1}   # 8 units
    (rr,), cm = _run([_rr("prod-a", multi_az=True)], reserved=[ri])
    assert rr.kept == [] and cm["findings"] == 0


def test_no_commitment_for_dev_low_uptime_or_open_class_change():
    (a, b, c), cm = _run([_rr("dev-a", env="dev"), _rr("prod-b", coverage=0.5),
                          _rr("prod-c", kept=[finding("R8", 30)])])
    assert all(not any(f.component == "commitment" for f in r.kept) for r in (a, b, c))
    assert cm["skipped_for_open_changes"] == {"prod-c": "R8"}
