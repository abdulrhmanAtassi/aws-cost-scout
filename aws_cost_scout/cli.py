"""
cli.py
------
Entry-point for the aws-cost-scout command-line interface.

Commands
--------
  analyze  — full collect → analyze pipeline
  summary  — one-panel quick overview
  version  — print tool version

Output routing
--------------
• normal mode  : rich tables/panels → stdout
• --json mode  : clean JSON          → stdout, nothing else
• --verbose    : step-by-step trace  → stderr  (compatible with --json)
"""

import json
import sys
from contextlib import nullcontext
from datetime import datetime, timezone

import click
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from aws_cost_scout import __version__
from aws_cost_scout.utils.config import Config

console     = Console()                  # stdout — report output
err_console = Console(stderr=True)       # stderr — errors only

_SEVERITY_COLOR = {"HIGH": "bold red", "MEDIUM": "yellow", "LOW": "dim green"}
_SEVERITY_ICON  = {"HIGH": "🔴", "MEDIUM": "🟡", "LOW": "🟢"}


# ---------------------------------------------------------------------------
# Root group
# ---------------------------------------------------------------------------

@click.group()
@click.version_option(version=__version__, prog_name="aws-cost-scout")
@click.option(
    "--profile", envvar="AWS_PROFILE", default=None,
    help="AWS named profile (overrides AWS_PROFILE env var).",
)
@click.option(
    "--region", envvar="AWS_REGION", default=None,
    help="AWS region to target (overrides AWS_REGION env var).",
)
@click.pass_context
def cli(ctx: click.Context, profile: str | None, region: str | None) -> None:
    """AWS Cost Scout — AI-Enhanced AWS Cost Optimization Platform."""
    ctx.ensure_object(dict)
    ctx.obj["profile"] = profile
    ctx.obj["region"]  = region or Config.AWS_REGION


# ---------------------------------------------------------------------------
# analyze
# ---------------------------------------------------------------------------

