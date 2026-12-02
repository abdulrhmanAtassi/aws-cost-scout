"""
cli.py
------
Command-line interface for aws-cost-scout.

    aws-cost-scout scan --mock                         # mock data, no AWS needed
    aws-cost-scout scan --profile gp --region us-east-1
    aws-cost-scout scan --mock --details               # evidence for every finding
    aws-cost-scout scan --mock --output report.json    # also save the JSON report
    aws-cost-scout scan --mock --json                  # JSON only, to stdout
    aws-cost-scout rules [--service rds|aurora]        # list the rule catalog
    aws-cost-scout version

Pipeline (engine/runner.py): collect -> fetch -> aggregate -> rules -> de-duplicate.
Terminal output and the JSON file are built from the same report dict.
"""

from __future__ import annotations

import json
import sys

import click
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from aws_cost_scout import __version__

console = Console()
err = Console(stderr=True)


def _force_utf8_output() -> None:
    """Make stdout/stderr UTF-8 safe on Windows code pages.

    Finding text from every contributor may contain characters outside cp1252
    (for example "≥" or "·"). On a legacy Windows console those crash rich's
    renderer with UnicodeEncodeError, so ask for UTF-8 and, when attached to a
    real console, switch the console to code page 65001 as well.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            if kernel32.GetConsoleOutputCP() != 65001:
                kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass


_force_utf8_output()

SEV_STYLE = {"HIGH": "bold red", "MEDIUM": "yellow", "LOW": "green"}


@click.group()
@click.version_option(version=__version__, prog_name="aws-cost-scout")
def cli() -> None:
    """aws-cost-scout: find cost waste in AWS managed databases.

    \b
    Quick start:
      aws-cost-scout scan --mock                  run on mock data (no AWS)
      aws-cost-scout scan --profile gp            scan your AWS account
      aws-cost-scout scan --mock --details        show the evidence per finding
      aws-cost-scout scan --mock -o report.json   save the full JSON report
    """


# OpenSearch contribution: `aws-cost-scout opensearch collect|analyze`.
from aws_cost_scout.opensearch.cli import opensearch_cli  # noqa: E402  (needs `cli` above)

cli.add_command(opensearch_cli)


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--service", "services", multiple=True, default=["rds"], show_default=True,
              help="Service to scan (repeatable): rds, aurora, dynamodb, documentdb, opensearch, all.")
@click.option("--region", envvar="AWS_REGION", default="us-east-1", show_default=True,
              help="AWS region to scan.")
@click.option("--profile", envvar="AWS_PROFILE", default=None,
              help="AWS named profile (from ~/.aws/credentials).")
@click.option("--mock", is_flag=True, help="Use bundled mock data instead of calling AWS.")
@click.option("--details", is_flag=True, help="Print evidence, action and constraints for every finding.")
@click.option("--alternatives/--no-alternatives", default=True, show_default=True,
              help="Show findings that were not counted after de-duplication.")
@click.option("-o", "--output", type=click.Path(dir_okay=False), default=None,
              help="Write the full JSON report to this file.")
@click.option("--json", "as_json", is_flag=True, help="Print only the JSON report to stdout.")
def scan(services, region, profile, mock, details, alternatives, output, as_json) -> None:
    """Scan databases, apply the rule catalog and estimate savings."""
    from aws_cost_scout.engine.runner import run, ALL_SERVICES
    from aws_cost_scout.report.json_out import build_report, write_json

    services = list(ALL_SERVICES) if "all" in services else list(services)
    unknown = [s for s in services if s not in ALL_SERVICES]
    if unknown:
        _fail(f"Unknown service: {', '.join(unknown)}", f"Implemented services: {', '.join(ALL_SERVICES)}")

    session = None
    if not mock:
        session = _session(profile, region)

    try:
        with err.status("[cyan]Scanning…[/cyan]", spinner="dots"):
            result = run(session=session, use_mock=mock, region=region, services=services)
    except Exception as exc:                     # turn AWS errors into readable messages
        _aws_error(exc)

    report = build_report(result, region=region, services=services, mode="mock" if mock else "live")
    if output:
        path = write_json(report, output)

    if as_json:
        click.echo(json.dumps(report, indent=2, default=str))
        return

    _print_report(report, details=details, alternatives=alternatives)
    if output:
        console.print(f"\n[dim]Full report written to[/dim] [bold]{path}[/bold]")


@cli.command()
@click.option("--region", envvar="AWS_REGION", default="us-east-1", show_default=True,
              help="Region label used in the report.")
@click.option("-o", "--output", type=click.Path(dir_okay=False), default="demo-report.json",
              show_default=True, help="Where to write the combined JSON report.")
def demo(region, output) -> None:
    """Offline demo: every service on mock data, one combined report."""
    from aws_cost_scout.engine.runner import run, ALL_SERVICES
    from aws_cost_scout.report.json_out import build_report, write_json

    result = run(use_mock=True, region=region, services=list(ALL_SERVICES))
    report = build_report(result, region=region, services=list(ALL_SERVICES), mode="mock")
    path = write_json(report, output)
    _print_report(report, details=False, alternatives=True)
    console.print(f"\n[dim]Combined demo report written to[/dim] [bold]{path}[/bold]")


# ---------------------------------------------------------------------------
# rules
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--service", type=click.Choice(["rds", "aurora", "all"]), default="all", show_default=True,
              help="Service whose rules to list.")
def rules(service) -> None:
    """List the rule catalog and which rules are implemented."""
    from aws_cost_scout.rules.rds import RULE_CATALOG
    from aws_cost_scout.rules.aurora import AURORA_RULE_CATALOG
    catalogs = {"rds": RULE_CATALOG, "aurora": AURORA_RULE_CATALOG}
    for name in (catalogs if service == "all" else [service]):
        _print_catalog(name, catalogs[name])


def _print_catalog(service: str, cat: list) -> None:
    """Print one service's rule catalog as a table."""
    t = Table(title=f"{service.upper()} rule catalog (Data Foundations doc)", box=box.SIMPLE_HEAVY,
              show_lines=True, expand=True)
    t.add_column("Rule", style="bold", no_wrap=True)
    t.add_column("Name", ratio=2)
    t.add_column("Checks", ratio=5)
    t.add_column("Window (days)", ratio=2)
    t.add_column("Action", ratio=3)
    t.add_column("Basis", ratio=2)
    t.add_column("Status", ratio=2)
    for r in cat:
        status = "[green]implemented[/green]" if r["implemented"] else f"[dim]not started\nneeds {r.get('needs', '')}[/dim]"
        t.add_row(r["id"], r["name"], r["checks"], r["window"], r["action"], r["basis"], status)
    console.print(t)
    done = sum(r["implemented"] for r in cat)
    console.print(f"[bold]{done} of {len(cat)}[/bold] {service.upper()} rules implemented. "
                  "[dim]Window = minimum / default / high-confidence lookback.[/dim]\n")


