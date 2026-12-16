"""Tests for leave: dated attendance sheet, leave history, personal leave,
sick leave half pay with a 30-day annual cap, hire-anniversary or calendar year.
Expected values are worked out by hand. Most cap tests use a 30000 salary so
that one day = 30000 / 30 = 1000.
"""

import copy
import csv
import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from helpers import ZERO_PREMIUM_CONFIG
from payroll.calculate import (
    Employee,
    PayrollDataError,
    calculate_employee,
    calculate_payroll,
    load_config,
    main,
)
from payroll.leave import (
    LeaveRecord,
    load_attendance,
    load_leave_history,
    save_leave_history,
    sick_year_start,
)

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ZERO_PREMIUM_CONFIG  # insurance rates 0: see tests/helpers.py
EMPLOYEES_PATH = ROOT / "data" / "employees.csv"
ATTENDANCE_PATH = ROOT / "data" / "attendance_2026-12.csv"


@pytest.fixture
def config():
    return load_config(CONFIG_PATH)


@pytest.fixture
def calendar_config(config):
    cfg = copy.deepcopy(config)
    cfg["leave"]["sick_leave"]["year_basis"] = "calendar_year"
    return cfg


def emp(salary, hire="2020-01-01", emp_id="T001", term=None):
    return Employee(emp_id, "測試員工", date.fromisoformat(hire), Decimal(str(salary)), "000-TEST-9999999",
                    date.fromisoformat(term) if term else None)


def rec(day, leave_type="sick", days="1", emp_id="T001", source=None):
    """A leave record; source defaults to the month of the date."""
    return LeaveRecord(emp_id, date.fromisoformat(day), leave_type, Decimal(days), source or day[:7])


def opening(day, days, emp_id="T001"):
    """Sick leave taken before the system was used."""
    return LeaveRecord(emp_id, date.fromisoformat(day), "sick", Decimal(str(days)), "opening")


# ---------- personal leave (事假): full day, salary / 30 per day ----------

def test_personal_leave_one_day(config):
    # 45000 / 30 * 1 = 1500
    line = calculate_employee(emp(45000), "2026-12", config, [rec("2026-12-10", "personal")])
    assert line.gross_pay == Decimal("45000")
    assert line.personal_leave_deduction == Decimal("1500")
    assert line.sick_half_pay_deduction == Decimal("0")
    assert line.total_deductions == Decimal("1500")
    assert line.net_pay == Decimal("43500")


def test_personal_leave_half_day_with_rounding(config):
    # 33333 / 30 * 0.5 = 555.55 -> 556
    line = calculate_employee(emp(33333), "2026-12", config, [rec("2026-12-10", "personal", "0.5")])
    assert line.personal_leave_deduction == Decimal("556")
    assert line.net_pay == Decimal("32777")


def test_personal_leave_uses_30_days_in_february(config):
    # Daily rate is salary / 30 every month: 42000 / 30 * 2 = 2800
    leaves = [rec("2027-02-03", "personal"), rec("2027-02-04", "personal")]
    line = calculate_employee(emp(42000), "2027-02", config, leaves)
    assert line.personal_leave_days == Decimal("2")
    assert line.personal_leave_deduction == Decimal("2800")
    assert line.net_pay == Decimal("39200")


def test_no_leave_means_no_deduction(config):
    line = calculate_employee(emp(42000), "2026-12", config)
    assert line.total_deductions == Decimal("0")
    assert line.net_pay == Decimal("42000")


# ---------- sick leave within the cap: half pay ----------

def test_sick_leave_one_day(config):
    # 42000 / 30 * 1 * 0.5 = 700
    line = calculate_employee(emp(42000), "2026-12", config, [rec("2026-12-03")])
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_half_pay_deduction == Decimal("700")
    assert line.sick_unpaid_days == Decimal("0")
    assert line.sick_unpaid_deduction == Decimal("0")
    assert line.net_pay == Decimal("41300")


