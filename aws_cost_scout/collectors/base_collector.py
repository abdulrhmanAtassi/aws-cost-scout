"""
collectors/base_collector.py
-----------------------------
Abstract base class that every collector must inherit from.

Responsibilities
----------------
- Enforce a common `collect()` interface via ABC.
- Provide `use_mock` mode so collectors can run without real AWS credentials
  (handy for local development, CI, and unit tests).
- Centralise mock-data loading so subclasses never have to know where the
  JSON fixtures live on disk.
"""

import json
from abc import ABC, abstractmethod
from pathlib import Path

from rich.console import Console

console = Console(stderr=True)

# Path to the shared mock-data directory, resolved relative to this file so it
# works regardless of the current working directory.
#   aws_cost_scout/collectors/base_collector.py
#   └─ parents[0] → aws_cost_scout/collectors/
#   └─ parents[1] → aws_cost_scout/
#   └─ parents[2] → project root
#   └─ project root / tests / mock_data
_MOCK_DATA_DIR: Path = Path(__file__).resolve().parents[2] / "tests" / "mock_data"


class BaseCollector(ABC):
    """
    Abstract base for all AWS resource collectors.

    Parameters
    ----------
    session : boto3.Session | None
        An authenticated boto3 Session.  May be None when ``use_mock=True``.
    use_mock : bool
        When *True* the collector reads from local JSON fixtures instead of
        calling the AWS APIs.  No credentials are required in this mode.
    """

    def __init__(self, session=None, use_mock: bool = False) -> None:
        self.session = session
        self.use_mock = use_mock

        if use_mock:
            console.print(
                "[dim][mock][/dim] Running in mock mode — no AWS calls will be made."
            )

    # ------------------------------------------------------------------
    # Abstract interface — every subclass must implement this
    # ------------------------------------------------------------------

    @abstractmethod
    def collect(self) -> dict:
        """
        Collect resource data and return a normalised dictionary.

        In mock mode this must return data sourced from ``_load_mock()``.
        In live mode this must call the appropriate boto3 APIs.

        Returns
        -------
        dict
            Normalised resource data.  The exact schema is defined by each
            concrete subclass.
        """

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    def _load_mock(self, filename: str) -> dict:
        """
        Load a JSON fixture from the mock-data directory.

        Parameters
        ----------
        filename : str
            Filename inside ``tests/mock_data/`` (e.g. ``"rds_instances.json"``).

        Returns
        -------
        dict
            Parsed JSON content.

        Raises
        ------
        FileNotFoundError
            If the fixture file does not exist.
        """
        path = _MOCK_DATA_DIR / filename

        if not path.exists():
            raise FileNotFoundError(
                f"Mock data file not found: {path}\n"
                "Make sure 'tests/mock_data/' contains the required fixtures."
            )

        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def _require_session(self) -> None:
        """Assert that a boto3 session is available (for live-mode guards)."""
        if self.session is None:
            raise RuntimeError(
                f"{self.__class__.__name__} requires a boto3 Session when "
                "use_mock=False.  Pass a session via get_session() from "
                "aws_cost_scout.utils.aws_auth."
            )
