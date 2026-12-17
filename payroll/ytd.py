"""Year-to-date (年度累計) figures for the payslip.

The year is the calendar year of the pay date (as for withholding and the 扣繳憑單). YTD adds up the
closed months before this pay month (from their snapshots, by the pay date recorded then) and this run.
A month closed again counts once (one snapshot a month). A trial run of an earlier month after a later
month was closed counts only closed months before it.

Lines (user decisions, all Recommended):
  應發（已扣請假）gross pay less leave deductions; 應稅所得 pay for withholding (taxable items less
  voluntary pension, as on the 扣繳憑單); 免稅 tax-free pay; 所得稅; 勞保＋就保; 健保; 勞退自提;
  前期保費調整; 二代健保補充保費; 實發 (negative months count as negative).
Review fixes (all Recommended):
  - 應稅所得 is the net taxable pay of the year, as the 扣繳憑單 shows it: negative non-monthly items (a
    negative leave correction, a bonus recovered for a month of the same year) reduce it, although they do
    not reduce this month's withholding.
  - Wages recovered that were first paid in an earlier year (by pay date) belong to that year's 扣繳憑單:
    they are left out of this year's 應發, 應稅 and 免稅 and shown on a line of their own.
  - 實發 is what reached the bank in the year: a negative month counts as 0 (nothing transferred; it is
    carried as an outstanding balance) and the month it is recovered counts its actual transfer, so a
    negative month and its recovery are not counted twice, even across years.
  - A negative leave correction (前期請假調整) of a month paid in an earlier year is shown with the
    earlier-year recoveries, as wages recovered are.
  - Each closed month's figures are saved in its snapshot (ytd_* columns), so the payslip shows what was
    computed then; older snapshots are read with the earlier formulas and a note.
Notes say when months are missing: closed before the system started (go-live), not closed yet, or an
old snapshot with no pay date; a rehire in the same year counts the earlier period too (same 扣繳單位).
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from payroll.common import parse_period

ZERO = Decimal(0)
FIELDS = ["gross", "taxable", "tax_free", "tax", "labor_employment", "health", "pension", "premium_adjustment",
          "nhi", "net", "prior_year_recovery"]
LABELS = {
    "gross": "應發（已扣請假）Gross Pay after Leave",
    "taxable": "應稅所得（年度淨額）Taxable Pay (net for the year)",
    "tax_free": "免稅所得 Tax-free Pay",
    "tax": "所得稅 Income Tax Withheld",
    "labor_employment": "勞保＋就保 Labor & Employment Insurance",
    "health": "健保 Health Insurance",
    "pension": "勞退自提 Voluntary Pension",
    "premium_adjustment": "前期保費調整 Prior Insurance Adjustment",
    "nhi": "二代健保補充保費 NHI Supplementary Premium",
    "net": "實發（實際入帳）Net Pay Received",
    "prior_year_recovery": "追回以前年度工資 Earlier-year Wages Recovered",
}
OLD_SNAPSHOT_NOTE = ("{periods} 舊快照未記錄前期保費調整、扣回待扣餘額及負數項目，年度累計可能與實際有差異 "
                     "Old snapshot: some figures not recorded")


def _d(row: dict, name: str) -> Decimal:
    text = (row.get(name) or "").strip()
    return Decimal(text) if text else ZERO


def tax_free_pay(ln, config: dict) -> Decimal:
    from payroll.classification import withholding_category
    items = {i["code"]: i for i in config["pay_items"]}
    return sum((a for c, a in ln.payment_amounts.items()
                if items[c]["type"] == "earning" and withholding_category(config, c) == "NOT_TAXABLE"), ZERO)


def _first_paid_year(relates_to: str, config: dict, paid_dates: dict | None) -> int | None:
    from payroll.common import PayrollDataError
    from payroll.withholding import pay_date
    first = (paid_dates or {}).get(relates_to)
    if first is None:
        try:
            first = pay_date(relates_to, config)
        except PayrollDataError:
            return None  # the withholding report asks for a manual check
    return first.year


def line_values(ln, config: dict, paid_dates: dict | None = None) -> dict:
    """This run's YTD figures. paid_dates: closed month -> pay date recorded then (the year of a recovery)."""
    from payroll.classification import withholding_category
    ins = ln.insurance
    leave = ln.personal_leave_deduction + ln.sick_half_pay_deduction + ln.sick_unpaid_deduction
    w = ln.withholding
    year = w.pay_date.year
    items = {i["code"]: i for i in config["pay_items"]}
    # wages recovered: same year -> net in this year's figures; earlier year -> a line of its own
    earlier_year = ZERO
    earlier_taxable = earlier_free = ZERO
    same_year_taxable = ZERO
    for code, amount, relates_to in ln.recoveries:
        taxable = withholding_category(config, code) != "NOT_TAXABLE"
        first = _first_paid_year(relates_to, config, paid_dates)
        if first is not None and first != year:
            earlier_year += amount
            if taxable:
                earlier_taxable += amount
            else:
                earlier_free += amount
        elif taxable:
            same_year_taxable += amount
    # a negative leave correction of a month paid in an earlier year: as an earlier-year recovery
    prior_code = config["prior_adjustment"]["pay_item"]
    earlier_prior = ZERO
    for adj in getattr(ln, "prior_adjustments", ()):
        if adj.adjustment < 0:
            first = _first_paid_year(adj.adjusted_period, config, paid_dates)
            if first is not None and first != year:
                earlier_prior += adj.adjustment
    if earlier_prior:
        earlier_year += earlier_prior
        if withholding_category(config, prior_code) == "NOT_TAXABLE":
            earlier_free += earlier_prior
        else:
            earlier_taxable += earlier_prior
    # negative non-monthly items that did not reduce this run's withholding (recoveries apart)
    without = dict(ln.payment_amounts)
    for code, amount, _ in ln.recoveries:
        without[code] -= amount
    amounts = [(c, a) for c, a in without.items() if items[c]["type"] == "earning"]
    amounts.append((prior_code, ln.prior_adjustment))
    skipped = sum((a for c, a in amounts if a < 0 and withholding_category(config, c) == "NON_MONTHLY"), ZERO)
    if withholding_category(config, prior_code) != "NOT_TAXABLE":
        skipped -= earlier_prior  # the earlier-year part is on its own line, not in this year's taxable
    return {
        "gross": ln.gross_pay - leave - earlier_year,
        "taxable": w.monthly_pay + w.non_monthly_pay + skipped + same_year_taxable,
        "tax_free": tax_free_pay(ln, config) - earlier_free,
        "tax": w.total,
        "labor_employment": ins.ee_labor + ins.ee_employment,
        "health": ins.ee_health,
        "pension": ins.ee_pension,
        "premium_adjustment": ln.premium_deduction,
        "nhi": ln.supplementary.premium,
        "net": max(ln.net_pay, ZERO),
        "prior_year_recovery": earlier_year,
    }


