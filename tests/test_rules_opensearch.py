"""rules/opensearch.py: O1–O7 with hand-built domains and collections, the O8 Reserved Instances step and
the pricing helpers."""

import pytest

from aws_cost_scout.collectors.opensearch import OpenSearchCollector
from aws_cost_scout.engine.commitments_opensearch import o8_reserved_instances
from aws_cost_scout.engine.dedupe import ResourceResult
from aws_cost_scout.models import InsufficientData
from aws_cost_scout.pricing.opensearch_prices import (
    OpenSearchPrices, engine_supports_graviton, graviton_equivalent, heap_gib, next_smaller,
)
from aws_cost_scout.rules import opensearch as o
from tests.helpers import NOW, finding
from tests.helpers_dynamodb_documentdb import ACCOUNT, DAY, GiB, agg_of, ctx_for

from datetime import timedelta

P = OpenSearchPrices()
H = 730
_c = OpenSearchCollector(use_mock=True)


def dom(name="d", itype="r6g.large.search", count=2, *, version="OpenSearch_2.11", volume=("gp3", 100),
        masters=None, azs=1, warm=False, tags=None, age_days=365):
    cc = {"InstanceType": itype, "InstanceCount": count, "DedicatedMasterEnabled": bool(masters),
          "ZoneAwarenessEnabled": azs > 1, "WarmEnabled": warm}
    if azs > 1:
        cc["ZoneAwarenessConfig"] = {"AvailabilityZoneCount": azs}
    if masters:
        cc["DedicatedMasterType"], cc["DedicatedMasterCount"] = masters
    if warm:
        cc["WarmType"], cc["WarmCount"] = "ultrawarm1.medium.search", 2
    raw = {"DomainName": name, "ARN": f"arn:aws:es:us-east-1:{ACCOUNT}:domain/{name}", "Created": True,
           "EngineVersion": version, "ClusterConfig": cc,
           "EBSOptions": {"EBSEnabled": True, "VolumeType": volume[0], "VolumeSize": volume[1]},
           "_CreatedAt": NOW - timedelta(days=age_days)}
    return _c._domain_to_resource(raw, tags or {})


def busy(used_gib, size_gib, n, cpu=20, jvm=30, searches=100, days=30):
    return {o.SEARCH: (searches, days, 300), o.INDEX: (50, days, 300), o.CPU: (cpu, days, 300),
            o.JVM: (jvm, days, 300), o.USED: (used_gib * 1024, days, 300),
            o.FREE: ((size_gib - used_gib / n) * 1024, days, 300)}


def run(rule, res, ctx):
    return rule(res, agg_of(ctx, res), P, ctx)


# ---------------------------------------------------------------- pricing helpers

def test_pricing_helpers():
    assert next_smaller("r5.2xlarge.search") == "r5.xlarge.search"
    assert next_smaller("m5.large.search") is None
    assert graviton_equivalent("r5.xlarge.search") == "r6g.xlarge.search"
    assert graviton_equivalent("r6g.large.search") is None
    assert heap_gib("r6g.4xlarge.search") == 32 and heap_gib("r6g.large.search") == 8
    assert engine_supports_graviton("OpenSearch_1.3") and engine_supports_graviton("Elasticsearch_7.10")
    assert not engine_supports_graviton("Elasticsearch_7.4")


# ---------------------------------------------------------------- O1

def test_o1_idle_domain_is_a_delete():
    d = dom("idle", "r5.large.search", 2, volume=("gp2", 50))
    ctx = ctx_for([d], {d.arn: {o.SEARCH: 0, o.INDEX: 0, o.CPU: 3, o.USED: 2 * 1024}})
    f = run(o.o1_idle_domain, d, ctx)
    assert f.rule_id == "O1" and f.confidence == "HIGH" and f.severity == "HIGH"
    expected = 2 * P.instance("r5.large.search") * H + 2 * 50 * P.ebs("gp2") - 2 * P.s3_snapshot_gb_month
    assert f.savings_monthly == pytest.approx(expected, abs=0.02)


def test_o1_one_search_means_not_idle():
    d = dom()
    ctx = ctx_for([d], {d.arn: {o.SEARCH: [0] * (DAY - 1) + [5], o.INDEX: 0, o.CPU: 3}})
    assert run(o.o1_idle_domain, d, ctx) is None


def test_o1_new_domain_is_not_evaluated():
    d = dom(age_days=5)
    ctx = ctx_for([d], {d.arn: {o.SEARCH: (0, 5, 300), o.INDEX: (0, 5, 300)}})
    assert isinstance(run(o.o1_idle_domain, d, ctx), InsufficientData)


# ---------------------------------------------------------------- O2

