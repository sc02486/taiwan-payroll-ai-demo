"""Leave records: monthly attendance sheet, leave history, sick leave year and annual cap.

Attendance sheet (data/attendance_YYYY-MM.csv): one row per leave taken,
with its date. Leave history (data/leave_history.csv): every leave record
saved when a pay period is closed, plus "opening" rows for leave taken before
the system was used. The sick leave already taken in the current sick leave
year is worked out from the history, so nobody keeps a running total by hand.
"""

from __future__ import annotations

import csv
from typing import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from payroll.common import PayrollDataError, parse_period, round_amount

LEAVE_TYPE_LABELS = {"personal": "事假", "sick": "病假"}

# How the sick leave year is counted (client config leave.sick_leave.year_basis):
#   hire_anniversary: from each anniversary of the hire date
#   calendar_year:    from 1 January
SICK_YEAR_BASES = {"hire_anniversary", "calendar_year"}

OPENING_SOURCE = "opening"
ATTENDANCE_FIELDS = ["employee_id", "leave_date", "leave_type", "days"]
HISTORY_FIELDS = ["employee_id", "leave_date", "leave_type", "days", "source", "note"]


@dataclass(frozen=True)
class LeaveRecord:
    employee_id: str
    leave_date: date
    leave_type: str  # "personal" or "sick"
    days: Decimal
    source: str = ""  # pay period the record belongs to, or "opening"
    note: str = ""


@dataclass(frozen=True)
class SickLeaveSplit:
    within_cap_days: Decimal  # half pay
    over_cap_days: Decimal  # unpaid
    year_to_date_days: Decimal  # sick days used in the sick leave year, as of the end of the period
    parts: tuple = ()  # (leave date, half-pay days, unpaid days) per sick record of this month


# ---------- parsing ----------

def parse_days(text: str, where: str, config: dict, max_days: Decimal | None) -> Decimal:
    text = (text or "").strip()
    try:
        days = Decimal(text)
    except InvalidOperation:
        raise PayrollDataError(f"{where}：日數不是數字 '{text}'")
    if not days.is_finite():
        raise PayrollDataError(f"{where}：日數不是數字 '{text}'")
    if days <= 0:
        raise PayrollDataError(f"{where}：日數必須大於 0（目前為 {days}）")
    unit = Decimal(str(config["leave"]["min_unit_days"]))
    if days % unit != 0:
        raise PayrollDataError(f"{where}：日數 {days} 不是 {unit} 日的倍數")
    if max_days is not None and days > max_days:
        raise PayrollDataError(f"{where}：一行最多 {max_days} 日（目前為 {days}）")
    return days


def parse_record(row: dict, where: str, config: dict, source: str, max_days: Decimal | None) -> LeaveRecord:
    emp_id = (row.get("employee_id") or "").strip()
    if not emp_id:
        raise PayrollDataError(f"{where}：員工編號空白")
    raw_date = (row.get("leave_date") or "").strip()
    try:
        leave_date = date.fromisoformat(raw_date)
    except ValueError:
        raise PayrollDataError(f"{where}：請假日期格式錯誤 '{raw_date}'（應為 YYYY-MM-DD）")
    leave_type = (row.get("leave_type") or "").strip()
    if leave_type not in LEAVE_TYPE_LABELS:
        raise PayrollDataError(
            f"{where}：假別 '{leave_type}' 不正確（應為 {' 或 '.join(LEAVE_TYPE_LABELS)}）"
        )
    days = parse_days(row.get("days"), where, config, max_days)
    return LeaveRecord(emp_id, leave_date, leave_type, days, source, (row.get("note") or "").strip())


def check_columns(reader: csv.DictReader, required: list[str], label: str) -> None:
    missing = [c for c in required if c not in (reader.fieldnames or [])]
    if missing:
        raise PayrollDataError(f"{label}缺少欄位: {', '.join(missing)}")


def check_one_day_per_date(records: list[LeaveRecord], label: str) -> None:
    """All leave on one date for one employee cannot add up to more than 1 day."""
    totals: dict[tuple[str, date], Decimal] = {}
    for r in records:
        key = (r.employee_id, r.leave_date)
        totals[key] = totals.get(key, Decimal(0)) + r.days
    for (emp_id, leave_date), total in sorted(totals.items()):
        if total > 1:
            raise PayrollDataError(f"{label}員工 {emp_id}：{leave_date} 請假合共 {total} 日，超過 1 日")


# ---------- attendance sheet ----------

