"""Fixed allowances, overtime pay and the tax-free meal allowance / overtime pay.

Cases and expected figures from the test-designer's hand-worked design (written before the code).
Fixture: E001 salary 48,000, allowances DUTY 2,000 + TRANSPORT 1,000 + MEAL 3,000 = 6,000;
daily wage 54,000 / 30 = 1,800; hourly wage 54,000 / 240 = 225 (x 4/3 = 300, x 5/3 = 375).
"""

import copy
import csv
import json
import shutil
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from helpers import REAL_CONFIG, ZERO_PREMIUM_CONFIG
from payroll.allowances import (
    OvertimeRecord, check_overtime_dates, load_allowances, load_overtime, validate_allowance_config,
)
from payroll.calculate import Employee, calculate_employee, load_config, main
from payroll.common import PayrollDataError
from payroll.employment import Period
from payroll.leave import LeaveRecord
from payroll.work_calendar import WorkCalendar

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = (("DUTY_ALLOW", 2000), ("TRANSPORT_ALLOW", 1000), ("MEAL", 3000))


@pytest.fixture(scope="module")
def config():
    return load_config(ZERO_PREMIUM_CONFIG)


@pytest.fixture(scope="module")
def real():
    return load_config(REAL_CONFIG)


def emp(salary=48000, hire="2025-01-01", term=None, allow=FIXTURE, emp_id="E001", rows=None):
    history = rows if rows is not None else [("2026-01", c, a) for c, a in allow]
    return Employee(emp_id, "測試", date.fromisoformat(hire), D(salary), "999-0001-000000000001",
                    date.fromisoformat(term) if term else None,
                    allowance_history=tuple(sorted((m, c, D(a)) for m, c, a in history)))


def ot(day, hours, kind="weekday", emp_id="E001"):
    return OvertimeRecord(emp_id, date.fromisoformat(day), kind, D(str(hours)))


def leave(day, kind="personal", days=1, emp_id="E001"):
    return LeaveRecord(emp_id, date.fromisoformat(day), kind, D(str(days)), "attendance")


def run(config, e=None, period="2026-11", overtime=(), leaves=(), history=(), **kw):
    return calculate_employee(e or emp(), period, config, list(leaves), list(history),
                              overtime_records=list(overtime), **kw)


def amt(line, code):
    return line.payment_amounts.get(code, D(0))


def items(line, *codes):
    return [amt(line, c) for c in codes]


# ---------- A. allowances: full and partial month ----------

def test_full_month_allowances_paid_in_full(config):
    ln = run(config)
    assert ln.base_salary == 48000
    assert items(ln, "DUTY_ALLOW", "TRANSPORT_ALLOW", "MEAL_FREE", "MEAL") == [2000, 1000, 3000, 0]
    assert ln.gross_pay == 54000


def test_mid_month_hire_allowances_prorated_per_item(config):
    ln = run(config, emp(hire="2026-11-18"))
    assert (ln.paid_days, ln.base_salary) == (13, 20800)
    assert items(ln, "DUTY_ALLOW", "TRANSPORT_ALLOW", "MEAL_FREE", "MEAL") == [867, 433, 1300, 0]
    assert ln.gross_pay == 23400


def test_allowance_rounding_half_up_per_item_not_combined(config):
    e = emp(30000, hire="2026-11-30", allow=(("TRANSPORT_ALLOW", 1005), ("MEAL", 2505)), emp_id="E002")
    ln = run(config, e)
    assert ln.base_salary == 1000
    assert items(ln, "TRANSPORT_ALLOW", "MEAL_FREE", "MEAL") == [34, 84, 0]
    assert ln.gross_pay == 1118


def test_mid_month_termination_allowances_prorated(config):
    ln = run(config, emp(term="2026-11-10"))
    assert ln.base_salary == 16000
    assert items(ln, "DUTY_ALLOW", "TRANSPORT_ALLOW", "MEAL_FREE", "MEAL") == [667, 333, 1000, 0]
    assert ln.gross_pay == 18000
    assert run(config, emp(term="2026-11-30")).gross_pay == 54000


