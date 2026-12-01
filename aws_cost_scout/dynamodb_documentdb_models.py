"""
dynamodb_documentdb_models.py
-----------------------------
Shared data models for the DynamoDB / DocumentDB modules.

1. Re-exports ``Resource``, ``MetricSpec``, ``MetricSeries`` from the project's
   ``aws_cost_scout/models.py``.

   ``models.py`` currently has ``from __future__ import annotations`` *after*
   other imports, which Python rejects with a SyntaxError — so neither it nor
   ``collectors/base.py`` (which imports it) can be imported as-is.  Without
   editing that file, ``_load_project_models()`` loads it in memory with the
   future import moved to the top and registers it as ``aws_cost_scout.models``,
   so ``collectors/base.py`` imports normally afterwards.  The file on disk is
   never changed.  Once its owner moves that line to the top of ``models.py``,
   the normal import succeeds and this fallback is never used.

   Every DynamoDB/DocumentDB module imports models through this file, and this
   file must be imported before ``collectors/base.py``.

2. Defines ``ServiceScan`` — the bundle one service collector hands to its analyzer.
"""

from __future__ import annotations

import importlib
import sys
import types
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

_FUTURE = "from __future__ import annotations"


def _load_project_models() -> types.ModuleType:
    try:
        return importlib.import_module("aws_cost_scout.models")
    except SyntaxError as exc:
        if "__future__" not in str(exc):
            raise
        path = Path(__file__).resolve().with_name("models.py")
        source = path.read_text(encoding="utf-8")
        patched = _FUTURE + "\n" + source.replace(_FUTURE, "", 1)
        module = types.ModuleType("aws_cost_scout.models")
        module.__file__ = str(path)
        sys.modules["aws_cost_scout.models"] = module     # dataclasses need the module registered
        exec(compile(patched, str(path), "exec"), module.__dict__)
        return module


_models = _load_project_models()
Resource = _models.Resource
MetricSpec = _models.MetricSpec
MetricSeries = _models.MetricSeries


@dataclass
class ServiceScan:
    """
    Everything one service collector gathered in one Region, handed to its analyzer:
    inventory, CloudWatch series ({arn: {"Metric|Stat|Period": MetricSeries}}),
    the price book and account-level extras (e.g. Cost Explorer recommendations).
    """
    service: str                       # "dynamodb" | "docdb"
    region: str
    account_id: str
    collected_at: datetime
    window_end: datetime
    resources: List[Any]               # list[Resource]
    series: Dict[str, Dict[str, Any]]  # {arn: {key: MetricSeries}}
    pricing: Any
    extras: dict = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    def get(self, res: Union[Any, str], metric: str, statistic: str,
            period_s: int = 300) -> Optional[Any]:
        arn = res if isinstance(res, str) else res.arn
        return self.series.get(arn, {}).get(f"{metric}|{statistic}|{period_s}")

    def of_type(self, resource_type: str) -> list:
        return [r for r in self.resources if r.resource_type == resource_type]

    def children(self, parent_arn: str, resource_type: Optional[str] = None) -> list:
        return [r for r in self.resources if r.parent_arn == parent_arn
                and (resource_type is None or r.resource_type == resource_type)]

    def by_arn(self, arn: str) -> Optional[Any]:
        return next((r for r in self.resources if r.arn == arn), None)


__all__ = ["Resource", "MetricSpec", "MetricSeries", "ServiceScan"]