def load_attendance(path: str | Path, employee_ids: set[str], config: dict, period: str) -> dict[str, list[LeaveRecord]]:
    """Read one month's attendance sheet. Employees not listed have no leave."""
    start, end = parse_period(period)
    records: list[LeaveRecord] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        check_columns(reader, ATTENDANCE_FIELDS, "出勤表")
        for line_no, row in enumerate(reader, start=2):
            where = f"出勤表第 {line_no} 行"
            rec = parse_record(row, where, config, source=period, max_days=Decimal(1))
            if rec.employee_id not in employee_ids:
                raise PayrollDataError(f"{where}：員工編號 {rec.employee_id} 不在員工主檔")
            if not (start <= rec.leave_date <= end):
                raise PayrollDataError(f"{where}：請假日期 {rec.leave_date} 不在計薪月份 {period} 之內")
            records.append(rec)
    check_one_day_per_date(records, "出勤表")
    result: dict[str, list[LeaveRecord]] = {}
    for rec in records:
        result.setdefault(rec.employee_id, []).append(rec)
    return result


# ---------- leave history ----------

def load_leave_history(path: str | Path, config: dict) -> list[LeaveRecord]:
    """Read the leave history. A missing file means no history yet."""
    path = Path(path)
    if not path.exists():
        return []
    records: list[LeaveRecord] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        check_columns(reader, HISTORY_FIELDS, "請假紀錄檔")
        for line_no, row in enumerate(reader, start=2):
            where = f"請假紀錄檔第 {line_no} 行"
            source = (row.get("source") or "").strip()
            if source == OPENING_SOURCE:
                max_days = None  # opening rows may carry several days in one line
            else:
                try:
                    start, end = parse_period(source)
                except PayrollDataError:
                    raise PayrollDataError(f"{where}：source '{source}' 應為 YYYY-MM 或 {OPENING_SOURCE}")
                max_days = Decimal(1)
            rec = parse_record(row, where, config, source=source, max_days=max_days)
            if source != OPENING_SOURCE and not (start <= rec.leave_date <= end):
                raise PayrollDataError(f"{where}：請假日期 {rec.leave_date} 不在 {source} 之內")
            records.append(rec)
    check_one_day_per_date([r for r in records if r.source != OPENING_SOURCE], "請假紀錄檔")
    return records


def save_leave_history(path: str | Path, history: list[LeaveRecord], period: str,
                       period_records: list[LeaveRecord]) -> list[LeaveRecord]:
    """Close a pay period: replace that period's rows in the history with period_records."""
    kept = [r for r in history if r.source != period]
    new_history = kept + [
        LeaveRecord(r.employee_id, r.leave_date, r.leave_type, r.days, period, r.note) for r in period_records
    ]
    new_history.sort(key=lambda r: (r.employee_id, r.leave_date, r.source != OPENING_SOURCE, r.leave_type))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(HISTORY_FIELDS)
        for r in new_history:
            writer.writerow([r.employee_id, r.leave_date.isoformat(), r.leave_type, r.days, r.source, r.note])
    return new_history


# ---------- sick leave year and annual cap ----------

def anniversary(hire_date: date, year: int) -> date:
    """Hire anniversary in a given year. A 29 Feb hire uses 28 Feb in other years."""
    try:
        return hire_date.replace(year=year)
    except ValueError:
        return date(year, 2, 28)


def sick_year_start(leave_date: date, hire_date: date, basis: str) -> date:
    if basis == "calendar_year":
        return date(leave_date.year, 1, 1)
    this_year = anniversary(hire_date, leave_date.year)
    if this_year <= leave_date:
        return this_year
    return anniversary(hire_date, leave_date.year - 1)


def split_sick_leave(records: list[LeaveRecord], history: list[LeaveRecord], hire_date: date,
                     period: str, period_end: date, config: dict,
                     chain_start: Callable[[date], date] | None = None) -> SickLeaveSplit:
    """Split this period's sick leave into half-pay days (within the annual cap)
    and unpaid days (over the cap).

    Sick leave already taken is counted from the history: every sick record of
    the same sick leave year dated before the leave being checked. History rows
    of this same period are ignored, because this period's attendance sheet
    replaces them. Leave in one month is counted in date order, so the day that
    crosses the cap is split.
    """
    rule = config["leave"]["sick_leave"]
    cap = Decimal(str(rule["annual_cap_days"]))
    basis = rule["year_basis"]
    prior = [h for h in history if h.leave_type == "sick" and h.source != period]
    this_month = sorted((r for r in records if r.leave_type == "sick"), key=lambda r: r.leave_date)

    within = Decimal(0)
    over = Decimal(0)
    parts = []
    counted_this_month: list[LeaveRecord] = []
    def start_for(day: date) -> date:
        """(seniority start, start of the sick year) for a leave on `day`."""
        chain = chain_start(day) if chain_start else hire_date
        return chain, max(sick_year_start(day, chain, basis), chain)

    for rec in this_month:
        _, year_start = start_for(rec.leave_date)
        used = sum((h.days for h in prior if year_start <= h.leave_date < rec.leave_date), Decimal(0))
        used += sum((r.days for r in counted_this_month if r.leave_date >= year_start), Decimal(0))
        available = max(cap - used, Decimal(0))
        half_pay = min(rec.days, available)
        within += half_pay
        over += rec.days - half_pay
        parts.append((rec.leave_date, half_pay, rec.days - half_pay))
        counted_this_month.append(rec)

    _, year_start = start_for(period_end)
    ytd = sum((h.days for h in prior if year_start <= h.leave_date <= period_end), Decimal(0))
    ytd += sum((r.days for r in this_month if r.leave_date >= year_start), Decimal(0))
    return SickLeaveSplit(within, over, ytd, tuple(parts))