@cli.command()
def version() -> None:
    """Print the installed version."""
    console.print(f"aws-cost-scout {__version__}")


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------

def _emit_json(scan_ts: str, region: str, total_resources: int, report) -> None:
    """Machine-readable output for the DynamoDB/DocumentDB command.

    ``report`` is a :class:`analyzers.recommendations.RecommendationReport`.
    Shared JSON shape for every service so downstream tooling only parses once.
    """
    payload = report.to_dict()
    document = {
        "scan_timestamp": scan_ts,
        "region": region,
        "resources_scanned": total_resources,
        "summary": {
            "total_findings": len(payload["findings"]),
            "total_monthly_savings": payload["total_monthly_savings"],
            "count_idle": payload["count_idle"],
            "count_overprovisioned": payload["count_overprovisioned"],
            "count_high": payload["count_high"],
            "count_medium": payload["count_medium"],
        },
        "findings": payload["findings"],
    }
    click.echo(json.dumps(document, indent=2, default=str))


def _emit_rich(scan_ts: str, region: str, total_resources: int, report, mock: bool) -> None:
    """Human-readable table for the DynamoDB/DocumentDB command."""
    t = Table(box=box.SIMPLE_HEAVY, show_lines=False)
    t.add_column("Resource", style="bold")
    t.add_column("Type")
    t.add_column("Rule")
    t.add_column("Issue")
    t.add_column("Recommendation", ratio=3)
    t.add_column("Severity")
    t.add_column("Savings / month", justify="right")
    for f in report.findings:
        t.add_row(
            f.resource_id,
            f.resource_type,
            getattr(f, "rule_id", ""),
            f.issue_type,
            f.description,
            _sev(f.severity),
            f"${f.monthly_savings:,.2f}",
        )
    console.print(
        f"\n[bold]aws-cost-scout[/bold] · dynamodb, documentdb · {region} · "
        f"{'mock' if mock else 'live'} · {total_resources} resources · {scan_ts}\n"
    )
    if t.row_count:
        console.print(t)
    else:
        console.print("[green]No waste found.[/green]")
    console.print(Panel.fit(
        f"[bold green]${report.total_monthly_savings:,.2f}/month[/bold green]  "
        f"({report.count_idle} idle · {report.count_overprovisioned} over-provisioned)\n"
        f"[dim]{len(report.findings)} finding(s): {report.count_high} HIGH, "
        f"{report.count_medium} MEDIUM[/dim]",
        title="Monthly savings", border_style="green"))


