"""
pricing/class_specs.py
----------------------
Facts about RDS DB instance classes, used by the sizing rules (R2, R3, R8).

vCPU, memory, Graviton and current-generation come from the AWS Price List
(pricing/price_list.py), not from a hand-written table. Size ladders and
Graviton equivalents are derived from the classes the Price List offers for
the engine in the scanned region.

The only static data here is the burstable baseline CPU %, which AWS does not
publish in the Price List (doc R3: "must be a static table in the tool").

Every function takes `pl`, a PriceList. Pass the same object the rules get
as `prices`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Burstable baseline CPU % per vCPU (AWS burstable instance specs; doc R3).
_BURST_BASELINE = {
    "t2":  {"micro": 10, "small": 20, "medium": 20, "large": 30, "xlarge": 22.5, "2xlarge": 17},
    "t3":  {"micro": 10, "small": 20, "medium": 20, "large": 30, "xlarge": 40, "2xlarge": 40},
    "t4g": {"micro": 10, "small": 20, "medium": 20, "large": 30, "xlarge": 40, "2xlarge": 40},
}


# Maximum CPU credit balance per burstable class (24 h of earned credits;
# AWS burstable instance specs). Used by the R2/R3 credit guard.
_BURST_MAX_CREDITS = {
    "t2":  {"micro": 144, "small": 288, "medium": 576, "large": 864, "xlarge": 1296, "2xlarge": 1944},
    "t3":  {"micro": 288, "small": 576, "medium": 576, "large": 864, "xlarge": 2304, "2xlarge": 4608},
    "t4g": {"micro": 288, "small": 576, "medium": 576, "large": 864, "xlarge": 2304, "2xlarge": 4608},
}


@dataclass(frozen=True)
class ClassSpec:
    name: str              # "db.m5.large"
    family: str            # "m5"
    size: str              # "large"
    vcpu: int
    memory_gib: float
    graviton: bool
    burstable: bool
    previous_generation: bool
    network: str | None


def parse(cls: str) -> tuple[str, str] | None:
    """'db.m5.large' -> ('m5', 'large'); None if it isn't a DB instance class."""
    parts = (cls or "").split(".")
    if len(parts) != 3 or parts[0] != "db":
        return None
    return parts[1], parts[2]


def spec(cls: str, pl, engine: str | None = None) -> ClassSpec | None:
    """Hardware facts for a class from the Price List, or None if unknown."""
    p = parse(cls)
    hw = pl.hardware(cls, engine) if (p and pl is not None and hasattr(pl, "hardware")) else None
    if not hw:
        return None
    family, size = p
    return ClassSpec(name=cls, family=family, size=size,
                     vcpu=hw["vcpu"], memory_gib=hw["memory_gib"],
                     graviton=hw["graviton"], burstable=family.startswith("t"),
                     previous_generation=not hw["current_gen"], network=hw.get("network"))


def family_ladder(family: str, pl, engine: str | None = None) -> list[str]:
    """Classes of one family offered for the engine, smallest first (by vCPU, then memory)."""
    members = [c for c in pl.offered_classes(engine) if (parse(c) or ("", ""))[0] == family]
    specs = [s for s in (spec(c, pl) for c in members) if s is not None]
    return [s.name for s in sorted(specs, key=lambda s: (s.vcpu, s.memory_gib))]


def smaller(cls: str, pl, steps: int = 1, engine: str | None = None) -> str | None:
    """The class `steps` sizes smaller in the same family; None if there is none."""
    p = parse(cls)
    if p is None:
        return None
    ladder = family_ladder(p[0], pl, engine)
    if cls not in ladder:
        return None
    i = ladder.index(cls) - steps
    return ladder[i] if i >= 0 else None


def larger(cls: str, pl, steps: int = 1, engine: str | None = None) -> str | None:
    """The class `steps` sizes larger in the same family; None if there is none."""
    p = parse(cls)
    if p is None:
        return None
    ladder = family_ladder(p[0], pl, engine)
    if cls not in ladder:
        return None
    i = ladder.index(cls) + steps
    return ladder[i] if i < len(ladder) else None


def graviton_equivalents(cls: str, pl, engine: str | None = None) -> list[str]:
    """
    Same-size Graviton classes of the same kind (t / m / r), offered for the
    engine in this region, cheapest first. [] if already Graviton or none exist.
    """
    return _same_size(cls, pl, engine, want_graviton=True)


def current_gen_equivalents(cls: str, pl, engine: str | None = None) -> list[str]:
    """For a previous-generation class: same-size current-generation classes, cheapest first."""
    return _same_size(cls, pl, engine, want_graviton=None, want_current=True)


def burstable_baseline_pct(cls: str) -> float | None:
    """Baseline CPU % a db.t* class sustains without spending credits (R3)."""
    p = parse(cls)
    return _BURST_BASELINE.get(p[0], {}).get(p[1]) if p else None


def burstable_max_credits(cls: str) -> float | None:
    """Maximum CPU credit balance a db.t* class can hold."""
    p = parse(cls)
    return _BURST_MAX_CREDITS.get(p[0], {}).get(p[1]) if p else None


def kind_and_generation(family: str) -> tuple[str, int] | None:
    """'m5' -> ('m', 5), 't4g' -> ('t', 4), 'r6gd' -> ('r', 6), 'x2iedn' -> ('x', 2)."""
    m = re.match(r"([a-z]+)(\d+)", family or "")
    return (m.group(1), int(m.group(2))) if m else None


def newer_equivalents(cls: str, pl, engine: str | None = None) -> list[str]:
    """
    Same kind (t / m / r…), same size, NEWER generation number, offered for the
    engine in this region; cheapest first. Used by R8 and as R2 targets.
    Generation numbers are used instead of the Price List's currentGeneration
    flag, because AWS still labels families like m4 / r4 as current.
    """
    cur = spec(cls, pl, engine)
    kg = kind_and_generation(cur.family) if cur else None
    if kg is None:
        return []
    kind, gen = kg
    out = []
    for c in pl.offered_classes(engine):
        p = parse(c)
        if p is None or p[1] != cur.size:
            continue
        ckg = kind_and_generation(p[0])
        if ckg and ckg[0] == kind and ckg[1] > gen:
            out.append(c)

    def price(c):
        h = pl.instance_hourly(c, engine, False) if engine else None
        return h if h is not None else float("inf")
    return sorted(out, key=price)


def is_previous_generation(cls: str, pl, engine: str | None = None) -> bool:
    s = spec(cls, pl, engine)
    return bool(s and s.previous_generation)


# ----------------------------------------------------------------------

def _same_size(cls, pl, engine, want_graviton, want_current=True) -> list[str]:
    cur = spec(cls, pl, engine)
    if cur is None or (want_graviton and cur.graviton):
        return []
    kind = cur.family[0]                      # "m" for m5, "r" for r6i, "t" for t3
    out = []
    for c in pl.offered_classes(engine):
        p = parse(c)
        if p is None or c == cls or p[1] != cur.size or p[0][0] != kind:
            continue
        s = spec(c, pl)
        if s is None or (want_current and s.previous_generation):
            continue
        if want_graviton is not None and s.graviton != want_graviton:
            continue
        out.append(c)

    def price(c):
        h = pl.instance_hourly(c, engine, False) if engine else None
        return h if h is not None else float("inf")
    return sorted(out, key=price)
