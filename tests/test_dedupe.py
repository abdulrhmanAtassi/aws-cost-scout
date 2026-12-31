"""engine/dedupe.py: delete beats everything, one change per cost component (doc section 12)."""

from aws_cost_scout.engine.dedupe import dedupe_resource, total_savings
from aws_cost_scout.models import InsufficientData
from tests.helpers import finding, resource

RES = resource()


def ids(fs):
    return sorted(f.rule_id for f in fs)


def test_delete_supersedes_everything():
    out = dedupe_resource(RES, [finding("R2", 100), finding("R1", 80), finding("R4", 30)])
    assert ids(out.kept) == ["R1"]
    assert ids(f for f, _ in out.alternatives) == ["R2", "R4"]
    assert out.savings_monthly == 80


def test_same_component_keeps_largest_saving():
    out = dedupe_resource(RES, [finding("R2", 50), finding("R8", 20), finding("R7", 90)])
    assert ids(out.kept) == ["R7"]
    assert out.savings_monthly == 90


def test_different_components_add_up():
    out = dedupe_resource(RES, [finding("R2", 50), finding("R4", 20)])
    assert ids(out.kept) == ["R2", "R4"]
    assert out.savings_monthly == 70


def test_aurora_backup_is_its_own_component():
    out = dedupe_resource(RES, [finding("A6", 196.64), finding("A7", 43.84)])
    assert ids(out.kept) == ["A6", "A7"]


def test_performance_and_insufficient_are_kept_apart():
    perf = finding("R3", None)
    nd = InsufficientData("R1", RES.arn, RES.id, "too new")
    out = dedupe_resource(RES, [perf, nd, finding("R5", 10)])
    assert out.performance == [perf]
    assert out.insufficient == [nd]
    assert out.savings_monthly == 10


def test_total_savings():
    a = dedupe_resource(RES, [finding("R2", 10.5)])
    b = dedupe_resource(RES, [finding("R4", 4.25)])
    assert total_savings([a, b]) == 14.75


def test_component_override_keeps_engine_upgrade_next_to_class_change():
    gen, es = finding("A8", 20), finding("A8", 584)
    es.component = "support"
    out = dedupe_resource(RES, [gen, es])
    assert out.savings_monthly == 604
