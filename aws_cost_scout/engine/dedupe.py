"""
engine/dedupe.py
----------------
One honest answer per resource (Data Foundations doc, section 12):

  1. A delete-type finding (R1, R6, R10) wins: everything else on that
     resource becomes an alternative, because deleting it makes resizing moot.
  2. Otherwise keep ONE change per cost component:
       instance cost : R2, R3, R7, R8   (class / deployment changes)
       storage cost  : R4, R5
     The largest saving in each component is kept; the others are listed
     as alternatives. An instance change and a storage change can both be kept.
  3. Findings with no saving (e.g. R3 "out of CPU credits") are kept as
     performance findings and never counted.
  4. Commitments (R12) would come last; not implemented yet.

Only kept findings count toward the total. When two instance-cost findings
could be combined (e.g. drop Multi-AZ AND change class), the extra saving of
doing both is not added: the total stays conservative.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from aws_cost_scout.models import Resource, Finding, InsufficientData

DELETE_RULES = {"R1", "R6", "R10", "A1", "A3",
                "D1", "D2", "D7", "C1", "C3",                                   # DynamoDB / DocumentDB
                "O1"}                                                           # OpenSearch idle domain
COMPONENT = {
    "R2": "instance", "R3": "instance", "R7": "instance", "R8": "instance",
    "R4": "storage", "R5": "storage",
    "A2": "instance", "A4": "instance", "A5": "storage",
    "A6": "instance", "A7": "backup", "A8": "instance",
    "R9": "support", "R11": "backup", "R12": "commitment",                       # engine upgrade: separate from class/storage changes
    # DynamoDB: D3/D4/D6 all change the same capacity bill; D5 is the table class (storage + throughput rates)
    "D3": "capacity", "D4": "capacity", "D6": "capacity", "D5": "table_class", "D8": "backup", "D9": "commitment",
    # DocumentDB
    "C2": "instance", "C6": "instance", "C4": "storage", "C5": "backup",
    # OpenSearch: O5 (gp2 -> storage, generation -> instance) and O7 set their component on the finding
    "O2": "instance", "O3": "storage", "O4": "master", "O6": "tiering", "O8": "commitment",
}

# Parent -> child folding (DynamoDB / DocumentDB): these resources live inside a parent resource
CHILD_TYPES = {"gsi", "replica", "instance"}


@dataclass
class ResourceResult:
    resource: Resource
    kept: list[Finding] = field(default_factory=list)                     # counted
    alternatives: list[tuple[Finding, str]] = field(default_factory=list) # (finding, why not counted)
    performance: list[Finding] = field(default_factory=list)              # no saving, always shown
    insufficient: list[InsufficientData] = field(default_factory=list)

    @property
    def savings_monthly(self) -> float:
        return round(sum(f.savings_monthly or 0 for f in self.kept), 2)


def dedupe_resource(res: Resource, results: list) -> ResourceResult:
    out = ResourceResult(resource=res)
    findings = []
    for r in results:
        if isinstance(r, InsufficientData):
            out.insufficient.append(r)
        elif r.savings_monthly is None:
            out.performance.append(r)
        else:
            findings.append(r)
    if not findings:
        return out

    # 1. delete beats everything
    deletes = [f for f in findings if f.rule_id in DELETE_RULES]
    if deletes:
        top = max(deletes, key=lambda f: f.savings_monthly)
        out.kept.append(top)
        for f in findings:
            if f is not top:
                out.alternatives.append((f, f"superseded by {top.rule_id} ({_verb(top)} the resource)"))
        return out

    # 2. one change per cost component, largest saving wins
    by_comp: dict[str, list[Finding]] = {}
    for f in findings:
        by_comp.setdefault(f.component or COMPONENT.get(f.rule_id, f.rule_id), []).append(f)
    for comp, group in by_comp.items():
        top = max(group, key=lambda f: f.savings_monthly)
        out.kept.append(top)
        for f in group:
            if f is not top:
                out.alternatives.append((f, f"same {comp} cost as {top.rule_id}: savings are not additive"))
    return out


def dedupe_all(resources: list[Resource], results_by_arn: dict[str, list]) -> list[ResourceResult]:
    return [dedupe_resource(r, results_by_arn.get(r.arn, [])) for r in resources]


def fold_children(results: list[ResourceResult]) -> list[ResourceResult]:
    """
    Cross-resource step for services whose rules see a resource family (doc 12, one answer per resource):
      - a kept delete on the parent (D1 table, C1 cluster) supersedes every kept finding on its
        GSIs, replicas or instances: they go away with it;
      - a kept capacity-mode change on a table (D4, priced with its GSIs) supersedes capacity
        findings (D3 / D6) on its GSIs.
    Works in place and returns the list.
    """
    by_arn = {rr.resource.arn: rr for rr in results}
    for rr in results:
        res = rr.resource
        parent = by_arn.get(res.parent_arn) if res.parent_arn and res.resource_type in CHILD_TYPES else None
        if parent is None or not rr.kept:
            continue
        delete = next((f for f in parent.kept if f.rule_id in DELETE_RULES), None)
        mode = next((f for f in parent.kept if f.rule_id == "D4"), None)
        keep = []
        for f in rr.kept:
            comp = f.component or COMPONENT.get(f.rule_id, f.rule_id)
            if delete:
                rr.alternatives.append((f, f"superseded by {delete.rule_id} on {parent.resource.id} "
                                           f"({_verb(delete)} the parent resource)"))
            elif mode and comp == "capacity":
                rr.alternatives.append((f, f"superseded by D4 on {parent.resource.id} (capacity mode change "
                                           "covers the table and its GSIs)"))
            else:
                keep.append(f)
        rr.kept = keep
    return results


def total_savings(results: list[ResourceResult]) -> float:
    return round(sum(r.savings_monthly for r in results), 2)


def _verb(f: Finding) -> str:
    return "stops or deletes" if f.rule_id in ("R1", "C1") else "deletes"
