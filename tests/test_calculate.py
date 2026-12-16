"""Tests for payroll.calculate. Expected values are worked out by hand."""

import copy
import csv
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
    load_employees,
    main,
    write_register,
)
from payroll.leave import load_attendance

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ZERO_PREMIUM_CONFIG  # insurance rates 0: see tests/helpers.py
EMPLOYEES_PATH = ROOT / "data" / "employees.csv"
ATTENDANCE_PATH = ROOT / "data" / "attendance_2026-12.csv"


@pytest.fixture
def config():
    return load_config(CONFIG_PATH)


def emp(salary, hire="2020-01-01", emp_id="T001", term=None):
    return Employee(emp_id, "測試員工", date.fromisoformat(hire), Decimal(str(salary)), "000-TEST-9999999",
                    date.fromisoformat(term) if term else None)



# ---------- full month ----------

def test_full_month_net_equals_monthly_salary(config):
    line = calculate_employee(emp(52000), "2026-12", config)
    assert line.paid_days is None
    assert line.base_salary == Decimal("52000")
    assert line.gross_pay == Decimal("52000")
    assert line.total_deductions == Decimal("0")
    assert line.net_pay == Decimal("52000")


def test_hired_on_first_day_of_month_is_full_month(config):
    line = calculate_employee(emp(45000, hire="2026-12-01"), "2026-12", config)
    assert line.paid_days is None
    assert line.net_pay == Decimal("45000")


def test_amounts_are_decimal(config):
    line = calculate_employee(emp(33333), "2026-12", config)
    assert isinstance(line.net_pay, Decimal)


# ---------- mid-month hire: salary / 30 * actual days ----------

def test_mid_month_hire_december(config):
    # 2026-12-16 to 12-31 = 16 days; 42000 / 30 * 16 = 22400
    line = calculate_employee(emp(42000, hire="2026-12-16"), "2026-12", config)
    assert line.paid_days == 16
    assert line.net_pay == Decimal("22400")


def test_mid_month_hire_with_rounding(config):
    # 2026-12-15 to 12-31 = 17 days; 33333 / 30 * 17 = 18888.7 -> 18889
    line = calculate_employee(emp(33333, hire="2026-12-15"), "2026-12", config)
    assert line.paid_days == 17
    assert line.net_pay == Decimal("18889")


def test_hired_last_day_of_month(config):
    # 1 day; 30000 / 30 * 1 = 1000
    line = calculate_employee(emp(30000, hire="2026-12-31"), "2026-12", config)
    assert line.paid_days == 1
    assert line.net_pay == Decimal("1000")


def test_hired_on_2nd_of_31_day_month(config):
    # 31-day month uses actual days: 31 - 2 + 1 = 30 days; 42000 / 30 * 30 = 42000
    line = calculate_employee(emp(42000, hire="2026-12-02"), "2026-12", config)
    assert line.paid_days == 30
    assert line.net_pay == Decimal("42000")


# February, short_month_treatment = treat_as_30_days (demo config):
# count as if February had 30 days.

def test_february_hire_3rd_treated_as_30_days(config):
    # 2027-02 (28 days); 30 - 3 + 1 = 28 days; 42000 / 30 * 28 = 39200
    line = calculate_employee(emp(42000, hire="2027-02-03"), "2027-02", config)
    assert line.paid_days == 28
    assert line.net_pay == Decimal("39200")


def test_february_hire_2nd_treated_as_30_days(config):
    # 30 - 2 + 1 = 29 days; 42000 / 30 * 29 = 40600
    line = calculate_employee(emp(42000, hire="2027-02-02"), "2027-02", config)
    assert line.paid_days == 29
    assert line.net_pay == Decimal("40600")


def test_february_hire_last_day_treated_as_30_days(config):
    # 2027-02-28: 30 - 28 + 1 = 3 days; 42000 / 30 * 3 = 4200
    line = calculate_employee(emp(42000, hire="2027-02-28"), "2027-02", config)
    assert line.paid_days == 3
    assert line.net_pay == Decimal("4200")


