"""二代健保補充保險費 (全民健康保險法第 31、34 條).

Individual (deducted from the employee when the bonus is paid):
  bonuses = pay items classified nhi_employee_bonus (pay_item_classification; 年終獎金、
  恩惠性獎金: rewards not counted in the insured amount). Negative amounts are ignored.
  The bonuses paid in one run are one payment. The part of the year-to-date bonuses
  (calendar year of the pay date, closed months only) above 4 x this month's health
  insured amount is charged 2.11%:
      base = max(0, YTD + this - T) - max(0, YTD - T)
  Paid after leaving, or in a leaving month with no health premium: T uses the health
  insured amount the employee last had (the latest closed month up to the leaving month;
  if none, the leaving month's 月薪資總額 graded on that month's table).
  The part of one payment above the single-payment cap (10,000,000) is not charged.
  A bonus recovered later (negative 二代健保 bonus with relates_to, 用戶決定 final review):
  the bonus paid in the relates_to month is reduced by the amount recovered, that calendar
  year's bonuses are recalculated payment by payment (each with the threshold it was charged
  with), and the premium no longer due is refunded in this run (a negative deduction) for the
  payments deducted within the last 6 months (扣取及繳納補充保險費辦法第 9 條: the employee asks
  the 扣費義務人 within 6 months from the month after deduction; after that, 健保署). Older
  payments, or a recovery larger than the bonus of that month or with no bonus on record, get
  a remark: the employee applies to 健保署 / handled by hand. The company offsets the refund
  against later premiums it pays to 健保署 (same 第 9 條). Later bonuses of that year count the
  reduced amount in the year-to-date.
Employer (投保單位負擔, whole company, each month):
  (salary paid this month - health insured amounts of employees charged health this month)
  x 2.11%, 0 if negative; the rate in effect on the pay date (premiums follow the month paid).
  Not recalculated when hire / termination dates are corrected after closing: the client
  adjusts it by hand when 健保署 bills the difference.
Rates are in config/statutory/tw_health_insurance.json; the client config section
"nhi_supplementary" gives the deduction pay item and the rounding.
"""

from __future__ import annotations

import csv
import decimal
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from payroll.classification import in_nhi_salary, is_nhi_bonus
from payroll.common import PayrollDataError

ZERO = Decimal(0)

# kept in the month's snapshot (year-to-date bonuses of later months; recalculation after a recovery)
SNAPSHOT_NHI_FIELDS = ["nhi_bonus", "nhi_supplementary", "nhi_insured_amount", "nhi_threshold", "nhi_recovered"]
REFUND_MONTHS = 6  # 扣取及繳納補充保險費辦法第 9 條


def months_between(earlier: str, later: str) -> int:
    return (int(later[:4]) - int(earlier[:4])) * 12 + int(later[5:7]) - int(earlier[5:7])


def format_recovered(recovered) -> str:
    """(relates_to, amount) pairs as kept in the snapshot: 2026-03:60000;2026-01:5000"""
    return ";".join(f"{m}:{a}" for m, a in recovered)


def parse_recovered(text: str) -> list:
    result = []
    for part in (text or "").split(";"):
        if part.strip():
            month, amount = part.strip().split(":")
            result.append((month, Decimal(amount)))
    return result


def load_supplementary_config(config: dict) -> None:
    section = config.get("nhi_supplementary")
    if not isinstance(section, dict):
        raise PayrollDataError("設定檔缺少 nhi_supplementary（二代健保補充保費）設定")
    items = {i["code"]: i for i in config["pay_items"]}
    item = items.get(section.get("pay_item"))
    if item is None or not item.get("enabled") or item.get("type") != "deduction":
        raise PayrollDataError(
            f"nhi_supplementary.pay_item 必須係已啟用嘅扣項（目前為 {section.get('pay_item')}）")
    rule = section.get("rounding") or {}
    if not hasattr(decimal, str(rule.get("method"))) or not isinstance(rule.get("decimal_places"), int):
        raise PayrollDataError("nhi_supplementary.rounding 必須有 method（例如 ROUND_HALF_UP）同 decimal_places")


def supplementary_rules(config: dict, day: date) -> dict:
    entries = config["social_insurance"]["_health"]["supplementary"]
    chosen = None
    for e in sorted(entries, key=lambda e: e["effective_from"]):
        if date.fromisoformat(e["effective_from"]) <= day:
            chosen = e
    if chosen is None:
        raise PayrollDataError(f"{day} 未有適用嘅二代健保補充保險費率")
    return chosen