def test_february_short_month_allowances_treat_as_30_days(config):
    ln = run(config, emp(hire="2026-02-03"), period="2026-02")
    assert (ln.paid_days, ln.base_salary) == (28, 44800)
    assert items(ln, "DUTY_ALLOW", "TRANSPORT_ALLOW", "MEAL_FREE") == [1867, 933, 2800]
    assert ln.gross_pay == 50400
    full = run(config, emp(term="2026-02-28"), period="2026-02")
    assert (full.gross_pay, amt(full, "MEAL_FREE")) == (54000, 3000)


# ---------- B. an allowance that starts or stops ----------

def test_latest_effective_row_on_or_before_month_applies(config):
    rows = [("2026-01", "DUTY_ALLOW", 2000), ("2026-11", "DUTY_ALLOW", 2500), ("2026-12", "DUTY_ALLOW", 3000),
            ("2026-01", "TRANSPORT_ALLOW", 1000), ("2026-01", "MEAL", 3000)]
    assert amt(run(config, emp(rows=rows), period="2026-10"), "DUTY_ALLOW") == 2000
    ln = run(config, emp(rows=rows), overtime=[ot("2026-11-02", 3)])
    assert amt(ln, "DUTY_ALLOW") == 2500
    assert ln.fixed_allowances == 6500
    # hourly 54,500 / 240 = 227.083..., 2 x 4/3 + 1 x 5/3 = 13/3 -> 984.03 -> 984 (not rounded hourly first)
    assert amt(ln, "OVERTIME_FREE") == 984


def test_allowance_stopped_with_zero_amount(config):
    rows = [("2026-01", "DUTY_ALLOW", 2000), ("2026-01", "TRANSPORT_ALLOW", 1000), ("2026-11", "TRANSPORT_ALLOW", 0),
            ("2026-01", "MEAL", 3000)]
    ln = run(config, emp(rows=rows), overtime=[ot("2026-11-02", 1)], leaves=[leave("2026-11-03")])
    assert "TRANSPORT_ALLOW" not in ln.payment_amounts
    assert ln.personal_leave_deduction == 1767  # 53,000 / 30
    assert (amt(ln, "OVERTIME_FREE"), amt(ln, "OVERTIME")) == (294, 0)  # 53,000 / 240 x 4/3
    assert ln.gross_pay == 53294
    late = emp(rows=[("2026-12", "DUTY_ALLOW", 2000)])
    assert "DUTY_ALLOW" not in run(config, late).payment_amounts


# ---------- C. meal allowance under, at and above 3,000 ----------

@pytest.mark.parametrize("meal, free, taxable", [(2400, 2400, 0), (3000, 3000, 0), (3500, 3000, 500)])
def test_meal_cap(config, meal, free, taxable):
    ln = run(config, emp(allow=(("MEAL", meal),)))
    assert items(ln, "MEAL_FREE", "MEAL") == [free, taxable]


def test_meal_cap_not_prorated_partial_month(config):
    a = run(config, emp(hire="2026-11-10", allow=(("MEAL", 4500),)))
    assert items(a, "MEAL_FREE", "MEAL") == [3000, 150]
    b = run(config, emp(hire="2026-11-16", allow=(("MEAL", 4500),)))
    assert items(b, "MEAL_FREE", "MEAL") == [2250, 0]


# ---------- D. leave with allowances ----------

def test_leave_daily_wage_includes_allowances(config):
    ln = run(config, leaves=[leave("2026-11-03"), leave("2026-11-04", days="0.5"), leave("2026-11-05", "sick")])
    assert ln.personal_leave_deduction == 2700
    assert ln.sick_half_pay_deduction == 900
    assert ln.gross_pay - ln.personal_leave_deduction - ln.sick_half_pay_deduction == 50400
    # 用戶決定 (Recommended, option B): the meal share of the leave (3,000 / 30 x (1.5 + 0.5) = 200) was not
    # actually paid, so it is not tax-free: MEAL_FREE 2,800, MEAL 200 taxable; gross unchanged
    assert items(ln, "MEAL_FREE", "MEAL") == [2800, 200]


