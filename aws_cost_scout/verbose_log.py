"""
verbose_log.py
--------------
VerboseLogger — renders a step-by-step pipeline trace when the user passes
--verbose to the `analyze` command.

All output is written to stderr so that --verbose --json still produces
clean JSON on stdout.

When VerboseLogger is constructed it also silences the terse module-level
console prints in every collector and analyzer module; those one-liners are
redundant when the full trace is already printed here.
"""

from rich import box
from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from aws_cost_scout.analyzers.base_analyzer import RDS_MONTHLY_PRICE, RDS_DOWNSIZE_MAP
from aws_cost_scout.analyzers.idle_detector import (
    CPU_IDLE_THRESHOLD,
    CONN_IDLE_THRESHOLD,
)
from aws_cost_scout.analyzers.overprovisioned import CPU_OVERPROVISIONED_THRESHOLD

# Colour per layer
_LAYER_COLOR = {1: "bright_cyan", 2: "bright_magenta", 3: "bright_green"}

_SEVERITY_COLOR = {"HIGH": "bold red", "MEDIUM": "yellow", "LOW": "dim green"}


# ---------------------------------------------------------------------------
# Module-level stat helpers (mirror BaseAnalyzer's statics)
# ---------------------------------------------------------------------------

def _avg(series: list[dict], key: str = "average") -> float:
    if not series:
        return 0.0
    return sum(dp[key] for dp in series) / len(series)


def _peak(series: list[dict], key: str = "average") -> float:
    if not series:
        return 0.0
    return max(dp[key] for dp in series)


# ---------------------------------------------------------------------------
# VerboseLogger
# ---------------------------------------------------------------------------

