"""
utils/aws_auth.py
-----------------
Boto3 session factory for AWS Cost Scout.

`get_session()` creates an authenticated boto3 Session, immediately verifies
credentials via STS GetCallerIdentity, and prints a rich-formatted success or
error message.  Any auth failure raises a clear exception so the CLI can exit
with a helpful message instead of a raw stack trace.
"""

import boto3
import botocore.exceptions
from rich.console import Console
from rich.text import Text

from aws_cost_scout.utils.config import Config

console = Console()


def get_session(
    profile: str | None = None,
    region: str | None = None,
) -> boto3.Session:
    """
    Create and validate a boto3 Session.

    Credential resolution order (standard boto3 chain):
      1. Explicit ``profile`` argument → AWS named profile
      2. ``Config.AWS_PROFILE`` env variable
      3. Environment variables (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY)
      4. ~/.aws/credentials default profile
      5. IAM instance / task role

    Args:
        profile: Override the AWS named profile to use.
        region:  Override the AWS region.

    Returns:
        An authenticated :class:`boto3.Session`.

    Raises:
        EnvironmentError: If credentials are missing or invalid.
        RuntimeError:     If the STS validation call fails for any other reason.
    """
    resolved_profile = profile or Config.AWS_PROFILE or None
    resolved_region = region or Config.AWS_REGION

    # ------------------------------------------------------------------
    # Build session
    # ------------------------------------------------------------------
    session_kwargs: dict = {"region_name": resolved_region}
    if resolved_profile:
        session_kwargs["profile_name"] = resolved_profile

    try:
        session = boto3.Session(**session_kwargs)
    except botocore.exceptions.ProfileNotFound as exc:
        _print_error(
            f"AWS profile [bold]{resolved_profile}[/bold] not found in ~/.aws/credentials.\n"
            f"  Available profiles: {boto3.session.Session().available_profiles}"
        )
        raise EnvironmentError(str(exc)) from exc

    # ------------------------------------------------------------------
    # Validate credentials via STS
    # ------------------------------------------------------------------
    try:
        sts = session.client("sts")
        identity = sts.get_caller_identity()
    except botocore.exceptions.NoCredentialsError as exc:
        _print_error(
            "No AWS credentials found.\n"
            "  Set AWS_PROFILE in .env, configure ~/.aws/credentials, "
            "or attach an IAM role to this instance."
        )
        raise EnvironmentError("No AWS credentials found.") from exc
    except botocore.exceptions.ClientError as exc:
        error_code = exc.response["Error"]["Code"]
        error_msg = exc.response["Error"]["Message"]
        _print_error(
            f"AWS credential validation failed ([bold]{error_code}[/bold]):\n"
            f"  {error_msg}"
        )
        raise EnvironmentError(f"AWS auth error [{error_code}]: {error_msg}") from exc
    except Exception as exc:
        _print_error(f"Unexpected error while validating AWS credentials:\n  {exc}")
        raise RuntimeError(f"AWS session creation failed: {exc}") from exc

    # ------------------------------------------------------------------
    # Success banner
    # ------------------------------------------------------------------
    account_id = identity.get("Account", "unknown")
    arn = identity.get("Arn", "unknown")
    console.print(
        Text.assemble(
            ("[+] ", "bold green"),
            ("AWS authenticated  ", "green"),
            (f"account={account_id}  ", "dim"),
            (f"region={resolved_region}  ", "dim"),
            (f"arn={arn}", "dim"),
        )
    )

    return session


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _print_error(message: str) -> None:
    """Print a rich-formatted error block to stderr."""
    console.print(
        Text.assemble(
            ("[!] ", "bold red"),
            ("AWS authentication failed\n    ", "red"),
        ),
        highlight=False,
    )
    console.print(f"    {message}", style="red", highlight=False)