def test_leave_meal_share_moves_to_taxable(config):
    ln = run(config, leaves=[leave("2026-11-03")])
    assert items(ln, "MEAL_FREE", "MEAL") == [2900, 100]
    no_leave = run(config)
    # taxable pay falls by 1,700, not 1,800
    assert no_leave.withholding.monthly_pay - ln.withholding.monthly_pay == 1700


def test_leave_deduction_rounding_with_allowances(config):
    e = emp(31000, allow=(("TRANSPORT_ALLOW", 1000),), emp_id="E003")
    ln = run(config, e, leaves=[leave("2026-11-03", emp_id="E003"), leave("2026-11-04", "sick", emp_id="E003")])
    assert (ln.personal_leave_deduction, ln.sick_half_pay_deduction) == (1067, 533)


def test_sick_leave_over_cap_with_allowances(config):
    history = [LeaveRecord("E001", date(2026, 1, 5) + __import__("datetime").timedelta(days=i), "sick", D(1),
                           "2026-01") for i in range(30)]
    ln = run(config, leaves=[leave("2026-11-05", "sick")], history=history)
    assert ln.sick_unpaid_deduction == 1800


def test_leave_daily_wage_uses_full_monthly_allowances_mid_month_hire(config):
    ln = run(config, emp(hire="2026-11-16"), leaves=[leave("2026-11-17")])
    assert ln.personal_leave_deduction == 1800


# ---------- E. weekday overtime ----------

def test_weekday_overtime_half_1_2_3_4_hours(config):
    ln = run(config, overtime=[ot("2026-11-02", "0.5"), ot("2026-11-03", 1), ot("2026-11-04", 2),
                               ot("2026-11-05", 3), ot("2026-11-06", 4)])
    assert items(ln, "OVERTIME_FREE", "OVERTIME") == [3375, 0]
    assert ln.overtime.hours == D("10.5")
    assert not any("第 32 條" in r for r in ln.remarks)


def test_overtime_total_rounded_once_per_month(config):
    e = emp(50000, allow=(), emp_id="E004")
    ln = run(config, e, overtime=[ot(d, 1, emp_id="E004") for d in ("2026-11-02", "2026-11-03", "2026-11-04")])
    assert amt(ln, "OVERTIME_FREE") == 833


# ---------- F. rest-day overtime ----------

def test_rest_day_overtime_2_5_8_hours(config):
    ln = run(config, overtime=[ot("2026-11-07", 2, "rest_day"), ot("2026-11-14", 5, "rest_day"),
                               ot("2026-11-21", 8, "rest_day")])
    assert items(ln, "OVERTIME_FREE", "OVERTIME") == [5175, 0]
    assert ln.overtime.hours == 15


def test_rest_day_overtime_half_hour_rounds_half_up(config):
    ln = run(config, overtime=[ot("2026-11-07", "2.5", "rest_day")])
    assert items(ln, "OVERTIME_FREE", "OVERTIME") == [788, 0]


# ---------- G, H. wrong kind of day, bad rows, outside employment ----------

def write_ot(tmp_path, period, body):
    path = tmp_path / f"overtime_{period}.csv"
    path.write_text("employee_id,date,type,hours,note\n" + body, encoding="utf-8")
    return path


def check(tmp_path, config, body, period="2026-11", employees=None):
    employees = employees or {"E001": emp()}
    records = load_overtime(write_ot(tmp_path, period, body), set(employees), config, period)
    check_overtime_dates(WorkCalendar(config, ZERO_PREMIUM_CONFIG.parent), records, employees, config)
    return records