def test_leap_february_treated_as_30_days(config):
    # 2028-02 (29 days); 30 - 3 + 1 = 28 days; 42000 / 30 * 28 = 39200
    line = calculate_employee(emp(42000, hire="2028-02-03"), "2028-02", config)
    assert line.paid_days == 28
    assert line.net_pay == Decimal("39200")


def test_february_full_month_is_full_salary(config):
    line = calculate_employee(emp(42000, hire="2027-02-01"), "2027-02", config)
    assert line.paid_days is None
    assert line.net_pay == Decimal("42000")


def test_february_actual_days_option(config):
    # Other client practice: actual days. 28 - 3 + 1 = 26 days; 42000 / 30 * 26 = 36400
    cfg = copy.deepcopy(config)
    cfg["proration"]["short_month_treatment"] = "actual_days"
    line = calculate_employee(emp(42000, hire="2027-02-03"), "2027-02", cfg)
    assert line.paid_days == 26
    assert line.net_pay == Decimal("36400")


def test_30_day_month_uses_actual_days(config):
    # 2026-11 (30 days); 30 - 3 + 1 = 28 days; 42000 / 30 * 28 = 39200
    line = calculate_employee(emp(42000, hire="2026-11-03"), "2026-11", config)
    assert line.paid_days == 28
    assert line.net_pay == Decimal("39200")


def test_unknown_short_month_treatment_rejected(tmp_path, config):
    cfg = copy.deepcopy(config)
    cfg["proration"]["short_month_treatment"] = "something_else"
    p = tmp_path / "cfg.json"
    import json
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(PayrollDataError, match="short_month_treatment"):
        load_config(p)


def test_rounding_half_up_from_config(config):
    # 33 / 30 * 15 = 16.5 -> 17 (ROUND_HALF_UP)
    line = calculate_employee(emp(33, hire="2026-12-17"), "2026-12", config)
    assert line.paid_days == 15
    assert line.net_pay == Decimal("17")


def test_rounding_method_comes_from_config(config):
    # Same case with banker's rounding: 16.5 -> 16. Proves rounding is not hard-coded.
    cfg = copy.deepcopy(config)
    cfg["rounding"]["method"] = "ROUND_HALF_EVEN"
    line = calculate_employee(emp(33, hire="2026-12-17"), "2026-12", cfg)
    assert line.net_pay == Decimal("16")


# ---------- whole demo file ----------

def demo_lines(config):
    employees = load_employees(EMPLOYEES_PATH)
    attendance = load_attendance(ATTENDANCE_PATH, {e.employee_id for e in employees}, config, "2026-12")
    return calculate_payroll(employees, "2026-12", config, attendance, history=[])


def test_demo_file_totals(config):
    lines = demo_lines(config)
    assert len(lines) == 11
    by_id = {ln.employee.employee_id: ln for ln in lines}
    # Gross: E001-E009 full month = 541833; E010 hired 12-16 = 22400; E011 left 12-15 = 18000
    assert sum(ln.gross_pay for ln in lines) == Decimal("582233")
    # Deductions: E002 1500 + E005 983 + E008 (556 + 278) + E010 1400 = 4717
    assert sum(ln.total_deductions for ln in lines) == Decimal("4717")
    assert sum(ln.net_pay for ln in lines) == Decimal("577516")
    assert by_id["E006"].net_pay == Decimal("120000")
    assert by_id["E010"].net_pay == Decimal("21000")
    assert by_id["E011"].paid_days == 15
    assert by_id["E011"].net_pay == Decimal("18000")


