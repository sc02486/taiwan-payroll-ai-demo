"""Fixed monthly allowances, overtime pay and the tax-free parts of meal allowance and overtime.

data/allowances.csv: employee_id, pay_item, amount, effective_from (YYYY-MM), note
    The row with the latest effective_from on or before the pay month applies (0 stops it).
    Allowances are wages (勞基法第 2 條第 3 款): prorated like base salary, part of the daily wage
    for leave and of the hourly wage for overtime, counted in the insured wage.

data/overtime_YYYY-MM.csv: employee_id, date, type (weekday / rest_day), hours, note
    Hourly wage = (monthly salary that day + fixed allowances) / 30 / 8 (勞動部); first 2 hours of a
    day x 4/3, the rest x 5/3 (勞基法第 24 條). Weekday overtime only on working days, at most 4 hours;
    rest-day overtime only on days off, at most 8 hours (more: by hand).

Tax (client config tax_free):
    meal allowance up to 3,000 a month is tax-free (營利事業所得稅查核準則第 88 條), the rest taxable;
    overtime of the first 46 hours of the month is tax-free (查核準則第 71 條第 13 款, 勞基法第 32 條),
    the rest taxable. Each is shown as two pay items (免稅 / 應稅).
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path

from payroll.common import PayrollDataError, parse_period, round_amount

ZERO = Decimal(0)
ALLOWANCE_INPUT = "allowance"
OVERTIME_INPUT = "overtime"
SPLIT_INPUT = "tax_free_split"
ALLOWANCE_FIELDS = ["employee_id", "pay_item", "amount", "effective_from"]
OVERTIME_FIELDS = ["employee_id", "date", "type", "hours"]
OVERTIME_TYPES = {"weekday": "平日", "rest_day": "休息日"}
REMARK_OVER_LIMIT = "加班超過勞基法第 32 條每月上限"


def allowance_items(config: dict) -> list[str]:
    return [i["code"] for i in config["pay_items"] if i.get("input") == ALLOWANCE_INPUT and i.get("enabled", True)]


def tax_free(config: dict) -> dict:
    return config.get("tax_free") or {}


def overtime_rules(config: dict) -> dict | None:
    return config.get("overtime")


def validate_allowance_config(config: dict) -> None:
    """The tax-free split items must be pay items of the right input; the overtime rules complete."""
    codes = {i["code"]: i for i in config["pay_items"]}
    ot_free = tax_free(config).get("overtime")
    if ot_free is not None and Decimal(str(ot_free.get("monthly_free_hours"))) != Decimal(46):
        raise PayrollDataError("設定 tax_free.overtime.monthly_free_hours 暫時只可以係 46（勞基法第 32 條）；"
                               "勞資會議同意延長到 54 要同時檢查每三個月 138 小時上限，未做，要人手處理")
    for key, rule in tax_free(config).items():
        for field in ("item", "free_item"):
            if rule.get(field) not in codes:
                raise PayrollDataError(f"設定 tax_free.{key}.{field} {rule.get(field)} 唔係薪資項目")
        if codes[rule["free_item"]].get("input") != SPLIT_INPUT:
            raise PayrollDataError(f"設定 tax_free.{key}.free_item {rule['free_item']} 嘅 input 要係 {SPLIT_INPUT}")
    enabled = [i for i in config["pay_items"] if i.get("enabled", True)]
    free_items = {r.get("free_item") for r in tax_free(config).values()}
    for i in enabled:
        if i.get("input") == SPLIT_INPUT and i["code"] not in free_items:
            raise PayrollDataError(f"薪資項目 {i['code']}（input {SPLIT_INPUT}）唔係 tax_free 任何一項嘅 free_item")
        if i.get("input") == OVERTIME_INPUT and i["code"] != (tax_free(config).get("overtime") or {}).get("item"):
            raise PayrollDataError(f"薪資項目 {i['code']}（input {OVERTIME_INPUT}）要係 tax_free.overtime.item")
        if i.get("input") in (ALLOWANCE_INPUT, OVERTIME_INPUT, SPLIT_INPUT) and i.get("type") != "earning":
            raise PayrollDataError(f"薪資項目 {i['code']} 係津貼／加班費，type 要係 earning")
    if any(i.get("input") == OVERTIME_INPUT for i in enabled) and overtime_rules(config) is None:
        raise PayrollDataError("設定啟用咗加班費項目，但冇 overtime（加班費規則）")
    for key, rule in tax_free(config).items():
        for field in ("item", "free_item"):
            if not any(i["code"] == rule.get(field) for i in enabled):
                raise PayrollDataError(f"設定 tax_free.{key}.{field} {rule.get(field)} 唔係已啟用嘅薪資項目")
    ot = overtime_rules(config)
    if ot is not None:
        for field in ("hours_per_day", "weekday_max_hours", "rest_day_max_hours", "tiers"):
            if field not in ot:
                raise PayrollDataError(f"設定 overtime 缺少 {field}")
        from payroll.work_calendar import WEEKDAY_CODES
        if ot.get("regular_day_off") not in WEEKDAY_CODES:
            raise PayrollDataError("設定 overtime.regular_day_off（例假日）要係星期代號，例如 Sun")
        if ot["regular_day_off"] not in (config.get("calendar") or {}).get("weekly_days_off", []):
            raise PayrollDataError("設定 overtime.regular_day_off（例假日）要係 calendar.weekly_days_off 其中一日")
        tiers = _tiers(config)
        legal = [(Fraction(2), Fraction(4, 3)), (None, Fraction(5, 3))]  # 勞基法第 24 條
        if len(tiers) != 2 or tiers[0][0] != legal[0][0] or tiers[1][0] is not None \
                or tiers[0][1] < legal[0][1] or tiers[1][1] < legal[1][1]:
            raise PayrollDataError("設定 overtime.tiers 要係頭 2 小時倍率唔低過 4/3，之後唔低過 5/3（勞基法第 24 條）")
        if "overtime" not in tax_free(config):
            raise PayrollDataError("設定有 overtime 但冇 tax_free.overtime（加班費免稅時數同項目）")


def _fraction(text: str, where: str) -> Fraction:
    try:
        return Fraction(str(text))
    except (ValueError, ZeroDivisionError):
        raise PayrollDataError(f"{where} 倍率 '{text}' 唔係數字或者分數（例如 4/3）")


def _tiers(config: dict) -> list[tuple[Fraction | None, Fraction]]:
    """(hours in the tier or None for the rest, multiplier)."""
    return [(None if t.get("hours") is None else Fraction(str(t["hours"])), _fraction(t["multiplier"], "overtime.tiers"))
            for t in overtime_rules(config)["tiers"]]


# ---------- loading ----------

def load_allowances(path, employee_ids: set[str], config: dict) -> dict[str, tuple]:
    """employee_id -> ((YYYY-MM, pay item, amount), ...) oldest first. A missing file means none.
    Every wrong row is listed at once."""
    path = Path(path)
    if not path.exists():
        return {}
    allowed = set(allowance_items(config))
    result: dict[str, list] = {}
    seen = {}
    problems = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in ALLOWANCE_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"津貼表 {path.name} 缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            where = f"第 {line_no} 行"
            emp = (row.get("employee_id") or "").strip()
            code = (row.get("pay_item") or "").strip()
            month = (row.get("effective_from") or "").strip()
            bad = []
            if emp not in employee_ids:
                bad.append(f"員工編號 {emp} 不在員工主檔")
            if code not in allowed:
                bad.append(f"{code} 唔係已啟用嘅固定津貼項目（{', '.join(sorted(allowed))}）")
            if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
                bad.append(f"生效月份 '{month}' 要係 YYYY-MM（津貼唔可以月中轉）")
            try:
                amount = Decimal((row.get("amount") or "").strip())
                if amount < 0 or amount != amount.to_integral_value():
                    bad.append(f"金額 {amount} 要係 0 或正整數（停發填 0）")
            except InvalidOperation:
                bad.append(f"金額唔係數字 '{row.get('amount')}'")
            key = (emp, code, month)
            if not bad and key in seen:
                bad.append(f"同第 {seen[key]} 行重複（{emp} {code} {month}）")
            if bad:
                problems.append(f"{where}：" + "，".join(bad))
                continue
            seen[key] = line_no
            result.setdefault(emp, []).append((month, code, amount))
    if problems:
        raise PayrollDataError(f"津貼表 {path.name} 有問題：" + "；".join(problems))
    return {k: tuple(sorted(v)) for k, v in result.items()}


def attach_allowances(employees: list, allowances: dict) -> list:
    from dataclasses import replace
    return [replace(e, allowance_history=allowances[e.employee_id]) if e.employee_id in allowances else e
            for e in employees]


def check_allowances_against_closed(by_id: dict, snapshots: dict) -> None:
    """The allowance table may not change a closed month (as for salary changes): 補發 BACK_PAY instead."""
    for (month, emp_id), snap in sorted(snapshots.items()):
        e = by_id.get(emp_id)
        if e is None or snap.fixed_allowances is None:
            continue
        now = allowances_in(e, month)
        then = snap.allowance_items if snap.allowance_items is not None else None
        changed = (now != then) if then is not None else (sum(now.values(), ZERO) != snap.fixed_allowances)
        if changed:
            raise PayrollDataError(
                f"津貼表改咗已入帳月份 {month} 員工 {emp_id} 嘅固定津貼（入帳時 {format_items(then) if then is not None else snap.fixed_allowances}，"
                f"而家計出 {format_items(now)}）：已入帳月份唔可以追溯改津貼，請改生效月份，舊月份用補發 BACK_PAY")


def format_items(items: dict[str, Decimal]) -> str:
    """Snapshot text of a month's allowances: CODE:amount;... in code order (empty: none)."""
    return ";".join(f"{c}:{a}" for c, a in sorted(items.items()))


