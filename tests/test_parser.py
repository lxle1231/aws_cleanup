import os
from pathlib import Path

import pytest

from app.parser import ReportError, parse_report
from test_app import cost_row, make_report, sh_row

# A real weekly report holds account data and must not be committed to this
# public repository. Point AWS_CLEANUP_SAMPLE at one to also test against it.
REAL = os.environ.get("AWS_CLEANUP_SAMPLE")


def test_parses_synthetic_report(tmp_path):
    p = tmp_path / "r.xlsx"
    p.write_bytes(make_report(
        [cost_row("vol-0aaaaaaaaaaaaaaaa"), cost_row("vol-0bbbbbbbbbbbbbbbb", region="us-east-2")],
        [sh_row("sg-0123", "EC2.19"), sh_row("sg-0123", "EC2.13"), sh_row("sg-0456", "Lambda.3")],
    ))
    r = parse_report(str(p))
    assert r.summary() == {"cost": 2, "securityhub": 3, "guardduty": 0}
    assert r.generated == "2026-12-07 11:31"
    assert [i.fix for i in r.items if i.source == "cost"] == ["delete-volume", "delete-volume"]
    assert [i.resource_id for i in r.items if i.fix == "revoke-open-ingress"] == ["sg-0123", "sg-0123"]
    assert not [i for i in r.items if i.action == "Lambda.3" and i.actionable]


@pytest.mark.skipif(not REAL, reason="set AWS_CLEANUP_SAMPLE to a real report to run")
def test_parses_real_report():
    r = parse_report(REAL)
    assert r.summary()["cost"] > 0 or r.summary()["securityhub"] > 0
    assert all(i.resource_id for i in r.items if i.actionable)


def test_rejects_other_files(tmp_path):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active.title = "Something else"
    p = tmp_path / "x.xlsx"
    wb.save(p)
    with pytest.raises(ReportError):
        parse_report(str(p))
    bad = tmp_path / "bad.xlsx"
    bad.write_text("not excel")
    with pytest.raises(ReportError):
        parse_report(str(bad))
