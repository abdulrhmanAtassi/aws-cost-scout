"""
snapshot.py
-----------
Save collected resources + metric series to one JSON file, and load it back.

The "series" section uses the same format as tests/mock_data/metric_series.json,
so a real snapshot can be copied there to drive mock mode and tests.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from aws_cost_scout.models import Resource, MetricSpec, MetricSeries


def _ts(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def save_snapshot(path: str | Path, resources: list[Resource], series: list[MetricSeries]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    data = {
        "created_at": _ts(datetime.now().astimezone()),
        "resources": [
            {**asdict(r), "created_at": _ts(r.created_at)} for r in resources
        ],
        "series": [
            {
                "arn": s.arn,
                "namespace": s.spec.namespace,
                "metric": s.spec.metric,
                "dimensions": [list(d) for d in s.spec.dimensions],
                "statistic": s.spec.statistic,
                "period_s": s.spec.period_s,
                "window_days": s.spec.window_days,
                "start": _ts(s.start),
                "end": _ts(s.end),
                "coverage": round(s.coverage, 4),
                "points": [[_ts(t), v] for t, v in s.points],
            }
            for s in series
        ],
    }
    path.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    return path


def load_snapshot(path: str | Path) -> tuple[list[Resource], list[MetricSeries]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))

    resources = []
    for r in data["resources"]:
        r = dict(r)
        r["created_at"] = datetime.fromisoformat(r["created_at"]) if r["created_at"] else None
        resources.append(Resource(**r))

    series = []
    for s in data["series"]:
        spec = MetricSpec(s["namespace"], s["metric"],
                          tuple(tuple(d) for d in s["dimensions"]),
                          s["statistic"], s["period_s"], s["window_days"])
        series.append(MetricSeries(
            arn=s["arn"], spec=spec,
            start=datetime.fromisoformat(s["start"]),
            end=datetime.fromisoformat(s["end"]),
            points=[(datetime.fromisoformat(t), v) for t, v in s["points"]],
        ))
    return resources, series