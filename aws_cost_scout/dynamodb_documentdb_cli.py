"""
dynamodb_documentdb_cli.py
--------------------------
Command line for the DynamoDB / DocumentDB rule sets (catalog D1–D9, C1–C6),
added without modifying ``cli.py``.  It reuses that module's report renderers
(``_emit_rich`` / ``_emit_json``) and ``utils.aws_auth.get_session``, so the
output looks exactly like ``aws-cost-scout analyze``.

    python -m aws_cost_scout.dynamodb_documentdb_cli analyze --mock
    python -m aws_cost_scout.dynamodb_documentdb_cli analyze --mock --verbose
    python -m aws_cost_scout.dynamodb_documentdb_cli analyze --service dynamodb --json
    python -m aws_cost_scout.dynamodb_documentdb_cli analyze --no-mock --profile prod --region eu-west-1
    python -m aws_cost_scout.dynamodb_documentdb_cli summary --mock

Output routing matches cli.py: report → stdout, --verbose trace → stderr.
"""

from __future__ import annotations

import sys
from contextlib import nullcontext
from datetime import datetime, timezone

import click
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from aws_cost_scout import __version__
from aws_cost_scout.utils.config import Config

err_console = Console(stderr=True)

_SERVICES = {
    "dynamodb": ("dynamodb_scan", "DynamoDB", "dynamodb:table"),
    "documentdb": ("docdb_scan", "DocumentDB", "docdb:cluster"),
}


def run_scans(session, mock: bool, region: str, services: list[str], db_data: dict) -> int:
    """
    Run the selected scanners and attach each ``ServiceScan`` to ``db_data``.
    A failing service is reported and skipped.  Returns tables + clusters scanned.
    """
    from aws_cost_scout.collectors.documentdb import scan_documentdb
    from aws_cost_scout.collectors.dynamodb import scan_dynamodb

    fns = {"dynamodb": scan_dynamodb, "documentdb": scan_documentdb}
    count = 0
    for svc in services:
        key, label, top_type = _SERVICES[svc]
        try:
            scan = fns[svc](session=session, use_mock=mock, region=region)
        except Exception as exc:  # noqa: BLE001
            err_console.print(f"[bold yellow][!] {label} scan failed — skipped:[/bold yellow] {exc}")
            continue
        db_data[key] = scan
        count += len(scan.of_type(top_type))
    return count


def _session_or_exit(mock: bool, profile: str | None, region: str):
    if mock:
        return None
    try:
        from aws_cost_scout.utils.aws_auth import get_session
        return get_session(profile=profile, region=region)
    except (EnvironmentError, RuntimeError) as exc:
        err_console.print(f"\n[bold red][!] AWS connection failed:[/bold red] {exc}")
        sys.exit(1)


def _selected(service: str) -> list[str]:
    return list(_SERVICES) if service == "all" else [service]


# ---------------------------------------------------------------------------
@click.group()
@click.version_option(version=__version__, prog_name="aws-cost-scout (DynamoDB/DocumentDB)")
def ddb_docdb_cli() -> None:
    """AWS Cost Scout — DynamoDB and DocumentDB cost rules (catalog D1–D9, C1–C6)."""


_common = [
    click.option("--region", envvar="AWS_REGION", default=None, help="AWS region to scan."),
    click.option("--profile", envvar="AWS_PROFILE", default=None, help="AWS named profile."),
    click.option("--mock/--no-mock", default=True, show_default=True, help="Use mock data instead of AWS."),
    click.option("--service", type=click.Choice(["all", "dynamodb", "documentdb"]), default="all",
                 show_default=True, help="Which service(s) to scan."),
]


def _apply(options):
    def deco(f):
        for opt in reversed(options):
            f = opt(f)
        return f
    return deco


