"""
cli.py
------
Entry-point for the aws-cost-scout command-line interface.

Sub-commands will be added here as the project grows (collect, analyze,
report, …).  For now this module wires up the root Click group and a
basic `version` command so the installed entry-point is immediately usable.
"""

import click
from rich.console import Console
from rich.text import Text

from aws_cost_scout import __version__

console = Console()


@click.group()
@click.version_option(version=__version__, prog_name="aws-cost-scout")
@click.option(
    "--profile",
    envvar="AWS_PROFILE",
    default=None,
    help="AWS named profile (overrides AWS_PROFILE env var).",
)
@click.option(
    "--region",
    envvar="AWS_REGION",
    default=None,
    help="AWS region to target (overrides AWS_REGION env var).",
)
@click.pass_context
def cli(ctx: click.Context, profile: str | None, region: str | None) -> None:
    """
    AWS Cost Scout — AI-Enhanced AWS Cost Optimization Platform.

    Analyses RDS, DynamoDB, Aurora, DocumentDB, and OpenSearch resources
    and generates actionable cost-saving recommendations powered by AI.
    """
    # Store shared options on the Click context so sub-commands can access them.
    ctx.ensure_object(dict)
    ctx.obj["profile"] = profile
    ctx.obj["region"] = region


@cli.command()
def version() -> None:
    """Print the aws-cost-scout version and exit."""
    console.print(
        Text.assemble(
            ("aws-cost-scout ", "bold cyan"),
            (f"v{__version__}", "cyan"),
        )
    )