@pytest.mark.parametrize("body, period, message", [
    ("E001,2026-11-02,weekday,4.5\n", "2026-11", "最多 4 小時"),
    ("E001,2026-11-07,rest_day,9\n", "2026-11", "超過 8 小時，暫時要人手計"),
    ("E001,2026-11-07,weekday,2\n", "2026-11", "唔係工作日"),
    ("E001,2026-11-02,rest_day,2\n", "2026-11", "唔係休息日"),
    ("E001,2026-02-16,weekday,2\n", "2026-02", "農曆除夕"),
    ("E001,2026-12-25,rest_day,2\n", "2026-12", "國定假日"),
    ("E001,2026-11-08,rest_day,2\n", "2026-11", "例假日"),  # Sunday (regular_day_off)
])
def test_overtime_day_checks_stop(tmp_path, config, body, period, message):
    with pytest.raises(PayrollDataError, match=message) as err:
        check(tmp_path, config, body, period)
    assert "E001" in str(err.value)


def test_overtime_date_problems_listed_at_once(tmp_path, config):
    with pytest.raises(PayrollDataError) as err:
        check(tmp_path, config, "E001,2026-11-07,weekday,2\nE001,2026-11-02,rest_day,2\n")
    assert "2026-11-07" in str(err.value) and "2026-11-02" in str(err.value)


@pytest.mark.parametrize("row, message", [
    ("E001,2026-11-02,weekday,1.25", "半小時"),
    ("E001,2026-11-02,weekday,-1", "半小時"),
    ("E001,2026-11-02,weekday,0", "半小時"),
    ("E001,2026-11-02,holiday,2", "weekday"),
    ("E001,2026/11/02,weekday,2", "YYYY-MM-DD"),
    ("E001,2026-12-01,weekday,2", "唔喺計薪月份"),
    ("E999,2026-11-02,weekday,2", "不在員工主檔"),
    ("E001,2026-11-02,weekday,2\nE001,2026-11-02,weekday,2", "重複"),
])
def test_overtime_bad_rows_stop(tmp_path, config, row, message):
    with pytest.raises(PayrollDataError, match=message):
        check(tmp_path, config, row + "\n")


@pytest.mark.parametrize("e, day, ok", [
    (dict(hire="2026-11-16"), "2026-11-13", False),
    (dict(hire="2026-11-16"), "2026-11-16", True),
    (dict(term="2026-11-10"), "2026-11-10", True),
    (dict(term="2026-11-10"), "2026-11-11", False),
])
def test_overtime_outside_employment_stops(tmp_path, config, e, day, ok):
    body = f"E001,{day},weekday,2\n"
    if not ok:
        with pytest.raises(PayrollDataError, match="唔喺任職期間"):
            check(tmp_path, config, body, employees={"E001": emp(**e)})
        return
    records = check(tmp_path, config, body, employees={"E001": emp(**e)})
    assert amt(run(config, emp(**e), overtime=records["E001"]), "OVERTIME_FREE") == 600  # rate 225, full allowances


def test_overtime_in_gap_between_employment_periods_stops(tmp_path, config):
    e = replace(emp(hire="2026-11-20"), periods=(
        Period(date(2025, 1, 1), date(2026, 11, 5), seniority_start=date(2025, 1, 1)),
        Period(date(2026, 11, 20), None, seniority_start=date(2026, 11, 20))))
    with pytest.raises(PayrollDataError, match="唔喺任職期間"):
        check(tmp_path, config, "E001,2026-11-10,weekday,2\n", employees={"E001": e})


@pytest.mark.parametrize("e", [dict(term="2026-10-31"), dict(hire="2026-12-01")])
def test_overtime_left_before_or_not_yet_hired_stops(config, e):
    from payroll.calculate import calculate_payroll
    with pytest.raises(PayrollDataError, match="加班表有紀錄"):
        calculate_payroll([emp(**e)], "2026-11", config, overtime={"E001": [ot("2026-11-02", 2)]})


# ---------- I. the 46-hour split ----------

FORTY_EIGHT = ["2026-11-0%d" % d for d in (2, 3, 4, 5, 6, 9)] + ["2026-11-%d" % d for d in (10, 11, 12, 13, 16, 17)]