def search_prod():
    return dom("search", "r5.2xlarge.search", 4, volume=("gp3", 500), azs=2, tags={"env": "prod"})


def test_o2_picks_the_cheapest_candidate_that_fits():
    d = search_prod()
    ctx = ctx_for([d], {d.arn: busy(400, 500, 4, cpu=20, jvm=30)})
    f = run(o.o2_overprovisioned, d, ctx)
    assert f.rule_id == "O2" and "2 x r6g.2xlarge.search" in f.evidence["Candidate"][0]
    cur = 4 * P.instance("r5.2xlarge.search") * H + 4 * 500 * P.ebs("gp3")
    new = 2 * P.instance("r6g.2xlarge.search") * H + 2 * 500 * P.ebs("gp3")
    assert f.savings_monthly == pytest.approx(cur - new, abs=0.02)


@pytest.mark.parametrize("extra", [{o.S_REJ: [0] * (DAY - 1) + [3]}, {o.JVM: [30] * (DAY - 1) + [96]}])
def test_o2_aws_alarm_guards_suppress(extra):
    d = search_prod()
    ctx = ctx_for([d], {d.arn: {**busy(400, 500, 4), **extra}})
    assert run(o.o2_overprovisioned, d, ctx) is None


def test_o2_needs_low_cpu():
    d = search_prod()
    ctx = ctx_for([d], {d.arn: busy(400, 500, 4, cpu=55)})
    assert run(o.o2_overprovisioned, d, ctx) is None


# ---------------------------------------------------------------- O3

def test_o3_shrinks_volumes_and_keeps_headroom():
    d = search_prod()
    ctx = ctx_for([d], {d.arn: busy(400, 500, 4)})
    f = run(o.o3_overallocated_ebs, d, ctx)
    assert f.rule_id == "O3" and "500 GiB -> 140 GiB" in f.evidence["Volume per node"][0]
    assert f.savings_monthly == pytest.approx(4 * 360 * P.ebs("gp3"), abs=0.02)


def test_o3_not_when_mostly_used():
    d = search_prod()
    ctx = ctx_for([d], {d.arn: busy(1200, 500, 4)})
    assert run(o.o3_overallocated_ebs, d, ctx) is None


# ---------------------------------------------------------------- O4

def test_o4_removes_masters_on_small_dev_domain():
    d = dom("stg", "m5.large.search", 2, masters=("m5.large.search", 3), tags={"env": "staging"})
    f = run(o.o4_dedicated_masters, d, ctx_for([d], {}))
    assert f.title.startswith("Dedicated masters on a small")
    assert f.savings_monthly == pytest.approx(3 * P.instance("m5.large.search") * H, abs=0.02)


def test_o4_downsizes_quiet_masters_but_not_below_the_sizing_floor():
    big = dom("p", "r6g.xlarge.search", 4, masters=("m6g.xlarge.search", 3), tags={"env": "prod"})
    small = dom("q", "r6g.xlarge.search", 4, masters=("m6g.large.search", 3), tags={"env": "prod"})
    data = lambda r: {r.arn: {o.M_CPU: 5, o.M_JVM: 20}}
    f = run(o.o4_dedicated_masters, big, ctx_for([big], data(big)))
    assert f.savings_monthly == pytest.approx(3 * (0.256 - 0.128) * H, abs=0.02)
    assert run(o.o4_dedicated_masters, small, ctx_for([small], data(small))) is None


# ---------------------------------------------------------------- O5

def test_o5_gp2_to_gp3_nets_out_extra_iops():
    d = dom("g", "m5.large.search", 2, volume=("gp2", 100))
    low = ctx_for([d], {d.arn: {"ReadIOPS:Maximum": 400, "WriteIOPS:Maximum": 300}})
    high = ctx_for([d], {d.arn: {"ReadIOPS:Maximum": 2000, "WriteIOPS:Maximum": 1500}})
    assert run(o.o5_gp2_volumes, d, low).savings_monthly == pytest.approx(2 * 100 * (0.135 - 0.122), abs=0.01)
    assert run(o.o5_gp2_volumes, d, high) is None          # extra gp3 IOPS cost more than the GB saving


def test_o5_generation_needs_a_supported_engine():
    new = dom("n", "m5.large.search", 2, version="Elasticsearch_7.10")
    old = dom("x", "m5.large.search", 2, version="Elasticsearch_7.4")
    f = run(o.o5_previous_generation, new, ctx_for([new], {}))
    assert f.component == "instance" and f.savings_monthly == pytest.approx(2 * (0.142 - 0.128) * H, abs=0.02)
    assert run(o.o5_previous_generation, old, ctx_for([old], {})) is None


# ---------------------------------------------------------------- O6