def _print_report(rep: dict, details: bool, alternatives: bool) -> None:
    s = rep["summary"]
    console.print(f"\n[bold]aws-cost-scout[/bold] · {', '.join(rep['services'])} · {rep['region']} · "
                  f"{rep['mode']} · {s['resources_scanned']} resources, {s['metric_series']} metric series\n")

    t = Table(box=box.SIMPLE_HEAVY, show_lines=False)
    t.add_column("Resource", style="bold")
    t.add_column("Rule")
    t.add_column("Recommendation")
    t.add_column("Severity")
    t.add_column("Conf.")
    t.add_column("Savings / month", justify="right")
    perf_rows, alt_rows, review_rows = [], [], []
    for r in rep["resources"]:
        for f in r["recommendations"]:
            t.add_row(r["id"], f["rule_id"], f["title"], _sev(f["severity"]), f["confidence"],
                      f"${f['estimated_monthly_savings']:,.2f}")
        perf_rows += [(r["id"], f) for f in r["performance_findings"]]
        review_rows += [(r["id"], f) for f in r.get("review_findings", [])]
        alt_rows += [(r["id"], f) for f in r["alternatives"]]
    for rid, f in perf_rows:
        label = "[yellow]warning[/yellow]" if f.get("kind") == "warning" else "[cyan]performance[/cyan]"
        t.add_row(rid, f["rule_id"], f["title"], _sev(f["severity"]), f["confidence"], label)
    for rid, f in review_rows:
        t.add_row(rid, f["rule_id"], f["title"], _sev(f["severity"]), f["confidence"],
                  "[magenta]review[/magenta]")
    if t.row_count:
        console.print(t)
    else:
        console.print("[green]No waste found.[/green]")

    if alternatives and alt_rows:
        a = Table(title="Alternatives (not counted)", box=box.MINIMAL, title_style="dim", style="dim")
        a.add_column("Resource"); a.add_column("Rule"); a.add_column("Recommendation")
        a.add_column("Savings / month", justify="right"); a.add_column("Why not counted")
        for rid, f in alt_rows:
            a.add_row(rid, f["rule_id"], f["title"], f"${f['estimated_monthly_savings']:,.2f}", f["not_counted_because"])
        console.print(a)

    not_eval = [(r["id"], x) for r in rep["resources"] for x in r["not_evaluated"]]
    if not_eval:
        console.print(f"[dim]Not evaluated ({len(not_eval)}): "
                      + "; ".join(f"{rid} {x['rule_id']}: {x['reason']}" for rid, x in not_eval[:5])
                      + (" …" if len(not_eval) > 5 else "") + "[/dim]")

    if details:
        for r in rep["resources"]:
            for f in r["recommendations"] + r["performance_findings"] + r.get("review_findings", []):
                _print_finding(r["id"], f)

    cm = rep.get("commitments")
    if cm and cm["findings"]:
        unused = ", ".join(f"{k} {v:g}" for k, v in cm["ri_units_unused"].items()) or "none"
        console.print(f"[bold]Commitments (R12 / A8)[/bold]: {cm['findings']} steady instances not covered · "
                      f"suggested 1-year Database Savings Plan ≈ [bold]${cm['suggested_commitment_per_hour']:.3f}/hour[/bold] · "
                      f"unused RI units: {unused}. [dim]{len(cm['skipped_for_open_changes'])} instances wait for "
                      f"open changes first.[/dim]")

    console.print(Panel.fit(
        f"[bold green]${s['estimated_monthly_savings']:,.2f}/month[/bold green]  "
        f"(${s['estimated_yearly_savings']:,.2f}/year) after de-duplication\n"
        f"[dim]{s['kept']} recommendations · {s['alternatives']} alternatives · "
        f"{s['performance']} performance / warnings · {s.get('review', 0)} review-only · "
        f"{s['not_evaluated']} not evaluated\n"
        f"Sum of all findings before de-duplication: ${s['sum_of_all_findings_monthly']:,.2f}/month\n"
        f"{rep['pricing_basis']}[/dim]",
        title="Estimated savings", border_style="green"))


