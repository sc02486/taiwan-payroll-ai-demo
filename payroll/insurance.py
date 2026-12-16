"""勞保、就保、職災保險、積欠工資墊償基金、勞工退休金、全民健保.

Statutory rates and grade tables are shared by all clients
(config/statutory/tw_labor_insurance.json); each client config section
"social_insurance" says which file to use, the client's industry for the
occupational accident rate, how pay items count towards the insured wage, and
how leave is treated in the twice-yearly review.

Every month uses the tables in effect on the first day of the pay month.
Days covered: every month counts as 30 days (February too), from the hire day
(capped at 30) to the termination day (capped at 30).
Health insurance (config/statutory/tw_health_insurance.json) is charged by the
month, not by the day: the whole month if the employee is still employed on the
last day of the month, nothing otherwise (全民健康保險法第 30 條).
"""

from __future__ import annotations

import csv
import decimal
import json
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from payroll.classification import is_insured
from payroll.employment import (
    continuous_hire, employed_on, first_hire, period_for, periods_of, previous_period, salary_for_insurance,
)
from payroll.common import PayrollDataError, parse_period, round_amount

ZERO = Decimal(0)
LEAVE_TREATMENTS = {"deduct", "ignore"}

# employee pay items (client config social_insurance.employee_items -> pay item codes)
EMPLOYEE_ITEM_KEYS = ["labor", "employment", "pension_voluntary", "health"]


# ---------- config ----------