@cli.command()
@click.option(
    "--mock/--no-mock", default=True, show_default=True,
    help="Use mock data — no AWS credentials required.",
)
@click.option(
    "--json", "output_json", is_flag=True, default=False,
    help="Emit structured JSON to stdout instead of the rich terminal report.",
)
@click.option(
    "--verbose/--no-verbose", default=False,
    help="Print a step-by-step pipeline trace to stderr.",
)
@click.pass_context
def analyze(
    ctx: click.Context,
    mock: bool,
    output_json: bool,
    verbose: bool,
) -> None:
    """Run the full cost-analysis pipeline and display findings."""
    profile = ctx.obj.get("profile")
    region  = ctx.obj.get("region") or "us-east-1"
    scan_ts = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Verbose logger (also silences analyzer noise when active)
    vlog = None
    if verbose:
        from aws_cost_scout.verbose_log import VerboseLogger
        vlog = VerboseLogger()

    # In verbose mode the trace IS the progress feedback — no spinner needed.
    # In normal mode wrap everything in a spinner.
    _sc      = Console(stderr=True)
    spin_ctx = (
        nullcontext()
        if verbose
        else _sc.status("[bold cyan]Initialising…[/bold cyan]", spinner="dots")
    )

    with spin_ctx as spin:

        def _tick(msg: str) -> None:
            """Update spinner; no-op when spin is None (verbose mode)."""
            if spin is not None:
                spin.update(msg)

        # ── Step 1 : AWS session ─────────────────────────────────────
        session = None
        if not mock:
            _tick("[cyan]Connecting to AWS…[/cyan]")
            try:
                from aws_cost_scout.utils.aws_auth import get_session
                session = get_session(profile=profile, region=region)
            except (EnvironmentError, RuntimeError) as exc:
                err_console.print(
                    f"\n[bold red][!] AWS connection failed:[/bold red] {exc}"
                )
                sys.exit(1)

        # ── Step 2 : collect databases ───────────────────────────────
        if verbose:
            vlog.section_header(1, "Data Collection")
            vlog.layer1_db_status(mock)
        else:
            _tick("[cyan]Collecting database resources…[/cyan]")

        try:
            from aws_cost_scout.collectors.databases import DatabaseCollector
            db_data = DatabaseCollector(session=session, use_mock=mock).collect()
        except Exception as exc:
            err_console.print(
                f"\n[bold red][!] Failed to collect database resources:[/bold red] {exc}"
            )
            sys.exit(1)

        if verbose:
            vlog.layer1_rds_table(db_data)

        rds_ids    = [i["id"] for i in db_data.get("rds", [])]
        dynamo_ids = [t["id"] for t in db_data.get("dynamodb", [])]
        all_ids    = rds_ids + dynamo_ids

        # ── Step 3 : fetch CloudWatch metrics ────────────────────────
        if verbose:
            vlog.layer1_cloudwatch_status()
        else:
            _tick("[cyan]Fetching CloudWatch metrics…[/cyan]")

        try:
            from aws_cost_scout.collectors.cloudwatch import CloudWatchCollector
            metrics = CloudWatchCollector(
                session=session, use_mock=mock
            ).collect(all_ids)
        except Exception as exc:
            err_console.print(
                f"\n[bold red][!] Failed to fetch CloudWatch metrics:[/bold red] {exc}"
            )
            sys.exit(1)

        if verbose:
            vlog.layer1_cloudwatch_table(db_data, metrics)

        # ── Step 4 : analysis ────────────────────────────────────────
        if verbose:
            vlog.section_header(2, "Analysis Engine")
            vlog.layer2_resource_rules(db_data, metrics)
            vlog.section_header(3, "Recommendations")
        else:
            _tick("[cyan]Analysing resources…[/cyan]")

        try:
            from aws_cost_scout.analyzers.recommendations import RecommendationEngine
            report = RecommendationEngine().run(db_data, metrics)
        except Exception as exc:
            err_console.print(f"\n[bold red][!] Analysis failed:[/bold red] {exc}")
            sys.exit(1)

        if verbose:
            vlog.layer3_merge_sort(report)
        else:
            _tick("[bold green]✓ Done[/bold green]")

    # ── Output ───────────────────────────────────────────────────────
    if output_json:
        _emit_json(scan_ts, region, len(all_ids), report)
    else:
        _emit_rich(scan_ts, region, len(all_ids), report, mock)


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--mock/--no-mock", default=True, show_default=True)
@click.pass_context
def summary(ctx: click.Context, mock: bool) -> None:
    """Quick overview — resource count, findings, and potential savings."""
    profile = ctx.obj.get("profile")
    region  = ctx.obj.get("region") or "us-east-1"

    session = None
    if not mock:
        try:
            from aws_cost_scout.utils.aws_auth import get_session
            session = get_session(profile=profile, region=region)
        except (EnvironmentError, RuntimeError) as exc:
            err_console.print(f"[bold red][!] {exc}[/bold red]")
            sys.exit(1)

    try:
        from aws_cost_scout.collectors.databases import DatabaseCollector
        from aws_cost_scout.collectors.cloudwatch import CloudWatchCollector
        from aws_cost_scout.analyzers.recommendations import RecommendationEngine

        db_data = DatabaseCollector(session=session, use_mock=mock).collect()
        all_ids = (
            [i["id"] for i in db_data["rds"]]
            + [t["id"] for t in db_data["dynamodb"]]
        )
        metrics = CloudWatchCollector(session=session, use_mock=mock).collect(all_ids)
        report  = RecommendationEngine().run(db_data, metrics)
    except Exception as exc:
        err_console.print(f"[bold red][!] {exc}[/bold red]")
        sys.exit(1)

    yearly = report.total_monthly_savings * 12
    tbl = Table(box=box.SIMPLE, show_header=False, padding=(0, 3))
    tbl.add_column(style="dim",        min_width=22)
    tbl.add_column(style="bold white", min_width=14)

    tbl.add_row("Resources scanned", str(len(all_ids)))
    tbl.add_row("Findings",          str(len(report.findings)))
    tbl.add_row("  HIGH severity",   f"[bold red]{report.count_high}[/bold red]")
    tbl.add_row("  MEDIUM severity", f"[yellow]{report.count_medium}[/yellow]")
    tbl.add_row("Monthly savings",   f"[bold green]${report.total_monthly_savings:.2f}[/bold green]")
    tbl.add_row("Yearly savings",    f"[bold green]${yearly:.2f}[/bold green]")

    console.print(Panel(
        tbl,
        title="[bold cyan]⚡ AWS Cost Scout — Quick Summary[/bold cyan]",
        border_style="cyan",
        padding=(1, 2),
    ))


# ---------------------------------------------------------------------------
# version
# ---------------------------------------------------------------------------

