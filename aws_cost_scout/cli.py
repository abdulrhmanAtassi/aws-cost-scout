"""
cli.py
------
Command-line interface for aws-cost-scout.

    aws-cost-scout scan --mock                         # mock data, no AWS needed
    aws-cost-scout scan --profile gp --region us-east-1
    aws-cost-scout scan --mock --details               # evidence for every finding
    aws-cost-scout scan --mock --output report.json    # also save the JSON report
    aws-cost-scout scan --mock --json                  # JSON only, to stdout
    aws-cost-scout scan --mock --pdf report.pdf        # also write the PDF report
    aws-cost-scout pdf report.json -o report.pdf       # PDF from a saved JSON report
    aws-cost-scout scan --mock --service dynamodb --service documentdb --service opensearch
    aws-cost-scout rules [--service rds|aurora|dynamodb|documentdb|opensearch]   # list the rule catalog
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
      aws-cost-scout scan --mock --pdf report.pdf write the PDF report
    """


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--service", "services", multiple=True, default=["rds"], show_default=True,
              help="Service to scan (repeatable). Implemented: rds, aurora, dynamodb, documentdb, opensearch.")
@click.option("--region", envvar="AWS_REGION", default="us-east-1", show_default=True,
              help="AWS region to scan.")
@click.option("--profile", envvar="AWS_PROFILE", default=None,
              help="AWS named profile (from ~/.aws/credentials).")
@click.option("--mock", is_flag=True, help="Use tests/mock_data instead of calling AWS.")
@click.option("--details", is_flag=True, help="Print evidence, action and constraints for every finding.")
@click.option("--alternatives/--no-alternatives", default=True, show_default=True,
              help="Show findings that were not counted after de-duplication.")
@click.option("-o", "--output", type=click.Path(dir_okay=False), default=None,
              help="Write the full JSON report to this file.")
@click.option("--json", "as_json", is_flag=True, help="Print only the JSON report to stdout.")
@click.option("--pdf", "pdf_path", type=click.Path(dir_okay=False), default=None,
              help="Also write the PDF report to this file.")
@click.option("--pdf-summary", is_flag=True, help="PDF without the per-finding evidence pages (shorter).")
@click.option("--ai", "use_ai", is_flag=True,
              help="AI layer: explain each finding (priority, steps) from AWS best practices and past findings.")
@click.option("--ai-provider", type=click.Choice(["bedrock", "mock"]), default="bedrock", show_default=True,
              help="LLM for --ai: Amazon Bedrock (your AWS profile), or mock (no model call, for demos).")
@click.option("--ai-limit", default=20, show_default=True, help="Explain the N largest savings (plus all warnings).")
@click.option("--embedder", type=click.Choice(["local", "bedrock", "hash"]), default="local", show_default=True,
              help="Embedding model for the vector database.")
@click.option("--no-history", is_flag=True,
              help="Do not save this scan's findings to the pattern history (saved by default).")
def scan(services, region, profile, mock, details, alternatives, output, as_json, pdf_path, pdf_summary,
         use_ai, ai_provider, ai_limit, embedder, no_history) -> None:
    """Scan databases, apply the rule catalog and estimate savings."""
    from aws_cost_scout.engine.runner import run, SERVICES
    from aws_cost_scout.report.json_out import build_report, write_json

    unknown = [s for s in services if s not in SERVICES]
    if unknown:
        _fail(f"Unknown service: {', '.join(unknown)}", f"Implemented services: {', '.join(SERVICES)}")

    session = None
    if not mock:
        session = _session(profile, region)

    try:
        with err.status("[cyan]Scanning…[/cyan]", spinner="dots"):
            result = run(session=session, use_mock=mock, region=region, services=list(services))
    except Exception as exc:                     # turn AWS errors into readable messages
        _aws_error(exc)

    report = build_report(result, region=region, services=list(services), mode="mock" if mock else "live")
    if use_ai:
        _run_ai(report, ai_provider, embedder, ai_limit, profile, session, save=not no_history)
    elif not no_history:
        _save_history(report, embedder, profile, quiet=as_json)   # --json: keep stdout/stderr clean
    if output:
        path = write_json(report, output)
    pdf_written = _write_pdf(report, pdf_path, not pdf_summary) if pdf_path else None

    if as_json:
        click.echo(json.dumps(report, indent=2, default=str))
        return

    _print_report(report, details=details, alternatives=alternatives)
    if output:
        console.print(f"\n[dim]Full report written to[/dim] [bold]{path}[/bold]")
    if pdf_written:
        console.print(f"[dim]PDF report written to[/dim] [bold]{pdf_written}[/bold]")