def growing(start_gib, per_day, days=30):
    return [(start_gib + per_day * i / DAY) * 1024 for i in range(days * DAY)]


def test_o6_growing_log_domain_without_warm_tier():
    d = dom("app-logs", "r6g.2xlarge.search", 6, volume=("gp3", 2000), masters=("m6g.large.search", 3),
            tags={"env": "prod"})
    ctx = ctx_for([d], {d.arn: {o.USED: growing(8100, 20)}})
    f = run(o.o6_hot_tiering, d, ctx)
    assert f.rule_id == "O6" and f.confidence == "LOW" and f.savings_monthly > 0
    other = dom("catalog", "r6g.2xlarge.search", 6, volume=("gp3", 2000))
    assert run(o.o6_hot_tiering, other, ctx_for([other], {other.arn: {o.USED: growing(8100, 20)}})) is None


# ---------------------------------------------------------------- O7

def collections(standby_dev=True, settings=None):
    raw = [{"id": "a1", "name": "poc", "type": "VECTORSEARCH", "status": "ACTIVE",
            "arn": f"arn:aws:aoss:us-east-1:{ACCOUNT}:collection/a1",
            "standbyReplicas": "ENABLED" if standby_dev else "DISABLED", "tags": [{"key": "env", "value": "dev"}],
            "createdDate": (NOW - timedelta(days=200)).timestamp() * 1000},
           {"id": "b2", "name": "shop", "type": "SEARCH", "status": "ACTIVE",
            "arn": f"arn:aws:aoss:us-east-1:{ACCOUNT}:collection/b2",
            "standbyReplicas": "ENABLED", "tags": [{"key": "env", "value": "prod"}],
            "createdDate": (NOW - timedelta(days=200)).timestamp() * 1000}]
    cols = [_c._collection_to_resource(x) for x in raw]
    return cols, _c._ocu_resource(cols, settings or {})


office = lambda on, off: [on if 9 <= (i * 5) // 60 < 17 else off for i in range(DAY)]


def test_o7_unused_collection_counts_its_storage():
    (poc, shop), ocu = collections()
    ctx = ctx_for([poc, shop, ocu], {poc.arn: {o.C_SEARCH: 0, o.C_INGEST: 0, o.C_STORAGE: 12 * GiB},
                                    shop.arn: {o.C_SEARCH: office(100, 0), o.C_INGEST: office(10, 0)}})
    f = run(o.o7_unused_collection, poc, ctx)
    assert f.component == "collection" and f.savings_monthly == pytest.approx(12 * 0.024, abs=0.01)
    assert run(o.o7_unused_collection, shop, ctx) is None


def test_o7_ocu_floor_lowered_to_the_default():
    (poc, shop), ocu = collections(settings={"capacityLimits": {"minIndexingCapacityInOCU": 2,
                                                                "minSearchCapacityInOCU": 2}})
    ctx = ctx_for([poc, shop, ocu], {
        poc.arn: {o.C_SEARCH: office(5, 0), o.C_INGEST: 0},
        shop.arn: {o.C_SEARCH: office(100, 0), o.C_INGEST: office(10, 0)},
        ocu.arn: {o.IDX_OCU: office(3, 2), o.SRCH_OCU: office(4, 2)}})
    f = run(o.o7_ocu_floor, ocu, ctx)
    assert f.component == "capacity" and f.evidence["New floor"][0] == "2 OCU"
    assert f.savings_monthly == pytest.approx(2 * (16 / 24) * H * P.ocu_hour, abs=0.05)


# ---------------------------------------------------------------- O8

def test_o8_reserves_uncovered_nodes_and_waits_for_open_changes():
    steady = dom("orders", "r6g.xlarge.search", 3, tags={"env": "prod"})
    resizing = dom("search", "r5.2xlarge.search", 4, tags={"env": "prod"})
    ctx = ctx_for([steady, resizing], {steady.arn: {o.CPU: 50}, resizing.arn: {o.CPU: 20}})
    results = [ResourceResult(resource=steady), ResourceResult(resource=resizing)]
    results[1].kept.append(finding("O2", 100.0, arn=resizing.arn, rid=resizing.id))
    reserved = [{"id": "ri", "instance_type": "r6g.xlarge.search", "count": 1, "payment": "NO_UPFRONT"}]
    summary = o8_reserved_instances(results, ctx["aggs"], P, reserved)
    f = next(x for x in results[0].kept if x.rule_id == "O8")
    assert f.savings_monthly == pytest.approx(2 * P.instance("r6g.xlarge.search") * H * P.ri_discount, abs=0.02)
    assert summary["skipped_for_open_changes"] == {"search": "O2"} and summary["reserved_unused"] == {}