@cli.command()
def version() -> None:
    """Print the aws-cost-scout version and exit."""
    console.print(Text.assemble(
        ("aws-cost-scout ", "bold cyan"),
        (f"v{__version__}", "cyan"),
    ))


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def _emit_json(
    scan_ts: str,
    region: str,
    total_resources: int,
    report,
) -> None:
    payload = {
        "scan_timestamp": scan_ts,
        "region":         region,
        "summary": {
            "total_resources":       total_resources,
            "total_findings":        len(report.findings),
            "count_idle":            report.count_idle,
            "count_overprovisioned": report.count_overprovisioned,
            "count_high":            report.count_high,
            "count_medium":          report.count_medium,
            "total_monthly_savings": round(report.total_monthly_savings, 2),
            "total_yearly_savings":  round(report.total_monthly_savings * 12, 2),
        },
        "findings": [f.to_dict() for f in report.findings],
    }
    print(json.dumps(payload, indent=2))


def _emit_rich(
    scan_ts: str,
    region: str,
    total_resources: int,
    report,
    mock: bool,
) -> None:
    yearly = report.total_monthly_savings * 12

    # Header
    console.print()
    console.print(Panel(
        Text.assemble(
            ("⚡  AWS Cost Scout", "bold cyan"),
            (f"   v{__version__}\n\n", "dim cyan"),
            ("  Region      ", "dim"), (region, "bold white"), ("\n", ""),
            ("  Scanned at  ", "dim"), (scan_ts, "bold white"), ("\n", ""),
            ("  Mode        ", "dim"),
            ("mock (no AWS credentials used)" if mock else "live", "bold white"),
        ),
        title="[bold cyan]Cost Analysis Report[/bold cyan]",
        border_style="cyan",
        padding=(1, 4),
    ))

    # Summary panel
    summary_tbl = Table(box=box.SIMPLE, show_header=False, padding=(0, 3))
    summary_tbl.add_column(style="dim",        min_width=22)
    summary_tbl.add_column(style="bold white", min_width=14)

    summary_tbl.add_row("Resources scanned",  str(total_resources))
    summary_tbl.add_row("Total findings",      str(len(report.findings)))
    summary_tbl.add_row("  HIGH severity",     f"[bold red]{report.count_high}[/bold red]")
    summary_tbl.add_row("  MEDIUM severity",   f"[yellow]{report.count_medium}[/yellow]")
    summary_tbl.add_row("Idle resources",      str(report.count_idle))
    summary_tbl.add_row("Over-provisioned",    str(report.count_overprovisioned))
    summary_tbl.add_row("Monthly savings",     f"[bold green]${report.total_monthly_savings:.2f}[/bold green]")
    summary_tbl.add_row("Yearly savings",      f"[bold green]${yearly:.2f}[/bold green]")

    console.print(Panel(
        summary_tbl,
        title="[bold]Summary[/bold]",
        border_style="blue",
        padding=(1, 2),
    ))

    # No-findings path
    if not report.findings:
        console.print(Panel(
            Text.assemble(
                ("\n  ✓  ", "bold green"),
                ("No issues found!\n\n", "bold white"),
                ("  All scanned resources appear correctly sized and active.\n", "dim"),
            ),
            border_style="green",
            padding=(0, 2),
        ))
        return

    # Findings table
    findings_tbl = Table(
        box=box.ROUNDED,
        show_lines=True,
        title="[bold white]Cost Optimisation Findings[/bold white]",
        padding=(0, 1),
        header_style="bold white on grey23",
    )
    findings_tbl.add_column("Resource ID",       style="cyan",       min_width=24)
    findings_tbl.add_column("Type",              style="white",      width=10)
    findings_tbl.add_column("Issue",             style="white",      width=18)
    findings_tbl.add_column("Severity",                              width=10)
    findings_tbl.add_column("Saves / mo",        style="bold green", width=12, justify="right")
    findings_tbl.add_column("Recommended Action",                    min_width=44)

    for f in report.findings:
        sev_style = _SEVERITY_COLOR.get(f.severity, "white")
        sev_icon  = _SEVERITY_ICON.get(f.severity, "")
        findings_tbl.add_row(
            f.resource_id,
            f.resource_type.upper(),
            f.issue_type,
            f"{sev_icon} [{sev_style}]{f.severity}[/{sev_style}]",
            f"${f.monthly_savings:.2f}",
            f.recommended_action,
        )

    console.print(findings_tbl)

    # Footer
    console.print(Panel(
        Text.assemble(
            ("  Total potential savings:  ", "dim"),
            (f"${report.total_monthly_savings:.2f}", "bold green"),
            (" / month   ·   ", "dim"),
            (f"${yearly:.2f}", "bold green"),
            (" / year", "dim"),
        ),
        title="[bold green]💰 Savings Estimate[/bold green]",
        border_style="green",
        padding=(0, 2),
    ))
    console.print()