def _print_finding(rid: str, f: dict) -> None:
    t = Table(box=box.MINIMAL, show_header=True, header_style="dim")
    t.add_column("Signal"); t.add_column("Observed"); t.add_column("Limit", style="dim")
    for e in f["evidence"]:
        t.add_row(str(e["signal"]), str(e["observed"]), str(e["limit"]))
    sav = (f"${f['estimated_monthly_savings']:,.2f}/month" if f["estimated_monthly_savings"] is not None
           else "none yet: upcoming charge, act before the date" if f.get("kind") == "warning"
           else "review prompt: no savings claimed" if f.get("kind") == "review"
           else "no saving (performance fix)")
    body = Table.grid(padding=(0, 1))
    body.add_row(t)
    body.add_row(f"[bold]Action:[/bold] {f['action']}")
    body.add_row(f"[bold]Savings:[/bold] {sav}")
    for c in f["constraints"]:
        body.add_row(f"[yellow]⚠[/yellow] {c}")
    console.print(Panel(body, title=f"{f['rule_id']} · {f['title']} · {rid}",
                        subtitle=f"severity {f['severity']} · confidence {f['confidence']} · {f['lookback_days']} d",
                        border_style=SEV_STYLE.get(f["severity"], "white")))


def _sev(s: str) -> str:
    return f"[{SEV_STYLE.get(s, 'white')}]{s}[/]"


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------

def _session(profile, region):
    try:
        from aws_cost_scout.utils.aws_auth import get_session
        return get_session(profile=profile, region=region)
    except (EnvironmentError, RuntimeError) as exc:
        _fail(f"Could not start an AWS session: {exc}",
              "Run `aws configure`, pass --profile, or use --mock to try without AWS.")


def _aws_error(exc: Exception) -> None:
    code = getattr(getattr(exc, "response", None), "get", lambda *_: None)("Error") or {}
    code = code.get("Code") if isinstance(code, dict) else None
    if code in ("AccessDenied", "AccessDeniedException", "UnauthorizedOperation"):
        _fail(f"Access denied: {exc}",
              "The IAM user/role needs rds:DescribeDBInstances, cloudwatch:GetMetricData "
              "and pricing:GetProducts.")
    if code in ("ExpiredToken", "ExpiredTokenException", "RequestExpired"):
        _fail("AWS credentials have expired.", "Refresh them (e.g. `aws sso login`) and run again.")
    if isinstance(exc, FileNotFoundError):
        _fail(str(exc), "Mock data missing: run `python scripts/make_mock_metrics.py`.")
    raise exc


def _fail(msg: str, hint: str = "") -> None:
    err.print(f"[bold red]Error:[/bold red] {msg}")
    if hint:
        err.print(f"[dim]Fix:[/dim] {hint}")
    sys.exit(1)


if __name__ == "__main__":
    cli()