def _round(value: Decimal, config: dict) -> Decimal:
    rule = config["nhi_supplementary"]["rounding"]
    return value.quantize(Decimal(1).scaleb(-int(rule["decimal_places"])), rounding=getattr(decimal, rule["method"]))


def bonus_recovered(payments, config: dict) -> list:
    """(relates_to, amount recovered as a positive number) of negative bonuses in this run."""
    types = {i["code"]: i["type"] for i in config["pay_items"]}
    return [(p.relates_to, -p.amount) for p in payments
            if types.get(p.pay_item) == "earning" and p.amount < 0 and is_nhi_bonus(config, p.pay_item)]


def bonus_paid(payments, config: dict) -> Decimal:
    """Bonuses in this run's payment instructions (negative amounts ignored)."""
    types = {i["code"]: i["type"] for i in config["pay_items"]}
    return sum((p.amount for p in payments
                if types.get(p.pay_item) == "earning" and p.amount > 0 and is_nhi_bonus(config, p.pay_item)), ZERO)


@dataclass(frozen=True)
class Supplementary:
    bonus: Decimal = ZERO  # bonuses paid this run
    year_to_date: Decimal = ZERO  # bonuses paid earlier this year (closed months)
    insured_amount: Decimal = ZERO  # 健保投保金額 the threshold is based on
    threshold: Decimal = ZERO
    base: Decimal = ZERO
    premium: Decimal = ZERO  # deducted this run: charge on this run's bonus less refund (negative = paid back)
    charge: Decimal = ZERO  # premium on this run's bonus
    refund: Decimal = ZERO  # refunded this run for bonuses recovered (positive)
    recovered: tuple = ()  # (relates_to, amount) bonuses recovered this run
    notes: tuple = ()  # what is left for 健保署 / by hand


NO_SUPPLEMENTARY = Supplementary()


def compute_supplementary(bonus: Decimal, year_to_date: Decimal, insured_amount: Decimal,
                          pay_day: date, config: dict) -> Supplementary:
    if bonus <= 0:
        return Supplementary(ZERO, year_to_date, insured_amount)
    rules = supplementary_rules(config, pay_day)
    threshold = insured_amount * Decimal(str(rules["bonus_threshold_multiple"]))
    counted = min(bonus, Decimal(str(rules["single_payment_cap"])))  # above the cap: not charged
    base = max(ZERO, year_to_date + counted - threshold) - max(ZERO, year_to_date - threshold)
    premium = _round(base * Decimal(rules["rate"]), config)
    return Supplementary(bonus, year_to_date, insured_amount, threshold, base, premium, premium)


def salary_paid(base: Decimal, payment_amounts: dict, prior_adjustment: Decimal, leave, config: dict) -> Decimal:
    """Salary paid this month for the employer premium (薪資總額): every taxable item
    (withholding MONTHLY or NON_MONTHLY), as entered (negative amounts included), less leave deductions.
    Premium refunds are not salary."""
    items = {i["code"]: i for i in config["pay_items"]}
    total = base if in_nhi_salary(config, "BASE") else ZERO
    for code, amount in payment_amounts.items():
        if items[code]["type"] == "earning" and in_nhi_salary(config, code):
            total += amount
    if in_nhi_salary(config, config["prior_adjustment"]["pay_item"]):
        total += prior_adjustment
    return total - leave.total


@dataclass(frozen=True)
class EmployerSupplementary:
    salary_total: Decimal
    insured_total: Decimal
    difference: Decimal
    rate: Decimal
    premium: Decimal
    recovered: Decimal = ZERO  # taxable wages recovered this run (positive), already in salary_total
    charged_earlier: Decimal = ZERO  # part of it the original months charged employer premium on
    offset_now: Decimal = ZERO  # part of it that lowered this month's premium
    overpaid: Decimal = ZERO  # premium paid earlier and not taken back this month (for 健保署, by hand)
    underpaid: Decimal = ZERO  # premium this month lowered by amounts never charged (for 健保署, by hand)
    notes: tuple = ()