class VerboseLogger:
    """Writes the three-layer pipeline trace to stderr."""

    def __init__(self) -> None:
        self.vc = Console(stderr=True)
        self._silence_noise()

    # ------------------------------------------------------------------
    # Section separators
    # ------------------------------------------------------------------

    def section_header(self, layer: int, title: str) -> None:
        """Print a bold, coloured full-width rule marking a new layer."""
        color = _LAYER_COLOR.get(layer, "white")
        self.vc.print()
        self.vc.print(Rule(
            f"[bold {color}][ LAYER {layer} ]  {title}[/bold {color}]",
            style=color,
        ))
        self.vc.print()

    # ------------------------------------------------------------------
    # LAYER 1 — Data Collection
    # ------------------------------------------------------------------

    def layer1_db_status(self, mock: bool) -> None:
        mode = "[dim](mock mode)[/dim]" if mock else "[green](live)[/green]"
        self.vc.print(f"  [bold cyan]▶  DatabaseCollector[/bold cyan]  {mode}")
        self.vc.print()

    def layer1_rds_table(self, db_data: dict) -> None:
        instances = db_data.get("rds", [])
        self.vc.print(
            f"  [bold green]✓[/bold green]  DatabaseCollector complete — "
            f"[bold]{len(instances)}[/bold] RDS instance(s) collected\n"
        )

        tbl = Table(
            box=box.ROUNDED,
            show_lines=True,
            title="[bold white]Collected RDS Instances[/bold white]",
            header_style="bold white on grey23",
            padding=(0, 1),
        )
        tbl.add_column("Instance ID",  style="cyan",       min_width=26)
        tbl.add_column("Type",         style="white",      width=14)
        tbl.add_column("Engine",       style="white",      width=10)
        tbl.add_column("Status",                           width=12)
        tbl.add_column("Monthly Cost", style="bold green", width=14, justify="right")

        for inst in instances:
            status = inst.get("status", "")
            sty    = "green" if status == "available" else "yellow"
            cost   = RDS_MONTHLY_PRICE.get(inst["class"], 0.0)
            tbl.add_row(
                inst["id"],
                inst["class"],
                inst["engine"],
                f"[{sty}]{status}[/{sty}]",
                f"${cost:.2f}",
            )

        self.vc.print(tbl)
        self.vc.print()

    def layer1_cloudwatch_status(self) -> None:
        self.vc.print(
            "  [bold cyan]▶  CloudWatchCollector[/bold cyan]  "
            "[dim](7-day look-back, daily granularity)[/dim]"
        )
        self.vc.print()

    def layer1_cloudwatch_table(self, db_data: dict, metrics: dict) -> None:
        instances = db_data.get("rds", [])
        self.vc.print(
            f"  [bold green]✓[/bold green]  CloudWatchCollector complete — "
            f"metrics for [bold]{len(metrics)}[/bold] resource(s)\n"
        )

        tbl = Table(
            box=box.ROUNDED,
            show_lines=True,
            title="[bold white]CloudWatch Metrics — 7-day Window[/bold white]",
            header_style="bold white on grey23",
            padding=(0, 1),
        )
        tbl.add_column("Instance ID",  style="cyan", min_width=26)
        tbl.add_column("Avg CPU",      width=10, justify="right")
        tbl.add_column("Peak CPU",     width=10, justify="right")
        tbl.add_column("Avg Conns",    width=12, justify="right")
        tbl.add_column("Free Storage", width=14, justify="right")

        for inst in instances:
            rid = inst["id"]
            m   = metrics.get(rid, {})

            avg_cpu     = _avg(m.get("CPUUtilization", []))
            peak_cpu    = _peak(m.get("CPUUtilization", []))
            avg_conn    = _avg(m.get("DatabaseConnections", []))
            avg_stor_gb = _avg(m.get("FreeStorageSpace", [])) / 1e9

            # Colour avg CPU by scenario
            if avg_cpu < CPU_IDLE_THRESHOLD:
                cpu_str = f"[bold red]{avg_cpu:.1f}%[/bold red]"
            elif peak_cpu < CPU_OVERPROVISIONED_THRESHOLD:
                cpu_str = f"[yellow]{avg_cpu:.1f}%[/yellow]"
            else:
                cpu_str = f"[green]{avg_cpu:.1f}%[/green]"

            tbl.add_row(
                rid,
                cpu_str,
                f"{peak_cpu:.1f}%",
                f"{avg_conn:.1f}",
                f"{avg_stor_gb:.1f} GB" if avg_stor_gb > 0 else "—",
            )

        self.vc.print(tbl)
        self.vc.print()

    # ------------------------------------------------------------------
    # LAYER 2 — Analysis Engine
    # ------------------------------------------------------------------

    def layer2_resource_rules(self, db_data: dict, metrics: dict) -> None:
        """Evaluate and display every rule for every RDS instance."""
        for inst in db_data.get("rds", []):
            self._layer2_single(inst, metrics)

    def _layer2_single(self, inst: dict, metrics: dict) -> None:
        rid        = inst["id"]
        inst_class = inst["class"]
        m          = metrics.get(rid, {})

        avg_cpu  = _avg(m.get("CPUUtilization", []))
        peak_cpu = _peak(m.get("CPUUtilization", []))
        avg_conn = _avg(m.get("DatabaseConnections", []))

        cpu_idle  = avg_cpu  < CPU_IDLE_THRESHOLD
        conn_idle = avg_conn < CONN_IDLE_THRESHOLD
        overprov  = peak_cpu < CPU_OVERPROVISIONED_THRESHOLD
        target    = RDS_DOWNSIZE_MAP.get(inst_class)

        # Resource sub-header
        self.vc.print(Rule(
            f"[bold white]{rid}[/bold white]  [dim]{inst_class}[/dim]",
            style="white",
        ))
        self.vc.print()

        # ── Idle Detector ──────────────────────────────────────────────
        self.vc.print("  [bold bright_cyan]Idle Detector[/bold bright_cyan]\n")

        self._rule(
            name="CPU Utilization (7-day avg)",
            value=f"{avg_cpu:.2f}%",
            threshold=f"< {CPU_IDLE_THRESHOLD}%",
            triggered=cpu_idle,
            label="CPU is idle",
        )
        self._rule(
            name="Database Connections (7-day avg)",
            value=f"{avg_conn:.2f}",
            threshold=f"< {CONN_IDLE_THRESHOLD}",
            triggered=conn_idle,
            label="No connections",
        )

        if cpu_idle or conn_idle:
            n_fired  = int(cpu_idle) + int(conn_idle)
            sev      = "HIGH" if (cpu_idle and conn_idle) else "MEDIUM"
            sev_col  = _SEVERITY_COLOR[sev]
            cost     = RDS_MONTHLY_PRICE.get(inst_class, 0.0)
            self.vc.print(
                f"  [dim]→[/dim]  Severity  [{sev_col}]{sev}[/{sev_col}]"
                f"  [dim]({n_fired}/2 rules fired)[/dim]"
            )
            self.vc.print(
                f"  [dim]→[/dim]  Finding   [bold yellow]IDLE[/bold yellow]"
                f"  ·  saves [bold green]${cost:.2f}[/bold green]/month"
            )
        else:
            self.vc.print("  [dim]→  No IDLE finding[/dim]")

        self.vc.print()

        # ── Over-Provisioned Detector ──────────────────────────────────
        self.vc.print("  [bold bright_cyan]Over-Provisioned Detector[/bold bright_cyan]\n")

        self._rule(
            name="Peak CPU Utilization (7-day max)",
            value=f"{peak_cpu:.2f}%",
            threshold=f"< {CPU_OVERPROVISIONED_THRESHOLD}%",
            triggered=overprov,
            label="Headroom available",
        )

        if overprov and target:
            delta = (
                RDS_MONTHLY_PRICE.get(inst_class, 0.0)
                - RDS_MONTHLY_PRICE.get(target, 0.0)
            )
            self.vc.print(
                f"  [dim]→[/dim]  Downsize  "
                f"[cyan]{inst_class}[/cyan] [dim]→[/dim] [bold cyan]{target}[/bold cyan]"
            )
            self.vc.print("  [dim]→[/dim]  Severity  [yellow]MEDIUM[/yellow]")
            self.vc.print(
                f"  [dim]→[/dim]  Finding   [bold yellow]OVER_PROVISIONED[/bold yellow]"
                f"  ·  saves [bold green]${delta:.2f}[/bold green]/month"
            )
        elif overprov and not target:
            self.vc.print(
                "  [dim]→  Already at smallest class — no downsize path[/dim]"
            )
        else:
            self.vc.print("  [dim]→  No OVER_PROVISIONED finding[/dim]")

        self.vc.print()

    def _rule(
        self,
        name: str,
        value: str,
        threshold: str,
        triggered: bool,
        label: str = "",
    ) -> None:
        """Print a single rule evaluation line."""
        icon    = "[bold green]✓[/bold green]" if triggered else "[bold red]✗[/bold red]"
        outcome = (
            "[bold green]TRIGGERED[/bold green]"
            + (f"  [dim]({label})[/dim]" if label else "")
            if triggered
            else "[dim]not triggered[/dim]"
        )
        self.vc.print(f"  {icon}  [bold]{name}[/bold]")
        self.vc.print(
            f"       value [bold white]{value:<10}[/bold white]"
            f"  threshold [dim]{threshold}[/dim]"
        )
        self.vc.print(f"       → {outcome}")
        self.vc.print()

    # ------------------------------------------------------------------
    # LAYER 3 — Recommendations
    # ------------------------------------------------------------------

    def layer3_merge_sort(self, report) -> None:
        total = report.count_idle + report.count_overprovisioned

        self.vc.print("  [bold]Merging findings from all analyzers:[/bold]\n")
        self.vc.print(
            f"    [cyan]IdleDetector[/cyan]              [dim]→[/dim]"
            f"  [bold]{report.count_idle}[/bold] finding(s)"
        )
        self.vc.print(
            f"    [cyan]OverprovisionedDetector[/cyan]   [dim]→[/dim]"
            f"  [bold]{report.count_overprovisioned}[/bold] finding(s)"
        )
        self.vc.print(
            f"    [dim]Total before sort[/dim]            [dim]→[/dim]"
            f"  [bold]{total}[/bold] finding(s)"
        )
        self.vc.print()
        self.vc.print(
            "  [bold]Sorting[/bold]  "
            "[dim]HIGH → MEDIUM → LOW, then alphabetically by resource ID:[/dim]\n"
        )

        for i, f in enumerate(report.findings, 1):
            sev_col = _SEVERITY_COLOR.get(f.severity, "white")
            self.vc.print(
                f"    {i}.  [{sev_col}]{f.severity:<8}[/{sev_col}]"
                f"  [cyan]{f.resource_id:<30}[/cyan]"
                f"  [dim]{f.issue_type}[/dim]"
            )

        self.vc.print()
        self.vc.print(
            f"  [bold]Final report ready:[/bold]  "
            f"[bold]{len(report.findings)}[/bold] finding(s)  ·  "
            f"[bold green]${report.total_monthly_savings:.2f}[/bold green] "
            f"potential savings/month"
        )
        self.vc.print()

    # ------------------------------------------------------------------
    # Internal: silence analyzer noise
    # ------------------------------------------------------------------

    @staticmethod
    def _silence_noise() -> None:
        """Replace module-level consoles with quiet ones.

        VerboseLogger owns all stderr output; the terse status lines
        from each module are redundant noise in verbose mode.
        """
        import aws_cost_scout.analyzers.recommendations as _rec
        import aws_cost_scout.analyzers.idle_detector   as _idle
        import aws_cost_scout.analyzers.overprovisioned as _overprov
        import aws_cost_scout.collectors.base_collector as _bc
        import aws_cost_scout.collectors.databases      as _dbc
        import aws_cost_scout.collectors.cloudwatch     as _cwc

        _q = Console(stderr=True, quiet=True)
        _rec.console    = _q
        _idle.console   = _q
        _overprov.console = _q
        _bc.console     = _q
        _dbc.console    = _q
        _cwc.console    = _q