def test_register_csv_output(config, tmp_path):
    lines = demo_lines(config)
    out = tmp_path / "register.csv"
    write_register(lines, out, config)

    assert out.read_bytes().startswith(b"\xef\xbb\xbf")  # BOM for Excel
    with open(out, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 12  # 11 employees + total row
    first = rows[0]
    assert first["員工編號 Employee ID"] == "E001"
    assert first["實發金額 Net Pay"] == "52000"
    assert first["計薪天數 Paid Days"] == "全月 Full"
    assert first["離職日 Termination Date"] == ""
    assert first["事假日數 Personal Leave Days"] == "0"
    assert rows[9]["計薪天數 Paid Days"] == "16"
    assert rows[9]["事假扣款 Personal Leave Deduction"] == "1400"
    assert rows[10]["離職日 Termination Date"] == "2026-12-15"
    assert rows[4]["病假日數（半薪）Sick Leave Days (Half Pay)"] == "2"
    assert rows[4]["病假扣款（半薪）Sick Leave Deduction (Half Pay)"] == "983"
    assert rows[4]["病假日數（無薪）Sick Leave Days (Unpaid)"] == "0"
    assert rows[4]["病假扣款（無薪）Sick Leave Deduction (Unpaid)"] == "0"
    assert rows[4]["病假年度累計日數 Sick Leave Days This Leave Year"] == "2"
    total = rows[-1]
    assert total["員工編號 Employee ID"] == "合計 Total"
    assert total["月薪 Monthly Salary"] == "619833"
    assert total["事假日數 Personal Leave Days"] == "2.5"
    assert total["病假日數（半薪）Sick Leave Days (Half Pay)"] == "2.5"
    assert total["病假扣款（半薪）Sick Leave Deduction (Half Pay)"] == "1261"
    assert total["病假日數（無薪）Sick Leave Days (Unpaid)"] == "0"
    assert total["扣項合計 Total Deductions"] == "4717"
    assert total["實發金額 Net Pay"] == "577516"


def test_main_runs_end_to_end(tmp_path):
    out = tmp_path / "r.csv"
    main(["--period", "2026-12", "--employees", str(EMPLOYEES_PATH),
          "--attendance", str(ATTENDANCE_PATH), "--leave-history", str(tmp_path / "none.csv"),
          "--config", str(CONFIG_PATH), "--data-dir", str(tmp_path), "--output-dir", str(tmp_path / "out"), "--balances", str(tmp_path / "balances.csv"), "--output", str(out)])
    with open(out, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert rows[-1]["實發金額 Net Pay"] == "577516"


def test_main_without_attendance_file_means_no_leave(tmp_path, monkeypatch):
    # No data/attendance_2027-01.csv in the working folder -> nobody has leave.
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "r.csv"
    main(["--period", "2027-01", "--employees", str(EMPLOYEES_PATH),
          "--config", str(CONFIG_PATH), "--data-dir", str(tmp_path), "--output-dir", str(tmp_path / "out"), "--balances", str(tmp_path / "balances.csv"), "--output", str(out)])
    with open(out, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert rows[-1]["扣項合計 Total Deductions"] == "0"
    # E011 left on 2026-12-15, so is not on the January payroll: 10 employees + total row
    assert len(rows) == 11
    assert "E011" not in [r["員工編號 Employee ID"] for r in rows]


def test_payroll_skips_employee_who_left_before_period(config):
    employees = [emp(30000, emp_id="A"), emp(36000, emp_id="B", term="2026-11-30")]
    lines = calculate_payroll(employees, "2026-12", config)
    assert [ln.employee.employee_id for ln in lines] == ["A"]


# ---------- bad data is rejected ----------

def write_employees(tmp_path, body):
    p = tmp_path / "emp.csv"
    p.write_text("employee_id,name,hire_date,monthly_salary,bank_account\n" + body, encoding="utf-8")
    return p


def write_employees_with_term(tmp_path, body):
    p = tmp_path / "emp.csv"
    p.write_text("employee_id,name,hire_date,termination_date,monthly_salary,bank_account\n" + body,
                 encoding="utf-8")
    return p


def test_hire_date_after_period_rejected(config):
    with pytest.raises(PayrollDataError, match="之後"):
        calculate_employee(emp(42000, hire="2027-01-05"), "2026-12", config)


@pytest.mark.parametrize("salary", ["-100", "0", "abc"])
def test_bad_salary_rejected(tmp_path, salary):
    p = write_employees(tmp_path, f"E1,甲,2020-01-01,{salary},000-TEST-1\n")
    with pytest.raises(PayrollDataError):
        load_employees(p)


def test_blank_field_rejected(tmp_path):
    p = write_employees(tmp_path, "E1,甲,2020-01-01,,000-TEST-1\n")
    with pytest.raises(PayrollDataError, match="空白"):
        load_employees(p)


def test_bad_date_rejected(tmp_path):
    p = write_employees(tmp_path, "E1,甲,2020/01/01,30000,000-TEST-1\n")
    with pytest.raises(PayrollDataError, match="到職日格式"):
        load_employees(p)


def test_duplicate_employee_id_rejected(tmp_path):
    p = write_employees(tmp_path, "E1,甲,2020-01-01,30000,000-TEST-1\nE1,乙,2020-01-01,30000,000-TEST-2\n")
    with pytest.raises(PayrollDataError, match="重複"):
        load_employees(p)


def test_bad_period_rejected(config):
    with pytest.raises(PayrollDataError, match="計薪月份"):
        calculate_employee(emp(30000), "2026/12", config)


def test_unsupported_pay_item_enabled_rejected(tmp_path, config):
    cfg = copy.deepcopy(config)
    # an earning with no program support and no input (not a payment instruction, allowance or overtime)
    cfg["pay_items"].append({"code": "SHIFT_PAY", "name_zh": "輪班津貼", "name_en": "Shift Pay",
                             "type": "earning", "enabled": True})
    p = tmp_path / "cfg.json"
    import json
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(PayrollDataError, match="SHIFT_PAY"):
        load_config(p)


# ---------- mid-month termination: salary / 30 * days from 1st to termination date ----------

def test_mid_month_termination_december(config):
    # Left 2026-12-15: 12-01 to 12-15 = 15 days; 36000 / 30 * 15 = 18000
    line = calculate_employee(emp(36000, term="2026-12-15"), "2026-12", config)
    assert line.paid_days == 15
    assert line.net_pay == Decimal("18000")


def test_termination_with_rounding(config):
    # Left 12-17: 17 days; 33333 / 30 * 17 = 18888.7 -> 18889
    line = calculate_employee(emp(33333, term="2026-12-17"), "2026-12", config)
    assert line.paid_days == 17
    assert line.net_pay == Decimal("18889")


def test_termination_on_first_day(config):
    # Left 12-01: 1 day; 30000 / 30 * 1 = 1000
    line = calculate_employee(emp(30000, term="2026-12-01"), "2026-12", config)
    assert line.paid_days == 1
    assert line.net_pay == Decimal("1000")


def test_termination_on_last_day_is_full_month(config):
    line = calculate_employee(emp(42000, term="2026-12-31"), "2026-12", config)
    assert line.paid_days is None
    assert line.net_pay == Decimal("42000")


def test_termination_on_30th_of_31_day_month(config):
    # 30 days; 42000 / 30 * 30 = 42000 (same as full month)
    line = calculate_employee(emp(42000, term="2026-12-30"), "2026-12", config)
    assert line.paid_days == 30
    assert line.net_pay == Decimal("42000")


def test_termination_in_later_month_is_full_month(config):
    line = calculate_employee(emp(42000, term="2027-03-10"), "2026-12", config)
    assert line.paid_days is None
    assert line.net_pay == Decimal("42000")


def test_termination_30_day_month(config):
    # 2026-11 (30 days), left 11-20: 20 days; 42000 / 30 * 20 = 28000
    line = calculate_employee(emp(42000, term="2026-11-20"), "2026-11", config)
    assert line.paid_days == 20
    assert line.net_pay == Decimal("28000")


# February termination (Q2: leaving on the last day of February = full month)

def test_february_termination_last_day_is_full_month(config):
    line = calculate_employee(emp(42000, term="2027-02-28"), "2027-02", config)
    assert line.paid_days is None
    assert line.net_pay == Decimal("42000")


def test_leap_february_termination_last_day_is_full_month(config):
    line = calculate_employee(emp(42000, term="2028-02-29"), "2028-02", config)
    assert line.paid_days is None
    assert line.net_pay == Decimal("42000")


def test_leap_february_termination_28th_is_28_days(config):
    # 2028-02 has 29 days; left 2-28: 28 days; 42000 / 30 * 28 = 39200
    line = calculate_employee(emp(42000, term="2028-02-28"), "2028-02", config)
    assert line.paid_days == 28
    assert line.net_pay == Decimal("39200")


def test_february_termination_mid_month(config):
    # Left 2027-02-14: 14 days; 42000 / 30 * 14 = 19600
    line = calculate_employee(emp(42000, term="2027-02-14"), "2027-02", config)
    assert line.paid_days == 14
    assert line.net_pay == Decimal("19600")


# ---------- hired and terminated in the same month ----------

def test_hire_and_termination_same_month(config):
    # 12-10 to 12-20 = 11 days; 42000 / 30 * 11 = 15400
    line = calculate_employee(emp(42000, hire="2026-12-10", term="2026-12-20"), "2026-12", config)
    assert line.paid_days == 11
    assert line.net_pay == Decimal("15400")


def test_hire_and_termination_same_day(config):
    line = calculate_employee(emp(30000, hire="2026-12-10", term="2026-12-10"), "2026-12", config)
    assert line.paid_days == 1
    assert line.net_pay == Decimal("1000")


def test_hire_mid_month_terminate_last_day(config):
    # Same as an ordinary mid-month hire: 12-16 to 12-31 = 16 days = 22400
    line = calculate_employee(emp(42000, hire="2026-12-16", term="2026-12-31"), "2026-12", config)
    assert line.paid_days == 16
    assert line.net_pay == Decimal("22400")


def test_february_hire_3rd_terminate_last_day(config):
    # Treated as 30 days: 30 - 3 + 1 = 28 days; 42000 / 30 * 28 = 39200
    line = calculate_employee(emp(42000, hire="2027-02-03", term="2027-02-28"), "2027-02", config)
    assert line.paid_days == 28
    assert line.net_pay == Decimal("39200")


def test_february_hire_3rd_terminate_27th(config):
    # 27 - 3 + 1 = 25 days; 42000 / 30 * 25 = 35000
    line = calculate_employee(emp(42000, hire="2027-02-03", term="2027-02-27"), "2027-02", config)
    assert line.paid_days == 25
    assert line.net_pay == Decimal("35000")


# ---------- bad data: termination date ----------

def test_termination_before_period_rejected(config):
    with pytest.raises(PayrollDataError, match="之前"):
        calculate_employee(emp(42000, term="2026-11-30"), "2026-12", config)


def test_termination_before_hire_rejected(tmp_path):
    p = write_employees_with_term(tmp_path, "E1,甲,2020-01-10,2020-01-05,30000,000-TEST-1\n")
    with pytest.raises(PayrollDataError, match="早過到職日"):
        load_employees(p)


def test_bad_termination_date_rejected(tmp_path):
    p = write_employees_with_term(tmp_path, "E1,甲,2020-01-01,2026/12/15,30000,000-TEST-1\n")
    with pytest.raises(PayrollDataError, match="離職日格式"):
        load_employees(p)


def test_termination_date_loaded_from_file(tmp_path):
    p = write_employees_with_term(
        tmp_path, "E1,甲,2020-01-01,2026-12-15,30000,000-TEST-1\nE2,乙,2020-01-01,,30000,000-TEST-2\n")
    e1, e2 = load_employees(p)
    assert e1.termination_date == date(2026, 12, 15)
    assert e2.termination_date is None


def test_old_employee_file_without_termination_column_still_works(tmp_path):
    p = write_employees(tmp_path, "E1,甲,2020-01-01,30000,000-TEST-1\n")
    assert load_employees(p)[0].termination_date is None


# ---------- employee not joined yet ----------

def test_employee_hired_after_period_is_not_paid(config):
    # E010-style new hire already in the master file: not on the November payroll.
    employees = [emp(30000, emp_id="A"), emp(42000, emp_id="NEW", hire="2026-12-16")]
    lines = calculate_payroll(employees, "2026-11", config)
    assert [ln.employee.employee_id for ln in lines] == ["A"]


def test_employee_hired_after_period_with_payment_rejected(config):
    from payroll.payments import Payment
    employees = [emp(42000, emp_id="NEW", hire="2026-12-16")]
    with pytest.raises(PayrollDataError, match="到職日 2026-12-16 在計薪月份 2026-11 之後"):
        calculate_payroll(employees, "2026-11", config,
                          payments={"NEW": [Payment("NEW", "BONUS", Decimal("1000"))]})
