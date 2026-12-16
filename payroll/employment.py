"""Employment periods (任職期間): one person, one employee ID, one or more periods.

data/employment_periods.csv (optional) lists the periods:
    employee_id, hire_date, termination_date (blank = still employed),
    termination_reason, seniority (blank/auto, merge, separate), seniority_note
An employee with rows there uses only those rows, and the employee master's
hire_date / termination_date must equal the latest period. Everyone else has one
period from the employee master, so clients without the file work as before.

Seniority (勞動基準法第 10 條): a period continues the previous one's seniority when
the rehire is before (previous termination + 1 day) + 3 calendar months; the
seniority column overrides this (merge / separate, with a note).

Identity: the employee master may carry national_id_hash, an HMAC-SHA256 of the
national ID with the client's secret key (environment variable PAYROLL_ID_KEY), so
the system can tell the same person apart without keeping the ID itself. Two
employee IDs with the same hash stop the run: one person must have one ID.
"""

from __future__ import annotations

import calendar
import csv
import hashlib
import hmac
import os
import re
import sys
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from payroll.common import PayrollDataError, parse_period

PERIOD_FIELDS = ["employee_id", "hire_date", "termination_date", "termination_reason", "seniority", "seniority_note"]
SENIORITY_CHOICES = {"", "auto", "merge", "separate"}
HASH_FIELD = "national_id_hash"
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
KEY_VARIABLE = "PAYROLL_ID_KEY"


@dataclass(frozen=True)
class Period:
    hire_date: date
    termination_date: date | None = None
    termination_reason: str = ""
    seniority: str = "auto"  # auto / merge / separate
    seniority_note: str = ""
    seniority_start: date | None = None  # filled in by with_seniority

    def covers(self, day: date) -> bool:
        return self.hire_date <= day and (self.termination_date is None or day <= self.termination_date)


# ---------- seniority ----------

def three_month_limit(termination: date) -> date:
    """First day that is no longer within 3 months after leaving (勞基法第 10 條「未滿三個月」).
    Counted from the day after leaving; the period ends the day before the corresponding day
    of the third month, or, with no corresponding day, on that month's last day (民法第 121 條)."""
    start = termination + timedelta(days=1)
    total = start.year * 12 + start.month - 1 + 3
    y, m = divmod(total, 12)
    m += 1
    if start.day <= calendar.monthrange(y, m)[1]:
        return date(y, m, start.day)  # the corresponding day: no longer within 3 months
    return date(y, m, calendar.monthrange(y, m)[1]) + timedelta(days=1)  # day after the month's last day


def merges_with_previous(previous: Period, current: Period) -> bool:
    if current.seniority == "merge":
        return True
    if current.seniority == "separate":
        return False
    return current.hire_date < three_month_limit(previous.termination_date)


def with_seniority(periods: list[Period]) -> tuple[Period, ...]:
    result: list[Period] = []
    for p in sorted(periods, key=lambda p: p.hire_date):
        start = p.hire_date
        if result and merges_with_previous(result[-1], p):
            start = result[-1].seniority_start
        result.append(replace(p, seniority_start=start))
    return tuple(result)


# ---------- reading an employee's periods ----------

def periods_of(employee) -> tuple[Period, ...]:
    periods = getattr(employee, "periods", ())
    if periods:
        return periods
    return with_seniority([Period(employee.hire_date, employee.termination_date)])


def employed_on(employee, day: date) -> bool:
    return any(p.covers(day) for p in periods_of(employee))


def segments(employee, month: str) -> list[tuple[date, date]]:
    """(first day, last day) of every period inside the month, in date order."""
    start, end = parse_period(month)
    result = []
    for p in periods_of(employee):
        first = max(p.hire_date, start)
        last = min(p.termination_date, end) if p.termination_date is not None else end
        if first <= last:
            result.append((first, last))
    return result


def first_hire(employee) -> date:
    return periods_of(employee)[0].hire_date


def period_for(employee, day: date) -> Period | None:
    """The period covering `day`, else the latest period that started on or before it."""
    chosen = None
    for p in periods_of(employee):
        if p.hire_date <= day:
            chosen = p
    return chosen


def continuous_hire(employee, day: date) -> date | None:
    """Hire date of the period of `day`, going back through rehires on the day after leaving
    (no break in employment): such a month counts as a full month (user decision)."""
    current = period_for(employee, day)
    if current is None:
        return None
    hire = current.hire_date
    for p in reversed([p for p in periods_of(employee) if p.hire_date < current.hire_date]):
        if p.termination_date is not None and p.termination_date + timedelta(days=1) == hire:
            hire = p.hire_date
        else:
            break
    return hire


def periods_in_month(employee, month: str) -> list[Period]:
    start, end = parse_period(month)
    return [p for p in periods_of(employee)
            if p.hire_date <= end and (p.termination_date is None or p.termination_date >= start)]


def previous_period(employee, period: Period) -> Period | None:
    earlier = [p for p in periods_of(employee) if p.hire_date < period.hire_date]
    return earlier[-1] if earlier else None