@cli.command()
@click.argument("report_json", type=click.Path(exists=True, dir_okay=False))
@click.option("-o", "--output", type=click.Path(dir_okay=False), default=None,
              help="PDF file to write (default: same name as the JSON, .pdf).")
@click.option("--summary", is_flag=True, help="Leave out the per-finding evidence pages.")
def pdf(report_json, output, summary) -> None:
    """Build the PDF report from a saved JSON report (scan -o report.json)."""
    from pathlib import Path
    try:
        report = json.loads(Path(report_json).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _fail(f"Could not read {report_json}: {exc}", "Create it with: aws-cost-scout scan --mock -o report.json")
    if "resources" not in report or "summary" not in report:
        _fail(f"{report_json} is not an aws-cost-scout report.", "Create it with: aws-cost-scout scan -o report.json")
    out = _write_pdf(report, output or str(Path(report_json).with_suffix(".pdf")), not summary)
    console.print(f"PDF report written to [bold]{out}[/bold]")


def _write_pdf(report: dict, path: str, details: bool):
    """Write the PDF, with a clear message if reportlab is missing."""
    try:
        from aws_cost_scout.report.pdf_out import write_pdf
    except ImportError:
        _fail("The PDF report needs the 'reportlab' package.", "pip install reportlab   (or: pip install -r requirements.txt)")
    return write_pdf(report, path, details=details)


# ---------------------------------------------------------------------------
# rules
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--service", type=click.Choice(["rds", "aurora", "dynamodb", "documentdb", "opensearch", "all"]),
              default="all", show_default=True,
              help="Service whose rules to list.")
def rules(service) -> None:
    """List the rule catalog and which rules are implemented."""
    from aws_cost_scout.rules.rds import RULE_CATALOG
    from aws_cost_scout.rules.aurora import AURORA_RULE_CATALOG
    from aws_cost_scout.rules.dynamodb import DYNAMODB_RULE_CATALOG
    from aws_cost_scout.rules.documentdb import DOCUMENTDB_RULE_CATALOG
    from aws_cost_scout.rules.opensearch import OPENSEARCH_RULE_CATALOG
    catalogs = {"rds": RULE_CATALOG, "aurora": AURORA_RULE_CATALOG,
                "dynamodb": DYNAMODB_RULE_CATALOG, "documentdb": DOCUMENTDB_RULE_CATALOG,
                "opensearch": OPENSEARCH_RULE_CATALOG}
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


# ---------------------------------------------------------------------------
# ai: vector database (knowledge base of AWS best practices)
# ---------------------------------------------------------------------------

EMBEDDER_HELP = "Embedding model: local (all-MiniLM-L6-v2), bedrock (Titan), hash (offline test)."


@cli.group()
def ai() -> None:
    """AI layer: the vector database of AWS best practices (Chroma)."""


@ai.command("index")
@click.option("--embedder", type=click.Choice(["local", "bedrock", "hash"]), default="local",
              show_default=True, help=EMBEDDER_HELP)
@click.option("--rebuild", is_flag=True, help="Delete and re-embed every note.")
@click.option("--profile", envvar="AWS_PROFILE", default=None, help="AWS profile (for --embedder bedrock).")
def ai_index(embedder, rebuild, profile) -> None:
    """Load ai/knowledge/best_practices.json into the vector database."""
    from aws_cost_scout.ai.knowledge import index_knowledge_base, open_store
    store = _ai_store(embedder, profile)
    with err.status("[cyan]Embedding the knowledge base…[/cyan]", spinner="dots"):
        r = index_knowledge_base(store, rebuild=rebuild)
    if r["skipped"]:
        console.print(f"Knowledge base already indexed: {r['total']} notes (version {r['version']}). "
                      "Use --rebuild to re-embed.")
    else:
        console.print(f"Indexed [bold]{r['added']}[/bold] notes (version {r['version']}).")
    console.print(f"[dim]{store.description} · {getattr(store.backend, 'directory', '')}[/dim]")


@ai.command("search")
@click.argument("text")
@click.option("--service", type=click.Choice(["rds", "aurora", "dynamodb", "documentdb", "opensearch"]), default=None,
              help="Only this service's notes (plus the general ones).")