def test_46_hour_split_straddling_day(config):
    ln = run(config, overtime=[ot(d, 4) for d in FORTY_EIGHT])
    assert items(ln, "OVERTIME_FREE", "OVERTIME") == [15450, 750]
    assert any("第 32 條" in r for r in ln.remarks)
    assert (ln.overtime.hours, ln.overtime.free_hours) == (48, 46)


def test_46_hour_split_with_fractional_rate(config):
    e = emp(50000, allow=(), emp_id="E004")
    ln = run(config, e, overtime=[ot(d, 4, emp_id="E004") for d in FORTY_EIGHT])
    assert items(ln, "OVERTIME_FREE", "OVERTIME") == [14306, 694]


def heavy_month():
    days = [date(2026, 11, d) for d in range(1, 31)]
    weekdays = [ot(d.isoformat(), 4) for d in days if d.weekday() < 5]
    rest = [ot(f"2026-11-{d}", 8, "rest_day") for d in ("07", "14", "21", "28")]
    return weekdays + rest


def test_46_hours_mixed_weekday_and_rest_day_in_date_order(config):
    ln = run(config, emp(hire="2026-11-01"), overtime=heavy_month())
    assert ln.overtime.hours == 116
    assert items(ln, "OVERTIME_FREE", "OVERTIME") == [15600, 24150]


@pytest.mark.parametrize("hours", [54, 50])
def test_tax_free_hours_only_46_for_now(config, hours):
    # 審查後決定: 54 needs the 3-month 138-hour check (勞基法第 32 條第 2 項), not done: stop
    c = copy.deepcopy(config)
    c["tax_free"]["overtime"]["monthly_free_hours"] = hours
    with pytest.raises(PayrollDataError, match="138"):
        validate_allowance_config(c)


@pytest.mark.parametrize("change, message", [
    (lambda c: c["overtime"]["tiers"][0].update(multiplier="1/3"), "4/3"),
    (lambda c: c["overtime"]["tiers"][1].update(multiplier="4/3"), "5/3"),
    (lambda c: c["overtime"]["tiers"][0].update(hours=3), "頭 2 小時"),
    (lambda c: c["overtime"].update(regular_day_off="Wed"), "weekly_days_off"),
])
def test_overtime_rules_not_below_law(config, change, message):
    c = copy.deepcopy(config)
    change(c)
    with pytest.raises(PayrollDataError, match=message):
        validate_allowance_config(c)


def test_higher_multiplier_allowed(config):
    c = copy.deepcopy(config)
    c["overtime"]["tiers"][0]["multiplier"] = "3/2"
    validate_allowance_config(c)
    assert amt(run(c, overtime=[ot("2026-11-02", 2)]), "OVERTIME_FREE") == 675  # 225 x 1.5 x 2


def test_meal_cap_before_effective_month_stops(config):
    from payroll.allowances import NO_OVERTIME, split_tax_free
    config = copy.deepcopy(config)
    config["tax_free"]["meal"]["effective_from"] = "2023-01"  # 查核準則第 88 條: 3,000 from 112/1/1
    with pytest.raises(PayrollDataError, match="2023-01"):
        split_tax_free({"MEAL": D(3000)}, NO_OVERTIME, config, period="2022-12")
    assert split_tax_free({"MEAL": D(3000)}, NO_OVERTIME, config, period="2023-01") == {"MEAL_FREE": 3000}


def test_overtime_on_leave_day_stops(config):
    for days in (1, "0.5"):
        with pytest.raises(PayrollDataError, match="同日有請假又有加班"):
            run(config, overtime=[ot("2026-11-03", 2)], leaves=[leave("2026-11-03", days=days)])


def test_makeup_workday_saturday_takes_weekday_overtime(tmp_path, config):
    # 2026-02-07? use the real 補班 workday rows if any; otherwise a test calendar row
    cal = WorkCalendar(config, ZERO_PREMIUM_CONFIG.parent)
    workdays = [d for d, e in cal.year(2026).items() if e.day_type == "workday"]
    if not workdays:
        pytest.skip("no 補班日 in the 2026 calendar")
    day = workdays[0]
    check(tmp_path, config, f"E001,{day},weekday,2\n", period=day.strftime("%Y-%m"))