def compute_employer_supplementary(lines, period: str, config: dict, paid_on: date,
                                   earlier_differences: dict | None = None,
                                   earlier_recoveries=()) -> EmployerSupplementary:
    """paid_on: the pay date of this run (the rate in effect then).
    Wages recovered this run lower this month's salary total. The original month charged employer
    premium only on the part above 0 of that month's company difference (earlier_differences: closed
    month -> difference recorded at close). What the original months charged and what this month
    takes back can differ; the difference x rate is reported for the person running payroll to take
    up with 健保署 (用戶決定: remark, by hand). Recoveries from the same month in earlier closed runs
    (earlier_recoveries: (period, employee_id, pay item, relates_to, amount)) have used part of that
    month's difference already. A month with no recorded difference: no figures, a remark only."""
    salary = sum((ln.salary_paid for ln in lines), ZERO)
    insured = sum((ln.insurance.health_wage for ln in lines), ZERO)
    difference = salary - insured
    rate = Decimal(supplementary_rules(config, paid_on)["rate"])
    premium = _round(difference * rate, config) if difference > 0 else ZERO
    by_month: dict[str, Decimal] = {}
    for ln in lines:
        for code, amount, month in getattr(ln, "recoveries", ()):
            if in_nhi_salary(config, code):
                by_month[month] = by_month.get(month, ZERO) - amount
    if not by_month:
        return EmployerSupplementary(salary, insured, difference, rate, premium)
    recovered = sum(by_month.values(), ZERO)
    known = dict(earlier_differences or {})
    for p, _, code, month, amount in earlier_recoveries:
        if p < period and month in known and in_nhi_salary(config, code):
            known[month] += amount  # amount is negative: that month's difference already taken back
    unknown = sorted(m for m in by_month if m not in known)
    notes = []
    if unknown:
        amount = sum((by_month[m] for m in unknown), ZERO)
        notes.append(f"雇主二代健保：{'、'.join(unknown)} 冇記低當月雇主差額，追回其中 {amount} 嘅影響"
                     "（之前多繳或本月少繳）要人手對返嗰個月報表")
    if unknown and difference < 0:
        # 用戶決定: part of the recoveries found nothing left to offset this month, and which part
        # depends on the unrecorded month: no figures
        notes.append(f"雇主二代健保：本月差額係負數（{difference}），有紀錄月份 "
                     f"{'、'.join(sorted(m for m in by_month if m in known)) or '（冇）'} 嘅多繳／少繳金額未定，"
                     "要同冇紀錄嗰個月一齊人手計")
        return EmployerSupplementary(salary, insured, difference, rate, premium, recovered,
                                     notes=tuple(notes))
    # figures for the months known only: the drop they make in this month's positive difference
    known_amount = sum((r for m, r in by_month.items() if m in known), ZERO)
    offset = max(ZERO, difference + known_amount) - max(ZERO, difference)
    charged = sum((min(r, max(ZERO, known[m])) for m, r in by_month.items() if m in known), ZERO)
    gap = charged - offset
    overpaid = _round(gap * rate, config) if gap > 0 else ZERO
    underpaid = _round(-gap * rate, config) if gap < 0 else ZERO
    if overpaid:
        notes.append(f"雇主二代健保：追回薪資 {known_amount}，原本月份有繳 {charged}，本月只抵到 {offset}，"
                     f"之前多繳約 {overpaid}，要人手向健保署處理")
    if underpaid:
        notes.append(f"雇主二代健保：追回薪資 {known_amount} 令本月少計 {offset}，但原本月份只為 {charged} 繳過，"
                     f"本月少繳約 {underpaid}，要人手向健保署處理")
    return EmployerSupplementary(salary, insured, difference, rate, premium, recovered, charged, offset,
                                 overpaid, underpaid, tuple(notes))


@dataclass(frozen=True)
class NhiHistory:
    bonuses: list  # (period, employee_id, pay date, bonus)
    insured: dict  # (period, employee_id) -> health insured amount charged that month
    unrecorded: list  # closed months that did not record bonuses (closed before 二代健保 was added)
    thresholds: dict = None  # (period, employee_id) -> threshold the bonus was charged with
    recoveries: list = None  # (period recovered in, employee_id, relates_to, amount)


