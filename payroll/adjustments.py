"""Prior-period adjustments (前期調整).

A closed pay period is never changed. When --close is run, the result of each
employee is saved as a snapshot (data/snapshots/payroll_YYYY-MM.csv): this is
"what was paid at the time".

Leave reported late, cancelled or corrected for a closed month is entered in
the current month's adjustment sheet (data/leave_adjustments_YYYY-MM.csv),
with the original leave date:

    employee_id, leave_date, leave_type, old_days, new_days, note

  old_days = days on record now (0 for leave reported late)
  new_days = corrected days (0 to cancel)

The program applies the corrections to the leave records, recalculates every
closed month of that employee from the earliest corrected month onwards (sick
leave year-to-date changes can move a later month from half pay to unpaid),
compares each month with what was already deducted (snapshot plus any earlier
adjustments) and pays or recovers the difference this month as the
prior-period adjustment pay item.

On --close the corrections are saved to data/leave_adjustment_log.csv and the
differences to data/prior_adjustments.csv. Closing the same month again
replaces that month's rows, so nothing is counted twice.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from payroll.insurance import SNAPSHOT_INSURANCE_FIELDS, snapshot_premiums
from payroll.nhi_supplementary import SNAPSHOT_NHI_FIELDS, format_recovered
from payroll.allowances import format_items, parse_items
from payroll.ytd import FIELDS as YTD_FIELDS, line_values as ytd_line_values, tax_free_pay
from payroll.common import PayrollDataError, parse_period
from payroll.employment import employed_on, period_for, periods_in_month, salary_on, salary_pieces, seniority_start
from payroll.leave import (
    LEAVE_TYPE_LABELS,
    OPENING_SOURCE,
    LeaveRecord,
    check_one_day_per_date,
    compute_leave_deductions,
)

ZERO = Decimal(0)
ADJUSTMENT_FIELDS = ["employee_id", "leave_date", "leave_type", "old_days", "new_days"]
LOG_FIELDS = ["employee_id", "leave_date", "leave_type", "old_days", "new_days", "entered_in", "note"]
LEDGER_FIELDS = ["employee_id", "adjusted_period", "paid_in", "pay_item",
                 "deduction_before", "deduction_after", "adjustment", "note"]


@dataclass(frozen=True)
class LeaveAdjustment:
    employee_id: str
    leave_date: date
    leave_type: str
    old_days: Decimal
    new_days: Decimal
    entered_in: str  # pay period the correction was entered in
    note: str = ""

    @property
    def month(self) -> str:
        return self.leave_date.strftime("%Y-%m")


@dataclass(frozen=True)
class PriorAdjustment:
    """One pay item of one closed month that changes after the corrections."""
    employee_id: str
    adjusted_period: str
    paid_in: str
    pay_item: str
    deduction_before: Decimal  # already deducted (snapshot + earlier adjustments)
    deduction_after: Decimal  # deduction after the corrections
    note: str = ""

    @property
    def adjustment(self) -> Decimal:
        """Amount paid this month: + pays back (補發), - recovers (扣回)."""
        return self.deduction_before - self.deduction_after


@dataclass(frozen=True)
class SnapshotRow:
    period: str
    employee_id: str
    monthly_salary: Decimal
    deductions: dict  # leave pay item code -> amount deducted
    # fixed monthly allowances (full-month amounts) that month; None in snapshots made before allowances
    fixed_allowances: Decimal | None = None
    allowance_items: dict | None = None  # pay item -> full-month amount that month (None: older snapshot)


def config_prior_item(config: dict) -> str:
    return config["prior_adjustment"]["pay_item"]


def validate_prior_adjustment_config(config: dict) -> None:
    section = config.get("prior_adjustment")
    if not isinstance(section, dict) or "pay_item" not in section:
        raise PayrollDataError("設定檔缺少 prior_adjustment.pay_item（前期調整的薪資項目）")
    items = {item["code"]: item for item in config["pay_items"]}
    code = section["pay_item"]
    if code not in items:
        raise PayrollDataError(f"prior_adjustment.pay_item {code} 不在 pay_items 之內")
    if items[code].get("type") != "earning" or items[code].get("input") != "prior_adjustment":
        raise PayrollDataError(
            f"前期調整項目 {code} 的 type 必須是 earning、input 必須是 prior_adjustment"
        )


def _decimal_days(text: str, where: str, config: dict, name: str) -> Decimal:
    text = (text or "").strip()
    try:
        days = Decimal(text)
    except InvalidOperation:
        raise PayrollDataError(f"{where}：{name} 不是數字 '{text}'")
    if not days.is_finite():
        raise PayrollDataError(f"{where}：{name} 不是數字 '{text}'")
    if days < 0 or days > 1:
        raise PayrollDataError(f"{where}：{name} 必須在 0 至 1 之間（目前為 {days}）")
    unit = Decimal(str(config["leave"]["min_unit_days"]))
    if days % unit != 0:
        raise PayrollDataError(f"{where}：{name} {days} 不是 {unit} 日的倍數")
    return days


def _parse_adjustment(row: dict, where: str, config: dict, entered_in: str) -> LeaveAdjustment:
    emp_id = (row.get("employee_id") or "").strip()
    if not emp_id:
        raise PayrollDataError(f"{where}：員工編號空白")
    raw_date = (row.get("leave_date") or "").strip()
    try:
        leave_date = date.fromisoformat(raw_date)
    except ValueError:
        raise PayrollDataError(f"{where}：原本請假日期格式錯誤 '{raw_date}'（應為 YYYY-MM-DD）")
    leave_type = (row.get("leave_type") or "").strip()
    if leave_type not in LEAVE_TYPE_LABELS:
        raise PayrollDataError(f"{where}：假別 '{leave_type}' 不正確（應為 {' 或 '.join(LEAVE_TYPE_LABELS)}）")
    old_days = _decimal_days(row.get("old_days"), where, config, "old_days")
    new_days = _decimal_days(row.get("new_days"), where, config, "new_days")
    if old_days == new_days:
        raise PayrollDataError(f"{where}：old_days 同 new_days 一樣（{old_days}），冇嘢要更正")
    return LeaveAdjustment(emp_id, leave_date, leave_type, old_days, new_days, entered_in,
                           (row.get("note") or "").strip())


# ---------- adjustment sheet (this month's input) ----------

def load_leave_adjustments(path: str | Path, employees: dict, config: dict, period: str) -> list[LeaveAdjustment]:
    """employees: employee_id -> Employee (to check the date was during employment)."""
    start, _ = parse_period(period)
    result: list[LeaveAdjustment] = []
    seen: dict[tuple, int] = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in ADJUSTMENT_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"前期調整輸入表缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            where = f"前期調整輸入表第 {line_no} 行"
            adj = _parse_adjustment(row, where, config, period)
            emp = employees.get(adj.employee_id)
            if emp is None:
                raise PayrollDataError(f"{where}：員工編號 {adj.employee_id} 不在員工主檔")
            if adj.leave_date >= start:
                raise PayrollDataError(
                    f"{where}：{adj.leave_date} 唔係之前月份；當月或之後的請假請直接改出勤表"
                )
            if not employed_on(emp, adj.leave_date):
                raise PayrollDataError(f"{where}：{adj.leave_date} 唔喺員工 {adj.employee_id} 在職期間")
            key = (adj.employee_id, adj.leave_date, adj.leave_type)
            if key in seen:
                raise PayrollDataError(
                    f"{where}：同第 {seen[key]} 行係同一員工、同一日、同一假別，請合併成一行"
                )
            seen[key] = line_no
            result.append(adj)
    return result


# ---------- adjustment log (corrections already closed) ----------

def load_adjustment_log(path: str | Path, config: dict) -> list[LeaveAdjustment]:
    path = Path(path)
    if not path.exists():
        return []
    result = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in LOG_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"前期調整紀錄缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            entered_in = (row.get("entered_in") or "").strip()
            parse_period(entered_in)
            result.append(_parse_adjustment(row, f"前期調整紀錄第 {line_no} 行", config, entered_in))
    return result


def save_adjustment_log(path: str | Path, log: list[LeaveAdjustment], period: str,
                        adjustments: list[LeaveAdjustment]) -> None:
    rows = [a for a in log if a.entered_in != period] + list(adjustments)
    rows.sort(key=lambda a: (a.entered_in, a.employee_id, a.leave_date, a.leave_type))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(LOG_FIELDS)
        for a in rows:
            writer.writerow([a.employee_id, a.leave_date.isoformat(), a.leave_type,
                             a.old_days, a.new_days, a.entered_in, a.note])


# ---------- applying corrections to the leave records ----------

def apply_adjustments(history: list[LeaveRecord], adjustments: list[LeaveAdjustment],
                      label: str = "前期調整") -> list[LeaveRecord]:
    """Leave records after the corrections. old_days must match the records."""
    state: dict[tuple, Decimal] = {}
    notes: dict[tuple, str] = {}
    for r in history:
        if r.source == OPENING_SOURCE:
            continue
        key = (r.employee_id, r.leave_date, r.leave_type)
        state[key] = state.get(key, ZERO) + r.days
        notes[key] = r.note
    for adj in adjustments:
        key = (adj.employee_id, adj.leave_date, adj.leave_type)
        current = state.get(key, ZERO)
        if current != adj.old_days:
            raise PayrollDataError(
                f"{label}：員工 {adj.employee_id} {adj.leave_date} {LEAVE_TYPE_LABELS[adj.leave_type]} "
                f"紀錄上係 {current} 日，但 old_days 寫 {adj.old_days} 日，請核對"
            )
        state[key] = adj.new_days
        notes[key] = f"前期調整（{adj.entered_in}）：{adj.note}".rstrip("：")
    result = [r for r in history if r.source == OPENING_SOURCE]
    for (emp_id, leave_date, leave_type), days in state.items():
        if days > 0:
            result.append(LeaveRecord(emp_id, leave_date, leave_type, days,
                                      leave_date.strftime("%Y-%m"), notes.get((emp_id, leave_date, leave_type), "")))
    result.sort(key=lambda r: (r.employee_id, r.leave_date, r.source != OPENING_SOURCE, r.leave_type))
    check_one_day_per_date([r for r in result if r.source != OPENING_SOURCE], f"{label}後")
    return result


# ---------- snapshots ----------

def snapshot_path(snapshot_dir: str | Path, period: str) -> Path:
    return Path(snapshot_dir) / f"payroll_{period}.csv"


def snapshot_config_path(snapshot_dir: str | Path, period: str) -> Path:
    return Path(snapshot_dir) / f"config_{period}.json"


def closed_periods(snapshot_dir: str | Path) -> list[str]:
    directory = Path(snapshot_dir)
    if not directory.exists():
        return []
    return sorted(p.stem.removeprefix("payroll_") for p in directory.glob("payroll_*.csv"))


def check_can_close(snapshot_dir: str | Path, period: str) -> None:
    """A month cannot be closed again once a later month is closed: its snapshot
    is the base that later prior-period adjustments were compared with."""
    later = [p for p in closed_periods(snapshot_dir) if p > period]
    if later:
        raise PayrollDataError(
            f"{'、'.join(later)} 已經入帳，唔可以再入帳較早嘅 {period}。"
            f"{period} 有錯請喺當月用前期調整處理"
        )


def leave_item_codes(config: dict) -> list[str]:
    leave = config["leave"]
    return [leave["personal_leave"]["pay_item"],
            leave["sick_leave"]["pay_item_within_cap"],
            leave["sick_leave"]["pay_item_over_cap"]]


# 薪資所得扣繳 of the month (kept for the yearly 扣繳憑單)
SNAPSHOT_TAX_FIELDS = ["tax_pay_date", "tax_monthly_pay", "tax_non_monthly_pay", "tax_withheld"]

SNAPSHOT_FIXED = ["employee_id", "name", "monthly_salary", "hire_date", "termination_date", "paid_days",
                  "base_salary", "gross_pay", "total_deductions", "net_pay",
                  "personal_leave_days", "sick_half_pay_days", "sick_unpaid_days"]


def write_snapshot(snapshot_dir: str | Path, period: str, lines, config: dict,
                   employer_difference: Decimal | None = None, paid_dates: dict | None = None) -> Path:
    """Save each employee's result, and the client config used, for this closed month.
    nhi_employer_difference: the company's 二代健保 employer difference that month."""
    codes = leave_item_codes(config)
    path = snapshot_path(snapshot_dir, period)
    path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_config_path(snapshot_dir, period).write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(SNAPSHOT_FIXED + [f"deduction_{c}" for c in codes] + ["insurable_pay"]
                        + SNAPSHOT_INSURANCE_FIELDS + SNAPSHOT_TAX_FIELDS + SNAPSHOT_NHI_FIELDS
                        + ["bank_account", "recoveries", "nhi_employer_difference", "fixed_allowances",
                           "allowance_items", "overtime_hours", "tax_free_pay", "premium_deduction"]
                        + [f"ytd_{k}" for k in YTD_FIELDS])
        for ln in lines:
            e = ln.employee
            # every employment period of this month (left and rehired in the same month: both)
            shown = periods_in_month(e, period) or [period_for(e, parse_period(period)[1])]
            by_item = {codes[0]: ln.personal_leave_deduction, codes[1]: ln.sick_half_pay_deduction,
                       codes[2]: ln.sick_unpaid_deduction}
            writer.writerow([
                e.employee_id, e.name, e.monthly_salary, "、".join(p.hire_date.isoformat() for p in shown),
                "、".join(p.termination_date.isoformat() for p in shown if p.termination_date),
                "" if ln.paid_days is None else ln.paid_days,
                ln.base_salary, ln.gross_pay, ln.total_deductions, ln.net_pay,
                ln.personal_leave_days, ln.sick_half_pay_days, ln.sick_unpaid_days,
            ] + [by_item[c] for c in codes] + ["" if ln.insurance.days == 0 else ln.insurable_pay]
                + snapshot_premiums(ln.insurance, e.pension_voluntary_rate, e.nhi_dependants)
                + [ln.withholding.pay_date.isoformat(), ln.withholding.monthly_pay, ln.withholding.non_monthly_pay,
                   ln.withholding.total]
                + [ln.supplementary.bonus, ln.supplementary.premium, ln.insurance.health_wage,
                   ln.supplementary.threshold if ln.supplementary.bonus else "",
                   format_recovered(ln.supplementary.recovered)]
                + [e.bank_account, ";".join(f"{c}:{m}:{a}" for c, a, m in ln.recoveries),
                   "" if employer_difference is None else employer_difference,
                   ln.fixed_allowances, format_items(ln.allowance_items), ln.overtime.hours,
                   tax_free_pay(ln, config), ln.premium_deduction]
                + [ytd_line_values(ln, config, paid_dates)[k] for k in YTD_FIELDS])
    return path