def parse_items(text: str) -> dict[str, Decimal]:
    return {c: Decimal(a) for c, a in (part.split(":") for part in text.split(";") if part)}


def allowances_in(employee, period: str) -> dict[str, Decimal]:
    """The fixed monthly allowances in force for a pay month (full-month amounts, zero ones left out).
    None in a month not employed (paid after leaving, between two periods). After a rehire only rows
    effective from the new period's hire month count: the old period's allowances are not carried over
    (審查後決定: a rehire's allowances are entered again)."""
    from payroll.employment import period_for, previous_period, segments
    segs = segments(employee, period)
    if not segs:
        return {}
    current = period_for(employee, segs[-1][0])
    first_month = "0000-00"
    if current is not None and previous_period(employee, current) is not None:
        first_month = current.hire_date.strftime("%Y-%m")
    latest: dict[str, Decimal] = {}
    for month, code, amount in getattr(employee, "allowance_history", ()):
        if first_month <= month <= period:
            latest[code] = amount
    return {c: a for c, a in latest.items() if a}


def fixed_allowances(employee, period: str) -> Decimal:
    return sum(allowances_in(employee, period).values(), ZERO)


@dataclass(frozen=True)
class OvertimeRecord:
    employee_id: str
    day: date
    kind: str  # weekday / rest_day
    hours: Decimal
    note: str = ""