def test_overtime_on_new_year_stops(tmp_path, config):
    with pytest.raises(PayrollDataError, match="開國紀念日"):
        check(tmp_path, config, "E001,2026-01-01,rest_day,2\n", period="2026-01")


def test_rehire_does_not_carry_old_allowances(config):
    periods = (Period(date(2025, 1, 1), date(2026, 6, 30), seniority_start=date(2025, 1, 1)),
               Period(date(2026, 11, 16), None, seniority_start=date(2026, 11, 16)))
    e = replace(emp(hire="2026-11-16"), periods=periods)
    ln = run(config, e)
    assert ln.fixed_allowances == 0 and "DUTY_ALLOW" not in ln.payment_amounts
    rows = [("2026-01", c, a) for c, a in FIXTURE] + [("2026-11", "DUTY_ALLOW", 2000)]
    again = run(config, replace(emp(hire="2026-11-16", rows=rows), periods=periods))
    assert again.allowance_items == {"DUTY_ALLOW": 2000}
    assert amt(again, "DUTY_ALLOW") == 1000  # 15 days


# ---------- J. mid-month salary change ----------

def test_mid_month_salary_change_overtime_and_leave(config):
    e = replace(emp(), salary_history=((date.min, D(48000)), (date(2026, 11, 16), D(54000))))
    ln = run(config, e, overtime=[ot("2026-11-13", 2), ot("2026-11-16", 1), ot("2026-11-17", 3)],
             leaves=[leave("2026-11-18")])
    assert amt(ln, "OVERTIME_FREE") == 2017
    assert ln.base_salary == 51000
    assert ln.personal_leave_deduction == 2000


# ---------- K. insured wage, review pay, withholding, 二代健保 ----------

def test_insured_wage_at_hire_includes_allowances(real):
    a = run(real, emp(hire="2026-11-16"))
    assert (a.insurance.labor_wage, a.insurance.health_wage, a.insurance.pension_wage) == (45800, 55400, 55400)
    b = run(real, emp(36000, hire="2026-11-01", allow=(("DUTY_ALLOW", 2000),), emp_id="E005"))
    assert (b.insurance.labor_wage, b.insurance.health_wage, b.insurance.pension_wage) == (38200, 38200, 38200)


def test_review_pay_includes_allowances_and_tax_free_items(config):
    may = run(config, period="2026-05")
    jun = run(config, period="2026-06", overtime=[ot("2026-06-01", 1), ot("2026-06-02", 2), ot("2026-06-03", 3),
                                                  ot("2026-06-04", 4)])
    jul = run(config, period="2026-07", leaves=[leave("2026-07-01"), leave("2026-07-02", "sick")])
    assert [may.insurable_pay, jun.insurable_pay, jul.insurable_pay] == [54000, 57225, 52200]


def test_withholding_5pct_excludes_tax_free_items(real):
    a = run(real, overtime=[ot(d, 4) for d in FORTY_EIGHT])
    assert a.withholding.monthly_pay == 51750
    assert a.withholding.total == 2587
    b = run(real, emp(37000, allow=(("DUTY_ALLOW", 3000), ("MEAL", 3000)), emp_id="E006"))
    assert b.withholding.monthly_pay == 40000
    assert b.withholding.total == 0  # 2,000 or less: not withheld
    c = run(real, emp(37000, allow=(("DUTY_ALLOW", 3000), ("MEAL", 3020)), emp_id="E006"))
    assert items(c, "MEAL_FREE", "MEAL") == [3000, 20]
    assert c.withholding.total == 2001


def test_employer_nhi_base_excludes_tax_free_items(real):
    ln = run(real, emp(hire="2026-11-01"), overtime=heavy_month())
    assert ln.salary_paid == 75150  # taxable items only
    assert ln.withholding.total == 3757


# ---------- config and allowance table ----------