def test_sick_leave_two_days_with_rounding(config):
    # 29500 / 30 * 2 * 0.5 = 983.33 -> 983
    line = calculate_employee(emp(29500), "2026-12", config, [rec("2026-12-03"), rec("2026-12-04")])
    assert line.sick_half_pay_deduction == Decimal("983")
    assert line.net_pay == Decimal("28517")


def test_sick_leave_half_day(config):
    # 33333 / 30 * 0.5 * 0.5 = 277.775 -> 278
    line = calculate_employee(emp(33333), "2026-12", config, [rec("2026-12-03", days="0.5")])
    assert line.sick_half_pay_deduction == Decimal("278")


def test_sick_leave_ratio_comes_from_config(config):
    # A client paying full salary on sick leave sets the within-cap ratio to 0.
    cfg = copy.deepcopy(config)
    cfg["leave"]["sick_leave"]["deduction_ratio_within_cap"] = "0"
    line = calculate_employee(emp(42000), "2026-12", cfg, [rec("2026-12-03")])
    assert line.sick_half_pay_deduction == Decimal("0")
    assert line.net_pay == Decimal("42000")


def test_personal_and_sick_rounded_separately(config):
    # Personal: 33333 / 30 * 0.5 = 555.55 -> 556; sick: 33333 / 30 * 0.5 * 0.5 = 277.775 -> 278
    # Per item 556 + 278 = 834 (rounding the total once would give 833)
    leaves = [rec("2026-12-18", "personal", "0.5"), rec("2026-12-18", "sick", "0.5")]
    line = calculate_employee(emp(33333), "2026-12", config, leaves)
    assert line.personal_leave_deduction == Decimal("556")
    assert line.sick_half_pay_deduction == Decimal("278")
    assert line.total_deductions == Decimal("834")
    assert line.net_pay == Decimal("32499")


def test_leave_rounding_method_comes_from_config(config):
    # 33 / 30 * 15 = 16.5; ROUND_HALF_EVEN -> 16, ROUND_HALF_UP -> 17
    leaves = [rec(f"2026-12-{d:02d}", "personal") for d in range(1, 16)]
    cfg = copy.deepcopy(config)
    cfg["rounding"]["method"] = "ROUND_HALF_EVEN"
    assert calculate_employee(emp(33), "2026-12", cfg, leaves).personal_leave_deduction == Decimal("16")
    assert calculate_employee(emp(33), "2026-12", config, leaves).personal_leave_deduction == Decimal("17")


# ---------- sick leave annual cap: 30 days half pay, over 30 days unpaid ----------
# Default employee hired 2020-01-01, so the hire-anniversary year starts 1 January.

def test_sick_leave_below_cap(config):
    # 20 days used + 2 = 22 -> all half pay: 1000 * 2 * 0.5 = 1000
    history = [opening("2026-06-01", 20)]
    line = calculate_employee(emp(30000), "2026-12", config, [rec("2026-12-01"), rec("2026-12-02")], history)
    assert line.sick_half_pay_days == Decimal("2")
    assert line.sick_half_pay_deduction == Decimal("1000")
    assert line.sick_unpaid_days == Decimal("0")
    assert line.sick_year_to_date_days == Decimal("22")


def test_sick_leave_reaches_cap_exactly(config):
    # 28 used + 2 = 30 -> both days still half pay: 1000
    history = [opening("2026-06-01", 28)]
    line = calculate_employee(emp(30000), "2026-12", config, [rec("2026-12-01"), rec("2026-12-02")], history)
    assert line.sick_half_pay_days == Decimal("2")
    assert line.sick_half_pay_deduction == Decimal("1000")
    assert line.sick_unpaid_days == Decimal("0")
    assert line.sick_year_to_date_days == Decimal("30")