def load_overtime(path, employee_ids: set[str], config: dict, period: str) -> dict[str, list[OvertimeRecord]]:
    path = Path(path)
    if overtime_rules(config) is None:
        raise PayrollDataError(f"有加班表 {path.name}，但客戶設定冇 overtime（加班費規則）")
    start, end = parse_period(period)
    result: dict[str, list] = {}
    seen = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in OVERTIME_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"加班表 {path.name} 缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            where = f"加班表第 {line_no} 行"
            emp = (row.get("employee_id") or "").strip()
            if emp not in employee_ids:
                raise PayrollDataError(f"{where}：員工編號 {emp} 不在員工主檔")
            try:
                day = date.fromisoformat((row.get("date") or "").strip())
            except ValueError:
                raise PayrollDataError(f"{where}：日期 '{row.get('date')}' 要係 YYYY-MM-DD")
            if not start <= day <= end:
                raise PayrollDataError(f"{where}：{day} 唔喺計薪月份 {period}")
            kind = (row.get("type") or "").strip()
            if kind not in OVERTIME_TYPES:
                raise PayrollDataError(f"{where}：type '{kind}' 要係 weekday（平日）或 rest_day（休息日）；"
                                       "國定假日、例假日加班暫時要人手處理")
            try:
                hours = Decimal((row.get("hours") or "").strip())
            except InvalidOperation:
                raise PayrollDataError(f"{where}：時數唔係數字 '{row.get('hours')}'")
            if hours <= 0 or hours % Decimal("0.5"):
                raise PayrollDataError(f"{where}：時數要大過 0，以半小時為單位（例如 1.5）")
            key = (emp, day)
            if key in seen:
                raise PayrollDataError(f"{where}：{emp} {day} 同第 {seen[key]} 行重複，請合併做一行")
            seen[key] = line_no
            result.setdefault(emp, []).append(OvertimeRecord(emp, day, kind, hours, (row.get("note") or "").strip()))
    return {k: sorted(v, key=lambda r: r.day) for k, v in result.items()}