def test_new_items_need_exception_reason(real):
    from payroll.classification import load_classification as validate_classification
    for code in ("MEAL_FREE", "OVERTIME_FREE"):
        c = copy.deepcopy(real)
        c["pay_item_classification"]["items"][code].pop("exception_reason")
        with pytest.raises(PayrollDataError, match=code):
            validate_classification(c)


def test_new_items_need_gl_mapping(real):
    from payroll.gl import validate_gl_config
    c = copy.deepcopy(real)
    c["gl"]["items"].pop("DUTY_ALLOW")
    with pytest.raises(PayrollDataError, match="DUTY_ALLOW"):
        validate_gl_config(c)


def write_allowances(tmp_path, body):
    path = tmp_path / "allowances.csv"
    path.write_text("employee_id,pay_item,amount,effective_from,note\n" + body, encoding="utf-8")
    return path


def test_allowance_table_loads(tmp_path, config):
    path = write_allowances(tmp_path, "E001,DUTY_ALLOW,2000,2026-01,\nE001,DUTY_ALLOW,0,2026-11,停發\n")
    assert load_allowances(path, {"E001"}, config) == {
        "E001": (("2026-01", "DUTY_ALLOW", D(2000)), ("2026-11", "DUTY_ALLOW", D(0)))}
    assert load_allowances(tmp_path / "none.csv", {"E001"}, config) == {}


def test_allowance_table_bad_rows_listed_at_once(tmp_path, config):
    body = ("E001,DUTY_ALLOW,2000,2026-01,\nE001,DUTY_ALLOW,2500,2026-01,\nE001,BONUS,100,2026-01,\n"
            "E001,MEAL,-1,2026-01,\nE001,MEAL,10.5,2026-02,\nE001,MEAL,100,2026-11-01,\nE999,MEAL,100,2026-01,\n")
    with pytest.raises(PayrollDataError) as err:
        load_allowances(write_allowances(tmp_path, body), {"E001"}, config)
    text = str(err.value)
    for line_no in (3, 4, 5, 6, 7, 8):
        assert f"第 {line_no} 行" in text
    assert "第 2 行：" not in text


# ---------- end to end: register, close, closed-month check, prior adjustment ----------

EMP_HEADER = ("employee_id,name,hire_date,termination_date,monthly_salary,bank_account,cost_centre\n"
              "E001,陳志明,2025-01-01,,48000,999-0001-000000000001,ADM\n")


