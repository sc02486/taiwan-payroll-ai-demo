"""薪資所得扣繳（居住者：查扣繳稅額表或 5%；非居住者：6% / 18%）.

Statutory figures are shared by all clients (config/statutory/tw_withholding.json),
one entry per tax year. The tax year is the year of the pay date, which each
client sets in withholding.pay_date. Each client maps its pay items to a tax
category (MONTHLY / NON_MONTHLY / NOT_TAXABLE).

Resident, flat:  5% of the month's monthly pay; 2,000 or less is not withheld.
Resident, table: the withholding table by monthly pay and number of spouse and
                 dependants; above the table, the table's own formula.
Non-monthly pay (bonus, back pay, leave corrections of other months), resident:
                 5% of this payroll's total if it reaches the threshold (起扣點).
Non-resident:    everything paid in the month; 6% if at most 1.5 x minimum wage,
                 else 18%; no exemption.
Monthly pay for tax excludes the employee's voluntary pension (勞退條例 §14).
"""

from __future__ import annotations

import calendar
import decimal
import json
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from payroll.classification import is_taxable, withholding_category
from payroll.common import PayrollDataError, parse_period

ZERO = Decimal(0)
RESIDENCIES = {"resident", "non_resident"}
METHODS = {"flat", "table"}


# ---------- config ----------

def load_withholding_config(config: dict, config_dir: str | Path) -> None:
    w = config.get("withholding")
    if not isinstance(w, dict):
        raise PayrollDataError("設定檔缺少 withholding（薪資所得扣繳）設定")
    path = Path(config_dir) / str(w.get("statutory_file", ""))
    if not w.get("statutory_file") or not path.exists():
        raise PayrollDataError(f"找不到扣繳法定資料檔 {path}")
    with open(path, encoding="utf-8") as f:
        statutory = json.load(f)
    if not isinstance(statutory.get("years"), dict) or not statutory["years"]:
        raise PayrollDataError("扣繳法定資料檔必須有 years（每個稅務年度一組）")
    if not RESIDENCIES <= set(statutory.get("payment_deadline") or {}):
        raise PayrollDataError("扣繳法定資料檔必須有 payment_deadline（居住者、非居住者繳稅期限）")

    pay_date_rule(w)  # validates
    rounding = w.get("rounding") or {}
    method = rounding.get("method", "")
    if not (method.startswith("ROUND_") and hasattr(decimal, method)) or not isinstance(rounding.get("decimal_places"), int):
        raise PayrollDataError("withholding.rounding 必須有 method（例如 ROUND_DOWN）同 decimal_places")

    items = {i["code"]: i for i in config["pay_items"]}
    tax_item = items.get(w.get("tax_item"))
    if tax_item is None or not tax_item.get("enabled") or tax_item.get("type") != "deduction":
        raise PayrollDataError(f"withholding.tax_item 必須係已啟用嘅扣項（目前為 {w.get('tax_item')}）")

    w["_statutory"] = statutory
    w["_config_dir"] = str(config_dir)  # the client calendar, for a pay day on a day off


def pay_date_rule(w: dict) -> tuple[str, object]:
    rule = w.get("pay_date")
    if not isinstance(rule, dict):
        raise PayrollDataError("withholding.pay_date 未填（出糧日：month 填 same 或 next，day 填 last 或 1 至 28）")
    month, day = rule.get("month"), rule.get("day")
    if month not in ("same", "next"):
        raise PayrollDataError(f"withholding.pay_date.month 必須係 same 或 next（目前為 {month!r}）")
    if day != "last" and not (isinstance(day, int) and not isinstance(day, bool) and 1 <= day <= 28):
        raise PayrollDataError(f"withholding.pay_date.day 必須係 last 或 1 至 28（目前為 {day!r}）")
    if rule.get("non_working_day", "none") not in NON_WORKING_DAY_RULES:
        raise PayrollDataError("withholding.pay_date.non_working_day 必須係 "
                               + " 或 ".join(NON_WORKING_DAY_RULES) + f"（目前為 {rule.get('non_working_day')!r}）")
    return month, day


NON_WORKING_DAY_RULES = ("none", "previous_working_day")


def pay_date(period: str, config: dict) -> date:
    """The day pay is paid. With non_working_day = previous_working_day, a pay day on a day off of
    the client's calendar moves back to the working day before it (勞基法第 23 條: pay on time);
    withholding, 二代健保 and the bank transfer all use this same date."""
    w = config["withholding"]
    month, day = pay_date_rule(w)
    start, _ = parse_period(period)
    y, m = start.year, start.month
    if month == "next":
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    d = calendar.monthrange(y, m)[1] if day == "last" else day
    paid = date(y, m, d)
    if w["pay_date"].get("non_working_day", "none") == "previous_working_day":
        from payroll.work_calendar import WorkCalendar
        if "_config_dir" not in w:
            raise PayrollDataError("出糧日要按公司行事曆提前，但未讀入設定檔資料夾")
        cal = WorkCalendar(config, w["_config_dir"])
        for _ in range(31):
            if cal.non_working_reason(paid) is None:
                return paid
            paid -= timedelta(days=1)
        raise PayrollDataError(f"{period} 出糧日之前 31 日都搵唔到工作日，請檢查公司行事曆")
    return paid