@click.option("--rule", "rule_id", default=None, help="Rule id to boost, e.g. R1.")
@click.option("-k", "k", default=4, show_default=True, help="Number of notes to return.")
@click.option("--embedder", type=click.Choice(["local", "bedrock", "hash"]), default="local",
              show_default=True, help=EMBEDDER_HELP)
@click.option("--profile", envvar="AWS_PROFILE", default=None, help="AWS profile (for --embedder bedrock).")
def ai_search(text, service, rule_id, k, embedder, profile) -> None:
    """Find the best-practice notes closest in meaning to TEXT."""
    from aws_cost_scout.ai.knowledge import index_knowledge_base, search_best_practices
    store = _ai_store(embedder, profile)
    if store.best_practices.count() == 0:
        index_knowledge_base(store)
    hits = search_best_practices(store, text, service=service, rule_id=rule_id, k=k)
    t = Table(box=box.SIMPLE_HEAVY, title=f"Closest notes to: {text}")
    t.add_column("Note", style="bold"); t.add_column("Service"); t.add_column("Similarity", justify="right")
    t.add_column("Title"); t.add_column("Source", style="dim")
    for h in hits:
        t.add_row(h["id"], h["service"], f"{h['similarity']:.2f}", h["title"], h["source"])
    console.print(t)


@ai.command("match")
@click.argument("report_json", type=click.Path(exists=True, dir_okay=False))
@click.option("-o", "--output", type=click.Path(dir_okay=False), default=None,
              help="Write the report with a 'retrieval' block per finding (default: print only).")
@click.option("--no-save", is_flag=True, help="Do not add this scan's findings to the pattern store.")
@click.option("--limit", default=None, type=int, help="Only the N largest savings.")
@click.option("--embedder", type=click.Choice(["local", "bedrock", "hash"]), default="local",
              show_default=True, help=EMBEDDER_HELP)
@click.option("--profile", envvar="AWS_PROFILE", default=None, help="AWS profile (for --embedder bedrock).")
def ai_match(report_json, output, no_save, limit, embedder, profile) -> None:
    """For each finding in a saved report: closest best practices and similar past findings."""
    from pathlib import Path
    from aws_cost_scout.ai.retrieval import match_report
    from aws_cost_scout.report.json_out import write_json
    report = json.loads(Path(report_json).read_text(encoding="utf-8"))
    store = _ai_store(embedder, profile)
    with err.status("[cyan]Matching findings…[/cyan]", spinner="dots"):
        summary = match_report(store, report, save=not no_save, limit=limit)
    t = Table(box=box.SIMPLE_HEAVY)
    t.add_column("Resource", style="bold"); t.add_column("Rule"); t.add_column("Best practices")
    t.add_column("Similar past findings")
    for r in report["resources"]:
        for f in r["recommendations"]:
            rt = f.get("retrieval")
            if not rt:
                continue
            bp = ", ".join(f"{b['id']} ({b['similarity']:.2f})" for b in rt["best_practices"][:3])
            past = ", ".join(f"{p['resource_id']} {p['rule_id']} ({p['similarity']:.2f})"
                             for p in rt["similar_patterns"]) or "—"
            t.add_row(r["id"], f["rule_id"], bp, past)
    console.print(t)
    console.print(f"{summary['matched']} findings matched · {summary['with_similar_past_findings']} with similar "
                  f"past findings · {summary['patterns_saved']} saved as patterns "
                  f"({summary['patterns_total']} in the store)\n[dim]{summary['store']}[/dim]")
    if output:
        console.print(f"[dim]Report with retrieval written to[/dim] [bold]{write_json(report, output)}[/bold]")


@ai.command("explain")
@click.argument("report_json", type=click.Path(exists=True, dir_okay=False))
@click.option("-o", "--output", type=click.Path(dir_okay=False), default=None,
              help="Write the report with an 'ai' block per finding (default: overwrite REPORT_JSON).")
@click.option("--pdf", "pdf_path", type=click.Path(dir_okay=False), default=None, help="Also write the PDF.")
@click.option("--ai-provider", type=click.Choice(["bedrock", "mock"]), default="bedrock", show_default=True)
@click.option("--limit", default=20, show_default=True, help="Explain the N largest savings (plus all warnings).")
@click.option("--embedder", type=click.Choice(["local", "bedrock", "hash"]), default="local", show_default=True,
              help=EMBEDDER_HELP)
