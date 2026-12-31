"""report/pdf_out.py: the PDF renders from a saved report (needs reportlab)."""

import json
from pathlib import Path

import pytest

pytest.importorskip("reportlab")

from aws_cost_scout.report.pdf_out import _t, write_pdf  # noqa: E402

SAMPLE = Path(__file__).parent / "mock_data" / "report_sample.json"


def _report():
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def test_full_pdf_is_written(tmp_path):
    out = write_pdf(_report(), tmp_path / "report.pdf")
    data = out.read_bytes()
    assert data[:5] == b"%PDF-" and len(data) > 20_000


def test_summary_pdf_is_shorter(tmp_path):
    full = write_pdf(_report(), tmp_path / "full.pdf").stat().st_size
    short = write_pdf(_report(), tmp_path / "short.pdf", details=False).stat().st_size
    assert short < full


def test_empty_report_still_renders(tmp_path):
    r = _report()
    r["resources"], r["commitments"] = [], None
    r["summary"].update(kept=0, estimated_monthly_savings=0, estimated_yearly_savings=0,
                        sum_of_all_findings_monthly=0)
    assert write_pdf(r, tmp_path / "empty.pdf").exists()


def test_text_is_safe_for_helvetica():
    assert _t("CPU p99 ≥ 40% → db.t4g & <b>") == "CPU p99 &gt;= 40% -&gt; db.t4g &amp; &lt;b&gt;"
    assert _t(None) == "—"