def payment_deadline(paid: date, residency: str, config: dict) -> date:
    """所得稅法 §92 (rules in the statutory file): residents by a day of the next month;
    non-residents within N days counted from the pay date (the pay date is day 1)."""
    rule = config["withholding"]["_statutory"]["payment_deadline"][residency]
    if rule["type"] == "next_month_day":
        y, m = (paid.year + 1, 1) if paid.month == 12 else (paid.year, paid.month + 1)
        return date(y, m, int(rule["day"]))
    if rule["type"] == "days_from_pay_date":
        return paid + timedelta(days=int(rule["days"]) - 1)
    raise PayrollDataError(f"扣繳法定資料檔 payment_deadline.{residency} 類型不明：{rule['type']}")


def year_rules(config: dict, paid: date) -> dict:
    years = config["withholding"]["_statutory"]["years"]
    rules = years.get(str(paid.year))
    if rules is None:
        raise PayrollDataError(
            f"出糧日 {paid} 屬 {paid.year} 年，扣繳法定資料檔未有 {paid.year} 年（民國 {paid.year - 1911} 年度）"
            "薪資所得扣繳稅額表，請先加入（附財政部官方來源）"
        )
    return rules


# ---------- employee master ----------

@dataclass(frozen=True)
class TaxProfile:
    residency: str = "resident"
    method: str = "flat"
    dependants: int | None = None


def parse_tax_profile(row: dict, emp_id: str) -> TaxProfile:
    def text(name):
        return (row.get(name) or "").strip().lower()

    residency = text("tax_residency") or "resident"
    if residency not in RESIDENCIES:
        raise PayrollDataError(f"員工 {emp_id}：居住身份 tax_residency '{row.get('tax_residency')}' 不明"
                               "（只可以係 resident 居住者 或 non_resident 非居住者）")
    method = text("withholding_method") or "flat"
    if method not in METHODS:
        raise PayrollDataError(f"員工 {emp_id}：扣繳方式 withholding_method '{row.get('withholding_method')}' 不明"
                               "（只可以係 flat 5% 或 table 查表）")
    raw = text("tax_dependants")
    dependants = None
    if raw:
        if not raw.isdigit():
            raise PayrollDataError(f"員工 {emp_id}：配偶及受扶養親屬人數 tax_dependants 必須係 0 或以上整數（目前為 '{raw}'）")
        dependants = int(raw)
    if residency == "resident" and method == "table" and dependants is None:
        raise PayrollDataError(f"員工 {emp_id}：扣繳方式係查表（table），要填配偶及受扶養親屬人數 tax_dependants")
    return TaxProfile(residency, method, dependants)


# ---------- calculation ----------

@dataclass(frozen=True)
class Withholding:
    pay_date: date | None = None
    residency: str = "resident"
    method: str = "flat"
    dependants: int | None = None
    monthly_pay: Decimal = ZERO
    monthly_tax: Decimal = ZERO
    non_monthly_pay: Decimal = ZERO
    non_monthly_tax: Decimal = ZERO

    @property
    def total(self) -> Decimal:
        return self.monthly_tax + self.non_monthly_tax


def _round(amount: Decimal, config: dict) -> Decimal:
    r = config["withholding"]["rounding"]
    return amount.quantize(Decimal(1).scaleb(-r["decimal_places"]), rounding=getattr(decimal, r["method"]))


def _floor(amount: Decimal, step: int) -> Decimal:
    return (amount / step).quantize(Decimal(1), rounding=decimal.ROUND_DOWN) * step


def formula_tax(monthly: Decimal, dependants: int, rules: dict) -> Decimal:
    """Monthly tax by the table's formula (說明 三), before rounding."""
    deduction = (Decimal(rules["exemption_per_person"]) * (dependants + 1)
                 + Decimal(rules["standard_deduction"]) + Decimal(rules["salary_special_deduction"]))
    net = monthly * 12 - deduction
    if net <= 0:
        return ZERO
    for b in rules["brackets"]:
        if b["up_to"] is None or net <= Decimal(b["up_to"]):
            return (net * Decimal(b["rate"]) - Decimal(b["progressive_difference"])) / 12
    raise PayrollDataError("扣繳法定資料檔 brackets 最後一級要係 up_to null")