def check_overtime_dates(calendar, overtime: dict, employees: dict, config: dict) -> None:
    """Weekday overtime on a working day, rest-day overtime on a day off, within the daily caps,
    while employed."""
    from payroll.employment import employed_on
    from payroll.work_calendar import WEEKDAY_CODES
    rules = overtime_rules(config) or {}
    problems = []
    for emp_id, records in overtime.items():
        e = employees[emp_id]
        for r in records:
            where = f"員工 {emp_id} {r.day} {OVERTIME_TYPES[r.kind]}加班 {r.hours} 小時"
            if not employed_on(e, r.day):
                problems.append(f"{where}：嗰日唔喺任職期間")
                continue
            off = calendar.non_working_reason(r.day)
            holiday = calendar.holiday_name(r.day)
            if holiday:
                problems.append(f"{where}：嗰日係{holiday}（假日），國定假日／補假加班（勞基法第 39 條）暫時要人手計")
                continue
            if r.kind == "rest_day" and WEEKDAY_CODES[r.day.weekday()] == rules.get("regular_day_off"):
                problems.append(f"{where}：嗰日係例假日（勞基法第 36、40 條），例假日加班暫時要人手處理")
                continue
            if r.kind == "weekday":
                if off:
                    problems.append(f"{where}：嗰日係{off}，唔係工作日（休息日加班 type 填 rest_day）")
                elif r.hours > Decimal(str(rules["weekday_max_hours"])):
                    problems.append(f"{where}：平日加班每日最多 {rules['weekday_max_hours']} 小時（勞基法第 32 條，一日連正常工時唔超過 12 小時）")
            else:
                if not off:
                    problems.append(f"{where}：嗰日係工作日，唔係休息日（平日加班 type 填 weekday）")
                elif r.hours > Decimal(str(rules["rest_day_max_hours"])):
                    problems.append(f"{where}：休息日加班超過 {rules['rest_day_max_hours']} 小時，暫時要人手計")
    if problems:
        raise PayrollDataError("加班表有問題：" + "；".join(problems))


# ---------- calculation ----------

def _tier_factor(hours: Fraction, tiers) -> Fraction:
    """Sum of hours x multiplier for one day's first `hours` hours."""
    left, total = hours, Fraction(0)
    for size, multiplier in tiers:
        take = left if size is None else min(left, size)
        total += take * multiplier
        left -= take
        if left <= 0:
            break
    return total


def _to_decimal(value: Fraction) -> Decimal:
    return Decimal(value.numerator) / Decimal(value.denominator)