# ---------- leave deductions for one employee and one month ----------

@dataclass(frozen=True)
class LeaveDeductions:
    personal_days: Decimal
    personal: Decimal
    sick_half_pay_days: Decimal
    sick_half_pay: Decimal
    sick_unpaid_days: Decimal
    sick_unpaid: Decimal
    sick_year_to_date_days: Decimal

    @property
    def total(self) -> Decimal:
        return self.personal + self.sick_half_pay + self.sick_unpaid

    def by_item(self, config: dict) -> dict[str, Decimal]:
        """Deduction per pay item code from the client config."""
        leave = config["leave"]
        return {
            leave["personal_leave"]["pay_item"]: self.personal,
            leave["sick_leave"]["pay_item_within_cap"]: self.sick_half_pay,
            leave["sick_leave"]["pay_item_over_cap"]: self.sick_unpaid,
        }


def leave_deduction(salary: Decimal, days: Decimal, ratio, config: dict) -> Decimal:
    """Monthly salary / leave divisor * days * ratio, rounded per the client config."""
    if days == 0:
        return Decimal(0)
    divisor = Decimal(str(config["leave"]["daily_rate_divisor"]))
    return round_amount(salary / divisor * days * Decimal(str(ratio)), config)


def _deduction_by_salary(salary, dated_days, ratio, config: dict) -> Decimal:
    """leave_deduction when the salary can change within the month (月中調薪): the daily rate of
    each day uses the salary in force that day; one rounding for the item."""
    if not callable(salary):
        return leave_deduction(salary, sum((d for _, d in dated_days), Decimal(0)), ratio, config)
    by_salary: dict[Decimal, Decimal] = {}
    for day, days in dated_days:
        if days:
            by_salary[salary(day)] = by_salary.get(salary(day), Decimal(0)) + days
    if len(by_salary) <= 1:
        return leave_deduction(next(iter(by_salary), Decimal(0)), sum(by_salary.values(), Decimal(0)), ratio, config)
    divisor = Decimal(str(config["leave"]["daily_rate_divisor"]))
    return round_amount(sum((s / divisor * d for s, d in by_salary.items()), Decimal(0)) * Decimal(str(ratio)),
                        config)


def compute_leave_deductions(salary, leaves: list[LeaveRecord], history: list[LeaveRecord],
                             hire_date: date, period: str, config: dict,
                             chain_start: Callable[[date], date] | None = None) -> LeaveDeductions:
    """Personal and sick leave deductions for one month, each rounded on its own.
    salary: the monthly salary, or salary(day) when it changes within the month (月中調薪).
    chain_start(day): seniority start of the employment period of that day (rehire):
    the sick year counts from it, and leave before it (an earlier, separate period) is
    not counted. Without it: hire_date."""
    _, end = parse_period(period)
    leave_cfg = config["leave"]
    sick_rule = leave_cfg["sick_leave"]
    personal = [(r.leave_date, r.days) for r in leaves if r.leave_type == "personal"]
    sick = split_sick_leave(leaves, history, hire_date, period, end, config, chain_start)
    return LeaveDeductions(
        personal_days=sum((d for _, d in personal), Decimal(0)),
        personal=_deduction_by_salary(salary, personal, leave_cfg["personal_leave"]["deduction_ratio"], config),
        sick_half_pay_days=sick.within_cap_days,
        sick_half_pay=_deduction_by_salary(salary, [(d, w) for d, w, _ in sick.parts],
                                           sick_rule["deduction_ratio_within_cap"], config),
        sick_unpaid_days=sick.over_cap_days,
        sick_unpaid=_deduction_by_salary(salary, [(d, o) for d, _, o in sick.parts],
                                         sick_rule["deduction_ratio_over_cap"], config),
        sick_year_to_date_days=sick.year_to_date_days,
    )
