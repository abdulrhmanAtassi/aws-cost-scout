"""
pricing/engine_support.py
-------------------------
RDS / Aurora engine lifecycle: when standard support ends and RDS Extended
Support (paid, per vCPU-hour) starts, for R9 and A8.

Dates come from the AWS release calendars (checked 2 Dec 2026):
  - RDS for MySQL major versions        (docs: MySQL.Concepts.VersionMgmt)
  - RDS for PostgreSQL release calendar (docs: postgresql-release-calendar)
  - Aurora MySQL / Aurora PostgreSQL release calendars
Refresh this table when AWS publishes new dates; `describe-db-major-engine-versions`
returns the same dates (LifecycleSupportStartDate / EndDate) if we collect it later.

    status("mysql", "8.0.35")            -> SupportStatus(state="extended", year=1, ...)
    status("postgres", "14.12")          -> SupportStatus(state="upcoming", days_left=88, ...)

Set COST_SCOUT_TODAY=YYYY-MM-DD to evaluate as of another date (tests, demos).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date

# (engine, major) -> (end of standard support, start of year-3 pricing or None, end of Extended Support)
_PG = {
    "11": ("2024-02-29", "2026-04-01", "2027-03-31"),
    "12": ("2025-02-28", "2027-03-01", "2028-02-29"),
    "13": ("2026-02-28", "2028-03-01", "2029-02-28"),
    "14": ("2027-02-28", "2029-03-01", "2030-02-28"),
    "15": ("2028-02-29", "2030-03-01", "2031-02-28"),
    "16": ("2029-02-28", "2031-03-01", "2032-02-29"),
    "17": ("2030-02-28", "2032-03-01", "2033-02-28"),
    "18": ("2031-02-28", "2033-03-01", "2034-02-28"),
}
CALENDAR: dict[tuple[str, str], tuple[str, str | None, str]] = {
    ("mysql", "5.7"):        ("2024-02-29", "2026-03-01", "2029-06-30"),   # extended to June 2029, year-3 price
    ("mysql", "8.0"):        ("2026-07-31", "2028-08-01", "2029-07-31"),
    ("aurora-mysql", "2"):   ("2024-10-31", "2026-12-01", "2029-06-30"),   # Aurora MySQL 2 = MySQL 5.7
    ("aurora-mysql", "3"):   ("2028-04-30", None,         "2029-07-31"),   # Aurora MySQL 3 = MySQL 8.0
    **{("postgres", v): d for v, d in _PG.items()},
    **{("aurora-postgresql", v): d for v, d in _PG.items()},              # Aurora PG matches RDS PG
}

UPGRADE_TO = {
    "mysql": "MySQL 8.4", "postgres": "PostgreSQL 17 or later",
    "aurora-mysql": "Aurora MySQL 3 (or the 8.4-compatible version)",
    "aurora-postgresql": "Aurora PostgreSQL 17 or later",
}

# us-east-1 list prices per vCPU-hour (provisioned) — fallback when the Price List has none
STATIC_RATE = {"yr1-2": 0.100, "yr3": 0.200}

WARN_DAYS = 90          # doc R9: "in Extended Support or entering within 90 days"
DISABLED = "open-source-rds-extended-support-disabled"


@dataclass
class SupportStatus:
    engine: str
    major: str
    state: str                    # standard | upcoming | extended | ended | unknown
    end_standard: date | None = None
    year3_start: date | None = None
    end_extended: date | None = None
    days_left: int | None = None  # days until standard support ends (negative once in ES)

    @property
    def year(self) -> int | None:
        """Extended Support pricing year (1-2 or 3), only when state == 'extended'."""
        if self.state != "extended":
            return None
        return 3 if self.year3_start and today() >= self.year3_start else 1

    @property
    def rate_key(self) -> str:
        return "yr3" if self.year == 3 else "yr1-2"


def today() -> date:
    v = os.environ.get("COST_SCOUT_TODAY")
    return date.fromisoformat(v) if v else date.today()


def major_version(engine: str, version: str) -> str | None:
    """'8.0.35' -> '8.0' (MySQL), '15.4' -> '15' (PG), '8.0.mysql_aurora.3.08.0' -> '3', '5.7.mysql_aurora.2.11.5' -> '2'."""
    if not engine or not version:
        return None
    if engine == "aurora-mysql":
        m = re.search(r"mysql_aurora\.(\d+)", version)
        if m:
            return m.group(1)
        return {"5.7": "2", "8.0": "3"}.get(".".join(version.split(".")[:2]))
    if engine == "mysql":
        return ".".join(version.split(".")[:2])
    if engine in ("postgres", "aurora-postgresql"):
        return version.split(".")[0]
    return None


def status(engine: str, version: str, on: date | None = None) -> SupportStatus:
    major = major_version(engine, version) or ""
    row = CALENDAR.get((engine, major))
    if row is None:
        return SupportStatus(engine, major, "unknown")
    end_std, y3, end_ext = (date.fromisoformat(x) if x else None for x in row)
    on = on or today()
    left = (end_std - on).days
    if on > end_ext:
        state = "ended"
    elif left < 0:
        state = "extended"
    elif left <= WARN_DAYS:
        state = "upcoming"
    else:
        state = "standard"
    return SupportStatus(engine, major, state, end_std, y3, end_ext, left)


def vcpu_from_class(cls: str) -> int | None:
    """Fallback vCPU count from the size name (micro..medium = 2, large = 2, Nxlarge = 4N)."""
    size = (cls or "").rsplit(".", 1)[-1]
    if size in ("micro", "small", "medium", "large"):
        return 2
    if size == "xlarge":
        return 4
    m = re.fullmatch(r"(\d+)xlarge", size)
    return 4 * int(m.group(1)) if m else None