def table_tax(monthly: Decimal, dependants: int, rules: dict, config: dict) -> Decimal:
    """The withholding table: bands of whole yuan; pay with cents falls in the band of its whole yuan.
    Above the table's top band, or more dependants than its columns, use the table's formula."""
    table = rules["table"]
    whole = int(monthly.to_integral_value(rounding=decimal.ROUND_DOWN))
    if whole < table[0][0]:
        return ZERO
    if whole <= table[-1][1] and dependants < len(table[0]) - 2:
        row = next(r for r in table if r[0] <= whole <= r[1])
        return Decimal(row[2 + dependants])
    tax = _round(formula_tax(monthly, dependants, rules), config)
    return ZERO if tax <= Decimal(rules["monthly_exempt_max"]) else tax


def compute_withholding(profile: TaxProfile, period: str, monthly_pay: Decimal, non_monthly_pay: Decimal,
                        config: dict) -> Withholding:
    paid = pay_date(period, config)
    rules = year_rules(config, paid)
    monthly_pay = max(monthly_pay, ZERO)
    if profile.residency == "non_resident":
        total = monthly_pay + non_monthly_pay
        low_max = Decimal(rules["minimum_wage"]) * Decimal(rules["nonresident_low_multiplier"])
        rate = Decimal(rules["nonresident_low_rate"]) if total <= low_max else Decimal(rules["nonresident_rate"])
        tax = _round(total * rate, config) if total > 0 else ZERO
        # one total for the month: shown on the monthly line
        return Withholding(paid, profile.residency, profile.method, profile.dependants,
                           monthly_pay, tax, non_monthly_pay, ZERO)
    exempt = Decimal(rules["monthly_exempt_max"])
    if profile.method == "table":
        monthly_tax = table_tax(monthly_pay, profile.dependants, rules, config)
    else:
        monthly_tax = _round(monthly_pay * Decimal(rules["flat_rate"]), config)
        if monthly_tax <= exempt:
            monthly_tax = ZERO
    if non_monthly_pay >= Decimal(rules["non_monthly_threshold"]):
        non_monthly_tax = _round(non_monthly_pay * Decimal(rules["non_monthly_rate"]), config)
    else:
        non_monthly_tax = ZERO
    return Withholding(paid, profile.residency, profile.method, profile.dependants,
                       monthly_pay, monthly_tax, non_monthly_pay, non_monthly_tax)


def taxable_pay(base: Decimal, payment_amounts: dict, prior_adjustment: Decimal, leave,
                voluntary_pension: Decimal, config: dict) -> tuple[Decimal, Decimal]:
    """(monthly pay for tax, non-monthly pay) per the client's tax categories.

    voluntary_pension: 勞退自提 deducted this month, including top-ups of earlier months
    (refunds of earlier months as a negative amount): not taxed (勞退條例 §14).
    A negative non-monthly item (e.g. leave pay recovered for an earlier month) does not
    reduce the tax on this payment's bonus or back pay: a bonus is a one-off payment
    taxed on its own (client decision)."""
    w = config["withholding"]
    items = {i["code"]: i for i in config["pay_items"]}
    amounts = [("BASE", base)] + [(code, amount) for code, amount in payment_amounts.items()
                                  if items[code]["type"] == "earning"]
    amounts.append((config["prior_adjustment"]["pay_item"], prior_adjustment))
    totals = {"MONTHLY": ZERO, "NON_MONTHLY": ZERO, "NOT_TAXABLE": ZERO}
    for code, amount in amounts:
        category = withholding_category(config, code)
        if category == "NON_MONTHLY" and amount < 0:
            continue
        totals[category] += amount
    monthly = totals["MONTHLY"] - leave.total - voluntary_pension
    return monthly, totals["NON_MONTHLY"]


def recovery_notes(recoveries, paid: date, config: dict, paid_dates: dict | None = None) -> list[str]:
    """What to do about tax on wages recovered (taxable negative earnings, 用戶決定): the recovery
    does not reduce this run's withholding; it belongs to the year the amount was first paid, which
    is the pay date of the relates_to month: as recorded when that month was closed (paid_dates),
    else by today's pay date rule. 扣繳憑單 are made per calendar year (所得稅法第 92 條), so an
    earlier year's must be corrected; in the same year that year's 扣繳憑單 shows the net amount."""
    notes = []
    for code, amount, relates_to in recoveries:
        if not is_taxable(config, code):
            continue
        first_paid = (paid_dates or {}).get(relates_to)
        if first_paid is None:
            try:
                first_paid = pay_date(relates_to, config)
            except PayrollDataError:
                notes.append(f"{code} {amount}（{relates_to} 發）：搵唔到嗰個月嘅出糧日，請人手確認屬邊個年度")
                continue
        what = ("同年度：年底扣繳憑單填淨額，多扣嘅稅要人手處理" if first_paid.year == paid.year
                else f"要更正 {first_paid.year} 年度扣繳憑單")
        notes.append(f"{code} {amount}（{relates_to} 發）：{what}")
    return notes