@dataclass(frozen=True)
class MonthRow:
    period: str
    pay_date: date | None
    values: dict
    old: bool = False  # snapshot from before the ytd_* columns


def load_ytd_history(snapshot_dir) -> dict[str, list[MonthRow]]:
    """employee id -> closed months (oldest first) with the values YTD needs."""
    from payroll.adjustments import closed_periods, snapshot_path
    result: dict[str, list[MonthRow]] = {}
    for period in closed_periods(snapshot_dir):
        with open(snapshot_path(snapshot_dir, period), encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                paid = (row.get("tax_pay_date") or "").strip()
                old = "ytd_net" not in row
                if not old:
                    values = {k: _d(row, f"ytd_{k}") for k in FIELDS}
                else:  # earlier formulas: no recoveries, balance or negative items recorded
                    leave = sum((_d(row, k) for k in row if k.startswith("deduction_")), ZERO)
                    values = {
                        "gross": _d(row, "gross_pay") - leave,
                        "taxable": _d(row, "tax_monthly_pay") + _d(row, "tax_non_monthly_pay"),
                        "tax_free": _d(row, "tax_free_pay"),
                        "tax": _d(row, "tax_withheld"),
                        "labor_employment": _d(row, "ins_ee_labor") + _d(row, "ins_ee_employment"),
                        "health": _d(row, "ins_ee_health"),
                        "pension": _d(row, "ins_ee_pension"),
                        "premium_adjustment": _d(row, "premium_deduction"),
                        "nhi": _d(row, "nhi_supplementary"),
                        "net": max(_d(row, "net_pay"), ZERO),
                        "prior_year_recovery": ZERO,
                    }
                result.setdefault(row["employee_id"].strip(), []).append(
                    MonthRow(period, date.fromisoformat(paid) if paid else None, values, old))
    return result


@dataclass(frozen=True)
class YearToDate:
    year: int
    pay_date: date
    months: tuple  # pay months counted, this run included
    totals: dict
    notes: tuple = field(default=())


def _months(first: str, last: str) -> list[str]:
    y, m = int(first[:4]), int(first[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= last:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _ym(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def _paid_in(month: str, year: int, config: dict) -> bool:
    from payroll.common import PayrollDataError
    from payroll.withholding import pay_date
    try:
        return pay_date(month, config).year == year
    except PayrollDataError:
        return month[:4] == str(year)


def payslip_year_to_date(ln, config: dict, paid_on: date, history: dict, closed: list[str],
                         paid_dates: dict | None = None) -> YearToDate:
    from payroll.employment import periods_of, segments
    emp = ln.employee
    period = ln.period
    year = paid_on.year
    counted, notes, old = [], [], []
    totals = {k: ZERO for k in FIELDS}
    for m in history.get(emp.employee_id, []):
        if m.period >= period:
            continue  # a later closed month does not count in an earlier month's trial
        if m.pay_date is None:
            notes.append(f"{m.period} 舊快照無發薪日，未計入年度累計 Old snapshot without pay date, not counted")
            continue
        if m.pay_date.year != year:
            continue
        counted.append(m.period)
        if m.old:
            old.append(m.period)
        for k in FIELDS:
            totals[k] += m.values[k]
    for k, v in line_values(ln, config, paid_dates).items():
        totals[k] += v
    counted.append(period)
    if old:
        notes.append(OLD_SNAPSHOT_NOTE.format(periods="、".join(old)))

    # months paid in this pay year that should be there but are not (go-live, not closed yet). A month is
    # paid in the year of its pay date: with pay the next month, December of the year before counts.
    first_closed = min(closed) if closed else period
    candidates = [m for m in _months(f"{year - 1}-12", period) if m < period and _paid_in(m, year, config)]
    missing_open = []
    before_golive = False
    for m in candidates:
        if m in counted or not segments(emp, m):
            continue
        if m < first_closed:
            before_golive = True
        elif m not in closed:
            missing_open.append(m)
    if before_golive:
        notes.append(f"年度累計由 {first_closed} 起（系統上線前月份未計）YTD from {first_closed} (months before the system started not included)")
    if missing_open:
        notes.append(f"{'、'.join(missing_open)} 未入帳，未計入年度累計 Not closed yet, not included")
    periods = periods_of(emp)
    if len(periods) > 1:
        # an earlier period whose months were actually counted (by pay date, not by termination year)
        earlier = [p for p in periods[:-1]
                   if any(_ym(p.hire_date) <= c <= _ym(p.termination_date) and c != period for c in counted
                          if p.termination_date)]
        if earlier:
            p = earlier[-1]
            notes.append(f"含前段任職（{p.hire_date} 至 {p.termination_date}）Includes the earlier employment period")
    return YearToDate(year, paid_on, tuple(counted), totals, tuple(notes))