def load_snapshot_recoveries(snapshot_dir: str | Path) -> list[tuple[str, str, str, str, Decimal]]:
    """(period recovered in, employee_id, pay item, relates_to, amount) of wages recovered in closed
    months (snapshot column recoveries: BACK_PAY:2026-03:-5000;...). Older snapshots have none."""
    result = []
    for period in closed_periods(snapshot_dir):
        with open(snapshot_path(snapshot_dir, period), encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                for part in (row.get("recoveries") or "").split(";"):
                    if part.strip():
                        code, month, amount = part.strip().split(":")
                        result.append((period, row["employee_id"].strip(), code, month, Decimal(amount)))
    return result


def load_snapshot_wages(snapshot_dir: str | Path, ledger: list | None = None,
                        before: str | None = None, pending=()) -> dict:
    """Closed month -> {employee_id: wages that month itself paid the employee} (用戶決定: the most a
    later recovery may take back):
      gross pay (應發合計)
      + recoveries of other months entered in it (they belong to those months)
      - prior adjustments paid in it for other months (they belong to those months)
      - its own leave deductions (事假、病假: not paid)
      + prior adjustments made later for it, paid before `before` (更正 that month's leave)
      + this run's prior adjustments for it (`pending`: 用戶決定, a correction worked out in the same
        run counts at once).
    An employee missing from a closed month was paid nothing that month."""
    ledger = ledger or []
    configs = load_snapshot_configs(snapshot_dir)
    result = {}
    for period in closed_periods(snapshot_dir):
        codes = leave_item_codes(configs[period])
        wages = {}
        with open(snapshot_path(snapshot_dir, period), encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                emp_id = row["employee_id"].strip()
                amount = Decimal(row["gross_pay"]) - sum(
                    (Decimal(row.get(f"deduction_{c}") or "0") for c in codes), Decimal(0))
                for part in (row.get("recoveries") or "").split(";"):
                    if part.strip():
                        amount -= Decimal(part.strip().split(":")[2])
                wages[emp_id] = amount
        for a in ledger:
            if a.employee_id in wages and a.paid_in == period and a.adjusted_period != period:
                wages[a.employee_id] -= a.adjustment
        result[period] = wages
    for a in ledger:
        month = result.get(a.adjusted_period)
        if month is not None and a.employee_id in month and (before is None or a.paid_in < before):
            month[a.employee_id] += a.adjustment
    for a in pending:
        month = result.get(a.adjusted_period)
        if month is not None and a.employee_id in month:
            month[a.employee_id] += a.adjustment
    return result


def pending_prior_adjustments(data_dir: str | Path, employees: dict, config: dict, period: str) -> list:
    """The prior adjustments the run of `period` will work out from data/leave_adjustments_{period}.csv
    (as the payroll does), so a check made before that run sees them too. None when there is no sheet."""
    from payroll.employment import attach_salary_changes, load_salary_changes
    from payroll.leave import load_leave_history
    data = Path(data_dir)
    path = data / f"leave_adjustments_{period}.csv"
    if not path.exists():
        return []
    by_id = {e.employee_id: e for e in attach_salary_changes(
        list(employees.values()), load_salary_changes(data / "salary_changes.csv", set(employees)))}
    adjustments = load_leave_adjustments(path, by_id, config, period)
    history = load_leave_history(data / "leave_history.csv", config)
    log = load_adjustment_log(data / "leave_adjustment_log.csv", config)
    before = apply_adjustments(history, [a for a in log if a.entered_in < period], "已入帳的前期調整")
    snapshot_dir = data / "snapshots"
    return compute_prior_adjustments(by_id, period, apply_adjustments(before, adjustments), adjustments,
                                     load_snapshots(snapshot_dir), load_snapshot_configs(snapshot_dir),
                                     load_prior_ledger(data / "prior_adjustments.csv"))


def load_snapshot_employer_differences(snapshot_dir: str | Path) -> dict:
    """Closed month -> the company's 二代健保 employer difference recorded then (if kept)."""
    result = {}
    for period in closed_periods(snapshot_dir):
        with open(snapshot_path(snapshot_dir, period), encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                value = (row.get("nhi_employer_difference") or "").strip()
                if value:
                    result[period] = Decimal(value)
                break
    return result


def load_snapshot_pay_dates(snapshot_dir: str | Path) -> dict[str, date]:
    """Closed month -> the pay date recorded when it was closed (older snapshots: not recorded)."""
    result = {}
    for period in closed_periods(snapshot_dir):
        with open(snapshot_path(snapshot_dir, period), encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if (row.get("tax_pay_date") or "").strip():
                    result[period] = date.fromisoformat(row["tax_pay_date"].strip())
                    break
    return result


def load_insurable_pay(snapshot_dir: str | Path) -> dict[tuple[str, str], Decimal]:
    """(period, employee_id) -> pay counted as 月薪資總額 in that closed month.
    Months closed before this was recorded (no column) are left out."""
    result = {}
    for period in closed_periods(snapshot_dir):
        with open(snapshot_path(snapshot_dir, period), encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if "insurable_pay" not in (reader.fieldnames or []):
                continue
            for row in reader:
                value = (row.get("insurable_pay") or "").strip()
                if value:
                    result[(period, row["employee_id"])] = Decimal(value)
    return result


def load_snapshot_configs(snapshot_dir: str | Path) -> dict[str, dict]:
    """period -> the client config used when that month was closed."""
    result = {}
    for period in closed_periods(snapshot_dir):
        path = snapshot_config_path(snapshot_dir, period)
        if not path.exists():
            raise PayrollDataError(f"快照 {period} 缺少入帳時的設定檔 {path.name}")
        result[period] = json.loads(path.read_text(encoding="utf-8"))
    return result


def load_snapshots(snapshot_dir: str | Path) -> dict[tuple[str, str], SnapshotRow]:
    """(period, employee_id) -> SnapshotRow for every closed period."""
    result = {}
    configs = load_snapshot_configs(snapshot_dir)
    for period in closed_periods(snapshot_dir):
        parse_period(period)
        codes = leave_item_codes(configs[period])
        path = snapshot_path(snapshot_dir, period)
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            missing = [c for c in ["employee_id", "monthly_salary"] + [f"deduction_{c}" for c in codes]
                       if c not in (reader.fieldnames or [])]
            if missing:
                raise PayrollDataError(f"快照 {path.name} 缺少欄位: {', '.join(missing)}")
            for row in reader:
                emp_id = row["employee_id"].strip()
                result[(period, emp_id)] = SnapshotRow(
                    period, emp_id, Decimal(row["monthly_salary"]),
                    {c: Decimal(row[f"deduction_{c}"]) for c in codes},
                    Decimal(row["fixed_allowances"]) if (row.get("fixed_allowances") or "").strip() else None,
                    parse_items(row["allowance_items"]) if "allowance_items" in row else None,
                )
    return result


# ---------- ledger of adjustments already paid ----------

def load_prior_ledger(path: str | Path) -> list[PriorAdjustment]:
    path = Path(path)
    if not path.exists():
        return []
    result = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in LEDGER_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"前期調整明細紀錄缺少欄位: {', '.join(missing)}")
        for row in reader:
            result.append(PriorAdjustment(
                row["employee_id"].strip(), row["adjusted_period"].strip(), row["paid_in"].strip(),
                row["pay_item"].strip(), Decimal(row["deduction_before"]), Decimal(row["deduction_after"]),
                (row.get("note") or "").strip(),
            ))
    return result


def save_prior_ledger(path: str | Path, ledger: list[PriorAdjustment], period: str,
                      adjustments: list[PriorAdjustment]) -> None:
    rows = [a for a in ledger if a.paid_in != period] + list(adjustments)
    rows.sort(key=lambda a: (a.paid_in, a.employee_id, a.adjusted_period, a.pay_item))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(LEDGER_FIELDS)
        for a in rows:
            writer.writerow([a.employee_id, a.adjusted_period, a.paid_in, a.pay_item,
                             a.deduction_before, a.deduction_after, a.adjustment, a.note])


# ---------- recalculating closed months ----------

def compute_prior_adjustments(employees: dict, period: str,
                              corrected_history: list[LeaveRecord],
                              adjustments: list[LeaveAdjustment],
                              snapshots: dict[tuple[str, str], SnapshotRow],
                              snapshot_configs: dict[str, dict],
                              ledger: list[PriorAdjustment]) -> list[PriorAdjustment]:
    """Differences to pay or recover this period, per employee, closed month and pay item.
    Each closed month is recalculated with the client config saved when it was closed."""
    closed_periods = sorted({p for p, _ in snapshots if p < period})
    result: list[PriorAdjustment] = []
    by_employee: dict[str, list[LeaveAdjustment]] = {}
    for adj in adjustments:
        by_employee.setdefault(adj.employee_id, []).append(adj)

    for emp_id, emp_adjs in sorted(by_employee.items()):
        for adj in emp_adjs:
            if (adj.month, emp_id) not in snapshots:
                raise PayrollDataError(
                    f"前期調整：員工 {emp_id} {adj.leave_date} 所屬月份 {adj.month} 未入帳（冇快照），"
                    "唔可以做前期調整"
                )
    # Employees with sick leave in closed months are checked too, even with no correction entered:
    # a later change of employment periods or seniority (rehire) can move the sick leave year.
    sick_months: dict[str, set] = {}
    for r in corrected_history:
        if r.leave_type == "sick" and r.source in closed_periods:
            sick_months.setdefault(r.employee_id, set()).add(r.source)

    for emp_id in sorted(set(by_employee) | set(sick_months)):
        emp_adjs = by_employee.get(emp_id, [])
        employee = employees.get(emp_id)
        if employee is None:
            continue
        months_entered = [adj.month for adj in emp_adjs]
        first_month = min(months_entered + sorted(sick_months.get(emp_id, ())))
        emp_history = [r for r in corrected_history if r.employee_id == emp_id]
        notes_by_month: dict[str, list[str]] = {}
        for adj in emp_adjs:
            label = LEAVE_TYPE_LABELS[adj.leave_type]
            text = f"{adj.leave_date} {label} {adj.old_days}→{adj.new_days} 日"
            if adj.note:
                text += f"（{adj.note}）"
            notes_by_month.setdefault(adj.month, []).append(text)
        default_note = (f"病假年度累計因 {min(months_entered)} 起的更正而改變" if months_entered
                        else "任職期間或年資合併更正，病假年度重算")

        for month in closed_periods:
            if month < first_month or (month, emp_id) not in snapshots:
                continue
            snap = snapshots[(month, emp_id)]
            month_config = snapshot_configs[month]
            leaves = [r for r in emp_history if r.source == month]
            # the month's salary from the snapshot; a mid-month change (月中調薪) uses each day's salary
            # plus the month's fixed allowances (日薪 includes them, 勞基法第 2 條)
            extra = snap.fixed_allowances or ZERO
            salary = (snap.monthly_salary + extra if len(salary_pieces(employee, month)) == 1
                      else (lambda day, e=employee, x=extra: salary_on(e, day) + x))
            after = compute_leave_deductions(salary, leaves, emp_history,
                                             employee.hire_date, month, month_config,
                                             chain_start=lambda day: seniority_start(employee, day)
                                             ).by_item(month_config)
            note = "；".join(notes_by_month.get(month, [])) or default_note
            for code, deducted_after in after.items():
                before = snap.deductions[code] + sum(
                    (a.deduction_after - a.deduction_before for a in ledger
                     if a.employee_id == emp_id and a.adjusted_period == month
                     and a.pay_item == code and a.paid_in < period),
                    ZERO,
                )
                if before != deducted_after:
                    result.append(PriorAdjustment(emp_id, month, period, code, before, deducted_after, note))
    return result


REPORT_HEADERS = [
    "計薪月份 Pay Period",
    "員工編號 Employee ID",
    "姓名 Name",
    "調整月份 Adjusted Period",
    "項目 Item",
    "已扣金額 Deducted Before",
    "更正後扣款 Deduction After",
    "前期調整 Adjustment (+補發 / -扣回)",
    "原因 Reason",
]


def write_adjustment_report(path: str | Path, period: str, adjustments: list[PriorAdjustment],
                            names: dict[str, str], config: dict) -> None:
    item_names = {item["code"]: item["name_zh"] for item in config["pay_items"]}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(REPORT_HEADERS)
        for a in adjustments:
            writer.writerow([period, a.employee_id, names.get(a.employee_id, ""), a.adjusted_period,
                             item_names.get(a.pay_item, a.pay_item), a.deduction_before, a.deduction_after,
                             a.adjustment, a.note])
        if adjustments:
            writer.writerow([period, "合計 Total", "", "", "",
                             sum((a.deduction_before for a in adjustments), ZERO),
                             sum((a.deduction_after for a in adjustments), ZERO),
                             sum((a.adjustment for a in adjustments), ZERO), ""])
