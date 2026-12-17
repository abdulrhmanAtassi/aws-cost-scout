"""
report/pdf_out.py
-----------------
Turns the JSON report (report/json_out.py) into a PDF.

    from aws_cost_scout.report.pdf_out import write_pdf
    write_pdf(report_dict, "report.pdf")

    aws-cost-scout scan --mock --service rds --service aurora --pdf report.pdf
    aws-cost-scout pdf report.json -o report.pdf          # from a saved JSON report

The PDF reads only the report dict, never the engine, so the terminal output,
the JSON file and the PDF always show the same numbers.

Layout:
  1. Summary          totals, savings by service, savings by action type
  2. Top savings      the largest recommendations across all services
  3. One section per service: recommendations table, then each finding with
                      its evidence (observed vs limit), action and constraints
  4. Warnings and performance fixes (no saving counted)
  5. Commitments      RI / Database Savings Plans / DynamoDB reserved capacity
  6. Not counted      alternatives and rules that could not be evaluated
  7. Method           pricing basis, de-duplication, confidence, limitations

Uses only reportlab's built-in Helvetica, so it renders the same on any
machine; characters outside that font are replaced (>=, ->, ~ ...).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.graphics.shapes import Drawing, Rect, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    CondPageBreak, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

# ----------------------------------------------------------------------
# look
# ----------------------------------------------------------------------

INK = colors.HexColor("#1F2933")
MUTED = colors.HexColor("#616E7C")
LINE = colors.HexColor("#D9DEE4")
SOFT = colors.HexColor("#F3F5F7")
ACCENT = colors.HexColor("#1D4E89")
GOOD = colors.HexColor("#1E7F4F")
SEV_COLOR = {"HIGH": colors.HexColor("#B42318"), "MEDIUM": colors.HexColor("#B54708"),
             "LOW": colors.HexColor("#3B7D4F")}
SERVICE_NAME = {"rds": "Amazon RDS", "aurora": "Amazon Aurora", "dynamodb": "Amazon DynamoDB",
                "documentdb": "Amazon DocumentDB", "opensearch": "Amazon OpenSearch Service"}
SERVICE_COLOR = {"rds": colors.HexColor("#1D4E89"), "aurora": colors.HexColor("#6B4FA0"),
                 "dynamodb": colors.HexColor("#1E7F4F"), "documentdb": colors.HexColor("#B54708"),
                 "opensearch": colors.HexColor("#8A6D3B")}

PAGE_W, PAGE_H = A4
MARGIN = 16 * mm
CONTENT_W = PAGE_W - 2 * MARGIN

_ss = getSampleStyleSheet()
S = {
    "title":  ParagraphStyle("title", parent=_ss["Title"], fontName="Helvetica-Bold", fontSize=22,
                             leading=26, textColor=INK, alignment=0, spaceAfter=2),
    "sub":    ParagraphStyle("sub", fontName="Helvetica", fontSize=10, leading=13, textColor=MUTED),
    "h1":     ParagraphStyle("h1", fontName="Helvetica-Bold", fontSize=15, leading=19, textColor=ACCENT,
                             spaceBefore=4, spaceAfter=6),
    "h2":     ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=11.5, leading=15, textColor=INK,
                             spaceBefore=8, spaceAfter=4),
    "body":   ParagraphStyle("body", fontName="Helvetica", fontSize=9, leading=12, textColor=INK),
    "small":  ParagraphStyle("small", fontName="Helvetica", fontSize=7.8, leading=10, textColor=MUTED),
    "cell":   ParagraphStyle("cell", fontName="Helvetica", fontSize=7.8, leading=9.6, textColor=INK),
    "cellb":  ParagraphStyle("cellb", fontName="Helvetica-Bold", fontSize=7.8, leading=9.6, textColor=INK),
    "cellr":  ParagraphStyle("cellr", fontName="Helvetica", fontSize=7.8, leading=9.6, textColor=INK,
                             alignment=TA_RIGHT),
    "head":   ParagraphStyle("head", fontName="Helvetica-Bold", fontSize=7.6, leading=9.4,
                             textColor=colors.white),
    "headr":  ParagraphStyle("headr", fontName="Helvetica-Bold", fontSize=7.6, leading=9.4,
                             textColor=colors.white, alignment=TA_RIGHT),
    "kpi":    ParagraphStyle("kpi", fontName="Helvetica-Bold", fontSize=16, leading=19, textColor=INK),
    "kpil":   ParagraphStyle("kpil", fontName="Helvetica", fontSize=7.8, leading=10, textColor=MUTED),
}

# characters Helvetica (WinAnsi) cannot draw -> plain equivalents
_REPLACE = {"≥": ">=", "≤": "<=", "→": "->", "←": "<-", "≈": "~", "−": "-", "⚠": "!", "✓": "ok",
            "✗": "x", "…": "...", "‑": "-", " ": " ", " ": " ", "≠": "!="}


def _t(v) -> str:
    """Any value -> text Helvetica can render, XML-escaped for Paragraph."""
    if v is None:
        return "—"
    if isinstance(v, float):
        v = f"{v:,.2f}".rstrip("0").rstrip(".") if abs(v) < 1e6 else f"{v:,.0f}"
    s = str(v)
    for a, b in _REPLACE.items():
        s = s.replace(a, b)
    s = s.encode("cp1252", errors="replace").decode("cp1252")
    return escape(s)


def _p(text, style="cell") -> Paragraph:
    return Paragraph(text if isinstance(text, str) and text.startswith("<") else _t(text), S[style])


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _money(v, digits=2) -> str:
    return "—" if v is None else f"${v:,.{digits}f}"


def _sev(sev: str) -> Paragraph:
    c = SEV_COLOR.get(sev, MUTED)
    return Paragraph(f'<font color="{c.hexval()}"><b>{_t(sev)}</b></font>', S["cell"])


def _table(rows, widths, *, header=True, zebra=True, right_cols=()) -> Table:
    t = Table(rows, colWidths=widths, repeatRows=1 if header else 0)
    style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, LINE),
    ]
    if header:
        style += [("BACKGROUND", (0, 0), (-1, 0), ACCENT), ("LINEBELOW", (0, 0), (-1, 0), 0, ACCENT)]
    if zebra:
        for i in range(1 if header else 0, len(rows)):
            if i % 2 == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), SOFT))
    t.setStyle(TableStyle(style))
    return t


def _head(*labels, right=()) -> list:
    return [Paragraph(_t(l), S["headr" if i in right else "head"]) for i, l in enumerate(labels)]


# ----------------------------------------------------------------------
# charts (plain reportlab shapes, no extra dependency)
# ----------------------------------------------------------------------

def _bars(items: list[tuple[str, float, colors.Color]], width=CONTENT_W, bar_h=13, label_w=120) -> Drawing:
    """Horizontal bars: [(label, value, colour)]."""
    gap, value_w = 6, 70
    h = max(1, len(items)) * (bar_h + gap)
    d = Drawing(width, h)
    top = max((v for _, v, _ in items), default=0) or 1
    track = width - label_w - value_w
    for i, (label, value, col) in enumerate(items):
        y = h - (i + 1) * (bar_h + gap) + gap / 2
        d.add(String(0, y + 3, _t(label).replace("&amp;", "&"), fontName="Helvetica", fontSize=8, fillColor=INK))
        d.add(Rect(label_w, y, track, bar_h, fillColor=SOFT, strokeColor=None))
        d.add(Rect(label_w, y, max(1.5, track * value / top), bar_h, fillColor=col, strokeColor=None))
        d.add(String(label_w + track + 6, y + 3, _money(value, 0), fontName="Helvetica-Bold", fontSize=8,
                     fillColor=INK))
    return d


def _kpis(cards: list[tuple[str, str]]) -> Table:
    row_v = [Paragraph(_t(v), S["kpi"]) for v, _ in cards]
    row_l = [Paragraph(_t(l), S["kpil"]) for _, l in cards]
    w = CONTENT_W / len(cards)
    t = Table([row_v, row_l], colWidths=[w] * len(cards))
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SOFT),
        ("LINEBEFORE", (1, 0), (-1, -1), 2, colors.white),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 8),
    ]))
    return t


# ----------------------------------------------------------------------
# page frame
# ----------------------------------------------------------------------

def _frame(report: dict):
    mode = "MOCK DATA" if report.get("mode") == "mock" else "LIVE SCAN"
    left = f"aws-cost-scout  ·  {report.get('region', '')}  ·  {mode}"

    def draw(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(MARGIN, PAGE_H - MARGIN + 4 * mm, PAGE_W - MARGIN, PAGE_H - MARGIN + 4 * mm)
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, PAGE_H - MARGIN + 5.5 * mm, left)
        canvas.drawRightString(PAGE_W - MARGIN, PAGE_H - MARGIN + 5.5 * mm,
                               f"Scanned {_date(report.get('scanned_at'))}")
        canvas.line(MARGIN, MARGIN - 5 * mm, PAGE_W - MARGIN, MARGIN - 5 * mm)
        canvas.drawString(MARGIN, MARGIN - 9 * mm, "Estimates use On-Demand list prices; verify before acting.")
        canvas.drawRightString(PAGE_W - MARGIN, MARGIN - 9 * mm, f"Page {doc.page}")
        canvas.restoreState()
    return draw


def _date(iso) -> str:
    try:
        return datetime.fromisoformat(str(iso)).strftime("%d %b %Y, %H:%M UTC")
    except (TypeError, ValueError):
        return str(iso or "")


# ----------------------------------------------------------------------
# sections
# ----------------------------------------------------------------------

def _all(report, key="recommendations"):
    """[(resource, finding)] for one finding list across all resources."""
    return [(r, f) for r in report["resources"] for f in r.get(key, [])]


def _summary(report: dict) -> list:
    s = report["summary"]
    services = report.get("services") or sorted({r["service"] for r in report["resources"]})
    out = [
        Paragraph("AWS Database Cost Review", S["title"]),
        Paragraph(_t(f"{', '.join(SERVICE_NAME.get(x, x) for x in services)}  ·  region {report.get('region')}  ·  "
                     f"{'mock data' if report.get('mode') == 'mock' else 'live scan'}  ·  "
                     f"scanned {_date(report.get('scanned_at'))}  ·  "
                     f"aws-cost-scout {report.get('tool', {}).get('version', '')}"), S["sub"]),
        Spacer(1, 10),
        _kpis([(_money(s["estimated_monthly_savings"]), "estimated savings per month"),
               (_money(s["estimated_yearly_savings"], 0), "per year"),
               (str(s["kept"]), "recommendations"),
               (str(s["resources_scanned"]), "resources scanned")]),
        Spacer(1, 6),
    ]
    if report.get("mode") == "mock":
        out.append(Paragraph("This report was produced from the tool's mock data set, not from a real AWS account.",
                             S["small"]))
    out.append(Paragraph(_t(f"Savings are counted once per resource after de-duplication (overlapping findings are "
                            f"listed as alternatives). Before de-duplication the findings add up to "
                            f"{_money(s['sum_of_all_findings_monthly'])}/month."), S["small"]))

    # by service
    by = defaultdict(lambda: {"res": 0, "rec": 0, "sav": 0.0, "warn": 0})
    for r in report["resources"]:
        b = by[r["service"]]
        b["res"] += 1
        b["rec"] += len(r["recommendations"])
        b["warn"] += len(r["performance_findings"])
        b["sav"] += r.get("estimated_monthly_savings") or 0
    order = [x for x in services if x in by] + [x for x in by if x not in services]
    out += [Paragraph("Savings by service", S["h2"]),
            _bars([(SERVICE_NAME.get(x, x), by[x]["sav"], SERVICE_COLOR.get(x, ACCENT)) for x in order]),
            Spacer(1, 6)]
    rows = [_head("Service", "Resources", "Recommendations", "Warnings", "Savings / month", "Share",
                  right=(1, 2, 3, 4, 5))]
    total = sum(by[x]["sav"] for x in order) or 1
    for x in order:
        b = by[x]
        rows.append([_p(SERVICE_NAME.get(x, x), "cellb"), _p(b["res"], "cellr"), _p(b["rec"], "cellr"),
                     _p(b["warn"], "cellr"), _p(_money(b["sav"]), "cellr"), _p(f"{b['sav'] / total:.0%}", "cellr")])
    rows.append([_p("Total", "cellb"), _p(sum(by[x]["res"] for x in order), "cellr"),
                 _p(sum(by[x]["rec"] for x in order), "cellr"), _p(sum(by[x]["warn"] for x in order), "cellr"),
                 _p(f"<b>{_money(s['estimated_monthly_savings'])}</b>", "cellr"), _p("100%", "cellr")])
    out.append(_table(rows, [52 * mm, 22 * mm, 30 * mm, 22 * mm, 30 * mm, CONTENT_W - 156 * mm]))

    # by action type
    acts = Counter()
    for _, f in _all(report):
        acts[f.get("action_type") or "Other"] += f.get("estimated_monthly_savings") or 0
    if acts:
        out += [Paragraph("Savings by type of action", S["h2"]),
                _bars([(a, v, ACCENT) for a, v in acts.most_common()], label_w=110)]
    return out


def _top(report: dict, n=12) -> list:
    recs = sorted(_all(report), key=lambda rf: rf[1].get("estimated_monthly_savings") or 0, reverse=True)[:n]
    if not recs:
        return [Paragraph("No savings found.", S["body"])]
    rows = [_head("#", "Resource", "Service", "Rule", "Recommendation", "Action", "Conf.", "Savings / mo",
                  right=(7,))]
    for i, (r, f) in enumerate(recs, 1):
        rows.append([_p(i), _p(r["id"], "cellb"), _p(SERVICE_NAME.get(r["service"], r["service"]).replace("Amazon ", "")),
                     _p(f["rule_id"]), _p(f["title"]), _p(f.get("action_type")), _p(f["confidence"]),
                     _p(_money(f["estimated_monthly_savings"]), "cellr")])
    share = sum(f["estimated_monthly_savings"] or 0 for _, f in recs) / (report["summary"]["estimated_monthly_savings"] or 1)
    return [Paragraph(f"Top {len(recs)} savings", S["h1"]),
            Paragraph(_t(f"These {len(recs)} recommendations are {share:.0%} of the estimated total."), S["small"]),
            Spacer(1, 4),
            _table(rows, [7 * mm, 34 * mm, 23 * mm, 10 * mm, CONTENT_W - 138 * mm, 24 * mm, 15 * mm, 25 * mm])]


def _finding_block(r: dict, f: dict) -> list:
    sev = SEV_COLOR.get(f["severity"], MUTED).hexval()
    sav = f.get("estimated_monthly_savings")
    sav_txt = (f"{_money(sav)}/month" if sav is not None
               else "no saving yet (warning)" if f.get("kind") == "warning" else "no saving (performance fix)")
    title = Paragraph(
        f'<font color="{sev}"><b>{_t(f["rule_id"])}</b></font>&nbsp;&nbsp;<b>{_t(f["title"])}</b>'
        f'&nbsp;&nbsp;<font color="{MUTED.hexval()}">{_t(r["id"])}</font>', S["body"])
    days = f.get("lookback_days") or 0
    data = f"{days} days of data" if days else "configuration check"
    meta = Paragraph(_t(f"{f['severity']} severity  ·  {f['confidence']} confidence  ·  "
                        f"{data}  ·  {f.get('action_type', '')}  ·  ") +
                     f"<b>{_t(sav_txt)}</b>", S["small"])
    ev_rows = [_head("Signal", "Observed", "Limit / reference")]
    for e in f.get("evidence", []):
        ev_rows.append([_p(e["signal"], "cellb"), _p(e["observed"]), _p(e["limit"])])
    parts = [title, meta, Spacer(1, 3)]
    if len(ev_rows) > 1:
        parts.append(_table(ev_rows, [48 * mm, 70 * mm, CONTENT_W - 118 * mm]))
    parts.append(Spacer(1, 3))
    parts.append(Paragraph("<b>Action:</b> " + _t(f.get("action")), S["body"]))
    parts += _ai_block(f.get("ai"))
    for c in f.get("constraints", []):
        parts.append(Paragraph("<b>!</b>&nbsp;" + _t(c), S["small"]))
    if f.get("provenance"):
        parts.append(Paragraph("<i>Basis:</i> " + _t(f["provenance"]), S["small"]))
    parts.append(Spacer(1, 9))
    # keep the title, meta and evidence together; long constraint lists may flow on
    return [KeepTogether(parts[:4]), *parts[4:]]


def _ai_block(ai: dict | None) -> list:
    """The AI explanation (scan --ai): priority, explanation, steps and the notes it used."""
    if not ai or ai.get("error"):
        return []
    pri = ai.get("priority", "")
    col = {"high": SEV_COLOR["HIGH"], "medium": SEV_COLOR["MEDIUM"], "low": SEV_COLOR["LOW"]}.get(pri, MUTED)
    rows = [[Paragraph(f'<b>AI explanation</b> &nbsp; <font color="{col.hexval()}"><b>{_t(pri.upper())} priority</b></font>',
                       S["body"])],
            [Paragraph(_t(ai.get("explanation")), S["body"])]]
    for i, step in enumerate(ai.get("steps") or [], 1):
        rows.append([Paragraph(f"{i}. " + _t(step), S["body"])])
    used = ", ".join(ai.get("sources") or []) or "none"
    foot = f"Model: {ai.get('model', '')}  ·  grounded in notes: {used}"
    if ai.get("similar_patterns"):
        foot += f"  ·  {len(ai['similar_patterns'])} similar past finding(s)"
    if not ai.get("numbers_checked", True):
        foot += "  ·  ! contains amounts not in the finding: trust the evidence above"
    rows.append([Paragraph(_t(foot), S["small"])])
    t = Table(rows, colWidths=[CONTENT_W])
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EEF3FA")),
                           ("LINEBEFORE", (0, 0), (0, -1), 2.5, ACCENT),
                           ("LEFTPADDING", (0, 0), (-1, -1), 7), ("TOPPADDING", (0, 0), (-1, -1), 2),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
    return [Spacer(1, 4), t]


def _service(report: dict, service: str, details: bool) -> list:
    res = [r for r in report["resources"] if r["service"] == service]
    recs = [(r, f) for r in res for f in r["recommendations"]]
    total = sum(r.get("estimated_monthly_savings") or 0 for r in res)
    types = Counter(r["resource_type"] for r in res)
    out = [PageBreak(),
           Paragraph(SERVICE_NAME.get(service, service), S["h1"]),
           Paragraph(_t(f"{len(res)} resources scanned ({', '.join(_count(n, t) for t, n in types.most_common())})  ·  "
                        f"{len(recs)} recommendations  ·  {_money(total)}/month"), S["sub"]),
           Spacer(1, 6)]
    if not recs:
        return out + [Paragraph("No savings found for this service.", S["body"])]
    rows = [_head("Resource", "Type", "Rule", "Recommendation", "Severity", "Conf.", "Savings / mo", right=(6,))]
    for r, f in sorted(recs, key=lambda rf: rf[1].get("estimated_monthly_savings") or 0, reverse=True):
        rows.append([_p(r["id"], "cellb"), _p(r["resource_type"]), _p(f["rule_id"]), _p(f["title"]),
                     _sev(f["severity"]), _p(f["confidence"]), _p(_money(f["estimated_monthly_savings"]), "cellr")])
    out.append(_table(rows, [40 * mm, 20 * mm, 11 * mm, CONTENT_W - 128 * mm, 17 * mm, 15 * mm, 25 * mm]))
    if details:
        out += [Paragraph("Findings in detail", S["h2"])]
        for r, f in sorted(recs, key=lambda rf: rf[1].get("estimated_monthly_savings") or 0, reverse=True):
            out += _finding_block(r, f)
    return out


def _warnings(report: dict, details: bool) -> list:
    items = _all(report, "performance_findings")
    if not items:
        return []
    out = [PageBreak(), Paragraph("Warnings and performance fixes", S["h1"]),
           Paragraph("These findings need action but save nothing today (an upcoming charge, a resource that is "
                     "too small, a setting to review). They are not part of the total.", S["small"]), Spacer(1, 4)]
    rows = [_head("Resource", "Service", "Rule", "Finding", "Kind", "Severity")]
    for r, f in items:
        rows.append([_p(r["id"], "cellb"), _p(SERVICE_NAME.get(r["service"], r["service"]).replace("Amazon ", "")),
                     _p(f["rule_id"]), _p(f["title"]), _p(f.get("kind") or "performance"), _sev(f["severity"])])
    out.append(_table(rows, [40 * mm, 24 * mm, 11 * mm, CONTENT_W - 117 * mm, 22 * mm, 20 * mm]))
    if details:
        out.append(Spacer(1, 8))
        for r, f in items:
            out += _finding_block(r, f)
    return out


def _commitments(report: dict) -> list:
    cm = report.get("commitments")
    if not cm:
        return []
    out = [CondPageBreak(70 * mm), Paragraph("Commitments", S["h1"]),
           Paragraph("Commitments are evaluated once for the whole account, after all other changes: an instance "
                     "that still has a delete or class change open waits until that change is done.", S["small"]),
           Spacer(1, 4)]
    rows = [_head("Item", "Value")]
    rows += [[_p("RDS / Aurora instances without RI or Savings Plan cover", "cellb"), _p(cm.get("findings", 0))],
             [_p("Suggested 1-year Database Savings Plan", "cellb"),
              _p(f"~${cm.get('suggested_commitment_per_hour', 0):.3f}/hour")],
             [_p("Active Database Savings Plans", "cellb"),
              _p("unknown (no permission)" if cm.get("active_database_savings_plans_per_hour") is None
                 else f"${cm['active_database_savings_plans_per_hour']:.2f}/hour")],
             [_p("Reserved Instance units owned", "cellb"),
              _p(", ".join(f"{k}: {v:g}" for k, v in (cm.get("ri_units_owned") or {}).items()) or "none")],
             [_p("Reserved Instance units unused", "cellb"),
              _p(", ".join(f"{k}: {v:g}" for k, v in (cm.get("ri_units_unused") or {}).items()) or "none")],
             [_p("Waiting for open changes", "cellb"),
              _p(", ".join(f"{k} ({v})" for k, v in (cm.get("skipped_for_open_changes") or {}).items()) or "none")]]
    dd = cm.get("dynamodb_documentdb") or {}
    rc = dd.get("dynamodb_reserved_capacity") or {}
    if rc:
        rows += [[_p("DynamoDB reserved capacity (D9)", "cellb"),
                  _p(_t(f"reserve {', '.join(f'{k} {v:g}' for k, v in (rc.get('reserve_units') or {}).items())} "
                        f"units for {len(rc.get('tables') or [])} tables, about {_money(rc.get('estimate_monthly'))}/month"))]]
    sp = dd.get("documentdb_savings_plans") or {}
    if sp:
        rows += [[_p("DocumentDB Savings Plans (C6)", "cellb"),
                  _p(f"{sp.get('findings', 0)} findings, suggested ~${sp.get('suggested_commitment_per_hour', 0):.3f}/hour")]]
    out.append(_table(rows, [75 * mm, CONTENT_W - 75 * mm], zebra=True))
    return out


def _not_counted(report: dict) -> list:
    alts = _all(report, "alternatives")
    ne = [(r, x) for r in report["resources"] for x in r.get("not_evaluated", [])]
    if not alts and not ne:
        return []
    out = [PageBreak(), Paragraph("Not counted", S["h1"])]
    if alts:
        out += [Paragraph("Alternatives", S["h2"]),
                Paragraph("Valid findings that overlap a kept recommendation on the same resource; counting both "
                          "would double the saving.", S["small"]), Spacer(1, 3)]
        rows = [_head("Resource", "Rule", "Finding", "Savings / mo", "Why not counted", right=(3,))]
        for r, f in alts:
            rows.append([_p(r["id"], "cellb"), _p(f["rule_id"]), _p(f["title"]),
                         _p(_money(f["estimated_monthly_savings"]), "cellr"), _p(f.get("not_counted_because"))])
        out.append(_table(rows, [38 * mm, 11 * mm, 48 * mm, 22 * mm, CONTENT_W - 119 * mm]))
    if ne:
        out += [Paragraph("Not evaluated", S["h2"]),
                Paragraph("Rules that did not have enough data to decide (too new, or too few days of metrics).",
                          S["small"]), Spacer(1, 3)]
        rows = [_head("Resource", "Rule", "Reason")]
        for r, x in ne:
            rows.append([_p(r["id"], "cellb"), _p(x["rule_id"]), _p(x["reason"])])
        out.append(_table(rows, [42 * mm, 14 * mm, CONTENT_W - 56 * mm]))
    return out


def _method(report: dict) -> list:
    basis = report.get("pricing_basis") or ""
    lines = [
        ("Data", "Configuration from the AWS describe APIs and 30 days of CloudWatch metrics at a 5-minute period "
                 "(longer windows where a rule needs them). Missing metrics are treated as missing, never as zero, "
                 "except DynamoDB counters, which CloudWatch omits when a table is idle."),
        ("Rules", "Thresholds come from the Data Foundations and Rule Catalog: [AWS] = published by AWS, "
                  "[Convention] = tool default. Every finding lists the observed value next to its limit."),
        ("Pricing", basis.replace("; ", ".  ")),
        ("De-duplication", "One answer per resource: a delete supersedes every other finding on it; otherwise one "
                           "change per cost component (instance, storage, backup, engine support, capacity) is kept, "
                           "the largest saving first. Overlapping findings are listed as alternatives."),
        ("Confidence", "HIGH / MEDIUM / LOW from how many days of data the rule saw against its minimum, default "
                       "and high-confidence windows (95% coverage counts as a full window)."),
        ("AI layer", "With scan --ai, each finding is turned into a short text, the closest AWS best-practice "
                     "notes and similar past findings are retrieved from a local Chroma vector database, and an "
                     "LLM (Amazon Bedrock) writes the explanation, priority and steps from that text only. "
                     "The rule engine's numbers are never changed; dollar amounts in the AI text are checked "
                     "against the finding." + (f" This report: {report['ai'].get('model', '')}, "
                     f"{report['ai'].get('explained', 0)} findings explained." if report.get("ai") else
                     " Not used for this report.")),
        ("Limits", "Savings are On-Demand list-price estimates before discounts, credits and taxes. Commitment "
                   "savings marked LOW confidence use AWS's published maximum discount until Reserved Instance "
                   "prices are available. Apply changes in a maintenance window after testing."),
    ]
    rows = [[_p(k, "cellb"), _p(v)] for k, v in lines]
    return [CondPageBreak(80 * mm), Paragraph("Method and assumptions", S["h1"]),
            _table(rows, [32 * mm, CONTENT_W - 32 * mm], header=False, zebra=True),
            Spacer(1, 6),
            Paragraph(_t(f"Report schema {report.get('schema_version', '')}, "
                         f"{report['summary'].get('metric_series', 0)} metric series, "
                         f"{report['summary'].get('findings', 0)} findings in total."), S["small"])]


# ----------------------------------------------------------------------
# entry point
# ----------------------------------------------------------------------

def build_story(report: dict, details: bool = True) -> list:
    services = report.get("services") or []
    present = [s for s in services if any(r["service"] == s for r in report["resources"])]
    present += sorted({r["service"] for r in report["resources"]} - set(present))
    story = _summary(report)
    story += [PageBreak()] + _top(report)
    story += _commitments(report)
    for svc in present:
        story += _service(report, svc, details)
    story += _warnings(report, details)
    story += _not_counted(report)
    story += _method(report)
    return story


def write_pdf(report: dict, path: str | Path, details: bool = True) -> Path:
    """Render the report dict to a PDF file and return its path."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN,
                            topMargin=MARGIN + 4 * mm, bottomMargin=MARGIN,
                            title="AWS Database Cost Review", author="aws-cost-scout",
                            subject=f"Cost review, {report.get('region', '')}")
    frame = _frame(report)
    doc.build(build_story(report, details), onFirstPage=frame, onLaterPages=frame)
    return path
