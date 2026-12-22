"""Module 4 - Adjustment claim lines across the new WD's effective date.

A price-adjustment claim under FAR 52.222-43 is often built from payroll,
pay period by pay period. When a pay period straddles the effective date of
the new wage determination (WD), only the hours worked on or after that date
carry the increase. A common error is a worksheet that applies the new rate to
the whole pay period.

For every claim line this module shows, with the records behind it:

- which hours fall before and on or after the effective date (from timesheets,
  with the dates);
- which rate was used as the baseline and why (the rate actually paid before
  the date, from payroll, or the prior WD rate if that is higher or no payroll
  week is available);
- the allowable increase per hour (FAR 52.222-43(d)) and the amount the
  records support, next to the amount claimed.

Dollar differences are split so that no dollar is counted twice: PA-06 values
extra hours at the increase claimed (they support no increase at all), and
PA-07 values the per-hour difference on the hours that do support an increase.
Together they equal the amount claimed minus the amount supported.

The amounts cover wages only. Fringe benefits and the accompanying taxes and
insurance are handled by the price-adjustment worksheet (Module 3).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd

from .common import Finding, InputError, cfg, read_csv, require_unique, to_float
from .invoice_check import TIMESHEET_COLUMNS, load_payroll
from .price_adjustment import allowable_wage_increase

WD_CHANGE_COLUMNS = ["occupation_code", "occupation_title", "prior_wd_rate", "new_wd_rate",
                     "new_wd_effective_date"]
CLAIM_COLUMNS = ["line_id", "employee_id", "occupation_code", "period_start", "period_end",
                 "hours_claimed", "increase_per_hour_claimed"]

TRACE_COLUMNS = [
    "line_id", "employee_id", "occupation_code", "period", "effective_date",
    "hours_before_effective_date", "dates_before", "hours_on_or_after_effective_date",
    "dates_on_or_after", "hours_claimed", "prior_wd_rate", "prior_rate_paid",
    "prior_rate_paid_source", "baseline_rate", "baseline_reason", "new_wd_rate",
    "new_rate_paid", "new_rate_paid_source", "allowable_increase_per_hour",
    "increase_per_hour_claimed", "amount_claimed", "amount_supported", "difference",
]


@dataclass
class ClaimData:
    wd_change: pd.DataFrame
    claim: pd.DataFrame
    timesheets: pd.DataFrame
    payroll: pd.DataFrame


@dataclass
class ClaimResult:
    findings: list[Finding]
    trace: pd.DataFrame


def load_claim_data(data_dir: str | Path) -> ClaimData:
    data_dir = Path(data_dir)
    wd_change = read_csv(data_dir / "wd_change.csv", WD_CHANGE_COLUMNS, ["new_wd_effective_date"])
    if wd_change.empty:
        raise InputError("wd_change.csv: no data rows. Add one row per occupation.")
    wd_change = to_float(wd_change, ["prior_wd_rate", "new_wd_rate"], "wd_change.csv")
    if wd_change["new_wd_effective_date"].isna().any():
        raise InputError("wd_change.csv: new_wd_effective_date is required on every row.")
    require_unique(wd_change, ["occupation_code"], "wd_change.csv")
    claim = read_csv(data_dir / "adjustment_claim.csv", CLAIM_COLUMNS,
                     ["period_start", "period_end"])
    if claim.empty:
        raise InputError("adjustment_claim.csv: no data rows. Add one row per claim line.")
    claim = to_float(claim, ["hours_claimed", "increase_per_hour_claimed"], "adjustment_claim.csv")
    require_unique(claim, ["line_id"], "adjustment_claim.csv")
    for column in ("period_start", "period_end"):
        if claim[column].isna().any():
            raise InputError(f"adjustment_claim.csv: {column} is required on every row.")
    bad = claim[claim["period_end"] < claim["period_start"]]
    if not bad.empty:
        raise InputError(f"adjustment_claim.csv: line {bad.iloc[0]['line_id']} ends before it "
                         "starts.")
    unknown = sorted(set(claim["occupation_code"]) - set(wd_change["occupation_code"]))
    if unknown:
        raise InputError(f"adjustment_claim.csv: occupation codes {unknown} are not in "
                         "wd_change.csv.")
    timesheets = read_csv(data_dir / "timesheets.csv", TIMESHEET_COLUMNS, ["work_date"])
    timesheets = to_float(timesheets, ["hours"], "timesheets.csv")
    payroll = load_payroll(data_dir)
    return ClaimData(wd_change, claim, timesheets, payroll)


def _dates(rows: pd.DataFrame) -> str:
    return "; ".join(f"{d} ({h:g} h)" for d, h in zip(rows["work_date"], rows["hours"]))


def _rate_before(payroll: pd.DataFrame, employee: str, effective: date):
    rows = payroll[(payroll["employee_id"] == employee) & (payroll["week_end"] < effective)]
    if rows.empty:
        return None, ""
    row = rows.sort_values("week_end").iloc[-1]
    return float(row["hourly_rate_paid"]), f"payroll week {row['week_start']} to {row['week_end']}"


def _rate_after(payroll: pd.DataFrame, employee: str, effective: date):
    rows = payroll[(payroll["employee_id"] == employee) & (payroll["week_start"] >= effective)]
    if rows.empty:
        return None, ""
    row = rows.sort_values("week_start").iloc[0]
    return float(row["hourly_rate_paid"]), f"payroll week {row['week_start']} to {row['week_end']}"


def check_adjustment_claim(data: ClaimData, config: dict) -> ClaimResult:
    hours_tol = float(cfg(config, "tolerances", "hours"))
    money_tol = float(cfg(config, "tolerances", "money"))
    wd = data.wd_change.set_index("occupation_code")
    findings: list[Finding] = []
    trace_rows = []

    for _, line in data.claim.iterrows():
        occupation = wd.loc[line["occupation_code"]]
        effective = occupation["new_wd_effective_date"]
        prior_wd, new_wd = float(occupation["prior_wd_rate"]), float(occupation["new_wd_rate"])
        employee = line["employee_id"]
        start, end = line["period_start"], line["period_end"]
        period = f"{start} to {end}"

        worked = data.timesheets[(data.timesheets["employee_id"] == employee)
                                 & (data.timesheets["work_date"] >= start)
                                 & (data.timesheets["work_date"] <= end)].sort_values("work_date")
        before = worked[worked["work_date"] < effective]
        after = worked[worked["work_date"] >= effective]
        hours_before, hours_after = float(before["hours"].sum()), float(after["hours"].sum())

        prior_paid, prior_source = _rate_before(data.payroll, employee, effective)
        new_paid, new_source = _rate_after(data.payroll, employee, effective)
        if prior_paid is None:
            baseline, reason = prior_wd, "no payroll week before the effective date; prior WD rate used"
        elif prior_paid > prior_wd:
            baseline, reason = prior_paid, "rate actually paid before the date is above the prior WD"
        else:
            baseline, reason = prior_wd, "prior WD rate (rate actually paid was not above it)"
        allowable = allowable_wage_increase(prior_wd, new_wd, baseline,
                                            new_paid if new_paid is not None else new_wd)

        claimed_hours = line["hours_claimed"]
        claimed_rate = line["increase_per_hour_claimed"]
        amount_claimed = round(claimed_hours * claimed_rate, 2)
        amount_supported = round(hours_after * allowable, 2)

        # PA-08: baseline or new rate not supported by payroll.
        missing = []
        if prior_paid is None:
            missing.append("no payroll week ending before the effective date, so the prior WD "
                           "rate was used as the baseline")
        if new_paid is None:
            missing.append("no payroll week starting on or after the effective date, so the "
                           "new rate actually paid could not be confirmed")
        if missing:
            findings.append(Finding(
                "PA-08", "Payroll does not show the needed rate: " + "; ".join(missing) + ".",
                employee, line_id=line["line_id"], period=period))

        # PA-06: hours claimed vs. hours on or after the effective date.
        hour_gap = claimed_hours - hours_after
        if hour_gap > hours_tol:
            whole = (hours_before > 0
                     and abs(claimed_hours - (hours_before + hours_after)) <= hours_tol)
            text = (f"{claimed_hours:g} hours claimed at the increase. Timesheets show "
                    f"{hours_before:g} hours before the effective date {effective}"
                    + (f" ({_dates(before)})" if not before.empty else "")
                    + f" and {hours_after:g} hours on or after it"
                    + (f" ({_dates(after)})" if not after.empty else "") + ". ")
            text += ("The new rate appears to be applied to the whole pay period."
                     if whole else "Only hours on or after the effective date carry the increase.")
            findings.append(Finding(
                "PA-06", text, employee, line_id=line["line_id"], period=period,
                billed_amount=hour_gap * claimed_rate, expected_amount=0.0,
                difference=hour_gap * claimed_rate, direction="overbilled"))
        elif hour_gap < -hours_tol:
            findings.append(Finding(
                "PA-06",
                f"{claimed_hours:g} hours claimed, but timesheets show {hours_after:g} hours on "
                f"or after the effective date {effective}. The increase on the other "
                f"{-hour_gap:g} hours was left out of the claim.",
                employee, line_id=line["line_id"], period=period,
                billed_amount=0.0, expected_amount=-hour_gap * allowable,
                difference=hour_gap * allowable, direction="underbilled", severity="medium"))

        # PA-07: increase per hour claimed vs. allowable from the actual baseline.
        rate_gap = claimed_rate - allowable
        supported_claimed_hours = min(claimed_hours, hours_after)
        if abs(rate_gap) > money_tol and supported_claimed_hours > 0:
            basis = (f"Baseline {baseline:,.2f}/hour ({reason}"
                     + (f"; {prior_source}" if prior_source else "") + "); new WD "
                     f"{new_wd:,.2f}/hour; rate paid after the date "
                     + (f"{new_paid:,.2f}/hour ({new_source})" if new_paid is not None
                        else "not shown in payroll") + ".")
            findings.append(Finding(
                "PA-07",
                f"Increase claimed {claimed_rate:,.2f}/hour; allowable {allowable:,.2f}/hour. "
                + basis,
                employee, line_id=line["line_id"], period=period,
                billed_amount=supported_claimed_hours * claimed_rate,
                expected_amount=supported_claimed_hours * allowable,
                difference=supported_claimed_hours * rate_gap,
                direction="overbilled" if rate_gap > 0 else "underbilled"))

        trace_rows.append({
            "line_id": line["line_id"], "employee_id": employee,
            "occupation_code": line["occupation_code"], "period": period,
            "effective_date": effective,
            "hours_before_effective_date": hours_before, "dates_before": _dates(before),
            "hours_on_or_after_effective_date": hours_after, "dates_on_or_after": _dates(after),
            "hours_claimed": claimed_hours, "prior_wd_rate": prior_wd,
            "prior_rate_paid": prior_paid, "prior_rate_paid_source": prior_source,
            "baseline_rate": baseline, "baseline_reason": reason, "new_wd_rate": new_wd,
            "new_rate_paid": new_paid, "new_rate_paid_source": new_source,
            "allowable_increase_per_hour": allowable,
            "increase_per_hour_claimed": claimed_rate, "amount_claimed": amount_claimed,
            "amount_supported": amount_supported,
            "difference": round(amount_claimed - amount_supported, 2),
        })

    return ClaimResult(findings, pd.DataFrame(trace_rows, columns=TRACE_COLUMNS))