def last_termination_on_or_before(employee, day: date) -> date | None:
    ends = [p.termination_date for p in periods_of(employee)
            if p.termination_date is not None and p.termination_date <= day]
    return max(ends) if ends else None


def seniority_start(employee, day: date) -> date:
    """Seniority start of the period covering `day` (or the latest one started before it)."""
    p = period_for(employee, day)
    return (p or periods_of(employee)[0]).seniority_start


def not_employed_in_month(employee, month: str) -> bool:
    return not segments(employee, month)


def left_before(employee, month: str) -> bool:
    """Not employed at all in the month, after at least one period ended before it
    (left, or between two periods)."""
    start, _ = parse_period(month)
    return not_employed_in_month(employee, month) and last_termination_on_or_before(employee, start) is not None


def describe_segments(segs: list[tuple[date, date]]) -> str:
    return "、".join(f"{a.month:02d}/{a.day:02d}–{b.month:02d}/{b.day:02d}" for a, b in segs)


# ---------- loading ----------

def _parse_date(raw: str, where: str, label: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise PayrollDataError(f"{where}：{label}格式錯誤 '{raw}'（應為 YYYY-MM-DD）")


def load_periods(path: str | Path) -> dict[str, list[Period]]:
    path = Path(path)
    if not path.exists():
        return {}
    result: dict[str, list[Period]] = {}
    problems = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in PERIOD_FIELDS[:3] if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"任職期間表 {path} 缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            where = f"任職期間表第 {line_no} 行"
            emp_id = (row.get("employee_id") or "").strip()
            try:
                hire = _parse_date((row.get("hire_date") or "").strip(), where, "到職日")
                raw_term = (row.get("termination_date") or "").strip()
                term = _parse_date(raw_term, where, "離職日") if raw_term else None
            except PayrollDataError as error:
                problems.append(str(error))
                continue
            seniority = (row.get("seniority") or "").strip().lower()
            note = (row.get("seniority_note") or "").strip()
            if seniority not in SENIORITY_CHOICES:
                problems.append(f"{where}：{emp_id} seniority '{seniority}' 不明（只可以留空、auto、merge 或 separate）")
                continue
            if seniority in ("merge", "separate") and not note:
                problems.append(f"{where}：{emp_id} 人手指定年資 {seniority} 要喺 seniority_note 寫明原因")
            if term is not None and term < hire:
                problems.append(f"{where}：{emp_id} 離職日 {term} 早過到職日 {hire}")
            result.setdefault(emp_id, []).append(
                Period(hire, term, (row.get("termination_reason") or "").strip(), seniority or "auto", note))
    for emp_id, periods in result.items():
        periods.sort(key=lambda p: p.hire_date)
        for a, b in zip(periods, periods[1:]):
            if a.termination_date is None:
                problems.append(f"{emp_id}：{a.hire_date} 起嘅任職未填離職日，但之後仲有 {b.hire_date} 起嘅任職")
            elif b.hire_date <= a.termination_date:
                problems.append(f"{emp_id}：{b.hire_date} 起嘅任職同 {a.hire_date}–{a.termination_date} 重疊")
        if periods and periods[0].seniority == "merge":
            problems.append(f"{emp_id}：第一段任職（{periods[0].hire_date}）冇之前嘅任職可以合併年資")
    if problems:
        raise PayrollDataError(f"任職期間表 {path} 有 {len(problems)} 項錯誤：\n"
                               + "\n".join(f"  {p}" for p in problems))
    return result


def attach_periods(employees: list, periods: dict[str, list[Period]]) -> list:
    """Employees with their periods. The master's dates must match the latest period."""
    by_id = {e.employee_id for e in employees}
    unknown = sorted(set(periods) - by_id)
    problems = [f"任職期間表有員工主檔冇嘅員工編號：{'、'.join(unknown)}"] if unknown else []
    result = []
    for e in employees:
        rows = periods.get(e.employee_id)
        if not rows:
            result.append(replace(e, periods=with_seniority([Period(e.hire_date, e.termination_date)])))
            continue
        latest = rows[-1]
        if (e.hire_date, e.termination_date) != (latest.hire_date, latest.termination_date):
            problems.append(
                f"{e.employee_id}：員工主檔到職／離職日（{e.hire_date}／{e.termination_date or '在職'}）"
                f"同任職期間表最後一段（{latest.hire_date}／{latest.termination_date or '在職'}）唔一致")
        result.append(replace(e, periods=with_seniority(rows)))
    if problems:
        raise PayrollDataError("任職期間資料唔一致：\n" + "\n".join(f"  {p}" for p in problems))
    return result


def check_identity(rows: list[dict]) -> None:
    """national_id_hash: 64 hex characters; one hash, one employee ID."""
    seen: dict[str, str] = {}
    problems = []
    for row in rows:
        emp_id = (row.get("employee_id") or "").strip()
        value = (row.get(HASH_FIELD) or "").strip().lower()
        if not value:
            continue
        if not HASH_PATTERN.match(value):
            problems.append(f"{emp_id}：{HASH_FIELD} 格式錯誤（要用 python -m payroll.employment 產生，64 個字元）")
            continue
        if value in seen and seen[value] != emp_id:
            problems.append(f"{seen[value]} 同 {emp_id} 係同一人（身份證指紋相同），請客戶合併成一個員工編號，"
                            "再入職喺任職期間表加一行")
        seen.setdefault(value, emp_id)
    if problems:
        raise PayrollDataError("員工主檔身份資料有問題：\n" + "\n".join(f"  {p}" for p in problems))


def national_id_hash(national_id: str, key: str) -> str:
    if not key:
        raise PayrollDataError(f"未設定 {KEY_VARIABLE}（客戶專用密鑰），唔可以產生身份證指紋")
    normalised = national_id.strip().upper()
    return hmac.new(key.encode("utf-8"), normalised.encode("utf-8"), hashlib.sha256).hexdigest()


if __name__ == "__main__":
    # python -m payroll.employment A123456789  -> prints the hash to put in national_id_hash
    if len(sys.argv) != 2:
        print("用法：python -m payroll.employment <身份證號碼>", file=sys.stderr)
        sys.exit(2)
    try:
        print(national_id_hash(sys.argv[1], os.environ.get(KEY_VARIABLE, "")))
    except PayrollDataError as error:
        print(f"錯誤：{error}", file=sys.stderr)
        sys.exit(1)


# ---------- salary changes with an effective month (調薪生效月份，用戶決定) ----------

SALARY_CHANGE_FIELDS = ["employee_id", "effective_from", "monthly_salary", "note"]


def parse_effective(text: str) -> date:
    """An effective date: YYYY-MM (the 1st of that month) or YYYY-MM-DD (a mid-month change)."""
    text = (text or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}", text):
        start, _ = parse_period(text)
        return start
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
    raise PayrollDataError(f"生效日期 '{text}' 格式唔啱（要 YYYY-MM 或 YYYY-MM-DD）")


def load_salary_changes(path, employee_ids: set[str]) -> dict[str, list[tuple[date, Decimal]]]:
    """data/salary_changes.csv: employee_id, effective_from (YYYY-MM or YYYY-MM-DD), monthly_salary, note.
    The master's monthly_salary is the salary before the first change. A missing file means none."""
    path = Path(path)
    if not path.exists():
        return {}
    result: dict[str, list] = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in SALARY_CHANGE_FIELDS[:3] if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"調薪紀錄缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            where = f"調薪紀錄第 {line_no} 行"
            emp = (row.get("employee_id") or "").strip()
            if emp not in employee_ids:
                raise PayrollDataError(f"{where}：員工編號 {emp} 不在員工主檔")
            try:
                day = parse_effective(row.get("effective_from") or "")
            except PayrollDataError as error:
                raise PayrollDataError(f"{where}：{error}（月份）")
            try:
                salary = Decimal((row.get("monthly_salary") or "").strip())
            except InvalidOperation:
                raise PayrollDataError(f"{where}：月薪不是數字 '{row.get('monthly_salary')}'")
            if salary <= 0:
                raise PayrollDataError(f"{where}：月薪要大過 0")
            changes = result.setdefault(emp, [])
            if any(d == day for d, _ in changes):
                raise PayrollDataError(f"{where}：員工 {emp} {day} 已經有一筆調薪，請合併")
            changes.append((day, salary))
    return {k: sorted(v) for k, v in result.items()}


def attach_salary_changes(employees: list, changes: dict) -> list:
    """Employees with their salary history: (effective date, salary) pairs, the master salary first."""
    return [replace(e, salary_history=((date.min, e.monthly_salary), *changes[e.employee_id]))
            if e.employee_id in changes else e for e in employees]


def salary_on(employee, day: date):
    """The monthly salary in force on a day (the latest change effective on or before it)."""
    history = getattr(employee, "salary_history", ())
    if not history:
        return employee.monthly_salary
    return [s for d, s in history if d <= day][-1]


def salary_in(employee, period: str):
    """The monthly salary in force at the end of the pay month."""
    return salary_on(employee, parse_period(period)[1])


def salary_pieces(employee, period: str) -> list[tuple[date, date, Decimal]]:
    """(first day, last day, salary) parts of the month; one part when no change starts mid-month."""
    start, end = parse_period(period)
    cuts = [d for d, _ in getattr(employee, "salary_history", ()) if start < d <= end]
    firsts = [start, *cuts]
    lasts = [d - timedelta(days=1) for d in cuts] + [end]
    return [(a, b, salary_on(employee, a)) for a, b in zip(firsts, lasts)]


def salary_for_insurance(employee, period: str):
    """月薪 plus fixed monthly allowances, used as the insured wage when there is no insured wage row: the salary on the first day of the
    month's (last) employment part, i.e. the salary when insured (a raise later in the month changes the
    insured wage only from a later month: 勞工保險條例第 14 條, user decision)."""
    from payroll.allowances import fixed_allowances
    segs = segments(employee, period)
    # plus the month's fixed allowances (經常性給與, 勞保局投保薪資申報範圍): 月薪 + 津貼 is the wage graded
    return salary_on(employee, segs[-1][0] if segs else parse_period(period)[0]) + fixed_allowances(employee, period)