def load_nhi_history(snapshot_dir: str | Path, closed: list[str], snapshot_path) -> NhiHistory:
    bonuses, insured, unrecorded, thresholds, recoveries = [], {}, [], {}, []
    for period in closed:
        with open(snapshot_path(snapshot_dir, period), encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fields = set(reader.fieldnames or [])
            if not {"nhi_bonus", "tax_pay_date"} <= fields:
                unrecorded.append(period)
                continue
            for row in reader:
                emp_id = row["employee_id"].strip()
                amount = (row.get("nhi_insured_amount") or "").strip()
                if amount and Decimal(amount) > 0:
                    insured[(period, emp_id)] = Decimal(amount)
                bonus = (row.get("nhi_bonus") or "").strip()
                paid = (row.get("tax_pay_date") or "").strip()
                if bonus and paid and Decimal(bonus) != 0:
                    bonuses.append((period, emp_id, date.fromisoformat(paid), Decimal(bonus)))
                threshold = (row.get("nhi_threshold") or "").strip()
                if threshold and Decimal(threshold) > 0:
                    thresholds[(period, emp_id)] = Decimal(threshold)
                for month, amount in parse_recovered(row.get("nhi_recovered") or ""):
                    recoveries.append((period, emp_id, month, amount))
    return NhiHistory(bonuses, insured, unrecorded, thresholds, recoveries)


def last_insured_amount(history: NhiHistory | None, employee_id: str, up_to_period: str) -> Decimal | None:
    """The health insured amount of the latest closed month up to `up_to_period` that charged one."""
    if history is None:
        return None
    months = sorted(p for p, e in history.insured if e == employee_id and p <= up_to_period)
    return history.insured[(months[-1], employee_id)] if months else None


def unrecorded_months_in_year(history: NhiHistory, period: str, pay_day: date) -> list[str]:
    """Closed months of the pay date's year (by period) that did not record bonuses: their
    bonuses are missing from the year-to-date, so the person running payroll must check."""
    return [p for p in history.unrecorded if p < period and int(p[:4]) == pay_day.year]


def _payments(history: NhiHistory | None, employee_id: str, period: str) -> list:
    """This employee's bonuses of closed months before `period`: [period, pay date, amount] in pay order."""
    if history is None:
        return []
    return sorted([p, paid, b] for p, emp, paid, b in history.bonuses if emp == employee_id and p < period)


def _apply_recoveries(payments: list, recoveries) -> list:
    """Take each recovery off the bonus paid in its relates_to month (the list's amounts change).
    Returns (relates_to, amount) that could not be taken off: no bonus that month, or more than it."""
    left = []
    by_month = {p[0]: p for p in payments}
    for month, amount in recoveries:
        target = by_month.get(month)
        taken = min(amount, target[2]) if target is not None and target[2] > 0 else ZERO
        if target is not None:
            target[2] -= taken
        if amount - taken > 0:
            left.append((month, amount - taken))
    return left


def _earlier_recoveries(history: NhiHistory | None, employee_id: str, period: str) -> list:
    return [(m, a) for p, emp, m, a in sorted((history.recoveries or []) if history else [])
            if emp == employee_id and p < period]


def year_to_date(history: NhiHistory | None, employee_id: str, period: str, pay_day: date,
                 recovered=()) -> Decimal:
    """Bonuses paid to this employee in closed months before `period`, in the pay date's calendar
    year, less what was recovered from them (earlier runs and `recovered` of this run)."""
    payments = _payments(history, employee_id, period)
    _apply_recoveries(payments, _earlier_recoveries(history, employee_id, period) + list(recovered))
    return sum((b for _, paid, b in payments if paid.year == pay_day.year), ZERO)


def _premiums(payments: list, thresholds: dict, config: dict) -> list:
    """The premium each payment of one year should have been charged, in pay order."""
    result, ytd = [], ZERO
    for p, paid, amount in payments:
        if amount <= 0:
            result.append(ZERO)
            continue
        rules = supplementary_rules(config, paid)
        counted = min(amount, Decimal(str(rules["single_payment_cap"])))
        t = thresholds[p]
        base = max(ZERO, ytd + counted - t) - max(ZERO, ytd - t)
        result.append(_round(base * Decimal(rules["rate"]), config))
        ytd += amount
    return result


def recovery_refund(history: NhiHistory | None, employee_id: str, period: str, recovered,
                    config: dict, pay_day: date | None = None) -> tuple[Decimal, list[str]]:
    """Premium refunded this run for bonuses recovered (see the module docstring), and remarks.
    pay_day: this run's pay date. The 6 months count from the month the premium was deducted
    (the pay date of that bonus) to this run's pay date month (第 9 條: 扣取之次月起 6 個月)."""
    refund_month = f"{pay_day:%Y-%m}" if pay_day else period
    notes = []
    payments = _payments(history, employee_id, period)
    _apply_recoveries(payments, _earlier_recoveries(history, employee_id, period))
    for month, amount in recovered:
        if not month:
            notes.append(f"二代健保：追回獎金 {amount} 冇填原本發放月份，補充保費要人手處理")
    recovered = [(m, a) for m, a in recovered if m]
    after = [list(p) for p in payments]
    for month, amount in _apply_recoveries(after, recovered):
        notes.append(f"二代健保：追回 {month} 獎金 {amount} 超過系統紀錄嗰個月嘅獎金（或者冇紀錄），"
                     "補充保費要人手同健保署處理")
    refund = ZERO
    years = {paid.year for p, paid, _ in payments if p in {m for m, _ in recovered}}
    for year in sorted(years):
        before_y = [p for p in payments if p[1].year == year]
        after_y = [p for p in after if p[1].year == year]
        thresholds = {}
        for p, paid, _ in before_y:
            t = (history.thresholds or {}).get((p, employee_id))
            if t is None and history.insured.get((p, employee_id)):
                t = history.insured[(p, employee_id)] * Decimal(
                    str(supplementary_rules(config, paid)["bonus_threshold_multiple"]))
            thresholds[p] = t
        missing = [p for p, _, b in before_y if b > 0 and thresholds[p] is None]
        if missing:
            notes.append(f"二代健保：{'、'.join(missing)} 冇記低補充保費門檻，追回獎金嘅退費要人手計")
            continue
        for (p, paid, _), was, now in zip(before_y, _premiums(before_y, thresholds, config),
                                          _premiums(after_y, thresholds, config)):
            if was <= now:
                continue
            if months_between(f"{paid:%Y-%m}", refund_month) <= REFUND_MONTHS:
                refund += was - now
            else:
                notes.append(f"二代健保：{p} 扣嘅補充保費多扣 {was - now}，已超過 {REFUND_MONTHS} 個月，"
                             "員工要自己向健保署申請退費")
    return refund, notes


def write_supplementary_report(path: str | Path, lines, employer: EmployerSupplementary) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["員工編號 Employee ID", "姓名 Name", "健保投保金額 Health Insured Amount",
                         "計薪資總額 Salary Counted", "本年已發獎金 Bonus YTD Before",
                         "本次獎金 Bonus This Payment", "門檻（4 倍投保金額）Threshold",
                         "計費金額 Premium Base", "本次應扣 Charge", "退還（追回獎金）Refund",
                         "個人補充保費 Individual Premium"])
        for ln in lines:
            s = ln.supplementary
            writer.writerow([ln.employee.employee_id, ln.employee.name,
                             ln.insurance.health_wage if ln.insurance.health_wage else "",
                             ln.salary_paid, s.year_to_date, s.bonus,
                             s.threshold if s.bonus else "", s.base, s.charge, s.refund, s.premium])
        individual = sum((ln.supplementary.premium for ln in lines), ZERO)
        writer.writerow(["合計 Total", f"{len(lines)} 人", employer.insured_total, employer.salary_total,
                         "", sum((ln.supplementary.bonus for ln in lines), ZERO), "",
                         sum((ln.supplementary.base for ln in lines), ZERO),
                         sum((ln.supplementary.charge for ln in lines), ZERO),
                         sum((ln.supplementary.refund for ln in lines), ZERO), individual])
        writer.writerow([])
        writer.writerow(["雇主補充保費 Employer Supplementary Premium"])
        writer.writerow(["薪資總額 Salary Total", employer.salary_total])
        writer.writerow(["健保投保金額總額 Insured Total", employer.insured_total])
        writer.writerow(["差額 Difference", employer.difference])
        writer.writerow(["費率 Rate", employer.rate])
        writer.writerow(["雇主負擔補充保費 Employer Premium", employer.premium])
        if employer.recovered:
            writer.writerow(["追回薪資 Wages Recovered", employer.recovered])
            writer.writerow(["原本月份有繳嘅部分 Charged Earlier", employer.charged_earlier])
            writer.writerow(["本月已抵 Offset This Month", employer.offset_now])
            writer.writerow(["之前多繳（要人手向健保署處理）Overpaid Earlier", employer.overpaid])
            writer.writerow(["本月少繳（要人手向健保署處理）Underpaid This Month", employer.underpaid])
            for note in employer.notes:
                writer.writerow([note])
