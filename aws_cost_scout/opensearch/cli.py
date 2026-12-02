"""
aws_cost_scout/opensearch/cli.py
--------------------------------
The OpenSearch commands from Omar's contribution, exposed through the shared
``aws-cost-scout`` entry point instead of a separate ``python -m`` CLI.

    aws-cost-scout opensearch collect  --regions us-east-1 --days 35 -o snapshot.json
    aws-cost-scout opensearch analyze  snapshot.json -o findings.json

``collect`` calls AWS (read-only); ``analyze`` is purely offline and is what the
tests and the demo use.
"""

from __future__ import annotations

import json
from pathlib import Path

import click

#: O7 evaluates a 30-day window, so the collection default leaves headroom.
DEFAULT_DAYS = 35


@click.group(name="opensearch")
def opensearch_cli() -> None:
    """OpenSearch inventory and O1-O8 review rules (offline-capable)."""


@opensearch_cli.command("collect")
@click.option("--regions", "regions", multiple=True, required=True,
              help="Explicit enabled AWS regions (repeatable).")
@click.option("--profile", envvar="AWS_PROFILE", default=None,
              help="AWS named profile (from ~/.aws/credentials).")
@click.option("--days", type=click.IntRange(14, 63), default=DEFAULT_DAYS, show_default=True,
              help="Collection window in days. O7 needs 30, so the default leaves headroom.")
@click.option("-o", "--output", type=click.Path(dir_okay=False, path_type=Path),
              default=Path("opensearch-snapshot.json"), show_default=True,
              help="Where to write the snapshot.")
def collect_command(regions, profile, days, output) -> None:
    """Read AWS OpenSearch configuration and CloudWatch metrics into a snapshot."""
    from aws_cost_scout.utils.aws_auth import get_session

    session = get_session(profile=profile)
    from aws_cost_scout.opensearch.collector import collect as collect_snapshot

    snapshot = collect_snapshot(session, list(regions), days)
    output.write_text(json.dumps(snapshot, indent=2, default=str) + "\n", encoding="utf-8")
    errors = len(snapshot.get("errors", []) or [])
    click.echo(f"Saved {output.resolve()} ({errors} collector error(s) recorded as evidence gaps)")


@opensearch_cli.command("analyze")
@click.argument("snapshot", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--options", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
              help="Optional JSON rule thresholds.")
@click.option("-o", "--output", type=click.Path(dir_okay=False, path_type=Path),
              default=Path("opensearch-findings.json"), show_default=True,
              help="Where to write the findings.")
def analyze_command(snapshot, options, output) -> None:
    """Evaluate an existing snapshot without any AWS access."""
    from aws_cost_scout.opensearch.rules import evaluate

    options_data = json.loads(options.read_text(encoding="utf-8-sig")) if options else None
    result = evaluate(json.loads(snapshot.read_text(encoding="utf-8-sig")), options_data)
    output.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
    findings = len(result.get("findings", []) or [])
    diagnostics = len(result.get("diagnostics", []) or [])
    click.echo(f"Saved {output.resolve()} ({findings} review finding(s), {diagnostics} diagnostic(s))")
