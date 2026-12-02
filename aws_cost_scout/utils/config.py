"""
utils/config.py
---------------
Centralised configuration loader for AWS Cost Scout.

All environment variables are read once at import time via python-dotenv
and exposed through the singleton `Config` class.  Call `Config.validate()`
early in the CLI entry-point to catch missing required variables before any
AWS or AI calls are made.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env from the project root (two levels up from this file).
# This is a no-op if the file does not exist, so the tool still works
# when variables are set directly in the shell environment.
_env_path = Path(__file__).resolve().parents[2] / ".env"
load_dotenv(dotenv_path=_env_path, override=False)


class Config:
    """
    Single source of truth for all runtime configuration.

    Attributes are populated from environment variables with sensible defaults.
    Call `Config.validate()` to assert that required variables are present
    before performing any AWS or AI operations.
    """

    # ------------------------------------------------------------------
    # AWS
    # ------------------------------------------------------------------
    AWS_PROFILE: str = os.getenv("AWS_PROFILE", "default")
    AWS_REGION: str = os.getenv("AWS_REGION", "us-east-1")
    AWS_ACCESS_KEY_ID: str | None = os.getenv("AWS_ACCESS_KEY_ID")
    AWS_SECRET_ACCESS_KEY: str | None = os.getenv("AWS_SECRET_ACCESS_KEY")
    AWS_SESSION_TOKEN: str | None = os.getenv("AWS_SESSION_TOKEN")

    # ------------------------------------------------------------------
    # AI / LLM
    # ------------------------------------------------------------------
    OPENAI_API_KEY: str | None = os.getenv("OPENAI_API_KEY")
    OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4o")

    BEDROCK_REGION: str = os.getenv("BEDROCK_REGION", "us-east-1")
    BEDROCK_MODEL_ID: str = os.getenv(
        "BEDROCK_MODEL_ID",
        "anthropic.claude-3-sonnet-20240229-v1:0",
    )

    # ------------------------------------------------------------------
    # Application
    # ------------------------------------------------------------------
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()
    OUTPUT_DIR: Path = Path(os.getenv("OUTPUT_DIR", "./reports"))
    COST_HISTORY_DAYS: int = int(os.getenv("COST_HISTORY_DAYS", "30"))

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    @classmethod
    def validate(cls, require_ai: bool = False) -> None:
        """
        Validate that all required configuration is present.

        Args:
            require_ai: When True, also assert that an AI provider key
                        (OPENAI_API_KEY) is configured.

        Raises:
            EnvironmentError: If any required variable is missing.
        """
        missing: list[str] = []

        # AWS region is always required; credentials can come from the
        # instance role / SSO so we do not hard-require explicit key vars.
        if not cls.AWS_REGION:
            missing.append("AWS_REGION")

        if require_ai and not cls.OPENAI_API_KEY:
            missing.append("OPENAI_API_KEY")

        if missing:
            raise EnvironmentError(
                f"Missing required environment variable(s): {', '.join(missing)}. "
                "Copy .env.example to .env and fill in the values."
            )

    @classmethod
    def as_dict(cls) -> dict:
        """Return a redacted snapshot of the current configuration (safe to log)."""
        return {
            "AWS_PROFILE": cls.AWS_PROFILE,
            "AWS_REGION": cls.AWS_REGION,
            "OPENAI_MODEL": cls.OPENAI_MODEL,
            "BEDROCK_REGION": cls.BEDROCK_REGION,
            "BEDROCK_MODEL_ID": cls.BEDROCK_MODEL_ID,
            "LOG_LEVEL": cls.LOG_LEVEL,
            "OUTPUT_DIR": str(cls.OUTPUT_DIR),
            "COST_HISTORY_DAYS": cls.COST_HISTORY_DAYS,
            # Sensitive fields are redacted
            "OPENAI_API_KEY": "***" if cls.OPENAI_API_KEY else "(not set)",
            "AWS_ACCESS_KEY_ID": "***" if cls.AWS_ACCESS_KEY_ID else "(not set)",
        }