def _load_json(path: Path, label: str) -> dict:
    if not path.exists():
        raise PayrollDataError(f"找不到{label} {path}")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _dec(value, name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise PayrollDataError(f"{name} 必須是數字（目前為 {value!r}）")
    if not result.is_finite():
        raise PayrollDataError(f"{name} 必須是數字（目前為 {value!r}）")
    return result


def _check_dated(entries, label: str) -> None:
    if not isinstance(entries, list) or not entries:
        raise PayrollDataError(f"法定費率檔 {label} 必須是按 effective_from 排列的清單")
    for e in entries:
        try:
            date.fromisoformat(e["effective_from"])
        except (KeyError, ValueError, TypeError):
            raise PayrollDataError(f"法定費率檔 {label}：effective_from 格式錯誤")


def _check_grades(grades, label: str) -> None:
    values = [_dec(g, f"{label} 分級表") for g in grades]
    if not values or any(b <= a for a, b in zip(values, values[1:])) or values[0] <= 0:
        raise PayrollDataError(f"法定費率檔 {label} 分級表必須由細到大排列")


def load_insurance_config(config: dict, config_dir: str | Path) -> None:
    """Validate the client's social_insurance section and attach the shared tables
    (config["social_insurance"]["_statutory"] and ["_health"])."""
    si = config.get("social_insurance")
    if not isinstance(si, dict):
        raise PayrollDataError("設定檔缺少 social_insurance（勞保、勞退）設定")
    base = Path(config_dir)
    for key in ("statutory_file", "health_statutory_file"):
        if not isinstance(si.get(key), str):
            raise PayrollDataError(f"social_insurance.{key} 必須是檔名")
    statutory = _load_json(base / si["statutory_file"], "法定費率檔")
    health = _load_json(base / si["health_statutory_file"], "健保法定費率檔")
    _check_health(health)

    for key in ("labor_insurance", "wage_arrears_fund", "pension"):
        _check_dated(statutory.get(key), key)
    occ = statutory.get("occupational_insurance") or {}
    _check_dated(occ.get("grades"), "occupational_insurance.grades")
    _check_dated(occ.get("industry_rates"), "occupational_insurance.industry_rates")
    for e in statutory["labor_insurance"]:
        _check_grades(e["grades"], "labor_insurance")
    for e in occ["grades"]:
        _check_grades(e["grades"], "occupational_insurance")
    for e in statutory["pension"]:
        _check_grades(e["grades"], "pension")

    code = si.get("occupational_industry_code")
    if not code:
        raise PayrollDataError("social_insurance.occupational_industry_code（職災行業別編號）未填")
    for entry in occ["industry_rates"]:
        if not any(i["code"] == str(code) for i in entry["industries"]):
            raise PayrollDataError(
                f"social_insurance.occupational_industry_code '{code}' 唔喺職災行業別費率表"
                f"（{entry['effective_from']} 起適用）"
            )

    months = si.get("review_months")
    if not isinstance(months, list) or not months or any(m not in range(1, 13) for m in months):
        raise PayrollDataError("social_insurance.review_months 必須列出檢討月份，例如 [2, 8]")

    leave_rule = si.get("leave_in_review_average")
    if not isinstance(leave_rule, dict):
        raise PayrollDataError("social_insurance.leave_in_review_average 未填：每個客戶要確認事假、病假扣款點計")
    for leave_type in ("personal", "sick"):
        if leave_rule.get(leave_type) not in LEAVE_TREATMENTS:
            raise PayrollDataError(
                f"social_insurance.leave_in_review_average.{leave_type} 必須填 deduct（扣）或 ignore（唔扣），"
                "每個客戶要確認"
            )

    items = {item["code"]: item for item in config["pay_items"]}
    emp_items = si.get("employee_items")
    if not isinstance(emp_items, dict):
        raise PayrollDataError("social_insurance.employee_items 未填")
    prior_code = si.get("prior_adjustment_item")
    prior_item = items.get(prior_code)
    if prior_item is None or not prior_item.get("enabled") or prior_item.get("type") != "deduction":
        raise PayrollDataError(
            f"social_insurance.prior_adjustment_item 必須係已啟用嘅扣項（前期保費調整，目前為 {prior_code}）"
        )
    for key in EMPLOYEE_ITEM_KEYS:
        code_ = emp_items.get(key)
        item = items.get(code_)
        if item is None or not item.get("enabled") or item.get("type") != "deduction":
            raise PayrollDataError(
                f"social_insurance.employee_items.{key} 必須係已啟用嘅扣項（目前為 {code_}）"
            )

    si["_statutory"] = statutory
    si["_health"] = health


def _check_health(health: dict) -> None:
    for key in ("health_insurance", "supplementary"):
        _check_dated(health.get(key), key)
    rule = health.get("rounding") or {}
    if not hasattr(decimal, str(rule.get("method"))) or not isinstance(rule.get("decimal_places"), int):
        raise PayrollDataError("健保法定費率檔 rounding 必須有 method（例如 ROUND_HALF_UP）同 decimal_places")
    for e in health["health_insurance"]:
        _check_grades(e["grades"], "health_insurance")
        for key in ("rate", "employee_share", "employer_share", "average_dependants"):
            if _dec(e.get(key), f"health_insurance.{key}") < 0:
                raise PayrollDataError(f"健保法定費率檔 health_insurance.{key} 不可以係負數")
        if not isinstance(e.get("max_dependants"), int) or e["max_dependants"] < 0:
            raise PayrollDataError("健保法定費率檔 health_insurance.max_dependants 必須係整數")
    for e in health["supplementary"]:
        if _dec(e.get("rate"), "supplementary.rate") < 0 or \
                _dec(e.get("bonus_threshold_multiple"), "supplementary.bonus_threshold_multiple") <= 0 or \
                _dec(e.get("single_payment_cap"), "supplementary.single_payment_cap") <= 0:
            raise PayrollDataError("健保法定費率檔 supplementary 費率或門檻倍數錯誤")


def _in_effect(entries: list[dict], day: date, label: str) -> dict:
    chosen = None
    for e in sorted(entries, key=lambda e: e["effective_from"]):
        if date.fromisoformat(e["effective_from"]) <= day:
            chosen = e
    if chosen is None:
        raise PayrollDataError(f"{day} 未有適用嘅{label}，請先加入法定費率檔")
    return chosen


def latest_year_covered(entries: list[dict]) -> int:
    return max(date.fromisoformat(e["effective_from"]).year for e in entries)


@dataclass(frozen=True)
class Tables:
    labor: dict
    occ_grades: list[Decimal]
    industry_rate: Decimal  # industry + commute, as a fraction
    arrears_rate: Decimal
    pension: dict
    health: dict | None = None  # None: a month closed before health insurance was calculated


def health_table(config: dict, day: date) -> dict | None:
    """The health table in effect on `day`; None if the config has no health section
    (a snapshot config of a month closed before health insurance was added)."""
    health = config["social_insurance"].get("_health")
    if health is None:
        return None
    entries = health["health_insurance"]
    newest = latest_year_covered(entries)
    if day.year > newest:
        raise PayrollDataError(
            f"健保投保金額分級表及負擔金額表最新只到 {newest} 年，{day.year} 年未確認，"
            "請先由健保署下載新表更新 config/statutory/tw_health_insurance.json（附官方來源）"
        )
    return _in_effect(entries, day, "健保投保金額分級表")


def tables_for(config: dict, day: date) -> Tables:
    si = config["social_insurance"]
    st = si["_statutory"]
    # Tables change on 1 January (minimum wage); a year later than the last table listed
    # may need a new one, so stop instead of guessing. Each table is checked on its own.
    for label, entries in (("勞保費率及分級表", st["labor_insurance"]), ("勞退月提繳分級表", st["pension"]),
                           ("職災投保薪資分級表", st["occupational_insurance"]["grades"])):
        newest = latest_year_covered(entries)
        if day.year > newest:
            raise PayrollDataError(
                f"{label}最新只到 {newest} 年，{day.year} 年未確認，請先更新法定費率檔（附官方來源）"
            )
    labor = _in_effect(st["labor_insurance"], day, "勞保費率")
    occ = _in_effect(st["occupational_insurance"]["grades"], day, "職災分級表")
    rates = _in_effect(st["occupational_insurance"]["industry_rates"], day, "職災行業別費率")
    industry = next(i for i in rates["industries"] if i["code"] == str(si["occupational_industry_code"]))
    rate = (_dec(industry["industry_rate_percent"], "職災費率") + _dec(industry["commute_rate_percent"], "上下班費率")) / 100
    arrears = _in_effect(st["wage_arrears_fund"], day, "墊償基金費率")
    pension = _in_effect(st["pension"], day, "勞退分級表")
    return Tables(labor, [Decimal(g) for g in occ["grades"]], rate, Decimal(arrears["rate"]), pension,
                  health_table(config, day))


def grade(wage: Decimal, grades: list) -> Decimal:
    """月薪資總額 -> 月投保薪資: the first level not below the wage; the top level above it."""
    levels = [Decimal(str(g)) for g in grades]
    for level in levels:
        if wage <= level:
            return level
    return levels[-1]


@dataclass(frozen=True)
class InsuredWages:
    labor: Decimal
    occupational: Decimal
    pension: Decimal


def insured_wages(wage: Decimal, tables: Tables) -> InsuredWages:
    return InsuredWages(grade(wage, tables.labor["grades"]), grade(wage, tables.occ_grades),
                        grade(wage, tables.pension["grades"]))


# ---------- monthly amounts ----------

def days_covered(hire: date, termination: date | None, period: str, basis: int = 30) -> int:
    start, end = parse_period(period)
    first = min(hire.day, basis) if hire >= start else 1
    last = min(termination.day, basis) if termination is not None and termination <= end else basis
    return last - first + 1


def premium(amount: Decimal, days: int, config: dict) -> Decimal:
    st = config["social_insurance"]["_statutory"]
    rule = st["premium_rounding"]
    value = amount * Decimal(days) / Decimal(st["days_basis"])
    value = value.quantize(Decimal(1).scaleb(-int(rule["cut_decimal_places"])), rounding=decimal.ROUND_DOWN)
    minimum = Decimal(rule["minimum_if_positive"])
    if ZERO < value < minimum:
        return minimum  # 小於 1 元者以 1 元計
    return value.quantize(Decimal(1).scaleb(-int(rule["decimal_places"])), rounding=getattr(decimal, rule["method"]))


@dataclass(frozen=True)
class Insurance:
    insured_wage: Decimal = ZERO  # 月薪資總額 used for this month
    days: int = 0
    labor_wage: Decimal = ZERO  # 勞保投保薪資
    occupational_wage: Decimal = ZERO  # 職災投保薪資
    pension_wage: Decimal = ZERO  # 勞退月提繳工資
    ee_labor: Decimal = ZERO
    ee_employment: Decimal = ZERO
    ee_pension: Decimal = ZERO
    er_labor: Decimal = ZERO
    er_employment: Decimal = ZERO
    er_occupational: Decimal = ZERO
    er_arrears: Decimal = ZERO
    er_pension: Decimal = ZERO
    health_wage: Decimal = ZERO  # 健保投保金額 (0: no health premium this month)
    nhi_dependants: int = 0  # 健保眷屬人數 (as entered; at most max_dependants are charged)
    ee_health: Decimal = ZERO
    er_health: Decimal = ZERO

    @property
    def employee_total(self) -> Decimal:
        return self.ee_labor + self.ee_employment + self.ee_pension + self.ee_health

    @property
    def employer_total(self) -> Decimal:
        return (self.er_labor + self.er_employment + self.er_occupational + self.er_arrears + self.er_pension
                + self.er_health)


NO_INSURANCE = Insurance()


def health_charged(hire: date, termination: date | None, period: str) -> bool:
    """健保 is charged for the month only if employed on the last day of the month
    (one period; compute_insurance checks every employment period)."""
    _, end = parse_period(period)
    return hire <= end and (termination is None or termination >= end)


def health_premiums(insured: Decimal, dependants: int, table: dict, config: dict) -> tuple[Decimal, Decimal]:
    """(employee, employer) health premium for one month, as in 健保署 負擔金額表."""
    rule = config["social_insurance"]["_health"]["rounding"]
    step = Decimal(1).scaleb(-int(rule["decimal_places"]))
    method = getattr(decimal, rule["method"])
    rate = Decimal(table["rate"])
    per_person = (insured * rate * Decimal(table["employee_share"])).quantize(step, rounding=method)
    charged = min(dependants, int(table["max_dependants"]))
    employer = (insured * rate * Decimal(table["employer_share"]) * (1 + Decimal(table["average_dependants"]))
                ).quantize(step, rounding=method)
    return per_person * (1 + charged), employer


def health_insured_amount(wage: Decimal, day: date, config: dict) -> Decimal:
    """健保投保金額 for 月薪資總額 `wage`, with the table in effect on `day`."""
    table = health_table(config, day)
    if table is None:
        raise PayrollDataError("設定檔缺少健保分級表")
    return grade(wage, table["grades"])


def compute_insurance(employee, period: str, wage: Decimal, config: dict) -> Insurance:
    start, _ = parse_period(period)
    t = tables_for(config, start)
    voluntary = employee.pension_voluntary_rate
    if voluntary > Decimal(t.pension["voluntary_max_rate"]):
        raise PayrollDataError(
            f"員工 {employee.employee_id}：勞退自提率 {voluntary * 100}% 超過上限 "
            f"{Decimal(t.pension['voluntary_max_rate']) * 100}%"
        )
    w = insured_wages(wage, t)
    basis = int(config["social_insurance"]["_statutory"]["days_basis"])
    m_start, m_end = parse_period(period)
    # every employment period in the month (left and rehired in the same month: both parts), at most a full month
    days = min(sum(days_covered(p.hire_date, p.termination_date, period, basis) for p in periods_of(employee)
                   if p.hire_date <= m_end and (p.termination_date is None or p.termination_date >= m_start)),
               basis)
    lab = t.labor
    ordinary, employment = Decimal(lab["ordinary_rate"]), Decimal(lab["employment_rate"])
    ee, er = Decimal(lab["employee_share"]), Decimal(lab["employer_share"])
    p = lambda amount: premium(amount, days, config)  # noqa: E731
    dependants = int(getattr(employee, "nhi_dependants", 0))
    health_wage = ee_health = er_health = ZERO
    if t.health is not None and employed_on(employee, m_end):  # employed on the last day of the month
        health_wage = grade(wage, t.health["grades"])
        ee_health, er_health = health_premiums(health_wage, dependants, t.health, config)
    return Insurance(
        insured_wage=wage, days=days,
        labor_wage=w.labor, occupational_wage=w.occupational, pension_wage=w.pension,
        ee_labor=p(w.labor * ordinary * ee),
        ee_employment=p(w.labor * employment * ee),
        ee_pension=p(w.pension * voluntary),
        er_labor=p(w.labor * ordinary * er),
        er_employment=p(w.labor * employment * er),
        er_occupational=p(w.occupational * t.industry_rate),
        er_arrears=p(w.labor * t.arrears_rate),
        er_pension=p(w.pension * Decimal(t.pension["employer_rate"])),
        health_wage=health_wage, nhi_dependants=dependants, ee_health=ee_health, er_health=er_health,
    )


def employee_item_codes(config: dict) -> dict[str, str]:
    return dict(config["social_insurance"]["employee_items"])


# ---------- pay counted towards the insured wage (for the review) ----------

def insurable_pay(base: Decimal, payment_amounts: dict, prior_adjustment: Decimal, leave, config: dict) -> Decimal:
    """What this month paid that counts as 月薪資總額 (勞基法 wage), per the client mapping."""
    si = config["social_insurance"]
    items = {i["code"]: i for i in config["pay_items"]}

    def counts(code: str) -> bool:
        return is_insured(config, code)

    total = base if counts("BASE") else ZERO
    for code, amount in payment_amounts.items():
        if items[code]["type"] == "earning" and counts(code):
            total += amount
    prior_item = config["prior_adjustment"]["pay_item"]
    if counts(prior_item):
        total += prior_adjustment
    rule = si["leave_in_review_average"]
    if rule["personal"] == "deduct":
        total -= leave.personal
    if rule["sick"] == "deduct":
        total -= leave.sick_half_pay + leave.sick_unpaid
    return total


# ---------- insured wage history: data/insured_salary.csv ----------

INSURED_FIELDS = ["employee_id", "effective_from", "insured_wage", "source", "note"]
SOURCES = {"hire", "opening", "review", "manual"}
SOURCE_LABELS = {"hire": "到職按月薪對級", "opening": "系統上線時按月薪對級", "review": "定期檢討（前三個月平均）",
                 "manual": "人手指定"}


@dataclass(frozen=True)
class InsuredWageRow:
    employee_id: str
    effective_from: date
    insured_wage: Decimal
    source: str
    note: str = ""


def load_insured_wages(path: str | Path, employees: dict) -> list[InsuredWageRow]:
    path = Path(path)
    if not path.exists():
        return []
    rows: list[InsuredWageRow] = []
    problems: list[str] = []
    seen: dict[tuple, tuple[int, str]] = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in INSURED_FIELDS[:4] if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"投保薪資紀錄 {path} 缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            where = f"第 {line_no} 行"
            emp_id = (row.get("employee_id") or "").strip()
            emp = employees.get(emp_id)
            if emp is None:
                problems.append(f"{where}：員工編號 '{emp_id}' 不在員工主檔")
                continue
            raw = (row.get("effective_from") or "").strip()
            try:
                eff = date.fromisoformat(raw)
            except ValueError:
                problems.append(f"{where}：{emp_id} 生效日格式錯誤 '{raw}'（應為 YYYY-MM-DD）")
                continue
            source = (row.get("source") or "").strip()
            if source not in SOURCES:
                problems.append(f"{where}：{emp_id} source '{source}' 不明（只可以係 {'、'.join(sorted(SOURCES))}）")
                continue
            try:
                wage = Decimal((row.get("insured_wage") or "").strip())
                if not wage.is_finite():
                    raise InvalidOperation
            except InvalidOperation:
                problems.append(f"{where}：{emp_id} 投保薪資不是數字 '{row.get('insured_wage')}'")
                continue
            if wage <= 0:
                problems.append(f"{where}：{emp_id} 投保薪資必須大於 0（目前為 {wage}）")
            if source != "hire" and eff.day != 1:
                problems.append(f"{where}：{emp_id} 生效日 {eff} 必須係每月 1 日")
            if source == "hire":
                # a corrected hire date moves the hire row with it: the period whose hire date is nearest
                eff = min((p.hire_date for p in periods_of(emp)), key=lambda d: (abs((d - eff).days), d))
            first = first_hire(emp)
            if eff < date(first.year, first.month, 1):
                problems.append(f"{where}：{emp_id} 生效日 {eff} 早過到職月份")
            key = (emp_id, eff)
            # Only a manual row may share a date with a review row (the manual one wins).
            earlier = seen.get(key)
            if earlier and sorted([earlier[1], source]) != ["manual", "review"]:
                problems.append(f"{where}：{emp_id} 生效日 {eff} 同第 {earlier[0]} 行重複")
            seen[key] = (line_no, source)
            rows.append(InsuredWageRow(emp_id, eff, wage, source, (row.get("note") or "").strip()))
    if problems:
        raise PayrollDataError(f"投保薪資紀錄 {path} 有 {len(problems)} 項錯誤：\n"
                               + "\n".join(f"  {p}" for p in problems))
    return rows


def row_in_effect(rows: list[InsuredWageRow], employee_id: str, day: date) -> InsuredWageRow | None:
    chosen = None
    for r in rows:
        if r.employee_id == employee_id and r.effective_from <= day:
            # Latest date wins; on the same date a manual row wins over a review row.
            if chosen is None or (r.effective_from, r.source == "manual") > \
                    (chosen.effective_from, chosen.source == "manual"):
                chosen = r
    return chosen


def rows_of_current_period(employee, day: date, rows: list[InsuredWageRow]) -> list[InsuredWageRow]:
    """The employee's rows that belong to the employment period of `day`: after a rehire, rows of
    an earlier period (dated up to its termination date) no longer apply."""
    current = period_for(employee, day)
    before = previous_period(employee, current) if current else None
    mine = [r for r in rows if r.employee_id == employee.employee_id]
    if before is None:
        return mine
    # From the rehire date on. A manual row may start on the 1st of the rehire month, but never
    # inside the earlier period; review rows dated before the rehire belong to the earlier period.
    manual_floor = max(before.termination_date + timedelta(days=1),
                       date(current.hire_date.year, current.hire_date.month, 1))
    return [r for r in mine if r.effective_from >= current.hire_date
            or (r.source == "manual" and r.effective_from >= manual_floor)]


def wage_for_period(employee, period: str, rows: list[InsuredWageRow]) -> Decimal:
    """Insured wage for the month: the latest row of this employment period on or before the
    month end, else the master salary (a rehire starts again from the salary at that time)."""
    _, end = parse_period(period)
    row = row_in_effect(rows_of_current_period(employee, end, rows), employee.employee_id, end)
    return row.insured_wage if row else salary_for_insurance(employee, period)


def without_auto_rows_of(rows: list[InsuredWageRow], period: str) -> list[InsuredWageRow]:
    """Rows without the hire / opening rows an earlier close of this same month made:
    those just repeat the master salary, so a corrected salary must replace them."""
    start, end = parse_period(period)
    return [r for r in rows if not (r.source in ("hire", "opening") and start <= r.effective_from <= end)]


def rows_for_close(lines, period: str, rows: list[InsuredWageRow],
                   first_period: str | None = None, premium_adjustments=()) -> list[InsuredWageRow]:
    """All rows after closing `period`: hire / opening rows made by an earlier close of this
    same month are made again (so a corrected master salary is used), and insured employees
    with no row yet get one, so the wage used is kept even if the master salary changes later.

    This covers employees insured this month and employees charged premiums for an earlier
    closed month only now (entered late, maybe already left). The row is a hire row on the
    hire date if they joined on or after the system start (first_period), else an opening row
    on the first day of the system start month."""
    start, end = parse_period(period)
    system_start = parse_period(first_period)[0] if first_period else start
    rows = without_auto_rows_of(rows, period)
    result = list(rows)
    done = set()

    def add(e, day: date, wage: Decimal) -> None:
        hire = period_for(e, day).hire_date  # the employment period of that month (a rehire: the rehire date)
        key = (e.employee_id, hire)  # one row per employment period
        if key in done or row_in_effect(rows_of_current_period(e, day, rows), e.employee_id, day):
            return
        done.add(key)
        if hire >= system_start:
            result.append(InsuredWageRow(e.employee_id, hire, wage, "hire", SOURCE_LABELS["hire"]))
        else:
            result.append(InsuredWageRow(e.employee_id, system_start, wage, "opening", SOURCE_LABELS["opening"]))

    by_id = {ln.employee.employee_id: ln.employee for ln in lines}
    # earliest month first, so the row is dated from the first month that was charged
    for a in sorted(premium_adjustments, key=lambda a: a.adjusted_period):
        e = by_id.get(a.employee_id)
        if e is not None and a.charged_after != 0:
            add(e, parse_period(a.adjusted_period)[1], salary_for_insurance(e, a.adjusted_period))
    for ln in lines:
        if ln.insurance.days:
            add(ln.employee, end, ln.insurance.insured_wage)
    return result


def save_insured_wages(path: str | Path, rows: list[InsuredWageRow]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(INSURED_FIELDS)
        for r in sorted(rows, key=lambda r: (r.employee_id, r.effective_from)):
            writer.writerow([r.employee_id, r.effective_from.isoformat(), r.insured_wage, r.source, r.note])


# ---------- twice-yearly review ----------

def _add_months(period: str, n: int) -> str:
    y, m = (int(x) for x in period.split("-"))
    total = y * 12 + (m - 1) + n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def is_review_month(period: str, config: dict) -> bool:
    return int(period.split("-")[1]) in config["social_insurance"]["review_months"]


@dataclass(frozen=True)
class ReviewResult:
    employee_id: str
    name: str
    months_used: tuple[str, ...]
    average: Decimal | None
    old_wage: Decimal
    old: InsuredWages | None
    new: InsuredWages | None
    effective_from: date
    outcome: str  # "change", "same", "no_data", "manual_kept"


def add_back_leave_corrections(pay_by_month: dict, corrections: list, config: dict) -> dict:
    """Leave deductions corrected later (前期調整) belong to the month they were taken in:
    put them back into that month's pay, for the leave types the client counts."""
    leave = config["leave"]
    leave_type = {leave["personal_leave"]["pay_item"]: "personal",
                  leave["sick_leave"]["pay_item_within_cap"]: "sick",
                  leave["sick_leave"]["pay_item_over_cap"]: "sick"}
    rule = config["social_insurance"]["leave_in_review_average"]
    result = dict(pay_by_month)
    for a in corrections:
        key = (a.adjusted_period, a.employee_id)
        if key in result and rule.get(leave_type.get(a.pay_item)) == "deduct":
            result[key] += a.adjustment
    return result


def add_back_recoveries(pay_by_month: dict, recoveries, config: dict) -> dict:
    """Wages recovered later (negative earnings with relates_to, e.g. back pay overpaid) belong to the
    month first paid (用戶決定): take them off that month's pay, for items counted in the insured wage.
    recoveries: (employee_id, pay item, relates_to, amount)."""
    result = dict(pay_by_month)
    for emp_id, code, month, amount in recoveries:
        key = (month, emp_id)
        if key in result and result[key] is not None and is_insured(config, code):
            result[key] += amount
    return result


def review(employees: list, period: str, pay_by_month: dict, rows: list[InsuredWageRow],
           config: dict) -> list[ReviewResult]:
    """Review month `period`: average the 3 months before it, effective the 1st of the next month.

    pay_by_month: (period, employee_id) -> insurable pay from closed months (None if not recorded).
    """
    _, end = parse_period(period)
    effective_period = _add_months(period, 1)
    eff, _ = parse_period(effective_period)
    t = tables_for(config, eff)
    months = [_add_months(period, -k) for k in (3, 2, 1)]
    results = []
    for e in employees:
        if not employed_on(e, end):
            continue  # not employed on the last day of the review month
        # months before this employment period (rehire) don't count; a rehire on the day after
        # leaving is no break, so the employment continues from the earlier hire date
        hire = continuous_hire(e, end)
        counted, used = ZERO, []
        for m in months:
            m_start, m_end = parse_period(m)
            if m_end < hire:
                continue
            if m_start < hire <= m_end and hire.day != 1:
                continue  # partial hire month
            value = pay_by_month.get((m, e.employee_id))
            if value is None:
                continue  # month not in the system
            counted += max(value, ZERO)
            used.append(m)
        before = [r for r in rows if not (r.source == "review" and r.effective_from == eff)]
        # compare with this employment period's own wage (a rehire starts again from the master salary)
        current_row = row_in_effect(rows_of_current_period(e, end, before), e.employee_id, eff)
        old_wage = current_row.insured_wage if current_row else salary_for_insurance(e, period)
        old = insured_wages(old_wage, t)
        if not used:
            results.append(ReviewResult(e.employee_id, e.name, (), None, old_wage, old, None, eff, "no_data"))
            continue
        average = round_amount(counted / len(used), config)
        new = insured_wages(average, t)
        if current_row and current_row.effective_from == eff and current_row.source == "manual":
            outcome = "manual_kept"
        else:
            outcome = "same" if new == old else "change"
        results.append(ReviewResult(e.employee_id, e.name, tuple(used), average, old_wage, old, new, eff, outcome))
    return results


def apply_review(rows: list[InsuredWageRow], results: list[ReviewResult], period: str) -> list[InsuredWageRow]:
    eff, _ = parse_period(_add_months(period, 1))
    kept = [r for r in rows if not (r.source == "review" and r.effective_from == eff)]
    for res in results:
        if res.outcome == "change":
            kept.append(InsuredWageRow(res.employee_id, res.effective_from, res.average, "review",
                                       f"{period} 檢討：{'、'.join(res.months_used)} 平均"))
    return kept


OUTCOME_LABELS = {"change": "調整", "same": "級距不變", "no_data": "冇可用月份，不變",
                  "manual_kept": "已有人手紀錄，保留人手"}


def write_review_report(path: str | Path, results: list[ReviewResult]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["員工編號 Employee ID", "姓名 Name", "計算月份 Months Used", "平均月薪資總額 Average",
                         "原投保薪資 Old Wage", "原勞保 Old Labor", "原職災 Old Occ", "原勞退 Old Pension",
                         "新勞保 New Labor", "新職災 New Occ", "新勞退 New Pension", "生效日 Effective",
                         "結果 Outcome"])
        for r in results:
            new = r.new
            writer.writerow([
                r.employee_id, r.name, "、".join(r.months_used), "" if r.average is None else r.average,
                r.old_wage, r.old.labor, r.old.occupational, r.old.pension,
                new.labor if new else "", new.occupational if new else "", new.pension if new else "",
                r.effective_from.isoformat(), OUTCOME_LABELS[r.outcome],
            ])


# ---------- closed months recalculated (late termination / hire dates, retro insured wage) ----------

HEALTH_PREMIUM_ITEMS = ["ee_health", "er_health"]
PREMIUM_ITEMS = ["ee_labor", "ee_employment", "ee_pension", "ee_health",
                 "er_labor", "er_employment", "er_occupational", "er_arrears", "er_pension", "er_health"]
EMPLOYEE_PREMIUM_ITEMS = ["ee_labor", "ee_employment", "ee_pension", "ee_health"]
PREMIUM_LABELS = {"ee_labor": "員工勞保", "ee_employment": "員工就保", "ee_pension": "員工勞退自提",
                  "ee_health": "員工健保", "er_labor": "雇主勞保", "er_employment": "雇主就保",
                  "er_occupational": "雇主職災", "er_arrears": "墊償基金", "er_pension": "雇主勞退",
                  "er_health": "雇主健保"}
SNAPSHOT_PREMIUM_FIELDS = [f"ins_{k}" for k in PREMIUM_ITEMS]
# Snapshots of months closed before health insurance was added have no health columns:
# their health premiums are not recalculated.
REQUIRED_SNAPSHOT_PREMIUM_FIELDS = [f"ins_{k}" for k in PREMIUM_ITEMS if k not in HEALTH_PREMIUM_ITEMS]
# 勞退自提率 used that month (fraction): a later change of the rate is not applied backwards.
SNAPSHOT_VOLUNTARY_FIELD = "ins_pension_voluntary_rate"
# 健保眷屬人數 used that month: a later change is not applied backwards either.
SNAPSHOT_DEPENDANTS_FIELD = "ins_nhi_dependants"
SNAPSHOT_INSURANCE_FIELDS = SNAPSHOT_PREMIUM_FIELDS + [SNAPSHOT_VOLUNTARY_FIELD, SNAPSHOT_DEPENDANTS_FIELD]
VOLUNTARY_KEY = "_pension_voluntary_rate"
DEPENDANTS_KEY = "_nhi_dependants"
UNRECORDED_KEY = "_unrecorded"  # premium items the closed month did not record


def snapshot_premiums(ins: Insurance, voluntary_rate: Decimal, dependants: int = 0) -> list:
    return [getattr(ins, k) for k in PREMIUM_ITEMS] + [voluntary_rate, dependants]


@dataclass(frozen=True)
class PremiumAdjustment:
    """One premium of one closed month that changes after a correction."""
    employee_id: str
    adjusted_period: str
    paid_in: str
    item: str  # one of PREMIUM_ITEMS
    charged_before: Decimal  # already charged (snapshot + earlier adjustments)
    charged_after: Decimal  # what it should be now
    note: str = ""

    @property
    def difference(self) -> Decimal:
        """charged_after - charged_before: + more premium, - premium given back."""
        return self.charged_after - self.charged_before

    @property
    def employee_item(self) -> bool:
        return self.item in EMPLOYEE_PREMIUM_ITEMS


PREMIUM_LEDGER_FIELDS = ["employee_id", "adjusted_period", "paid_in", "item",
                         "charged_before", "charged_after", "difference", "note"]


def load_premium_ledger(path: str | Path) -> list[PremiumAdjustment]:
    path = Path(path)
    if not path.exists():
        return []
    result = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in PREMIUM_LEDGER_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"前期保費調整紀錄缺少欄位: {', '.join(missing)}")
        for row in reader:
            result.append(PremiumAdjustment(
                row["employee_id"].strip(), row["adjusted_period"].strip(), row["paid_in"].strip(),
                row["item"].strip(), Decimal(row["charged_before"]), Decimal(row["charged_after"]),
                (row.get("note") or "").strip()))
    return result


def save_premium_ledger(path: str | Path, ledger: list[PremiumAdjustment], period: str,
                        adjustments: list[PremiumAdjustment]) -> None:
    rows = [a for a in ledger if a.paid_in != period] + list(adjustments)
    rows.sort(key=lambda a: (a.paid_in, a.employee_id, a.adjusted_period, PREMIUM_ITEMS.index(a.item)))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(PREMIUM_LEDGER_FIELDS)
        for a in rows:
            writer.writerow([a.employee_id, a.adjusted_period, a.paid_in, a.item,
                             a.charged_before, a.charged_after, a.difference, a.note])


def compute_premium_adjustments(employees: list, period: str, snapshot_premiums_: dict,
                                snapshot_configs: dict, rows: list[InsuredWageRow],
                                ledger: list[PremiumAdjustment]) -> list[PremiumAdjustment]:
    """Recalculate every closed month before `period` with today's employee master
    (hire / termination dates) and insured wage records, and compare with what was charged.

    snapshot_premiums_: (period, employee_id) -> {item: amount} for months that recorded premiums;
    a month with no record at all (closed before premiums were kept) is not recalculated.
    """
    known = {e.employee_id for e in employees}
    missing = sorted({(m, emp_id) for (m, emp_id), charged in snapshot_premiums_.items()
                      if emp_id and emp_id not in known
                      and any(charged.get(k, ZERO) != 0 for k in PREMIUM_ITEMS)})
    if missing:
        raise PayrollDataError(
            "以下員工已入帳月份有扣保費，但已經唔喺員工主檔（唔可以刪除，離職請填離職日）："
            + "、".join(f"{emp_id}（{m}）" for m, emp_id in missing))
    months = sorted({m for m, _ in snapshot_premiums_ if m < period})
    earlier = [a for a in ledger if a.paid_in < period]
    result = []
    for m in months:
        config_m = snapshot_configs.get(m)
        if not config_m or "_statutory" not in config_m.get("social_insurance", {}):
            continue
        m_start, m_end = parse_period(m)
        for e in employees:
            employed = any(p.hire_date <= m_end and (p.termination_date is None or p.termination_date >= m_start)
                           for p in periods_of(e))
            charged = snapshot_premiums_.get((m, e.employee_id), {})
            if not employed and not charged:
                continue
            if VOLUNTARY_KEY in charged:
                # the 勞退自提率 the employee had that month, not today's
                e = replace(e, pension_voluntary_rate=charged[VOLUNTARY_KEY])
            if DEPENDANTS_KEY in charged and hasattr(e, "nhi_dependants"):
                e = replace(e, nhi_dependants=charged[DEPENDANTS_KEY])  # 健保眷屬人數 of that month
            unrecorded = charged.get(UNRECORDED_KEY, ())
            should = compute_insurance(e, m, wage_for_period(e, m, rows), config_m) if employed else NO_INSURANCE
            for item in PREMIUM_ITEMS:
                if item in unrecorded:
                    continue
                before = charged.get(item, ZERO)
                for a in earlier:
                    if (a.employee_id, a.adjusted_period, a.item) == (e.employee_id, m, item):
                        before = a.charged_after  # latest earlier correction (ledger is in paid_in order)
                after = getattr(should, item)
                if after != before:
                    note = "到職／離職日或投保薪資更正"
                    result.append(PremiumAdjustment(e.employee_id, m, period, item, before, after, note))
    return result


def write_premium_report(path: str | Path, adjustments: list[PremiumAdjustment], names: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["員工編號 Employee ID", "姓名 Name", "調整月份 Adjusted Period", "項目 Item",
                         "已計 Charged Before", "應計 Should Be", "差額 Difference",
                         "員工退回(+)/補扣(-) Employee Refund", "備註 Note"])
        for a in adjustments:
            writer.writerow([a.employee_id, names.get(a.employee_id, ""), a.adjusted_period,
                             PREMIUM_LABELS[a.item], a.charged_before, a.charged_after, a.difference,
                             -a.difference if a.employee_item else "", a.note])


def load_snapshot_premiums(snapshot_dir: str | Path, closed: list[str], snapshot_path) -> dict:
    result = {}
    for period in closed:
        with open(snapshot_path(snapshot_dir, period), encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fields = set(reader.fieldnames or [])
            if not set(REQUIRED_SNAPSHOT_PREMIUM_FIELDS) <= fields:
                continue
            has_rate = SNAPSHOT_VOLUNTARY_FIELD in fields
            has_dependants = SNAPSHOT_DEPENDANTS_FIELD in fields
            unrecorded = tuple(k for k in PREMIUM_ITEMS if f"ins_{k}" not in fields)
            for row in reader:
                charged = {k: Decimal(row[f"ins_{k}"] or "0") for k in PREMIUM_ITEMS if k not in unrecorded}
                if unrecorded:
                    charged[UNRECORDED_KEY] = unrecorded
                if has_rate and (row[SNAPSHOT_VOLUNTARY_FIELD] or "").strip():
                    charged[VOLUNTARY_KEY] = Decimal(row[SNAPSHOT_VOLUNTARY_FIELD])
                if has_dependants and (row[SNAPSHOT_DEPENDANTS_FIELD] or "").strip():
                    charged[DEPENDANTS_KEY] = int(row[SNAPSHOT_DEPENDANTS_FIELD])
                result[(period, row["employee_id"])] = charged
            # a closed month where nobody was paid still counts as recorded
            result.setdefault((period, ""), {})
    return result