def run_main(tmp_path, period, close=False):
    out = tmp_path / "out"
    main(["--period", period, "--config", str(ZERO_PREMIUM_CONFIG), "--data-dir", str(tmp_path / "data"),
          "--output-dir", str(out)] + (["--close"] if close else []))
    with open(out / f"payroll_register_{period}.csv", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return rows[0]


@pytest.fixture
def data(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    (d / "employees.csv").write_text(EMP_HEADER, encoding="utf-8")
    write_allowances(d, "E001,DUTY_ALLOW,2000,2026-01,\nE001,TRANSPORT_ALLOW,1000,2026-01,\nE001,MEAL,3000,2026-01,\n")
    return d


def test_register_shows_allowances_and_overtime(tmp_path, data):
    (data / "overtime_2026-11.csv").write_text(
        "employee_id,date,type,hours,note\n" + "".join(f"E001,{d},weekday,4,\n" for d in FORTY_EIGHT),
        encoding="utf-8")
    row = run_main(tmp_path, "2026-11")
    assert row["職務加給 Duty Allowance"] == "2000"
    assert row["交通津貼 Transport Allowance"] == "1000"
    assert row["伙食津貼（免稅） Meal Allowance (Tax-free)"] == "3000"
    assert row["加班費（免稅） Overtime Pay (Tax-free)"] == "15450"
    assert row["加班費（應稅） Overtime Pay (Taxable)"] == "750"
    assert row["加班時數 Overtime Hours"] == "48"
    assert "第 32 條" in row["備註 Remarks"]


def test_overtime_on_holiday_stops_the_run(tmp_path, data):
    (data / "overtime_2026-12.csv").write_text(
        "employee_id,date,type,hours,note\nE001,2026-12-25,rest_day,2,\n", encoding="utf-8")
    with pytest.raises(PayrollDataError, match="行憲紀念日"):
        run_main(tmp_path, "2026-12")


def test_closed_month_allowances_cannot_change(tmp_path, data):
    run_main(tmp_path, "2026-11", close=True)
    write_allowances(data, "E001,DUTY_ALLOW,2500,2026-01,\nE001,TRANSPORT_ALLOW,1000,2026-01,\n"
                           "E001,MEAL,3000,2026-01,\n")
    with pytest.raises(PayrollDataError, match="已入帳月份 2026-11"):
        run_main(tmp_path, "2026-12")
    # a change from December on is fine
    write_allowances(data, "E001,DUTY_ALLOW,2000,2026-01,\nE001,DUTY_ALLOW,2500,2026-12,\n"
                           "E001,TRANSPORT_ALLOW,1000,2026-01,\nE001,MEAL,3000,2026-01,\n")
    assert run_main(tmp_path, "2026-12")["職務加給 Duty Allowance"] == "2500"


def test_prior_adjustment_daily_wage_includes_allowances(tmp_path, data):
    run_main(tmp_path, "2026-11", close=True)
    # personal leave on 2026-11-03 reported late: 1 day at (48,000 + 6,000) / 30 = 1,800
    (data / "leave_adjustments_2026-12.csv").write_text(
        "employee_id,leave_date,leave_type,old_days,new_days,note\nE001,2026-11-03,personal,0,1,遲報\n",
        encoding="utf-8")
    row = run_main(tmp_path, "2026-12")
    assert row["前期調整 Prior Period Adjustment"] == "-1800"


def test_post_termination_month_closed_then_next_month_runs(tmp_path, data):
    # 審查 P1: a closed month paid after leaving keeps fixed allowances 0; the next month must still run
    (data / "employees.csv").write_text(EMP_HEADER.replace("2025-01-01,,", "2025-01-01,2026-10-31,"),
                                        encoding="utf-8")
    (data / "payments_2026-11.csv").write_text(
        "employee_id,pay_item,amount,note,relates_to\nE001,BONUS,10000,,\n", encoding="utf-8")
    row = run_main(tmp_path, "2026-11", close=True)
    assert row["職務加給 Duty Allowance"] == "0"
    (data / "payments_2026-12.csv").write_text(
        "employee_id,pay_item,amount,note,relates_to\nE001,BONUS,5000,,\n", encoding="utf-8")
    assert run_main(tmp_path, "2026-12")["獎金 Bonus"] == "5000"


def test_closed_month_allowance_items_compared_one_by_one(tmp_path, data):
    run_main(tmp_path, "2026-11", close=True)
    # same total (6,000) but MEAL moved to TRANSPORT: stops
    write_allowances(data, "E001,DUTY_ALLOW,2000,2026-01,\nE001,TRANSPORT_ALLOW,4000,2026-01,\n")
    with pytest.raises(PayrollDataError, match="TRANSPORT_ALLOW:4000"):
        run_main(tmp_path, "2026-12")


def test_gl_and_payslip_show_new_items(tmp_path, data):
    from payroll.gl import item_amounts
    (data / "overtime_2026-11.csv").write_text(
        "employee_id,date,type,hours,note\nE001,2026-11-02,weekday,2,\n", encoding="utf-8")
    run_main(tmp_path, "2026-11")
    gl = (tmp_path / "out" / "gl_journal_2026-11.csv")
    files = list((tmp_path / "out").glob("gl*2026-11*.csv"))
    assert files, "GL journal written"
    text = files[0].read_text(encoding="utf-8-sig")
    assert "6111" in text
    config = load_config(ZERO_PREMIUM_CONFIG)
    earnings, _ = item_amounts(run(config, overtime=[ot("2026-11-02", 2)]), config)
    assert {k: v for k, v in earnings.items() if v} == {
        "BASE": 48000, "DUTY_ALLOW": 2000, "TRANSPORT_ALLOW": 1000, "MEAL_FREE": 3000, "OVERTIME_FREE": 600}