def test_sick_leave_crosses_cap_in_month(config):
    # 29 used; 12-01 is day 30 (half pay), 12-02 is day 31 (unpaid)
    # Half pay 1000 * 1 * 0.5 = 500; unpaid 1000 * 1 = 1000; net 30000 - 1500 = 28500
    history = [opening("2026-06-01", 29)]
    line = calculate_employee(emp(30000), "2026-12", config, [rec("2026-12-01"), rec("2026-12-02")], history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_half_pay_deduction == Decimal("500")
    assert line.sick_unpaid_days == Decimal("1")
    assert line.sick_unpaid_deduction == Decimal("1000")
    assert line.net_pay == Decimal("28500")
    assert line.sick_year_to_date_days == Decimal("31")


def test_sick_leave_half_day_crosses_cap(config):
    # 29.5 used; a 1-day sick leave is split 0.5 half pay + 0.5 unpaid
    # Half pay 1000 * 0.5 * 0.5 = 250; unpaid 1000 * 0.5 = 500
    history = [opening("2026-06-01", "29.5")]
    line = calculate_employee(emp(30000), "2026-12", config, [rec("2026-12-01")], history)
    assert line.sick_half_pay_days == Decimal("0.5")
    assert line.sick_half_pay_deduction == Decimal("250")
    assert line.sick_unpaid_days == Decimal("0.5")
    assert line.sick_unpaid_deduction == Decimal("500")
    assert line.net_pay == Decimal("29250")


def test_sick_leave_already_over_cap(config):
    # 30 used already: every new day is unpaid, 1000 per day
    history = [opening("2026-03-01", 30)]
    line = calculate_employee(emp(30000), "2026-12", config, [rec("2026-12-01")], history)
    assert line.sick_half_pay_days == Decimal("0")
    assert line.sick_unpaid_days == Decimal("1")
    assert line.sick_unpaid_deduction == Decimal("1000")


def test_sick_leave_from_saved_monthly_history(config):
    # 29 days saved over earlier months (Jan-Nov), then 2 days in December
    history = [rec(f"2026-{m:02d}-{d:02d}", source=f"2026-{m:02d}")
               for m in range(1, 12) for d in (5, 6, 7)][:29]
    assert sum(h.days for h in history) == 29
    line = calculate_employee(emp(30000), "2026-12", config, [rec("2026-12-01"), rec("2026-12-02")], history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_unpaid_days == Decimal("1")


def test_unpaid_sick_leave_rounding(config):
    # 33333 / 30 * 1 = 1111.1 -> 1111 unpaid
    history = [opening("2026-06-01", 30)]
    line = calculate_employee(emp(33333), "2026-12", config, [rec("2026-12-01")], history)
    assert line.sick_unpaid_deduction == Decimal("1111")


def test_over_cap_ratio_comes_from_config(config):
    cfg = copy.deepcopy(config)
    cfg["leave"]["sick_leave"]["deduction_ratio_over_cap"] = "0.5"
    history = [opening("2026-06-01", 30)]
    line = calculate_employee(emp(30000), "2026-12", cfg, [rec("2026-12-01")], history)
    assert line.sick_unpaid_deduction == Decimal("500")


def test_cap_comes_from_config(config):
    cfg = copy.deepcopy(config)
    cfg["leave"]["sick_leave"]["annual_cap_days"] = 10
    history = [opening("2026-06-01", 10)]
    line = calculate_employee(emp(30000), "2026-12", cfg, [rec("2026-12-01")], history)
    assert line.sick_unpaid_days == Decimal("1")


def test_personal_leave_does_not_count_towards_sick_cap(config):
    history = [rec("2026-11-02", "personal")] + [opening("2026-06-01", 29)]
    line = calculate_employee(emp(30000), "2026-12", config, [rec("2026-12-01")], history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_unpaid_days == Decimal("0")


def test_this_period_rows_in_history_are_replaced_not_double_counted(config):
    # December was closed once already (12-05 saved as source 2026-12). Running
    # December again must not count 12-05 twice: 29 + 1 = 30, still half pay.
    history = [opening("2026-06-01", 29), rec("2026-12-05", source="2026-12")]
    line = calculate_employee(emp(30000), "2026-12", config, [rec("2026-12-05")], history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_unpaid_days == Decimal("0")


def test_later_history_does_not_affect_earlier_month(config):
    # Re-running November after December was saved: December sick leave is not "already taken".
    history = [opening("2026-06-01", 29), rec("2026-12-05", source="2026-12")]
    line = calculate_employee(emp(30000), "2026-11", config, [rec("2026-11-10")], history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_unpaid_days == Decimal("0")


# ---------- sick leave year: hire anniversary (demo client) ----------

def test_anniversary_year_resets_on_anniversary(config):
    # Hired 2020-12-15 -> sick leave year 2025-12-15 to 2026-12-14, then a new year from 2026-12-15.
    # 29 days used in the old year. December: 12-10 (day 30, half pay), 12-11 (day 31, unpaid),
    # 12-20 (new year, day 1, half pay).
    # Half pay 2 days: 1000 * 2 * 0.5 = 1000; unpaid 1 day: 1000; year-to-date at 12-31 = 1
    history = [opening("2026-03-01", 29)]
    leaves = [rec("2026-12-20"), rec("2026-12-11"), rec("2026-12-10")]  # order in the sheet does not matter
    line = calculate_employee(emp(30000, hire="2020-12-15"), "2026-12", config, leaves, history)
    assert line.sick_half_pay_days == Decimal("2")
    assert line.sick_half_pay_deduction == Decimal("1000")
    assert line.sick_unpaid_days == Decimal("1")
    assert line.sick_unpaid_deduction == Decimal("1000")
    assert line.sick_year_to_date_days == Decimal("1")


def test_anniversary_year_ignores_previous_year(config):
    # Hired 2020-06-01 -> year from 2026-06-01. 30 days taken in May 2026 belong to the previous year.
    history = [opening("2026-05-01", 30)]
    line = calculate_employee(emp(30000, hire="2020-06-01"), "2026-12", config, [rec("2026-12-01")], history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_unpaid_days == Decimal("0")
    assert line.sick_year_to_date_days == Decimal("1")


def test_anniversary_counts_leave_across_calendar_years(config):
    # Hired 2020-07-01 -> year 2026-07-01 to 2027-06-30. 29 days in Nov 2026, then 2 days in Jan 2027:
    # still the same sick leave year, so 1 half pay + 1 unpaid.
    history = [opening("2026-11-01", 29)]
    leaves = [rec("2027-01-05"), rec("2027-01-06")]
    line = calculate_employee(emp(30000, hire="2020-07-01"), "2027-01", config, leaves, history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_unpaid_days == Decimal("1")


def test_sick_year_start_anniversary():
    hire = date(2020, 12, 15)
    assert sick_year_start(date(2026, 12, 14), hire, "hire_anniversary") == date(2025, 12, 15)
    assert sick_year_start(date(2026, 12, 15), hire, "hire_anniversary") == date(2026, 12, 15)
    assert sick_year_start(date(2027, 3, 1), hire, "hire_anniversary") == date(2026, 12, 15)


def test_sick_year_start_hired_29_february():
    # Non-leap years use 28 February as the anniversary.
    hire = date(2020, 2, 29)
    assert sick_year_start(date(2027, 2, 27), hire, "hire_anniversary") == date(2026, 2, 28)
    assert sick_year_start(date(2027, 2, 28), hire, "hire_anniversary") == date(2027, 2, 28)
    assert sick_year_start(date(2028, 2, 29), hire, "hire_anniversary") == date(2028, 2, 29)


def test_sick_year_start_first_year_is_hire_date():
    hire = date(2026, 3, 10)
    assert sick_year_start(date(2026, 12, 1), hire, "hire_anniversary") == date(2026, 3, 10)


# ---------- sick leave year: calendar year (option for other clients) ----------

def test_calendar_year_same_data_as_anniversary_test(calendar_config):
    # Same as test_anniversary_year_resets_on_anniversary, but counted by calendar year:
    # all of 2026 -> 29 used, 12-10 day 30 half pay, 12-11 and 12-20 unpaid.
    # Half pay 500; unpaid 2000; year-to-date 32
    history = [opening("2026-03-01", 29)]
    leaves = [rec("2026-12-10"), rec("2026-12-11"), rec("2026-12-20")]
    line = calculate_employee(emp(30000, hire="2020-12-15"), "2026-12", calendar_config, leaves, history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_half_pay_deduction == Decimal("500")
    assert line.sick_unpaid_days == Decimal("2")
    assert line.sick_unpaid_deduction == Decimal("2000")
    assert line.sick_year_to_date_days == Decimal("32")


def test_calendar_year_resets_on_1_january(calendar_config):
    # 30 days in 2026; January 2027 starts again -> half pay
    history = [opening("2026-11-01", 30)]
    line = calculate_employee(emp(30000, hire="2020-07-01"), "2027-01", calendar_config,
                              [rec("2027-01-05")], history)
    assert line.sick_half_pay_days == Decimal("1")
    assert line.sick_unpaid_days == Decimal("0")
    assert line.sick_year_to_date_days == Decimal("1")


# ---------- leave combined with mid-month hire / termination ----------

def test_mid_month_hire_with_personal_leave(config):
    # Base 12-16 to 12-31 = 16 days = 22400; personal leave 1 day = 1400; net 21000
    line = calculate_employee(emp(42000, hire="2026-12-16"), "2026-12", config, [rec("2026-12-22", "personal")])
    assert line.base_salary == Decimal("22400")
    assert line.personal_leave_deduction == Decimal("1400")
    assert line.net_pay == Decimal("21000")


def test_mid_month_termination_with_sick_leave(config):
    # Base 15 days = 18000; sick 2 days: 36000 / 30 * 2 * 0.5 = 1200; net 16800
    leaves = [rec("2026-12-03"), rec("2026-12-04")]
    line = calculate_employee(emp(36000, term="2026-12-15"), "2026-12", config, leaves)
    assert line.base_salary == Decimal("18000")
    assert line.sick_half_pay_deduction == Decimal("1200")
    assert line.net_pay == Decimal("16800")


def test_mid_month_termination_with_sick_leave_over_cap(config):
    # Left 12-15: base 30000 / 30 * 15 = 15000. 30 days used; 12-03 unpaid 1000; net 14000
    history = [opening("2026-06-01", 30)]
    line = calculate_employee(emp(30000, term="2026-12-15"), "2026-12", config, [rec("2026-12-03")], history)
    assert line.sick_unpaid_deduction == Decimal("1000")
    assert line.net_pay == Decimal("14000")


def test_leave_on_every_employed_day_gives_zero_net(config):
    # Hired 12-29: 3 days, base 3000; 3 days personal leave = 3000; net 0
    leaves = [rec("2026-12-29", "personal"), rec("2026-12-30", "personal"), rec("2026-12-31", "personal")]
    line = calculate_employee(emp(30000, hire="2026-12-29"), "2026-12", config, leaves)
    assert line.net_pay == Decimal("0")


def test_leave_before_hire_date_rejected(config):
    with pytest.raises(PayrollDataError, match="不在當月在職期間"):
        calculate_employee(emp(42000, hire="2026-12-16"), "2026-12", config, [rec("2026-12-10", "personal")])


def test_leave_after_termination_rejected(config):
    with pytest.raises(PayrollDataError, match="不在當月在職期間"):
        calculate_employee(emp(42000, term="2026-12-15"), "2026-12", config, [rec("2026-12-20")])


def test_attendance_for_employee_who_left_before_period_rejected(config):
    employees = [emp(30000, emp_id="A"), emp(36000, emp_id="B", term="2026-11-30")]
    with pytest.raises(PayrollDataError, match="B"):
        calculate_payroll(employees, "2026-12", config, {"B": [rec("2026-12-03", emp_id="B")]})


def test_payroll_uses_each_employees_own_history(config):
    # A has 30 days used, B has none. Both take 1 sick day in December.
    employees = [emp(30000, emp_id="A"), emp(30000, emp_id="B")]
    attendance = {"A": [rec("2026-12-01", emp_id="A")], "B": [rec("2026-12-01", emp_id="B")]}
    history = [opening("2026-06-01", 30, emp_id="A")]
    a, b = calculate_payroll(employees, "2026-12", config, attendance, history)
    assert a.sick_unpaid_days == Decimal("1")
    assert b.sick_half_pay_days == Decimal("1")
    assert b.sick_unpaid_days == Decimal("0")


def test_disabled_unpaid_item_rejected_only_when_used(config):
    cfg = copy.deepcopy(config)
    for item in cfg["pay_items"]:
        if item["code"] == "SICK_LEAVE_UNPAID":
            item["enabled"] = False
    # Within the cap: fine
    calculate_employee(emp(30000), "2026-12", cfg, [rec("2026-12-01")])
    # Over the cap: stops
    with pytest.raises(PayrollDataError, match="SICK_LEAVE_UNPAID"):
        calculate_employee(emp(30000), "2026-12", cfg, [rec("2026-12-01")], [opening("2026-06-01", 30)])


# ---------- attendance sheet ----------

def write_attendance(tmp_path, body):
    p = tmp_path / "att.csv"
    p.write_text("employee_id,leave_date,leave_type,days,note\n" + body, encoding="utf-8")
    return p


def test_attendance_loaded(tmp_path, config):
    p = write_attendance(tmp_path, "T001,2026-12-03,sick,1,\nT001,2026-12-18,personal,0.5,上午\n")
    att = load_attendance(p, {"T001"}, config, "2026-12")
    assert [(r.leave_date, r.leave_type, r.days) for r in att["T001"]] == [
        (date(2026, 12, 3), "sick", Decimal("1")),
        (date(2026, 12, 18), "personal", Decimal("0.5")),
    ]
    assert att["T001"][1].note == "上午"
    assert att["T001"][0].source == "2026-12"


def test_demo_attendance_file(config):
    ids = {f"E{n:03d}" for n in range(1, 12)}
    att = load_attendance(ATTENDANCE_PATH, ids, config, "2026-12")
    assert sorted(att) == ["E002", "E005", "E008", "E010"]


@pytest.mark.parametrize("row, message", [
    ("X999,2026-12-03,sick,1,", "不在員工主檔"),
    (",2026-12-03,sick,1,", "員工編號空白"),
    ("T001,2026/12/03,sick,1,", "請假日期格式"),
    ("T001,2026-11-30,sick,1,", "不在計薪月份"),
    ("T001,2027-01-01,sick,1,", "不在計薪月份"),
    ("T001,2026-12-03,annual,1,", "假別"),
    ("T001,2026-12-03,sick,-1,", "大於 0"),
    ("T001,2026-12-03,sick,0,", "大於 0"),
    ("T001,2026-12-03,sick,abc,", "不是數字"),
    ("T001,2026-12-03,sick,0.3,", "倍數"),
    ("T001,2026-12-03,sick,1.5,", "最多"),
])
def test_attendance_bad_rows_rejected(tmp_path, config, row, message):
    p = write_attendance(tmp_path, row + "\n")
    with pytest.raises(PayrollDataError, match=message):
        load_attendance(p, {"T001"}, config, "2026-12")


def test_attendance_more_than_one_day_on_same_date_rejected(tmp_path, config):
    p = write_attendance(tmp_path, "T001,2026-12-03,personal,1,\nT001,2026-12-03,sick,0.5,\n")
    with pytest.raises(PayrollDataError, match="超過 1 日"):
        load_attendance(p, {"T001"}, config, "2026-12")


def test_attendance_missing_column_rejected(tmp_path, config):
    p = tmp_path / "att.csv"
    p.write_text("employee_id,leave_date,days\nT001,2026-12-03,1\n", encoding="utf-8")
    with pytest.raises(PayrollDataError, match="leave_type"):
        load_attendance(p, {"T001"}, config, "2026-12")


# ---------- leave history file ----------

def write_history(tmp_path, body):
    p = tmp_path / "history.csv"
    p.write_text("employee_id,leave_date,leave_type,days,source,note\n" + body, encoding="utf-8")
    return p


def test_missing_history_file_means_no_history(tmp_path, config):
    assert load_leave_history(tmp_path / "nothing.csv", config) == []


def test_history_loaded_with_opening_rows(tmp_path, config):
    p = write_history(tmp_path, "T001,2026-06-01,sick,12.5,opening,上線前\nT001,2026-11-03,sick,1,2026-11,\n")
    history = load_leave_history(p, config)
    assert history[0].days == Decimal("12.5")  # opening rows may hold many days
    assert history[0].source == "opening"
    assert history[1].source == "2026-11"


@pytest.mark.parametrize("row, message", [
    ("T001,2026-11-03,sick,1,Nov,", "source"),
    ("T001,2026-10-03,sick,1,2026-11,", "不在 2026-11"),
    ("T001,2026-11-03,sick,2,2026-11,", "最多"),
])
def test_history_bad_rows_rejected(tmp_path, config, row, message):
    p = write_history(tmp_path, row + "\n")
    with pytest.raises(PayrollDataError, match=message):
        load_leave_history(p, config)


def test_save_history_replaces_same_period(tmp_path, config):
    p = tmp_path / "history.csv"
    history = [opening("2026-06-01", 5)]
    history = save_leave_history(p, history, "2026-12", [rec("2026-12-03"), rec("2026-12-04")])
    # Close December again with one record changed: still 1 opening + 2 December rows
    save_leave_history(p, load_leave_history(p, config), "2026-12", [rec("2026-12-03"), rec("2026-12-05")])
    reloaded = load_leave_history(p, config)
    assert [(r.leave_date.isoformat(), r.source) for r in reloaded] == [
        ("2026-06-01", "opening"),
        ("2026-12-03", "2026-12"),
        ("2026-12-05", "2026-12"),
    ]


# ---------- end to end: close December, then January uses the saved history ----------

def test_close_december_then_january_counts_december_sick_leave(tmp_path):
    # E005 hired 2022-05-16 -> sick leave year from 2026-05-16. 28.5 days already used (opening row).
    # December (demo sheet): 12-03, 12-04 sick -> 1.5 half pay + 0.5 unpaid
    #   half pay 29500 / 30 * 1.5 * 0.5 = 737.5 -> 738; unpaid 29500 / 30 * 0.5 = 491.67 -> 492
    # January: 1 more sick day -> over the cap, unpaid 29500 / 30 = 983.33 -> 983
    history = write_history(tmp_path, "E005,2026-08-10,sick,28.5,opening,上線前已請\n")
    dec_out = tmp_path / "dec.csv"
    common = ["--employees", str(EMPLOYEES_PATH), "--config", str(CONFIG_PATH), "--leave-history", str(history)]
    main(["--period", "2026-12", "--attendance", str(ATTENDANCE_PATH), "--data-dir", str(tmp_path), "--output-dir", str(tmp_path / "out"), "--balances", str(tmp_path / "balances.csv"), "--output", str(dec_out), "--close"] + common)

    with open(dec_out, encoding="utf-8-sig", newline="") as f:
        e005 = next(r for r in csv.DictReader(f) if r["員工編號 Employee ID"] == "E005")
    assert e005["病假日數（半薪）Sick Leave Days (Half Pay)"] == "1.5"
    assert e005["病假扣款（半薪）Sick Leave Deduction (Half Pay)"] == "738"
    assert e005["病假日數（無薪）Sick Leave Days (Unpaid)"] == "0.5"
    assert e005["病假扣款（無薪）Sick Leave Deduction (Unpaid)"] == "492"
    assert e005["病假年度累計日數 Sick Leave Days This Leave Year"] == "30.5"
    assert e005["實發金額 Net Pay"] == "28270"  # 29500 - 738 - 492

    saved = load_leave_history(history, load_config(CONFIG_PATH))
    assert len([r for r in saved if r.source == "2026-12"]) == 6  # all 6 rows of the December sheet

    jan_att = write_attendance(tmp_path, "E005,2027-01-05,sick,1,\n")
    jan_out = tmp_path / "jan.csv"
    main(["--period", "2027-01", "--attendance", str(jan_att), "--data-dir", str(tmp_path), "--output-dir", str(tmp_path / "out"), "--balances", str(tmp_path / "balances.csv"), "--output", str(jan_out)] + common)
    with open(jan_out, encoding="utf-8-sig", newline="") as f:
        e005 = next(r for r in csv.DictReader(f) if r["員工編號 Employee ID"] == "E005")
    assert e005["病假日數（半薪）Sick Leave Days (Half Pay)"] == "0"
    assert e005["病假扣款（無薪）Sick Leave Deduction (Unpaid)"] == "983"
    assert e005["病假年度累計日數 Sick Leave Days This Leave Year"] == "31.5"


def test_trial_run_does_not_save_history(tmp_path):
    history = tmp_path / "history.csv"
    main(["--period", "2026-12", "--employees", str(EMPLOYEES_PATH), "--config", str(CONFIG_PATH),
          "--attendance", str(ATTENDANCE_PATH), "--leave-history", str(history),
          "--data-dir", str(tmp_path), "--output-dir", str(tmp_path / "out"), "--balances", str(tmp_path / "balances.csv"), "--output", str(tmp_path / "r.csv")])
    assert not history.exists()


def test_closing_twice_does_not_duplicate(tmp_path):
    history = tmp_path / "history.csv"
    args = ["--period", "2026-12", "--employees", str(EMPLOYEES_PATH), "--config", str(CONFIG_PATH),
            "--attendance", str(ATTENDANCE_PATH), "--leave-history", str(history),
            "--data-dir", str(tmp_path), "--output-dir", str(tmp_path / "out"), "--balances", str(tmp_path / "balances.csv"), "--output", str(tmp_path / "r.csv"), "--close"]
    main(args)
    main(args)
    saved = load_leave_history(history, load_config(CONFIG_PATH))
    assert len(saved) == 6


# ---------- leave config ----------

def write_config(tmp_path, cfg):
    p = tmp_path / "cfg.json"
    if not (tmp_path / "statutory").exists():
        shutil.copytree(CONFIG_PATH.parent / "statutory", tmp_path / "statutory")
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.mark.parametrize("section, key, value", [
    ("personal_leave", "deduction_ratio", "1.5"),
    ("personal_leave", "deduction_ratio", "abc"),
    ("sick_leave", "deduction_ratio_within_cap", "-0.1"),
    ("sick_leave", "deduction_ratio_over_cap", "2"),
])
def test_bad_leave_ratio_rejected(tmp_path, config, section, key, value):
    cfg = copy.deepcopy(config)
    cfg["leave"][section][key] = value
    with pytest.raises(PayrollDataError, match=key):
        load_config(write_config(tmp_path, cfg))


def test_bad_year_basis_rejected(tmp_path, config):
    cfg = copy.deepcopy(config)
    cfg["leave"]["sick_leave"]["year_basis"] = "fiscal_year"
    with pytest.raises(PayrollDataError, match="year_basis"):
        load_config(write_config(tmp_path, cfg))


def test_negative_cap_rejected(tmp_path, config):
    cfg = copy.deepcopy(config)
    cfg["leave"]["sick_leave"]["annual_cap_days"] = -1
    with pytest.raises(PayrollDataError, match="annual_cap_days"):
        load_config(write_config(tmp_path, cfg))


def test_unknown_pay_item_in_leave_rule_rejected(tmp_path, config):
    cfg = copy.deepcopy(config)
    cfg["leave"]["sick_leave"]["pay_item_over_cap"] = "NOT_THERE"
    with pytest.raises(PayrollDataError, match="NOT_THERE"):
        load_config(write_config(tmp_path, cfg))


def test_missing_leave_config_rejected(tmp_path, config):
    cfg = copy.deepcopy(config)
    del cfg["leave"]
    with pytest.raises(PayrollDataError, match="leave"):
        load_config(write_config(tmp_path, cfg))


def test_calendar_year_option_accepted(tmp_path, config):
    cfg = copy.deepcopy(config)
    cfg["leave"]["sick_leave"]["year_basis"] = "calendar_year"
    assert load_config(write_config(tmp_path, cfg))["leave"]["sick_leave"]["year_basis"] == "calendar_year"
