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

DELETE_RULES = {"R1", "R6", "R10", "A1", "A3"}
COMPONENT = {
    "R2": "instance", "R3": "instance", "R7": "instance", "R8": "instance",
    "R4": "storage", "R5": "storage",
    "A2": "instance", "A4": "instance", "A5": "storage",
    "A6": "instance", "A7": "backup", "A8": "instance",
    "R9": "support", "R11": "backup", "R12": "commitment",                       # engine upgrade: separate from class/storage changes
}


@dataclass
class ResourceResult:
    resource: Resource
    kept: list[Finding] = field(default_factory=list)                     # counted
    alternatives: list[tuple[Finding, str]] = field(default_factory=list) # (finding, why not counted)
    performance: list[Finding] = field(default_factory=list)              # no saving, always shown
    reviews: list[Finding] = field(default_factory=list)                  # review prompts (OpenSearch)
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
            # Review-only prompts (OpenSearch O1-O8) are not performance fixes:
            # they never carry a saving and must not be counted or relabelled.
            if getattr(r, "review_only", False):
                out.reviews.append(r)
            else:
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


def total_savings(results: list[ResourceResult]) -> float:
    return round(sum(r.savings_monthly for r in results), 2)


def _verb(f: Finding) -> str:
    return "stops or deletes" if f.rule_id == "R1" else "deletes"
