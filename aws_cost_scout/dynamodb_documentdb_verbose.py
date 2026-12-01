"""
dynamodb_documentdb_verbose.py
------------------------------
``--verbose`` trace for the DynamoDB / DocumentDB command, in the same three-
layer style as ``verbose_log.VerboseLogger`` (that file is not modified).

  Layer 1  collected tables / clusters, metric series, pricing basis, warnings
  Layer 2  per rule set: triggered, not concluded (guards, too new, no data), folded
  Layer 3  merge counts per analyzer and the final sort order

Everything goes to stderr, so ``--verbose --json`` still prints clean JSON.
"""

from __future__ import annotations

from rich import box
from rich.console import Console
from rich.rule import Rule
from rich.table import Table

from aws_cost_scout.analyzers.dynamodb_documentdb_common import GIB

_LAYER_COLOR = {1: "bright_cyan", 2: "bright_magenta", 3: "bright_green"}
_SEVERITY_COLOR = {"HIGH": "bold red", "MEDIUM": "yellow", "LOW": "dim green"}
_TITLES = {"DynamoDBAnalyzer": "DynamoDB rules  D1–D9", "DocumentDBAnalyzer": "DocumentDB rules  C1–C6"}


def _size(gib: float) -> str:
    return f"{gib:,.2f} GiB" if gib >= 1 else f"{gib * 1024:,.1f} MiB"