@dataclass(frozen=True)
class Overtime:
    hours: Decimal = ZERO
    free_hours: Decimal = ZERO
    total: Decimal = ZERO  # overtime pay, rounded
    free: Decimal = ZERO  # tax-free part (first N hours of the month)
    taxable: Decimal = ZERO
    over_limit: bool = False


NO_OVERTIME = Overtime()


def compute_overtime(records: list[OvertimeRecord], wage_on, config: dict) -> Overtime:
    """wage_on(day): monthly salary that day plus the month's fixed allowances."""
    if not records:
        return NO_OVERTIME
    rules = overtime_rules(config)
    tiers = _tiers(config)
    divisor = Fraction(str(config["proration"]["divisor"])) * Fraction(str(rules["hours_per_day"]))
    limit = Fraction(str(tax_free(config)["overtime"]["monthly_free_hours"]))
    used = Fraction(0)
    total = free = Fraction(0)
    for r in sorted(records, key=lambda x: x.day):
        hours = Fraction(str(r.hours))
        rate = Fraction(str(wage_on(r.day))) / divisor
        total += rate * _tier_factor(hours, tiers)
        free_hours = max(min(hours, limit - used), Fraction(0))
        free += rate * _tier_factor(free_hours, tiers)
        used += hours
    total_r = round_amount(_to_decimal(total), config)
    free_r = round_amount(_to_decimal(free), config)
    all_hours = sum((r.hours for r in records), ZERO)
    return Overtime(all_hours, min(all_hours, _to_decimal(limit)), total_r, free_r, total_r - free_r,
                    all_hours > _to_decimal(limit))


def prorated_allowances(monthly: dict[str, Decimal], paid_days: int | None, config: dict) -> dict[str, Decimal]:
    """Full month (paid_days None): the full amounts; else amount / 30 x paid days, each rounded."""
    if paid_days is None:
        return dict(monthly)
    divisor = Decimal(str(config["proration"]["divisor"]))
    return {c: round_amount(a / divisor * Decimal(paid_days), config) for c, a in monthly.items()}


def meal_leave_share(monthly: dict[str, Decimal], leave, config: dict) -> Decimal:
    """The meal allowance's share of the leave deducted: meal / 30 x the deducted day-weights.
    That part of the meal allowance was not actually paid, so it is not tax-free."""
    meal = tax_free(config).get("meal")
    amount = monthly.get(meal["item"], ZERO) if meal else ZERO
    if not amount:
        return ZERO
    rules = config["leave"]
    weight = (leave.personal_days * Decimal(str(rules["personal_leave"]["deduction_ratio"]))
              + leave.sick_half_pay_days * Decimal(str(rules["sick_leave"]["deduction_ratio_within_cap"]))
              + leave.sick_unpaid_days * Decimal(str(rules["sick_leave"]["deduction_ratio_over_cap"])))
    return round_amount(amount / Decimal(str(rules["daily_rate_divisor"])) * weight, config)


def split_tax_free(amounts: dict[str, Decimal], overtime: Overtime, config: dict,
                   meal_leave: Decimal = ZERO, period: str | None = None) -> dict[str, Decimal]:
    """Pay item amounts with the meal allowance and overtime split into tax-free and taxable items.
    meal_leave: the meal share of the leave deducted (not actually paid, so not tax-free)."""
    result = dict(amounts)
    meal = tax_free(config).get("meal")
    if meal and result.get(meal["item"]):
        if period is not None and period < meal.get("effective_from", "0000-00"):
            raise PayrollDataError(f"伙食費免稅上限 {meal['monthly_cap']} 由 {meal['effective_from']} 起先適用，"
                                   f"{period} 嘅上限唔同（查核準則第 88 條舊規定），要人手處理")
        paid = result[meal["item"]]
        free = max(min(paid - meal_leave, Decimal(str(meal["monthly_cap"]))), ZERO)
        result[meal["free_item"]] = free
        result[meal["item"]] = paid - free
    ot = tax_free(config).get("overtime")
    if ot and overtime.total:
        result[ot["free_item"]] = overtime.free
        result[ot["item"]] = overtime.taxable
    return {c: a for c, a in result.items() if a}
