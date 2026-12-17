"""Payroll calculation: monthly salary, mid-month hire/termination, leave deductions.

Mid-month hires and terminations are prorated using the rule in the client
config (monthly salary / divisor * calendar days employed).
Leave is deducted at monthly salary / leave divisor per day:
  personal leave: full day
  sick leave:     half pay up to the annual cap (30 days a sick leave year),
                  unpaid above it; the year is counted from the hire
                  anniversary or 1 January, as the client config says.
Payment instructions (bonus, back pay, recovery of an outstanding balance)
are added from data/payments_YYYY-MM.csv.
Employees who left before the period are paid only if they have a payment
instruction ("離職後付款"); otherwise they are left out.
Negative net pay is shown on the register and recorded as an outstanding
balance when the period is closed; it is recovered only when the client asks.
Leave of a closed month reported late, cancelled or corrected is entered in
data/leave_adjustments_YYYY-MM.csv and paid or recovered this month as a
prior-period adjustment (see payroll/adjustments.py).
All amounts use Decimal; rounding is read from the client config.

Usage:
    python -m payroll.calculate --period 2026-12            # trial run
    python -m payroll.calculate --period 2026-12 --close    # also save snapshot, leave history,
                                                            # adjustments and outstanding balances
"""

from __future__ import annotations

import argparse
import csv
import decimal
import json
import shutil
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

from payroll.common import PayrollDataError, parse_period, round_amount
from payroll.allowances import (
    NO_OVERTIME, REMARK_OVER_LIMIT, Overtime, OvertimeRecord, allowances_in, attach_allowances,
    check_allowances_against_closed, check_overtime_dates, compute_overtime, load_allowances, load_overtime,
    meal_leave_share, prorated_allowances, split_tax_free, validate_allowance_config,
    ALLOWANCE_INPUT, OVERTIME_INPUT, SPLIT_INPUT, tax_free,
)
from payroll.insurance import (
    NO_INSURANCE, Insurance, InsuredWageRow, apply_review, compute_insurance, employee_item_codes,
    insurable_pay, is_review_month, load_insurance_config, load_insured_wages, rows_for_close,
    PremiumAdjustment, add_back_leave_corrections, add_back_recoveries, compute_premium_adjustments, load_premium_ledger,
    load_snapshot_premiums, save_premium_ledger, write_premium_report,
    review, save_insured_wages, wage_for_period, without_auto_rows_of, write_review_report,
)
from payroll.insurance import _add_months, health_insured_amount
from payroll.classification import exceptions as classification_exceptions, is_insured, is_taxable, load_classification
from payroll.employment import (
    attach_periods, check_identity, describe_segments, first_hire, last_termination_on_or_before, left_before,
    attach_salary_changes, load_periods, load_salary_changes, period_for, periods_in_month, salary_for_insurance, salary_in, salary_on, salary_pieces, segments,
    seniority_start,
)
from payroll.withholding import (
    TaxProfile, Withholding, compute_withholding, load_withholding_config, parse_tax_profile, payment_deadline,
    pay_date, recovery_notes, taxable_pay,
)
from payroll.nhi_supplementary import (
    NO_SUPPLEMENTARY, NhiHistory, Supplementary, bonus_paid, bonus_recovered, recovery_refund, compute_employer_supplementary, compute_supplementary,
    last_insured_amount, load_nhi_history, load_supplementary_config, salary_paid, unrecorded_months_in_year,
    write_supplementary_report, year_to_date,
)
from payroll.bank_file import last_closed_accounts, make_bank_files, remove_old_bank_files, validate_bank_config
from payroll.gl import build_journal, gl_path, supplementary_allocation, validate_gl_config, write_gl
from payroll.ytd import load_ytd_history, payslip_year_to_date
from payroll.register_report import ALL_CENTRES, RegisterExtras, account_tail, write_register_pdf, write_register_xlsx
from payroll.payslip import build_payslips, publish_payslips, remove_old_payslips, stage_payslips
from payroll.run_versions import (
    check_free_space, commit_version, prepare_version, read_log as read_version_log, record_incomplete_close,
    staging_dir,
)
from payroll.config_versions import record_close, resolve_for_run
from payroll.work_calendar import WorkCalendar, check_leave_dates, validate_calendar_config
from payroll.adjustments import (
    PriorAdjustment,
    apply_adjustments,
    check_can_close,
    compute_prior_adjustments,
    config_prior_item,
    load_adjustment_log,
    load_insurable_pay,
    load_snapshot_employer_differences,
    load_snapshot_wages,
    load_snapshot_pay_dates,
    load_snapshot_recoveries,
    load_leave_adjustments,
    load_prior_ledger,
    load_snapshot_configs,
    load_snapshots,
    closed_periods,
    snapshot_path,
    save_adjustment_log,
    save_prior_ledger,
    validate_prior_adjustment_config,
    write_adjustment_report,
    write_snapshot,
)
from payroll.payments import (
    Payment,
    balances_before,
    check_recoveries_against_paid,
    check_repeated_recoveries,
    load_balances,
    load_payments,
    offset_pay_item,
    payment_items,
    save_balances,
    validate_payment_config,
    write_balance_report,
)
from payroll.leave import (
    SICK_YEAR_BASES,
    LeaveRecord,
    load_attendance,
    load_leave_history,
    save_leave_history,
    compute_leave_deductions,
)

__all__ = ["PayrollDataError", "parse_period", "round_amount", "LeaveRecord", "Payment"]

# Pay items this program knows how to calculate. Enabling any other item in
# the client config stops the run instead of silently ignoring it.
SUPPORTED_ITEMS = {
    "BASE", "PERSONAL_LEAVE", "SICK_LEAVE_HALF", "SICK_LEAVE_UNPAID",
    "BONUS", "BACK_PAY", "OFFSET_BALANCE", "PRIOR_PERIOD_ADJ",
    "LABOR_INS", "EMPLOYMENT_INS", "PENSION_VOL", "PRIOR_INS_ADJ", "WITHHOLDING_TAX",
    "HEALTH_INS", "NHI_SUPP",
}

REMARK_POST_TERMINATION = "離職後付款"
REMARK_REHIRED_SAME_MONTH = "同月離職再入職"
REMARK_NEGATIVE_NET = "負數實發，記入待扣餘額"
REMARK_OFFSET = "扣回待扣餘額"
REMARK_PRIOR = "前期調整"
REMARK_PRIOR_PREMIUM = "前期保費調整"
REMARK_NEGATIVE_NET_TAX = "實發負數仍照扣所得稅（公司先墊繳，計入待扣餘額）"
REMARK_NEGATIVE_NET_NHI = "實發負數仍照扣二代健保補充保費（公司先墊繳，計入待扣餘額）"
REMARK_RECOVERY = "扣回已發工資（員工同意）"
REMARK_NHI_REFUND = "追回獎金，退還多扣二代健保補充保費（公司向健保署抵充之後應繳保費）"

LEAVE_ROUNDING_SCOPES = {"per_item"}

# How to count days in months shorter than 30 days (February):
#   treat_as_30_days: count as if the month had 30 days (hire 2/3 -> 30-3+1 = 28 days)
#   actual_days:      count real calendar days (hire 2/3 in a 28-day Feb -> 26 days)
SHORT_MONTH_TREATMENTS = {"treat_as_30_days", "actual_days"}

REQUIRED_EMPLOYEE_FIELDS = ["employee_id", "name", "hire_date", "monthly_salary", "bank_account"]
# Optional column; blank means still employed.
TERMINATION_FIELD = "termination_date"
# Optional column: 勞退自提率 in percent (e.g. 2.5 = 2.5%); blank means 0.
PENSION_VOLUNTARY_FIELD = "pension_voluntary_rate"
# Optional column: 健保眷屬人數 (whole number); blank means 0. More than 3 are charged as 3.
NHI_DEPENDANTS_FIELD = "nhi_dependants"
# Optional column: 成本中心 for the GL journal; blank means the client's gl.default_cost_centre.
COST_CENTRE_FIELD = "cost_centre"

ZERO = Decimal(0)


@dataclass(frozen=True)
class Employee:
    employee_id: str
    name: str
    hire_date: date
    monthly_salary: Decimal
    bank_account: str
    termination_date: date | None = None
    pension_voluntary_rate: Decimal = Decimal(0)  # fraction, 0.025 = 2.5%
    tax: TaxProfile = TaxProfile()  # 居住身份、扣繳方式、配偶及受扶養親屬人數
    nhi_dependants: int = 0  # 健保眷屬人數
    cost_centre: str = ""  # 成本中心 (blank: the client's default, for the GL journal)
    # 調薪紀錄 ((YYYY-MM, salary), oldest first, the master salary first); empty = no change
    salary_history: tuple = ()
    # 任職期間 (all periods, oldest first); empty = one period from hire_date / termination_date.
    # hire_date / termination_date are always the latest period's.
    periods: tuple = ()
    # 固定津貼 ((YYYY-MM, pay item, amount), oldest first) from data/allowances.csv; empty = none
    allowance_history: tuple = ()