@click.option("--profile", envvar="AWS_PROFILE", default=None, help="AWS profile for Bedrock.")
def ai_explain(report_json, output, pdf_path, ai_provider, limit, embedder, profile) -> None:
    """Add AI explanations to a saved report (scan -o report.json)."""
    from pathlib import Path
    from aws_cost_scout.report.json_out import write_json
    report = json.loads(Path(report_json).read_text(encoding="utf-8"))
    _run_ai(report, ai_provider, embedder, limit, profile, None)
    out = write_json(report, output or report_json)
    console.print(f"[dim]Report with AI explanations written to[/dim] [bold]{out}[/bold]")
    if pdf_path:
        console.print(f"[dim]PDF report written to[/dim] [bold]{_write_pdf(report, pdf_path, True)}[/bold]")


def _save_history(report: dict, embedder: str, profile, quiet: bool = False) -> None:
    """Every scan adds its findings to the pattern history, so later scans can match against them.
    Never fails the scan: if Chroma or the model is missing, it only warns."""
    try:
        from aws_cost_scout.ai.knowledge import open_store
        from aws_cost_scout.ai.retrieval import save_patterns
        session = None
        if embedder == "bedrock":
            import boto3
            session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        if quiet:
            import os
            os.environ.setdefault("TQDM_DISABLE", "1")    # no model-download progress bar
        store = open_store(embedder=embedder, session=session)
        n = save_patterns(store, report)
        if not quiet:
            err.print(f"[dim]History: {n} findings saved as patterns ({store.patterns.count()} in the store)[/dim]")
    except Exception as exc:
        if quiet:
            return
        err.print(f"[yellow]History not saved ({exc.__class__.__name__}: {str(exc)[:120]}). "
                  "Install the AI requirements (pip install -r requirements.txt) or use --no-history.[/yellow]")


def _run_ai(report: dict, provider: str, embedder: str, limit: int, profile, session, save: bool = True) -> None:
    """Retrieval + Bedrock explanation for the report, in place; prints a one-line summary."""
    from aws_cost_scout.ai.explain import explain_report
    from aws_cost_scout.ai.llm import LLMError, get_llm
    if provider == "bedrock" and session is None:
        session = _session(profile, None)
    store = _ai_store(embedder, profile)
    try:
        llm = get_llm(provider, session=session)
        with err.status("[cyan]AI: matching best practices and writing explanations…[/cyan]", spinner="dots"):
            s = explain_report(report, llm, store, limit=limit, save=save)
    except LLMError as exc:
        _fail(str(exc), "aws-cost-scout scan --mock --ai --ai-provider mock   (to try it without Bedrock)")
    err.print(f"[dim]AI: {s['explained']} findings explained with {s['model']}"
              + (f", {s['failed']} failed" if s["failed"] else "")
              + (f", {s['from_cache']} from cache" if s["from_cache"] else "")
              + f" · {s['patterns_saved']} saved as patterns ({s['patterns_total']} in the store)[/dim]")


def _ai_store(embedder: str, profile: str | None):
    from aws_cost_scout.ai.embeddings import EmbedderError
    from aws_cost_scout.ai.knowledge import open_store
    session = None
    if embedder == "bedrock":
        import boto3
        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    try:
        store = open_store(embedder=embedder, session=session)
    except EmbedderError as exc:
        _fail(str(exc), "pip install -r requirements.txt, or try --embedder hash to test offline")
    if store.backend.name != "chroma":
        err.print("[yellow]chromadb is not installed: using the simple JSON store instead "
                  "(pip install chromadb).[/yellow]")
    return store


@cli.command()
def version() -> None:
    """Print the installed version."""
    console.print(f"aws-cost-scout {__version__}")


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------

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
    perf_rows, alt_rows = [], []
    for r in rep["resources"]:
        for f in r["recommendations"]:
            t.add_row(r["id"], f["rule_id"], f["title"], _sev(f["severity"]), f["confidence"],
                      f"${f['estimated_monthly_savings']:,.2f}")
        perf_rows += [(r["id"], f) for f in r["performance_findings"]]
        alt_rows += [(r["id"], f) for f in r["alternatives"]]
    for rid, f in perf_rows:
        label = "[yellow]warning[/yellow]" if f.get("kind") == "warning" else "[cyan]performance[/cyan]"
        t.add_row(rid, f["rule_id"], f["title"], _sev(f["severity"]), f["confidence"], label)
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
            for f in r["recommendations"] + r["performance_findings"]:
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
        f"{s['performance']} performance / warnings · {s['not_evaluated']} not evaluated\n"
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
