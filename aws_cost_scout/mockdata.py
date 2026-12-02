"""
aws_cost_scout/mockdata.py
--------------------------
Locate the offline mock fixtures used by ``--mock``.

Mock mode is a development/CI feature and its fixtures are large (the generated
``metric_series.json`` is ~98 MB), so they are deliberately **not** shipped in
the wheel. Resolution order:

1. ``$COST_SCOUT_MOCK_DIR``                explicit override (packaged installs)
2. ``aws_cost_scout/data/mock``            small fixtures, if a deployment ships them
3. ``<checkout>/tests/mock_data``          the repository layout used by tests

Keeping this in one place means collectors, metrics and pricing no longer
hard-code ``Path(__file__).parents[2] / "tests" / "mock_data"``, which pointed
outside the installed package.
"""

from __future__ import annotations

import os
from pathlib import Path

#: Set this to a directory holding the fixture files to run ``--mock`` from an
#: installed wheel (or from a CI image that mounts the fixtures elsewhere).
ENV_VAR = "COST_SCOUT_MOCK_DIR"

_PACKAGE_DATA = Path(__file__).resolve().parent / "data" / "mock"
_CHECKOUT_DATA = Path(__file__).resolve().parents[1] / "tests" / "mock_data"


def candidates() -> list[Path]:
    """Every directory that may hold mock fixtures, in priority order."""
    dirs: list[Path] = []
    override = os.environ.get(ENV_VAR)
    if override:
        dirs.append(Path(override).expanduser())
    dirs.extend([_PACKAGE_DATA, _CHECKOUT_DATA])
    return dirs


def mock_dir() -> Path:
    """The first candidate directory that exists, else the checkout default."""
    for directory in candidates():
        if directory.is_dir():
            return directory
    return _CHECKOUT_DATA


def mock_file(name: str) -> Path:
    """Path of one fixture; may not exist (callers decide whether that is fatal)."""
    for directory in candidates():
        path = directory / name
        if path.exists():
            return path
    return mock_dir() / name


def require(name: str) -> Path:
    """Path of one fixture that must exist, with an actionable error if missing."""
    path = mock_file(name)
    if path.exists():
        return path
    searched = "\n  ".join(str(d) for d in candidates())
    raise FileNotFoundError(
        f"Mock fixture '{name}' not found. Searched:\n  {searched}\n"
        f"Run the tests from a repository checkout, point {ENV_VAR} at a directory "
        f"containing the fixtures, or regenerate them with "
        f"`python scripts/make_mock_metrics.py`."
    )


__all__ = ["ENV_VAR", "candidates", "mock_dir", "mock_file", "require"]