class DynamoDBDocumentDBVerboseLogger:
    def __init__(self) -> None:
        self.vc = Console(stderr=True)
        self._silence_noise()

    # ------------------------------------------------------------------
    def section_header(self, layer: int, title: str) -> None:
        color = _LAYER_COLOR.get(layer, "white")
        self.vc.print()
        self.vc.print(Rule(f"[bold {color}][ LAYER {layer} ]  {title}[/bold {color}]", style=color))
        self.vc.print()

    # ------------------------------------------------------------------
    # LAYER 1
    # ------------------------------------------------------------------
    def layer1_status(self, mock: bool, services: list[str]) -> None:
        mode = "[dim](mock mode)[/dim]" if mock else "[green](live)[/green]"
        for s in services:
            self.vc.print(f"  [bold cyan]▶  {s}Collector[/bold cyan]  {mode}")
        self.vc.print()

    def layer1_scans(self, db_data: dict) -> None:
        ddb = db_data.get("dynamodb_scan")
        if ddb is not None:
            tables = ddb.of_type("dynamodb:table")
            self.vc.print(
                f"  [bold green]✓[/bold green]  DynamoDBCollector complete — "
                f"[bold]{len(tables)}[/bold] table(s), {len(ddb.of_type('dynamodb:gsi'))} GSI(s), "
                f"{len(ddb.of_type('dynamodb:replica'))} replica(s) · "
                f"{sum(len(v) for v in ddb.series.values())} metric series "
                f"[dim](5-min, 30-day window; 60-day hourly for reservations)[/dim]\n"
            )
            tbl = Table(box=box.ROUNDED, padding=(0, 1), header_style="bold white on grey23",
                        title="[bold white]Collected DynamoDB Tables[/bold white]")
            tbl.add_column("Table", style="cyan", min_width=24)
            tbl.add_column("Mode", width=16)
            tbl.add_column("RCU / WCU", justify="right", width=12)
            tbl.add_column("Class", width=10)
            tbl.add_column("Size", justify="right", width=11)
            tbl.add_column("GSIs", justify="right", width=5)
            for t in tables:
                c = t.config
                prov = c["billing_mode"] == "PROVISIONED"
                tbl.add_row(
                    t.id,
                    ("provisioned" + (" +AS" if c.get("autoscaling") else "")) if prov else "on-demand",
                    f"{c['rcu']} / {c['wcu']}" if prov else "—",
                    "IA" if c["table_class"] != "STANDARD" else "Standard",
                    _size((c["size_bytes"] + c["gsi_size_bytes"]) / GIB),
                    str(len(c["gsi_names"])),
                )
            self.vc.print(tbl)
            self._footer(ddb)

        doc = db_data.get("docdb_scan")
        if doc is not None:
            clusters = doc.of_type("docdb:cluster")
            self.vc.print(
                f"  [bold green]✓[/bold green]  DocumentDBCollector complete — "
                f"[bold]{len(clusters)}[/bold] cluster(s), {len(doc.of_type('docdb:instance'))} instance(s) · "
                f"{sum(len(v) for v in doc.series.values())} metric series [dim](5-min, 30-day window)[/dim]\n"
            )
            tbl = Table(box=box.ROUNDED, padding=(0, 1), header_style="bold white on grey23",
                        title="[bold white]Collected DocumentDB Clusters[/bold white]")
            tbl.add_column("Cluster", style="cyan", min_width=24)
            tbl.add_column("Status", width=10)
            tbl.add_column("Engine", width=7)
            tbl.add_column("Storage", width=9)
            tbl.add_column("Instances", min_width=30)
            for cl in clusters:
                classes: dict = {}
                for i in doc.children(cl.arn, "docdb:instance"):
                    classes[i.config["instance_class"]] = classes.get(i.config["instance_class"], 0) + 1
                sty = "green" if cl.status == "available" else "yellow"
                tbl.add_row(cl.id, f"[{sty}]{cl.status}[/{sty}]", cl.config["engine_version"],
                            "I/O-Opt" if cl.config["storage_type"] == "iopt1" else "Standard",
                            ", ".join(f"{n}× {k}" for k, n in classes.items()))
            self.vc.print(tbl)
            self._footer(doc)

    def _footer(self, scan) -> None:
        self.vc.print(f"  [dim]pricing: {scan.pricing.basis}[/dim]")
        for w in scan.warnings:
            self.vc.print(f"  [yellow][!][/yellow] [dim]{w}[/dim]")
        self.vc.print()

    # ------------------------------------------------------------------
    # LAYER 2
    # ------------------------------------------------------------------
    def layer2_rules(self, engine) -> None:
        for analyzer in engine.analyzers:
            name = type(analyzer).__name__
            if name not in _TITLES or not (analyzer.findings or analyzer.skipped):
                continue
            self.vc.print(Rule(f"[bold white]{_TITLES[name]}[/bold white]", style="white"))
            self.vc.print()
            tbl = Table(box=box.SIMPLE_HEAD, padding=(0, 1), header_style="bold white")
            tbl.add_column("Rule", width=4)
            tbl.add_column("Resource", style="cyan", min_width=26)
            tbl.add_column("Issue", width=16)
            tbl.add_column("Basis", width=12)
            tbl.add_column("Conf.", width=6)
            tbl.add_column("Saves/mo", justify="right", width=10)
            for f in sorted(analyzer.findings, key=lambda f: (f.rule_id, f.resource_id)):
                basis = ("AWS" if f.provenance == "[AWS]"
                         else "Convention" if f.provenance == "[Convention]" else "AWS + Conv.")
                tbl.add_row(f.rule_id, f.resource_id, f.issue_type, basis, f.confidence,
                            f"[bold green]${f.monthly_savings:,.2f}[/bold green]")
            self.vc.print("  [bold bright_cyan]Triggered[/bold bright_cyan]")
            self.vc.print(tbl)
            if analyzer.skipped:
                self.vc.print("  [bold bright_cyan]Not concluded[/bold bright_cyan]  "
                              "[dim](guards, too new, insufficient data)[/dim]\n")
                for s in analyzer.skipped:
                    self.vc.print(f"    [bold red]✗[/bold red]  {s.rule_id:<10} [cyan]{s.resource_id:<30}[/cyan]"
                                  f" [dim]{s.reason}[/dim]")
                self.vc.print()
            if analyzer.suppressed:
                self.vc.print("  [bold bright_cyan]Folded into a stronger action[/bold bright_cyan]  "
                              "[dim](listed as alternatives, not added to totals)[/dim]\n")
                for f in analyzer.suppressed:
                    self.vc.print(f"    [dim]↳[/dim]  {f.rule_id:<4} [cyan]{f.resource_id:<30}[/cyan]"
                                  f" [dim]{f.issue_type} · ${f.monthly_savings:,.2f}/mo[/dim]")
                self.vc.print()

    # ------------------------------------------------------------------
    # LAYER 3
    # ------------------------------------------------------------------
    def layer3_merge_sort(self, engine, report) -> None:
        self.vc.print("  [bold]Merging findings from all analyzers:[/bold]\n")
        for analyzer in engine.analyzers:
            n = len(getattr(analyzer, "findings", []))
            self.vc.print(f"    [cyan]{type(analyzer).__name__:<25}[/cyan] [dim]→[/dim]  [bold]{n}[/bold] finding(s)")
        self.vc.print(f"    [dim]{'Total before sort':<25}[/dim] [dim]→[/dim]  [bold]{len(report.findings)}[/bold] finding(s)")
        self.vc.print()
        self.vc.print("  [bold]Sorting[/bold]  [dim]HIGH → MEDIUM → LOW, then alphabetically by resource ID:[/dim]\n")
        for i, f in enumerate(report.findings, 1):
            col = _SEVERITY_COLOR.get(f.severity, "white")
            self.vc.print(f"    {i:>2}.  [{col}]{f.severity:<8}[/{col}]  [cyan]{f.resource_id:<32}[/cyan]"
                          f"  [dim]{f.rule_id} {f.issue_type}[/dim]")
        self.vc.print()
        self.vc.print(f"  [bold]Final report ready:[/bold]  [bold]{len(report.findings)}[/bold] finding(s)  ·  "
                      f"[bold green]${report.total_monthly_savings:.2f}[/bold green] potential savings/month")
        self.vc.print()

    # ------------------------------------------------------------------
    @staticmethod
    def _silence_noise() -> None:
        """The one-line status prints are redundant while the full trace is shown."""
        import aws_cost_scout.analyzers.documentdb_analyzer as _a1
        import aws_cost_scout.analyzers.dynamodb_analyzer as _a2
        import aws_cost_scout.analyzers.recommendations as _a3
        import aws_cost_scout.collectors.documentdb as _c1
        import aws_cost_scout.collectors.dynamodb as _c2
        import aws_cost_scout.collectors.dynamodb_documentdb_base as _c3
        import aws_cost_scout.pricing.dynamodb_documentdb_price_list as _p1
        quiet = Console(stderr=True, quiet=True)
        for m in (_a1, _a2, _a3, _c1, _c2, _c3, _p1):
            m.console = quiet