@dataclass(frozen=True)
class PayLine:
    period: str
    employee: Employee
    paid_days: int | None  # None = full month
    base_salary: Decimal
    gross_pay: Decimal
    total_deductions: Decimal
    net_pay: Decimal
    personal_leave_days: Decimal = ZERO
    personal_leave_deduction: Decimal = ZERO
    sick_half_pay_days: Decimal = ZERO
    sick_half_pay_deduction: Decimal = ZERO
    sick_unpaid_days: Decimal = ZERO
    sick_unpaid_deduction: Decimal = ZERO
    sick_year_to_date_days: Decimal = ZERO
    leave_records: tuple[LeaveRecord, ...] = field(default=(), compare=False)
    # Payment instructions: pay item code -> amount shown on the register
    # (earnings as entered; deductions as a positive amount deducted)
    payment_amounts: dict = field(default_factory=dict, compare=False)
    balance_recovered: Decimal = ZERO  # outstanding balance recovered this period
    post_termination: bool = False  # paid after leaving (left before this period)
    prior_adjustment: Decimal = ZERO  # + pays back, - recovers (前期調整)
    prior_adjustments: tuple = field(default=(), compare=False)  # PriorAdjustment details
    remarks: tuple[str, ...] = ()
    insurance: Insurance = NO_INSURANCE  # 勞保、就保、職災、墊償、勞退
    insurable_pay: Decimal = ZERO  # pay counted as 月薪資總額 (for the twice-yearly review)
    # employee premiums of closed months: + charged more, - given back (shown as a deduction, not pay)
    premium_deduction: Decimal = ZERO
    premium_employer_adjustment: Decimal = ZERO  # employer premiums of closed months: + more, - less
    premium_adjustments: tuple = field(default=(), compare=False)  # PremiumAdjustment details
    withholding: Withholding = Withholding()  # 薪資所得扣繳
    supplementary: Supplementary = NO_SUPPLEMENTARY  # 二代健保個人補充保費
    salary_paid: Decimal = ZERO  # 薪資總額 counted for the employer supplementary premium
    recoveries: tuple = ()  # (pay item, amount, relates_to) of wages recovered this run (negative earnings)
    fixed_allowances: Decimal = ZERO  # 固定津貼 of the month, full-month amounts (part of the daily / hourly wage)
    allowance_items: dict = field(default_factory=dict, compare=False)  # pay item -> full-month amount
    overtime: Overtime = NO_OVERTIME  # 加班費 (hours, tax-free part)


# ---------- loading ----------

