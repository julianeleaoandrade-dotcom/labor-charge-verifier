from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from labor_charge_verifier.adjustment_claim import (ClaimData, check_adjustment_claim,
                                                    load_claim_data)
from labor_charge_verifier.common import InputError

ROOT = Path(__file__).resolve().parents[1]
STRADDLE = ROOT / "sample-data" / "straddle"
D = date.fromisoformat


def test_sample_produces_exactly_the_expected_findings(config):
    result = check_adjustment_claim(load_claim_data(STRADDLE), config)
    got = sorted((f.rule_id, f.employee_id, f.line_id, f.difference) for f in result.findings)
    assert got == [("PA-06", "S01", "C01", 10.40), ("PA-07", "S01", "C01", 7.20),
                   ("PA-07", "S01", "C02", 12.00), ("PA-08", "S04", "C07", None)]
    whole = [f for f in result.findings if f.rule_id == "PA-06"][0]
    assert "applied to the whole pay period" in whole.description
    assert "2026-02-16 (8 h); 2026-02-17 (8 h)" in whole.description


def test_trace_shows_hours_baseline_and_records_for_every_line(config):
    trace = check_adjustment_claim(load_claim_data(STRADDLE), config).trace.set_index("line_id")
    assert list(trace.index) == ["C01", "C02", "C03", "C04", "C05", "C06", "C07"]
    c01 = trace.loc["C01"]
    assert (c01["hours_before_effective_date"], c01["hours_on_or_after_effective_date"]) == (16, 24)
    assert c01["baseline_rate"] == 17.50
    assert c01["prior_rate_paid_source"] == "payroll week 2026-02-08 to 2026-02-14"
    assert c01["allowable_increase_per_hour"] == pytest.approx(0.35)
    assert (c01["amount_claimed"], c01["amount_supported"]) == (26.00, 8.40)
    assert trace.loc["C03", "baseline_reason"].startswith("prior WD rate")
    assert trace.loc["C07", "baseline_reason"].startswith("no payroll week before")
    # The line amounts reconcile with the findings: claimed - supported = findings total.
    assert round(trace["difference"].sum(), 2) == 29.60


def make_data(hours_claimed, increase, prior_paid=17.50, new_paid=17.85):
    wd = pd.DataFrame([{"occupation_code": "11150", "occupation_title": "Janitor",
                        "prior_wd_rate": 17.20, "new_wd_rate": 17.85,
                        "new_wd_effective_date": D("2026-02-18")}])
    claim = pd.DataFrame([{"line_id": "L1", "employee_id": "A", "occupation_code": "11150",
                           "period_start": D("2026-02-15"), "period_end": D("2026-02-21"),
                           "hours_claimed": hours_claimed,
                           "increase_per_hour_claimed": increase}])
    timesheets = pd.DataFrame([{"employee_id": "A", "post_id": "P1", "work_date": D(d),
                                "hours": 8.0} for d in ("2026-02-16", "2026-02-17",
                                                        "2026-02-18", "2026-02-19",
                                                        "2026-02-20")])
    payroll = pd.DataFrame([
        {"employee_id": "A", "week_start": D("2026-02-08"), "week_end": D("2026-02-14"),
         "regular_hours": 40.0, "overtime_hours": 0.0, "paid_leave_hours": 0.0,
         "hourly_rate_paid": prior_paid, "overtime_rate_paid": prior_paid * 1.5, "hw_paid": 0.0},
        {"employee_id": "A", "week_start": D("2026-02-22"), "week_end": D("2026-02-28"),
         "regular_hours": 40.0, "overtime_hours": 0.0, "paid_leave_hours": 0.0,
         "hourly_rate_paid": new_paid, "overtime_rate_paid": new_paid * 1.5, "hw_paid": 0.0},
    ])
    return ClaimData(wd, claim, timesheets, payroll)


def test_correct_claim_has_no_findings(config):
    assert check_adjustment_claim(make_data(24, 0.35), config).findings == []


@pytest.mark.parametrize("hours,increase", [(40, 0.65), (16, 0.65), (40, 0.20), (16, 0.20)])
def test_findings_always_add_up_to_claimed_minus_supported(config, hours, increase):
    result = check_adjustment_claim(make_data(hours, increase), config)
    supported = 24 * 0.35
    total = sum(f.difference for f in result.findings if f.difference is not None)
    assert round(total, 2) == round(hours * increase - supported, 2)


def test_underclaimed_hours_are_reported(config):
    result = check_adjustment_claim(make_data(16, 0.35), config)
    assert [(f.rule_id, f.direction, f.difference) for f in result.findings] == [
        ("PA-06", "underbilled", -2.80)]


def test_baseline_is_prior_wd_when_paid_rate_was_not_above_it(config):
    result = check_adjustment_claim(make_data(24, 0.65, prior_paid=17.20), config)
    assert result.findings == []
    assert result.trace.iloc[0]["allowable_increase_per_hour"] == pytest.approx(0.65)


def test_unknown_occupation_is_a_clear_error(tmp_path):
    for f in STRADDLE.glob("*.csv"):
        (tmp_path / f.name).write_bytes(f.read_bytes())
    claim = tmp_path / "adjustment_claim.csv"
    claim.write_text(claim.read_text().replace(",S01,11150,", ",S01,99999,", 1))
    with pytest.raises(InputError, match="99999"):
        load_claim_data(tmp_path)


def test_cli_writes_findings_and_trace(tmp_path, capsys):
    from labor_charge_verifier.cli import main
    assert main(["check-adjustment-claim", "--data", str(STRADDLE), "--out", str(tmp_path)]) == 0
    assert "4 findings" in capsys.readouterr().out
    assert (tmp_path / "adjustment_claim_trace.csv").is_file()
    report = (tmp_path / "adjustment_claim_report.md").read_text()
    assert "Claim lines: hours, baseline and records" in report


def test_expected_findings_document_states_the_sample_totals(config):
    trace = check_adjustment_claim(load_claim_data(STRADDLE), config).trace
    text = (ROOT / "sample-data" / "EXPECTED_FINDINGS.md").read_text()
    claimed, supported = trace["amount_claimed"].sum(), trace["amount_supported"].sum()
    assert f"claimed USD {claimed:,.2f}, supported USD {supported:,.2f}" in text
