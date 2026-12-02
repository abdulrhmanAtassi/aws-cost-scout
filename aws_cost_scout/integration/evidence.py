"""
integration/evidence.py
-----------------------
Every contributor describes evidence differently:

* Atassi's canonical ``Finding.evidence`` is ``{signal: (observed, limit)}``
  and ``report.json_out.finding_dict`` destructures exactly those pairs.
* Yaman's ``RuleFinding.evidence`` is a free-form dict of measurements.
* Omar's OpenSearch findings put a few values in ``evidence`` and the rest in
  ``missing_data``.

Handing a free-form dict to ``finding_dict`` raises (it unpacks two values per
entry), so everything crossing into the canonical report goes through
:func:`normalize`, which always yields ``(observed, limit)`` pairs. A limit may
be ``None`` when the rule has no threshold (e.g. "no activity observed").
"""

from __future__ import annotations

from typing import Any

# Keys that name the measured value / the bound it was compared against.
_OBSERVED_KEYS = ("observed", "value", "actual", "current", "measured", "found")
_LIMIT_KEYS = ("limit", "threshold", "expected", "target", "bound", "cap", "maximum")

_MISSING = object()


def _first(mapping: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return _MISSING


def to_pair(value: Any) -> tuple[Any, Any]:
    """Return ``(observed, limit)`` for one evidence value."""
    if isinstance(value, tuple) and len(value) == 2:
        return value
    if isinstance(value, list):
        if len(value) == 2:
            return (value[0], value[1])
        if len(value) == 1:
            return (value[0], None)
        return (value, None)
    if isinstance(value, dict):
        observed = _first(value, _OBSERVED_KEYS)
        limit = _first(value, _LIMIT_KEYS)
        if observed is not _MISSING or limit is not _MISSING:
            return (None if observed is _MISSING else observed,
                    None if limit is _MISSING else limit)
        # A small measurement dict: keep it as the observation, no limit.
        return (value, None)
    return (value, None)


def normalize(evidence: dict | None) -> dict[str, tuple[Any, Any]]:
    """Convert any contributor's evidence dict into canonical pairs."""
    if not evidence:
        return {}
    return {str(signal): to_pair(value) for signal, value in evidence.items()}


def merge(*blocks: dict | None) -> dict[str, tuple[Any, Any]]:
    """Normalise and merge several evidence dicts (later blocks win)."""
    out: dict[str, tuple[Any, Any]] = {}
    for block in blocks:
        out.update(normalize(block))
    return out