def load_config(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as f:
        config = json.load(f)
    enabled = [item["code"] for item in config["pay_items"] if item.get("enabled")]
    # Items entered on the payment instruction sheet need no special program support.
    # Fixed allowances, overtime and tax-free split items are computed (payroll/allowances.py, checked there).
    by_input = {item["code"] for item in config["pay_items"]
                if item.get("input") in ("payment_instruction", ALLOWANCE_INPUT, OVERTIME_INPUT, SPLIT_INPUT)}
    unsupported = [code for code in enabled if code not in SUPPORTED_ITEMS and code not in by_input]
    if unsupported:
        raise PayrollDataError(
            f"設定檔啟用了程式尚未支援的薪資項目: {', '.join(unsupported)}"
        )
    if "BASE" not in enabled:
        raise PayrollDataError("設定檔必須啟用 BASE（本薪）")
    rounding_method = config["rounding"]["method"]
    if not hasattr(decimal, rounding_method) or not rounding_method.startswith("ROUND_"):
        raise PayrollDataError(f"未知的捨入方式: {rounding_method}")
    if Decimal(str(config["proration"]["divisor"])) <= 0:
        raise PayrollDataError("proration.divisor 必須大於 0")
    if config["proration"]["numerator"] != "actual_calendar_days":
        raise PayrollDataError(f"未支援的 proration.numerator: {config['proration']['numerator']}")
    if config["proration"].get("short_month_treatment") not in SHORT_MONTH_TREATMENTS:
        raise PayrollDataError(
            "proration.short_month_treatment 必須是 "
            + " 或 ".join(sorted(SHORT_MONTH_TREATMENTS))
        )
    validate_leave_config(config)
    validate_payment_config(config)
    validate_prior_adjustment_config(config)
    validate_calendar_config(config)
    validate_allowance_config(config)
    load_insurance_config(config, Path(path).parent)
    load_classification(config)
    load_withholding_config(config, Path(path).parent)
    load_supplementary_config(config)
    validate_bank_config(config)
    validate_gl_config(config)
    return config


def _decimal(value, name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise PayrollDataError(f"{name} 必須是數字（目前為 {value!r}）")
    if not result.is_finite():
        raise PayrollDataError(f"{name} 必須是數字（目前為 {value!r}）")
    return result


def _ratio(rule: dict, key: str, name: str) -> Decimal:
    if key not in rule:
        raise PayrollDataError(f"設定檔缺少 {name}.{key}")
    ratio = _decimal(rule[key], f"{name}.{key}")
    if not (0 <= ratio <= 1):
        raise PayrollDataError(f"{name}.{key} 必須在 0 至 1 之間（目前為 {ratio}）")
    return ratio


def validate_leave_config(config: dict) -> None:
    leave = config.get("leave")
    if not isinstance(leave, dict):
        raise PayrollDataError("設定檔缺少 leave（請假扣薪規則）")
    for key in ("daily_rate_divisor", "min_unit_days"):
        if key not in leave or _decimal(leave[key], f"leave.{key}") <= 0:
            raise PayrollDataError(f"leave.{key} 必須是大於 0 的數字")
    if leave.get("rounding_scope") not in LEAVE_ROUNDING_SCOPES:
        raise PayrollDataError(f"未支援的 leave.rounding_scope: {leave.get('rounding_scope')}")
    codes = {item["code"] for item in config["pay_items"]}

    personal = leave.get("personal_leave")
    if not isinstance(personal, dict):
        raise PayrollDataError("設定檔缺少 leave.personal_leave（事假規則）")
    _ratio(personal, "deduction_ratio", "leave.personal_leave")
    pay_item_keys = [("personal_leave", "pay_item")]

    sick = leave.get("sick_leave")
    if not isinstance(sick, dict):
        raise PayrollDataError("設定檔缺少 leave.sick_leave（病假規則）")
    _ratio(sick, "deduction_ratio_within_cap", "leave.sick_leave")
    _ratio(sick, "deduction_ratio_over_cap", "leave.sick_leave")
    if "annual_cap_days" not in sick or _decimal(sick["annual_cap_days"], "leave.sick_leave.annual_cap_days") < 0:
        raise PayrollDataError("leave.sick_leave.annual_cap_days 必須是 0 或以上的數字")
    if sick.get("year_basis") not in SICK_YEAR_BASES:
        raise PayrollDataError(
            "leave.sick_leave.year_basis 必須是 " + " 或 ".join(sorted(SICK_YEAR_BASES))
        )
    pay_item_keys += [("sick_leave", "pay_item_within_cap"), ("sick_leave", "pay_item_over_cap")]

    for section, key in pay_item_keys:
        code = leave[section].get(key)
        if code not in codes:
            raise PayrollDataError(f"leave.{section}.{key} 不在 pay_items 之內: {code}")


def parse_employee(row: dict, line_no: int) -> Employee:
    for field in REQUIRED_EMPLOYEE_FIELDS:
        if not (row.get(field) or "").strip():
            raise PayrollDataError(f"員工主檔第 {line_no} 行：欄位 {field} 空白")
    emp_id = row["employee_id"].strip()
    try:
        hire_date = date.fromisoformat(row["hire_date"].strip())
    except ValueError:
        raise PayrollDataError(f"員工 {emp_id}：到職日格式錯誤 '{row['hire_date']}'（應為 YYYY-MM-DD）")
    try:
        salary = Decimal(row["monthly_salary"].strip())
    except InvalidOperation:
        raise PayrollDataError(f"員工 {emp_id}：月薪不是數字 '{row['monthly_salary']}'")
    if salary <= 0:
        raise PayrollDataError(f"員工 {emp_id}：月薪必須大於 0（目前為 {salary}）")
    termination_date = None
    raw_term = (row.get(TERMINATION_FIELD) or "").strip()
    if raw_term:
        try:
            termination_date = date.fromisoformat(raw_term)
        except ValueError:
            raise PayrollDataError(f"員工 {emp_id}：離職日格式錯誤 '{raw_term}'（應為 YYYY-MM-DD）")
        if termination_date < hire_date:
            raise PayrollDataError(
                f"員工 {emp_id}：離職日 {termination_date} 早過到職日 {hire_date}"
            )
    voluntary = Decimal(0)
    raw_rate = (row.get(PENSION_VOLUNTARY_FIELD) or "").strip()
    if raw_rate:
        try:
            voluntary = Decimal(raw_rate)
            if not voluntary.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            raise PayrollDataError(f"員工 {emp_id}：勞退自提率不是數字 '{raw_rate}'（例如 2.5 代表 2.5%）")
        if voluntary < 0:
            raise PayrollDataError(f"員工 {emp_id}：勞退自提率不可以係負數（目前為 {raw_rate}）")
        if voluntary != voluntary.quantize(Decimal("0.1")):
            raise PayrollDataError(f"員工 {emp_id}：勞退自提率最多一位小數（目前為 {raw_rate}）")
        voluntary = voluntary / 100
    nhi_dependants = 0
    raw_dep = (row.get(NHI_DEPENDANTS_FIELD) or "").strip()
    if raw_dep:
        if not raw_dep.isdigit():
            raise PayrollDataError(f"員工 {emp_id}：健保眷屬人數 nhi_dependants 必須係 0 或以上整數（目前為 '{raw_dep}'）")
        nhi_dependants = int(raw_dep)
    return Employee(
        employee_id=emp_id,
        name=row["name"].strip(),
        hire_date=hire_date,
        monthly_salary=salary,
        bank_account=row["bank_account"].strip(),
        termination_date=termination_date,
        pension_voluntary_rate=voluntary,
        tax=parse_tax_profile(row, emp_id),
        nhi_dependants=nhi_dependants,
        cost_centre=(row.get(COST_CENTRE_FIELD) or "").strip(),
    )


def load_employees(path: str | Path) -> list[Employee]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in REQUIRED_EMPLOYEE_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"員工主檔缺少欄位: {', '.join(missing)}")
        rows = list(reader)
        employees = [parse_employee(row, i) for i, row in enumerate(rows, start=2)]
    check_identity(rows)
    ids = [e.employee_id for e in employees]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise PayrollDataError(f"員工編號重複: {', '.join(dupes)}")
    return employees


# ---------- calculation ----------

def count_paid_days(first_day: date, last_day: date, month_end: date, config: dict) -> int:
    """Paid days from first_day to last_day (inclusive) within one month.

    In a month shorter than 30 days with treat_as_30_days, the month is counted
    as 30 days, and working through the last calendar day counts as day 30.
    """
    month_length = month_end.day
    if month_length < 30 and config["proration"]["short_month_treatment"] == "treat_as_30_days":
        month_length = 30
    end_day = month_length if last_day == month_end else last_day.day
    return end_day - first_day.day + 1


def check_leave_items_enabled(ld, emp_id: str, config: dict) -> None:
    leave_cfg = config["leave"]
    sick_rule = leave_cfg["sick_leave"]
    enabled = {item["code"] for item in config["pay_items"] if item.get("enabled")}
    for days, code, label in (
        (ld.personal_days, leave_cfg["personal_leave"]["pay_item"], "事假"),
        (ld.sick_half_pay_days, sick_rule["pay_item_within_cap"], "病假（半薪）"),
        (ld.sick_unpaid_days, sick_rule["pay_item_over_cap"], "病假（超過上限）"),
    ):
        if days > 0 and code not in enabled:
            raise PayrollDataError(f"員工 {emp_id}：有{label} {days} 日，但設定檔未啟用 {code}")


def check_salary_changes_against_closed(by_id: dict, snapshots: dict) -> None:
    """A salary change (調薪紀錄) may not change a closed month: the salary it gives for the last day employed
    must be the one in the month's snapshot. Older months are paid by hand with 補發 (BACK_PAY)."""
    for (month, emp_id), snap in sorted(snapshots.items()):
        e = by_id.get(emp_id)
        if e is None or not e.salary_history:
            continue
        if parse_period(month)[1] < e.salary_history[1][0]:
            continue  # before the first change: only the master salary, corrected by hand as before
        segs = segments(e, month)
        now = salary_on(e, segs[-1][1] if segs else parse_period(month)[1])
        if now != snap.monthly_salary:
            raise PayrollDataError(
                f"調薪紀錄改咗已入帳月份 {month} 員工 {emp_id} 嘅月薪（入帳時 {snap.monthly_salary}，"
                f"而家計出 {now}）：已入帳月份唔可以追溯調薪，請改生效日，舊月份用補發 BACK_PAY")


def calculate_employee(
    employee: Employee, period: str, config: dict,
    leaves: list[LeaveRecord] | None = None,
    history: list[LeaveRecord] | None = None,
    payments: list[Payment] | None = None,
    balance_before: Decimal = ZERO,
    prior_adjustments: list[PriorAdjustment] | None = None,
    insured_wage: Decimal | None = None,
    premium_adjustments: list[PremiumAdjustment] | None = None,
    bonus_year_to_date: Decimal = ZERO,
    leaving_insured_wage: Decimal | None = None,
    leaving_health_amount: Decimal | None = None,
    nhi_history: NhiHistory | None = None,
    overtime_records: list[OvertimeRecord] | None = None,
) -> PayLine:
    """leaves: this period's leave records for this employee.
    history: this employee's saved leave history (for the sick leave annual cap).
    payments: this period's payment instructions for this employee.
    balance_before: outstanding balance owed by this employee before this period.
    bonus_year_to_date: bonuses (二代健保) paid earlier in the pay date's year, from closed months.
    leaving_health_amount: 健保投保金額 the employee last had (from closed months), for the
    二代健保 threshold when no health premium this month.
    leaving_insured_wage: 月薪資總額 of the month the employee left, graded on that month's health
    table when leaving_health_amount is not known; the master salary if not given.
    nhi_history: bonuses of closed months (二代健保), to refund the premium on a bonus recovered."""
    start, end = parse_period(period)
    # the salary in force this month (調薪紀錄); the history stays, so other months still find theirs
    employee = replace(employee, monthly_salary=salary_in(employee, period))
    emp_id = employee.employee_id
    leaves = list(leaves or [])
    history = list(history or [])
    payments = list(payments or [])
    prior_adjustments = list(prior_adjustments or [])
    prior_amount = sum((a.adjustment for a in prior_adjustments), ZERO)
    premium_adjustments = list(premium_adjustments or [])
    premium_deduction = sum((a.difference for a in premium_adjustments if a.employee_item), ZERO)
    premium_er = sum((a.difference for a in premium_adjustments if not a.employee_item), ZERO)
    has_input = bool(payments) or prior_amount != 0 or bool(premium_adjustments)
    if first_hire(employee) > end:
        raise PayrollDataError(
            f"員工 {emp_id}：到職日 {first_hire(employee)} 在計薪月份 {period} 之後"
        )
    segs = segments(employee, period)
    if segs:  # the salary on the last day employed in the month (left before a later change: the old one)
        employee = replace(employee, monthly_salary=salary_on(employee, segs[-1][1]))
    # the last day the employee left on or before this month (for the 二代健保 threshold)
    term = last_termination_on_or_before(employee, end)
    post_termination = not segs
    if post_termination and not has_input:
        raise PayrollDataError(
            f"員工 {emp_id}：已於計薪月份 {period} 之前離職（最近離職日 {term}），當月唔喺任職期間，而且當月冇付款指令或前期調整"
        )
    if post_termination and leaves:
        raise PayrollDataError(
            f"員工 {emp_id}：已於計薪月份 {period} 之前離職（最近離職日 {term}），當月唔喺任職期間，但有請假紀錄"
        )

    pieces = salary_pieces(employee, period)
    if post_termination:
        # Not employed this month (left, or between two periods): only the payment instructions.
        paid_days = 0
        base = ZERO
    else:
        full_month = segs == [(start, end)] or (
            segs[0][0] == start and segs[-1][1] == end and all(
                (next_first - last).days == 1 for (_, last), (next_first, _) in zip(segs, segs[1:])))
        divisor = Decimal(str(config["proration"]["divisor"]))
        if full_month:
            # a full month (left and rehired the next day, no gap: also full, user decision)
            paid_days = None
            total_days = int(config["proration"]["divisor"])
        else:
            # one or more parts of the month (left and rehired in the same month: every part counts),
            # at most a full month's days (user decision)
            paid_days = min(sum(count_paid_days(a, b, end, config) for a, b in segs),
                            int(config["proration"]["divisor"]))
            total_days = paid_days
        if len(pieces) == 1:
            base = round_amount(employee.monthly_salary if full_month
                                else employee.monthly_salary / divisor * Decimal(paid_days), config)
        else:
            # salary changed mid-month (月中調薪, 30-day rule, user decision): each earlier salary for the
            # days employed under it, the last salary for the rest of the month's paid days
            employed = []
            for first, last, salary in pieces:
                days = sum(max((min(last, b) - max(first, a)).days + 1, 0) for a, b in segs)
                if days:
                    employed.append([salary, days])
            employed[-1][1] = max(total_days - sum(d for _, d in employed[:-1]), 0)
            base = round_amount(sum((s / divisor * Decimal(d) for s, d in employed), ZERO), config)

    # 固定津貼 (prorated like base) of this month; the full-month amounts count in the daily and hourly wage
    monthly_allowances = {} if post_termination else allowances_in(employee, period)
    allowance_total = sum(monthly_allowances.values(), ZERO)
    earned = prorated_allowances(monthly_allowances, paid_days, config)

    # Payment instructions, per the pay item type in the client config.
    item_types = {item["code"]: item["type"] for item in payment_items(config)}
    payment_amounts: dict[str, Decimal] = {}
    payment_earnings = ZERO
    payment_deductions = ZERO
    for pay in payments:
        if pay.employee_id != emp_id:
            raise PayrollDataError(f"員工 {emp_id}：收到其他員工 {pay.employee_id} 的付款指令")
        if item_types.get(pay.pay_item) == "earning":
            shown = pay.amount
            payment_earnings += pay.amount
        else:
            shown = -pay.amount  # a deduction entered as a negative amount
            payment_deductions += shown
        payment_amounts[pay.pay_item] = payment_amounts.get(pay.pay_item, ZERO) + shown
    balance_recovered = payment_amounts.get(offset_pay_item(config), ZERO)
    if balance_recovered > balance_before:
        raise PayrollDataError(
            f"員工 {emp_id}：扣回待扣餘額 {balance_recovered} 多過現有待扣餘額 {balance_before}"
        )
    for adj in prior_adjustments:
        if adj.employee_id != emp_id:
            raise PayrollDataError(f"員工 {emp_id}：收到其他員工 {adj.employee_id} 的前期調整")
    overtime_records = list(overtime_records or [])
    for rec in overtime_records:
        if rec.employee_id != emp_id:
            raise PayrollDataError(f"員工 {emp_id}：收到其他員工 {rec.employee_id} 的加班紀錄")
        if not any(a <= rec.day <= b for a, b in segs):
            raise PayrollDataError(f"員工 {emp_id}：加班日期 {rec.day} 不在當月在職期間 {describe_segments(segs)}")
    overtime = compute_overtime(overtime_records, lambda day: salary_on(employee, day) + allowance_total, config)

    for rec in leaves:
        if rec.employee_id != emp_id:
            raise PayrollDataError(f"員工 {emp_id}：收到其他員工 {rec.employee_id} 的請假紀錄")
        if not any(a <= rec.leave_date <= b for a, b in segs):
            raise PayrollDataError(
                f"員工 {emp_id}：請假日期 {rec.leave_date} 不在當月在職期間 {describe_segments(segs)}"
            )
    clash = sorted({r.day for r in overtime_records} & {r.leave_date for r in leaves})
    if clash:
        raise PayrollDataError(
            f"員工 {emp_id}：{'、'.join(d.isoformat() for d in clash)} 同日有請假又有加班（請假嗰日冇正常工時，"
            "加班唔係延長工時，勞基法第 32 條），要人手處理")

    # 日薪 = (月薪 + 固定津貼) / 30 (勞基法第 2 條第 3 款: 津貼 are wages)
    ld = compute_leave_deductions(employee.monthly_salary + allowance_total if len(pieces) == 1
                                  else (lambda day: salary_on(employee, day) + allowance_total), leaves, history, employee.hire_date, period, config,
                                  chain_start=lambda day: seniority_start(employee, day))
    check_leave_items_enabled(ld, emp_id, config)
    # the meal allowance (伙食費) actually paid is less the meal share of the leave deducted (用戶決定)
    computed = split_tax_free(earned, overtime, config, meal_leave_share(monthly_allowances, ld, config), period)
    for code, amount in computed.items():
        payment_amounts[code] = payment_amounts.get(code, ZERO) + amount
    gross = base + payment_earnings + prior_amount + sum(computed.values(), ZERO)

    # Left before this period: no insurance on a post-termination payment.
    insurance = NO_INSURANCE if post_termination else compute_insurance(
        employee, period, salary_for_insurance(employee, period) if insured_wage is None else insured_wage, config)
    # Wages recovered (negative earnings with relates_to) belong to the month first paid: they do not
    # lower this month's 月薪資總額 (the review adds them to that month) nor this month's withholding.
    recoveries = tuple((p.pay_item, p.amount, p.relates_to) for p in payments
                       if p.amount < 0 and p.relates_to and item_types.get(p.pay_item) == "earning")
    without_recoveries = dict(payment_amounts)
    for code, amount, _ in recoveries:
        without_recoveries[code] -= amount
    counted_pay = ZERO if post_termination else insurable_pay(base, without_recoveries, prior_amount, ld, config)

    # 勞退自提 deducted this month: this month's, plus top-ups (or minus refunds) of earlier months
    pension_for_tax = insurance.ee_pension + sum(
        (a.difference for a in premium_adjustments if a.item == "ee_pension"), ZERO)
    monthly_for_tax, non_monthly_for_tax = taxable_pay(base, without_recoveries, prior_amount, ld,
                                                       pension_for_tax, config)
    withholding = compute_withholding(employee.tax, period, monthly_for_tax, non_monthly_for_tax, config)

    # 二代健保: bonuses above 4 x the health insured amount (year to date)
    bonus = bonus_paid(payments, config)
    recovered = bonus_recovered(payments, config)
    refund, nhi_notes = ZERO, []
    if recovered:
        if nhi_history is not None:
            bonus_year_to_date = year_to_date(nhi_history, emp_id, period, withholding.pay_date, recovered)
        refund, nhi_notes = recovery_refund(nhi_history, emp_id, period, recovered, config, withholding.pay_date)
    supplementary = Supplementary(year_to_date=bonus_year_to_date)
    if bonus > 0:
        if insurance.health_wage:
            insured_amount = insurance.health_wage
        elif leaving_health_amount is not None:  # left: the insured amount last charged
            insured_amount = leaving_health_amount
        else:  # left, no closed month charged health: grade the leaving month's wage
            left = term if term is not None else end
            wage = employee.monthly_salary if leaving_insured_wage is None else leaving_insured_wage
            try:
                insured_amount = health_insured_amount(wage, date(left.year, left.month, 1), config)
            except PayrollDataError:
                raise PayrollDataError(
                    f"員工 {emp_id}：離職後發獎金要計二代健保補充保費，但系統冇佢離職時（{left}）嘅健保投保金額，"
                    "亦冇嗰年嘅健保分級表；請先加入嗰年分級表（附官方來源）或者人手確認投保金額"
                ) from None
        supplementary = compute_supplementary(bonus, bonus_year_to_date, insured_amount,
                                              withholding.pay_date, config)
    if recovered:
        supplementary = replace(supplementary, premium=supplementary.charge - refund, refund=refund,
                                recovered=tuple(recovered), notes=tuple(nhi_notes))
    deductions = (ld.total + payment_deductions + insurance.employee_total + premium_deduction + withholding.total
                  + supplementary.premium)
    net = gross - deductions
    if balance_recovered and net < 0:
        raise PayrollDataError(
            f"員工 {emp_id}：扣回待扣餘額 {balance_recovered} 之後實發變成負數（{net}），請減少扣回金額"
        )
    remarks = []
    if post_termination:
        remarks.append(REMARK_POST_TERMINATION)
    if len(segs) > 1:
        remarks.append(f"{REMARK_REHIRED_SAME_MONTH}（{describe_segments(segs)}）")
    if balance_recovered:
        remarks.append(REMARK_OFFSET)
    if prior_amount:
        months = sorted({a.adjusted_period for a in prior_adjustments})
        remarks.append(f"{REMARK_PRIOR}（{'、'.join(months)}）")
    if premium_adjustments:
        months = sorted({a.adjusted_period for a in premium_adjustments})
        remarks.append(f"{REMARK_PRIOR_PREMIUM}（{'、'.join(months)}）")
    if net < 0:
        remarks.append(REMARK_NEGATIVE_NET)
        if withholding.total:
            remarks.append(f"{REMARK_NEGATIVE_NET_TAX} {withholding.total}")
        if supplementary.premium > 0:
            remarks.append(f"{REMARK_NEGATIVE_NET_NHI} {supplementary.premium}")
    for code, amount, month in recoveries:
        remarks.append(f"{REMARK_RECOVERY} {month} {code} {amount}")
        reviewed = [rv for rv in (_add_months(month, k) for k in (1, 2, 3))
                    if rv < period and is_review_month(rv, config)]
        if reviewed and is_insured(config, code):
            remarks.append(f"{month} 已用喺 {'、'.join(reviewed)} 投保薪資定期檢討，扣回之後平均可能唔同，請人手核對投保薪資")
    if supplementary.refund:
        remarks.append(f"{REMARK_NHI_REFUND} {supplementary.refund}")
    if overtime.over_limit:
        remarks.append(f"{REMARK_OVER_LIMIT}（{overtime.hours} 小時，免稅只計 {overtime.free_hours} 小時）")
    remarks += supplementary.notes
    return PayLine(
        period, employee, paid_days, base, gross, deductions, net,
        personal_leave_days=ld.personal_days,
        personal_leave_deduction=ld.personal,
        sick_half_pay_days=ld.sick_half_pay_days,
        sick_half_pay_deduction=ld.sick_half_pay,
        sick_unpaid_days=ld.sick_unpaid_days,
        sick_unpaid_deduction=ld.sick_unpaid,
        sick_year_to_date_days=ld.sick_year_to_date_days,
        leave_records=tuple(leaves),
        payment_amounts=payment_amounts,
        balance_recovered=balance_recovered,
        post_termination=post_termination,
        prior_adjustment=prior_amount,
        prior_adjustments=tuple(prior_adjustments),
        remarks=tuple(remarks),
        insurance=insurance,
        insurable_pay=counted_pay,
        premium_deduction=premium_deduction,
        premium_employer_adjustment=premium_er,
        premium_adjustments=tuple(premium_adjustments),
        withholding=withholding,
        supplementary=supplementary,
        salary_paid=salary_paid(base, payment_amounts, prior_amount, ld, config),
        recoveries=recoveries,
        fixed_allowances=allowance_total,
        allowance_items=monthly_allowances,
        overtime=overtime,
    )


def calculate_payroll(
    employees: list[Employee], period: str, config: dict,
    attendance: dict[str, list[LeaveRecord]] | None = None,
    history: list[LeaveRecord] | None = None,
    payments: dict[str, list[Payment]] | None = None,
    balances: dict[str, Decimal] | None = None,
    prior_adjustments: list[PriorAdjustment] | None = None,
    insured_rows: list[InsuredWageRow] | None = None,
    premium_adjustments: list[PremiumAdjustment] | None = None,
    nhi_history: NhiHistory | None = None,
    overtime: dict | None = None,
) -> list[PayLine]:
    """Everyone employed in the period, plus anyone who left earlier but has a
    payment instruction this period. Others who left are left out.
    nhi_history: bonuses and health insured amounts of closed months (二代健保)."""
    attendance = attendance or {}
    overtime = overtime or {}
    history = history or []
    payments = payments or {}
    balances = balances or {}
    prior_by_emp: dict[str, list[PriorAdjustment]] = {}
    for adj in prior_adjustments or []:
        prior_by_emp.setdefault(adj.employee_id, []).append(adj)
    premium_by_emp: dict[str, list[PremiumAdjustment]] = {}
    for adj in premium_adjustments or []:
        premium_by_emp.setdefault(adj.employee_id, []).append(adj)
    _, period_end = parse_period(period)
    for e in employees:
        if first_hire(e) > period_end and (e.employee_id in attendance or payments.get(e.employee_id)
                                           or e.employee_id in prior_by_emp):
            raise PayrollDataError(
                f"員工 {e.employee_id}：到職日 {first_hire(e)} 在計薪月份 {period} 之後，但當月有請假、付款指令或前期調整"
            )
        if (left_before_period(e, period) or first_hire(e) > period_end) and e.employee_id in overtime:
            raise PayrollDataError(f"員工 {e.employee_id} 計薪月份 {period} 唔喺任職期間，但加班表有紀錄")
        if left_before_period(e, period) and e.employee_id in attendance:
            raise PayrollDataError(
                f"員工 {e.employee_id} 計薪月份 {period} 唔喺任職期間（最近離職日 "
                f"{last_termination_on_or_before(e, period_end)}），但出勤表有請假紀錄"
            )
    history_by_emp: dict[str, list[LeaveRecord]] = {}
    for rec in history:
        history_by_emp.setdefault(rec.employee_id, []).append(rec)
    by_id = {e.employee_id: e for e in employees}
    not_paid = sorted(emp_id for emp_id in premium_by_emp
                      if emp_id not in by_id or first_hire(by_id[emp_id]) > period_end)
    if not_paid:
        raise PayrollDataError(
            f"以下員工有前期保費調整，但唔喺計薪月份 {period} 薪資表（例如到職日改咗去之後）：{'、'.join(not_paid)}，"
            "請先核對員工主檔"
        )
    paid_on = pay_date(period, config)

    def left_on(e: Employee) -> date | None:
        return last_termination_on_or_before(e, period_end)

    def leaving_wage(e: Employee) -> Decimal | None:
        left = left_on(e)
        return None if left is None else wage_for_period(e, left.strftime("%Y-%m"), insured_rows or [])

    return [
        calculate_employee(
            e, period, config,
            attendance.get(e.employee_id),
            history_by_emp.get(e.employee_id),
            payments.get(e.employee_id),
            balances.get(e.employee_id, ZERO),
            prior_by_emp.get(e.employee_id),
            wage_for_period(e, period, insured_rows or []),
            premium_by_emp.get(e.employee_id),
            year_to_date(nhi_history, e.employee_id, period, paid_on),
            leaving_wage(e),
            last_insured_amount(nhi_history, e.employee_id, left_on(e).strftime("%Y-%m"))
            if left_on(e) else None,
            nhi_history,
            overtime.get(e.employee_id),
        )
        for e in employees
        if is_paid_this_period(e, period, payments, prior_by_emp.get(e.employee_id))
        or (left_before_period(e, period) and e.employee_id in premium_by_emp)
    ]


def left_before_period(employee: Employee, period: str) -> bool:
    """Not employed in the period after an earlier period ended (left, or between two periods)."""
    return left_before(employee, period)


def is_paid_this_period(employee: Employee, period: str,
                        payments: dict[str, list[Payment]] | None = None,
                        prior_adjustments: list[PriorAdjustment] | None = None) -> bool:
    """False for anyone not joined yet, and for anyone who left before the
    period with no payment instruction and no prior-period adjustment."""
    _, period_end = parse_period(period)
    if first_hire(employee) > period_end:
        return False  # not joined yet
    if not left_before_period(employee, period):
        return True
    if (payments or {}).get(employee.employee_id):
        return True
    return sum((a.adjustment for a in prior_adjustments or []), ZERO) != 0


# ---------- output ----------

def _date_text(d: date | None) -> str:
    return d.isoformat() if d else ""


def _days(d: Decimal) -> Decimal:
    """Show 0.0 as 0 and 2.0 as 2, keep 0.5 as 0.5."""
    return d.quantize(Decimal(1)) if d == d.to_integral_value() else d


# (header, value for one employee, summed in the total row?)
BASE_REGISTER_COLUMNS: list[tuple[str, Callable[[PayLine], object], bool]] = [
    ("計薪月份 Pay Period", lambda ln: ln.period, False),
    ("員工編號 Employee ID", lambda ln: ln.employee.employee_id, False),
    ("姓名 Name", lambda ln: ln.employee.name, False),
    ("到職日 Hire Date", lambda ln: "、".join(_date_text(p.hire_date) for p in _periods_shown(ln)), False),
    ("離職日 Termination Date", lambda ln: "、".join(_date_text(p.termination_date) for p in _periods_shown(ln)
                                                      if p.termination_date), False),
    ("計薪天數 Paid Days", lambda ln: "全月 Full" if ln.paid_days is None else ln.paid_days, False),
    ("月薪 Monthly Salary", lambda ln: ln.employee.monthly_salary, True),
    ("本薪 Base Salary", lambda ln: ln.base_salary, True),
    ("勞保投保薪資 Labor Insured Salary", lambda ln: _blank_if_none(ln, ln.insurance.labor_wage), False),
    ("職災投保薪資 Occupational Insured Salary", lambda ln: _blank_if_none(ln, ln.insurance.occupational_wage), False),
    ("勞退月提繳工資 Pension Wage", lambda ln: _blank_if_none(ln, ln.insurance.pension_wage), False),
    ("保險計費日數 Insured Days", lambda ln: _blank_if_none(ln, ln.insurance.days), False),
    ("健保投保金額 Health Insured Amount", lambda ln: ln.insurance.health_wage or "", False),
    ("健保眷屬人數 NHI Dependants", lambda ln: ln.insurance.nhi_dependants if ln.insurance.health_wage else "",
     False),
    "EARNING_PAYMENTS",
    ("應發合計 Gross Pay", lambda ln: ln.gross_pay, True),
    ("事假日數 Personal Leave Days", lambda ln: _days(ln.personal_leave_days), True),
    ("事假扣款 Personal Leave Deduction", lambda ln: ln.personal_leave_deduction, True),
    ("病假日數（半薪）Sick Leave Days (Half Pay)", lambda ln: _days(ln.sick_half_pay_days), True),
    ("病假扣款（半薪）Sick Leave Deduction (Half Pay)", lambda ln: ln.sick_half_pay_deduction, True),
    ("病假日數（無薪）Sick Leave Days (Unpaid)", lambda ln: _days(ln.sick_unpaid_days), True),
    ("病假扣款（無薪）Sick Leave Deduction (Unpaid)", lambda ln: ln.sick_unpaid_deduction, True),
    ("病假年度累計日數 Sick Leave Days This Leave Year", lambda ln: _days(ln.sick_year_to_date_days), False),
    "INSURANCE_DEDUCTIONS",
    "DEDUCTION_PAYMENTS",
    ("扣項合計 Total Deductions", lambda ln: ln.total_deductions, True),
    ("實發金額 Net Pay", lambda ln: ln.net_pay, True),
    ("雇主負擔勞保 ER Labor Insurance", lambda ln: ln.insurance.er_labor, True),
    ("雇主負擔就保 ER Employment Insurance", lambda ln: ln.insurance.er_employment, True),
    ("雇主負擔職災保險 ER Occupational Accident Insurance", lambda ln: ln.insurance.er_occupational, True),
    ("積欠工資墊償基金 ER Wage Arrears Fund", lambda ln: ln.insurance.er_arrears, True),
    ("雇主提繳勞退 ER Pension", lambda ln: ln.insurance.er_pension, True),
    ("雇主負擔健保 ER Health Insurance", lambda ln: ln.insurance.er_health, True),
    ("雇主前期保費調整 ER Prior Insurance Adjustment", lambda ln: ln.premium_employer_adjustment, True),
    ("雇主負擔合計 ER Total", lambda ln: ln.insurance.employer_total + ln.premium_employer_adjustment, True),
    # last 4 digits only: the full number is in the bank file alone (用戶決定)
    ("銀行帳號末 4 位 Bank Account (last 4)", lambda ln: account_tail(ln.employee.bank_account), False),
    ("備註 Remarks", lambda ln: "；".join(ln.remarks), False),
]


def _periods_shown(ln: PayLine):
    """The periods the register shows: every period in the pay month (left and rehired in the same
    month: both); paid after leaving: the latest period started by the end of the pay month."""
    shown = periods_in_month(ln.employee, ln.period)
    if shown:
        return shown
    _, end = parse_period(ln.period)
    return [period_for(ln.employee, end)]


def _blank_if_none(ln: PayLine, value):
    """Blank for someone with no insurance this month (paid after leaving)."""
    return "" if ln.insurance.days == 0 else value


def _insurance_columns(config: dict):
    names = {i["code"]: i for i in config["pay_items"]}
    codes = employee_item_codes(config)
    values = {"labor": lambda ln: ln.insurance.ee_labor, "employment": lambda ln: ln.insurance.ee_employment,
              "pension_voluntary": lambda ln: ln.insurance.ee_pension, "health": lambda ln: ln.insurance.ee_health}
    return [(f"{names[codes[k]]['name_zh']} {names[codes[k]]['name_en']}", values[k], True) for k in values]


def _payment_column(item: dict):
    code = item["code"]
    header = f"{item['name_zh']} {item['name_en']}"
    return (header, lambda ln: ln.payment_amounts.get(code, ZERO), True)


def register_columns(config: dict) -> list[tuple[str, Callable[[PayLine], object], bool]]:
    """Register columns; one column per payment-instruction pay item in the client config."""
    items = payment_items(config)
    columns = []
    for col in BASE_REGISTER_COLUMNS:
        if col == "EARNING_PAYMENTS":
            # computed earnings (固定津貼, 伙食費, 加班費 免稅／應稅), in config order, then payment instructions
            computed = [i for i in config["pay_items"] if i.get("enabled", True)
                        and i.get("input") in (ALLOWANCE_INPUT, OVERTIME_INPUT, SPLIT_INPUT)]
            for i in computed:
                columns.append(_payment_column(i))
                if i["code"] == (tax_free(config).get("overtime") or {}).get("item"):
                    columns.append(("加班時數 Overtime Hours", lambda ln: _days(ln.overtime.hours), False))
            columns += [_payment_column(i) for i in items if i["type"] == "earning"]
            prior = next(i for i in config["pay_items"] if i["code"] == config_prior_item(config))
            columns.append((f"{prior['name_zh']} {prior['name_en']}", lambda ln: ln.prior_adjustment, True))
        elif col == "INSURANCE_DEDUCTIONS":
            columns += _insurance_columns(config)
            ins_prior = next(i for i in config["pay_items"]
                             if i["code"] == config["social_insurance"]["prior_adjustment_item"])
            columns.append((f"{ins_prior['name_zh']} {ins_prior['name_en']}", lambda ln: ln.premium_deduction, True))
            tax = next(i for i in config["pay_items"] if i["code"] == config["withholding"]["tax_item"])
            columns.append((f"{tax['name_zh']} {tax['name_en']}", lambda ln: ln.withholding.total, True))
            supp = next(i for i in config["pay_items"] if i["code"] == config["nhi_supplementary"]["pay_item"])
            columns.append((f"{supp['name_zh']} {supp['name_en']}", lambda ln: ln.supplementary.premium, True))
        elif col == "DEDUCTION_PAYMENTS":
            columns += [_payment_column(i) for i in items if i["type"] == "deduction"]
        else:
            columns.append(col)
    return columns


def write_register(lines: list[PayLine], path: str | Path, config: dict) -> None:
    columns = register_columns(config)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig adds a BOM so Excel shows Chinese correctly.
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([header for header, _, _ in columns])
        for ln in lines:
            writer.writerow([value(ln) for _, value, _ in columns])
        total_row = []
        for header, value, summed in columns:
            if summed:
                total_row.append(sum((value(ln) for ln in lines), ZERO))
            else:
                total_row.append("")
        total_row[0] = lines[0].period if lines else ""
        total_row[1] = "合計 Total"
        total_row[2] = f"{len(lines)} 人"
        writer.writerow(total_row)


RESIDENCY_LABELS = {"resident": "居住者", "non_resident": "非居住者"}
METHOD_LABELS = {"flat": "5%", "table": "查表"}


def write_withholding_report(path: str | Path, lines: list[PayLine], config: dict,
                             paid_dates: dict | None = None) -> None:
    """paid_dates: closed month -> pay date recorded then (the year of a recovery)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["員工編號 Employee ID", "姓名 Name", "居住身份 Residency", "扣繳方式 Method",
                         "配偶及受扶養人數 Dependants", "按月薪資 Monthly Pay", "按月扣繳 Monthly Tax",
                         "非每月薪資 Non-monthly Pay", "非每月扣繳 Non-monthly Tax", "扣繳合計 Total Tax",
                         "發薪日 Pay Date", "繳稅期限 Payment Deadline", "追回已發薪資 Wages Recovered"])
        for ln in lines:
            w = ln.withholding
            non_res = w.residency == "non_resident"
            writer.writerow([
                ln.employee.employee_id, ln.employee.name, RESIDENCY_LABELS[w.residency],
                "6%／18%" if non_res else METHOD_LABELS[w.method],
                "" if non_res or w.method != "table" else w.dependants,
                w.monthly_pay, w.monthly_tax, w.non_monthly_pay, w.non_monthly_tax, w.total,
                w.pay_date.isoformat(), payment_deadline(w.pay_date, w.residency, config).isoformat(),
                "；".join(recovery_notes(ln.recoveries, w.pay_date, config, paid_dates)),
            ])
        total = sum((ln.withholding.total for ln in lines), ZERO)
        writer.writerow(["合計 Total", f"{len(lines)} 人", "", "", "", "", "", "", "", total, "", "", ""])


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="計算月薪 payroll register")
    parser.add_argument("--period", required=True, help="計薪月份 YYYY-MM")
    parser.add_argument("--config", default="config/client_demo.json")
    parser.add_argument("--data-dir", default="data",
                        help="資料夾：輸入表同各種紀錄（下面每個檔案都可以另外指定）")
    parser.add_argument("--employees", help="員工主檔（預設 <data-dir>/employees.csv）")
    parser.add_argument("--attendance",
                        help="當月出勤輸入表（預設 <data-dir>/attendance_YYYY-MM.csv，冇呢個檔就當全部人冇請假）")
    parser.add_argument("--payments",
                        help="當月付款指令表（預設 <data-dir>/payments_YYYY-MM.csv，冇呢個檔就當冇付款指令）")
    parser.add_argument("--adjustments",
                        help="當月前期調整輸入表（預設 <data-dir>/leave_adjustments_YYYY-MM.csv）")
    parser.add_argument("--leave-history", help="員工請假紀錄檔（預設 <data-dir>/leave_history.csv）")
    parser.add_argument("--balances", help="待扣餘額紀錄（預設 <data-dir>/outstanding_balances.csv）")
    parser.add_argument("--output-dir", default="output", help="報告輸出資料夾")
    parser.add_argument("--output", help="薪資表輸出檔案路徑")
    parser.add_argument("--close", action="store_true",
                        help="確認入帳：存快照、請假紀錄、前期調整同待扣餘額（同一個月再入帳會取代舊紀錄）")
    args = parser.parse_args(argv)

    period = args.period
    parse_period(period)
    data = Path(args.data_dir)
    # the approved config version in force for this month (設定管理)
    run_config = resolve_for_run(args.config, period, args.output_dir,
                                 load_snapshot_configs(data / "snapshots"))
    config_path = run_config.path
    config = load_config(config_path)
    config["_versions"] = run_config.versions
    config["_log_tips"] = run_config.log_tips
    employees = attach_periods(load_employees(args.employees or data / "employees.csv"),
                               load_periods(data / "employment_periods.csv"))
    employees = attach_salary_changes(employees, load_salary_changes(data / "salary_changes.csv",
                                                                     {e.employee_id for e in employees}))
    employees = attach_allowances(employees, load_allowances(data / "allowances.csv",
                                                             {e.employee_id for e in employees}, config))
    by_id = {e.employee_id: e for e in employees}
    employee_ids = set(by_id)

    def optional(path_arg, default_name, label):
        path = Path(path_arg) if path_arg else data / default_name
        if path_arg or path.exists():
            return path
        print(f"找不到{label} {path}，當冇資料")
        return None

    attendance_path = optional(args.attendance, f"attendance_{period}.csv", "出勤表")
    attendance = load_attendance(attendance_path, employee_ids, config, period) if attendance_path else {}
    payments_path = optional(args.payments, f"payments_{period}.csv", "付款指令表")
    payments = load_payments(payments_path, employee_ids, config, period) if payments_path else {}
    adjustments_path = optional(args.adjustments, f"leave_adjustments_{period}.csv", "前期調整輸入表")
    adjustments = load_leave_adjustments(adjustments_path, by_id, config, period) if adjustments_path else []
    # Leave may only be taken on the client's working days.
    calendar = WorkCalendar(config, Path(config_path).parent)
    check_leave_dates(calendar, attendance, adjustments, by_id)
    # 加班表: weekday overtime on working days, rest-day overtime on days off
    overtime_path = data / f"overtime_{period}.csv"
    overtime = load_overtime(overtime_path, employee_ids, config, period) if overtime_path.exists() else {}
    check_overtime_dates(calendar, overtime, by_id, config)

    history_path = Path(args.leave_history) if args.leave_history else data / "leave_history.csv"
    balances_path = Path(args.balances) if args.balances else data / "outstanding_balances.csv"
    log_path = data / "leave_adjustment_log.csv"
    ledger_path = data / "prior_adjustments.csv"
    snapshot_dir = data / "snapshots"

    history = load_leave_history(history_path, config)
    log = load_adjustment_log(log_path, config)
    # Leave records as they stand before this month: corrections closed in earlier months applied.
    earlier = [a for a in log if a.entered_in < period]
    history_before = apply_adjustments(history, earlier, "已入帳的前期調整")
    corrected = apply_adjustments(history_before, adjustments)
    if args.close:
        check_can_close(snapshot_dir, period)
    snapshots = load_snapshots(snapshot_dir)
    snapshot_configs = load_snapshot_configs(snapshot_dir)
    check_salary_changes_against_closed(by_id, snapshots)
    check_allowances_against_closed(by_id, snapshots)
    earlier_recoveries = load_snapshot_recoveries(snapshot_dir)
    check_repeated_recoveries(payments, earlier_recoveries, period, config)
    paid_dates = load_snapshot_pay_dates(snapshot_dir)
    ledger = load_prior_ledger(ledger_path)
    prior = compute_prior_adjustments(by_id, period, corrected, adjustments, snapshots, snapshot_configs, ledger)
    # this month's leave corrections count in the cap at once (用戶決定)
    check_recoveries_against_paid(payments, load_snapshot_wages(snapshot_dir, ledger, period, prior),
                                  earlier_recoveries, period, config)

    balance_entries = load_balances(balances_path)
    balances = balances_before(balance_entries, period)

    insured_path = data / "insured_salary.csv"
    insured_rows = load_insured_wages(insured_path, by_id)
    premium_ledger_path = data / "prior_insurance_adjustments.csv"
    premium_ledger = load_premium_ledger(premium_ledger_path)
    premium_adjustments = compute_premium_adjustments(
        employees, period, load_snapshot_premiums(snapshot_dir, closed_periods(snapshot_dir), snapshot_path),
        snapshot_configs, insured_rows, premium_ledger)
    nhi_history = load_nhi_history(snapshot_dir, closed_periods(snapshot_dir), snapshot_path)
    ytd_history = load_ytd_history(snapshot_dir)
    lines = calculate_payroll(employees, period, config, attendance, corrected, payments, balances, prior,
                              without_auto_rows_of(insured_rows, period), premium_adjustments, nhi_history,
                              overtime)
    review_results = None
    if is_review_month(period, config):
        # Leave corrections already paid, plus this month's, go back to the month the leave was in.
        corrections = [a for a in ledger if a.paid_in != period] + list(prior)
        pay_by_month = add_back_leave_corrections(load_insurable_pay(snapshot_dir), corrections, config)
        # wages recovered go back to the month first paid: earlier closed months', then this month's
        recovered = ([(emp, code, m, a) for p, emp, code, m, a in earlier_recoveries if p != period]
                     + [(ln.employee.employee_id, code, m, a) for ln in lines for code, a, m in ln.recoveries])
        pay_by_month = add_back_recoveries(pay_by_month, recovered, config)
        review_results = review(employees, period, pay_by_month, insured_rows, config)

    for code, reason in classification_exceptions(config):
        print(f"注意：薪資項目 {code} 嘅分類同法規唔一致，客戶寫明例外原因：{reason}")
    out_dir = Path(args.output_dir)
    output = args.output or out_dir / f"payroll_register_{period}.csv"
    paid_on = pay_date(period, config)
    employer_supp = compute_employer_supplementary(lines, period, config, paid_on,
                                                   load_snapshot_employer_differences(snapshot_dir),
                                                   earlier_recoveries)
    # never leave an earlier run's bank file or GL journal beside this register
    read_version_log(out_dir, period)  # stops before any report if the version log was changed
    remove_old_bank_files(out_dir, period)
    remove_old_payslips(out_dir, period)
    if gl_path(out_dir, period).exists():
        gl_path(out_dir, period).unlink()
    journal = build_journal(lines, config, employer_supp) if "gl" in config else None  # stops before any report
    balances_after = {ln.employee.employee_id: balances.get(ln.employee.employee_id, ZERO) - ln.balance_recovered
                      + max(-ln.net_pay, ZERO) for ln in lines}
    ytd = {ln.employee.employee_id: payslip_year_to_date(ln, config, paid_on, ytd_history, closed_periods(snapshot_dir),
                                                        paid_dates)
           for ln in lines}
    slips = build_payslips(lines, config, paid_on, balances_after, ytd=ytd)  # stops before any report too
    write_register(lines, output, config)
    bank = make_bank_files(out_dir, period, lines, config, pay_date(period, config),
                           last_closed_accounts(snapshot_dir, period), "入帳" if args.close else "試算")
    # the client uses one of the formats offered; left out of every format = no transfer
    not_paid = ({e.employee_id: "；".join(sorted({r for r in e.reasons.values() if r}))
                 for e in bank.entries if e.amount > 0 and e.reasons and all(e.reasons.values())}
                if bank is not None else {})
    by_centre = (supplementary_allocation(lines, config, employer_supp) if "gl" in config
                 else {ALL_CENTRES: employer_supp.premium} if employer_supp.premium else {})
    extras = RegisterExtras(employer_supp.premium, by_centre, not_paid,
                            {fmt: total for fmt, (_, total, _) in bank.controls.items()} if bank is not None else None)
    register_xlsx = write_register_xlsx(lines, out_dir / f"payroll_register_{period}.xlsx", config, period,
                                        not args.close, paid_on, extras)
    register_pdf = write_register_pdf(lines, out_dir / f"payroll_register_{period}.pdf", config, period,
                                      not args.close, paid_on, extras)
    names = {e.employee_id: e.name for e in employees}
    balance_report = out_dir / f"outstanding_balances_{period}.csv"
    write_balance_report(balance_report, balance_entries, period, lines, names)
    adjustment_report = out_dir / f"prior_adjustments_{period}.csv"
    write_adjustment_report(adjustment_report, period, prior, names, config)

    total = sum((ln.net_pay for ln in lines), ZERO)
    print(f"完成：{len(lines)} 位員工，實發合計 {total}，輸出至 {output}")
    for ln in lines:
        if ln.remarks:
            print(f"  {ln.employee.employee_id} {ln.employee.name}：{'；'.join(ln.remarks)}（實發 {ln.net_pay}）")
    print(f"待扣餘額報告：{balance_report}")
    if bank is not None:
        for fmt, (count, amount, _) in bank.controls.items():
            print(f"轉帳檔 {fmt.upper()}：{bank.files[fmt] if fmt in bank.files else '冇人入檔，冇出檔'}"
                  f"（{count} 筆，合計 {amount}，轉帳日 {pay_date(period, config)}）")
        for e in bank.entries:
            reasons = sorted({r for r in e.reasons.values() if r})
            if reasons and e.amount > 0:
                print(f"  注意：{e.employee_id} {e.name} 實發 {e.amount} 未入檔：{'；'.join(reasons)}")
        for emp, name, old, new in bank.account_changes:
            print(f"  帳號改動：{emp} {name} {old} → {new}")
        print(f"轉帳摘要：{bank.summary}")
    print(f"前期調整明細：{adjustment_report}（{len(prior)} 項）")
    tax_report = out_dir / f"withholding_{period}.csv"
    write_withholding_report(tax_report, lines, config, paid_dates)
    tax_total = sum((ln.withholding.total for ln in lines), ZERO)
    for ln in lines:
        for n in recovery_notes(ln.recoveries, ln.withholding.pay_date, config, paid_dates):
            print(f"  扣繳注意：{ln.employee.employee_id} {ln.employee.name} 追回 {n}")
    paid = lines[0].withholding.pay_date if lines else None
    print(f"扣繳明細：{tax_report}（扣繳合計 {tax_total}"
          + (f"，出糧日 {paid}，居住者 {payment_deadline(paid, 'resident', config)} 前繳；"
             f"非居住者 {payment_deadline(paid, 'non_resident', config)} 前繳）" if paid else "）"))
    supp_report = out_dir / f"nhi_supplementary_{period}.csv"
    missing = unrecorded_months_in_year(nhi_history, period, paid_on)
    if missing and any(ln.supplementary.bonus for ln in lines):
        print(f"注意：{'、'.join(missing)} 用舊版入帳，冇記低二代健保獎金，本年累計獎金未包括嗰啲月份，"
              "請人手核對補充保費")
    write_supplementary_report(supp_report, lines, employer_supp)
    gl = write_gl(out_dir, period, journal, config, "入帳" if args.close else "試算")
    if gl is not None:
        print(f"GL 分錄：{gl[0]}（借貸各 {gl[1]}）")
    print(f"二代健保補充保費：{supp_report}（個人合計 {sum((ln.supplementary.premium for ln in lines), ZERO)}，"
          f"雇主負擔 {employer_supp.premium}：薪資總額 {employer_supp.salary_total} − 投保金額總額 "
          f"{employer_supp.insured_total}）")
    for note in employer_supp.notes:
        print(f"  注意：{note}")
    premium_report = out_dir / f"prior_insurance_adjustments_{period}.csv"
    write_premium_report(premium_report, premium_adjustments, names)
    print(f"前期保費調整明細：{premium_report}（{len(premium_adjustments)} 項）")
    if review_results is not None:
        review_report = out_dir / f"insured_wage_review_{period}.csv"
        write_review_report(review_report, review_results)
        changes = [r for r in review_results if r.outcome == "change"]
        print(f"投保薪資定期檢討：{review_report}（{len(changes)} 人調整，{review_results[0].effective_from if review_results else ''} 生效）")
    # Payslips and this run's version are prepared before a close locks anything (用戶決定: a locked month
    # without its files must not happen); a close shows no watermark only once everything is saved.
    run_type = "入帳" if args.close else "試算"
    if bank is not None:
        slips = build_payslips(lines, config, paid_on, balances_after, not_paid, ytd)
    staged_slips = staged = None
    try:
        staged_slips = stage_payslips(out_dir, period, slips, draft=not args.close)
        sent = [(staged_slips, f"payslips_{period}"), *((p, p.name) for p in (bank.files.values() if bank else [])),
                (bank.summary if bank else None, f"bank_summary_{period}.csv"),
                (gl[0] if gl else None, f"gl_journal_{period}.csv"),
                (register_xlsx, register_xlsx.name), (register_pdf, register_pdf.name)]
        staged = prepare_version(out_dir, period, run_type, sent)
        if args.close:
            check_free_space(out_dir, 10_000_000 + 2 * staged.bytes)
            period_records = [rec for ln in lines for rec in ln.leave_records]
            save_leave_history(history_path, history, period, period_records)
            save_adjustment_log(log_path, log, period, adjustments)
            save_prior_ledger(ledger_path, ledger, period, prior)
            save_balances(balances_path, balance_entries, period, lines)
            new_rows = rows_for_close(lines, period, insured_rows, min(closed_periods(snapshot_dir) + [period]),
                                      premium_adjustments)
            if review_results is not None:
                new_rows = apply_review(new_rows, review_results, period)
            if new_rows != insured_rows or insured_path.exists():
                save_insured_wages(insured_path, new_rows)
            save_premium_ledger(premium_ledger_path, premium_ledger, period, premium_adjustments)
            snap = write_snapshot(snapshot_dir, period, lines, config, employer_supp.difference, paid_dates)
            if run_config.versions:
                record_close(args.config, period, run_config.versions, config["client_id"])
    except BaseException:
        # not closed: nothing marked 入帳 (bank files, GL) and no prepared files (names, pay) may stay behind
        if args.close:
            remove_old_bank_files(out_dir, period)
            if gl_path(out_dir, period).exists():
                gl_path(out_dir, period).unlink()
        for folder in (staged_slips, staged.folder if staged else staging_dir(out_dir, period)):
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
        raise
    if args.close:
        print(f"已入帳：{period}，快照存入 {snap}")
    else:
        print("試算：未入帳（確認無誤後加 --close 入帳）")
    try:
        slip_dir = publish_payslips(out_dir, period, staged_slips)
        version = commit_version(staged, len(lines), total, config.get("_versions"))
    except BaseException as error:
        if args.close:
            recorded = record_incomplete_close(out_dir, period, f"{type(error).__name__}: {error}")
            raise PayrollDataError(f"{period} 已入帳，但正式工資明細／版本未完成（{error}），"
                                   + ("已記低「入帳未完成」" if recorded else "未能記低（版本紀錄有問題），請人手記錄")
                                   + "；請再入帳一次出返正式檔")
        raise
    print(f"工資明細：{slip_dir}（{len(slips)} 份 PDF{'，試算有水印' if not args.close else ''}）")
    print(f"今次檔案版本：{version}（舊版本全部保留；交俾客戶後用 python -m payroll.run_versions sent 記錄）")


if __name__ == "__main__":
    import sys
    try:
        main()
    except PayrollDataError as error:
        # a data or setup problem: show the message only, without the Python traceback
        print(f"錯誤：{error}", file=sys.stderr)
        sys.exit(1)