@ddb_docdb_cli.command()
@_apply(_common)
@click.option("--verbose/--no-verbose", default=False, help="Layer-by-layer trace on stderr.")
@click.option("--json", "output_json", is_flag=True, default=False, help="Machine-readable JSON output.")
def analyze(region, profile, mock, service, verbose, output_json) -> None:
    """Collect, analyse and report DynamoDB / DocumentDB cost findings."""
    from aws_cost_scout.analyzers.dynamodb_documentdb_engine import DynamoDBDocumentDBEngine
    from aws_cost_scout.cli import _emit_json, _emit_rich

    region = region or Config.AWS_REGION or "us-east-1"
    scan_ts = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    services = _selected(service)

    vlog = None
    if verbose:
        from aws_cost_scout.dynamodb_documentdb_verbose import DynamoDBDocumentDBVerboseLogger
        vlog = DynamoDBDocumentDBVerboseLogger()

    spin_ctx = nullcontext() if verbose else Console(stderr=True).status(
        "[bold cyan]Initialising…[/bold cyan]", spinner="dots")
    with spin_ctx as spin:
        tick = (lambda msg: spin.update(msg)) if spin is not None else (lambda msg: None)

        tick("[cyan]Connecting to AWS…[/cyan]")
        session = _session_or_exit(mock, profile, region)

        if vlog:
            vlog.section_header(1, "Data Collection")
            vlog.layer1_status(mock, [_SERVICES[s][1] for s in services])
        tick("[cyan]Scanning DynamoDB / DocumentDB…[/cyan]")
        db_data: dict = {"rds": [], "dynamodb": []}
        total_resources = run_scans(session, mock, region, services, db_data)
        if vlog:
            vlog.layer1_scans(db_data)

        tick("[cyan]Analysing resources…[/cyan]")
        try:
            engine = DynamoDBDocumentDBEngine()
            report = engine.run(db_data, {})
        except Exception as exc:  # noqa: BLE001
            err_console.print(f"\n[bold red][!] Analysis failed:[/bold red] {exc}")
            sys.exit(1)

        if vlog:
            vlog.section_header(2, "Analysis Engine")
            vlog.layer2_rules(engine)
            vlog.section_header(3, "Recommendations")
            vlog.layer3_merge_sort(engine, report)
        tick("[bold green]✓ Done[/bold green]")

    if output_json:
        _emit_json(scan_ts, region, total_resources, report)
    else:
        _emit_rich(scan_ts, region, total_resources, report, mock)


@ddb_docdb_cli.command()
@_apply(_common)
def summary(region, profile, mock, service) -> None:
    """One-panel savings overview for DynamoDB / DocumentDB."""
    from aws_cost_scout.analyzers.dynamodb_documentdb_engine import DynamoDBDocumentDBEngine

    region = region or Config.AWS_REGION or "us-east-1"
    session = _session_or_exit(mock, profile, region)
    db_data: dict = {"rds": [], "dynamodb": []}
    total_resources = run_scans(session, mock, region, _selected(service), db_data)
    report = DynamoDBDocumentDBEngine().run(db_data, {})

    low = sum(1 for f in report.findings if f.severity == "LOW")
    tbl = Table(box=box.SIMPLE, show_header=False, padding=(0, 3))
    tbl.add_column(style="dim", min_width=22)
    tbl.add_column(style="bold white", min_width=14)
    tbl.add_row("Resources scanned", str(total_resources))
    tbl.add_row("Findings", str(len(report.findings)))
    tbl.add_row("  HIGH severity", f"[bold red]{report.count_high}[/bold red]")
    tbl.add_row("  MEDIUM severity", f"[yellow]{report.count_medium}[/yellow]")
    tbl.add_row("  LOW severity", f"[dim green]{low}[/dim green]")
    tbl.add_row("Monthly savings", f"[bold green]${report.total_monthly_savings:.2f}[/bold green]")
    tbl.add_row("Yearly savings", f"[bold green]${report.total_monthly_savings * 12:.2f}[/bold green]")
    Console().print(Panel(tbl, title="[bold cyan]⚡ DynamoDB / DocumentDB — Quick Summary[/bold cyan]",
                          border_style="cyan", padding=(1, 2)))


if __name__ == "__main__":
    ddb_docdb_cli()
