"""Tests for payment instructions, employees who left, negative net pay and
outstanding balances. Expected values are worked out by hand."""

import copy
import csv
import json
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
    write_register,
)
from payroll.payments import Payment, balances_before, load_balances, load_payments

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ZERO_PREMIUM_CONFIG  # insurance rates 0: see tests/helpers.py
EMPLOYEES_PATH = ROOT / "data" / "employees.csv"
JAN_PAYMENTS_PATH = ROOT / "data" / "payments_2027-01.csv"


@pytest.fixture
def config():
    return load_config(CONFIG_PATH)


def emp(salary, hire="2020-01-01", emp_id="T001", term=None):
    return Employee(emp_id, "測試員工", date.fromisoformat(hire), Decimal(str(salary)), "000-TEST-9999999",
                    date.fromisoformat(term) if term else None)


def pay(code, amount, emp_id="T001"):
    return Payment(emp_id, code, Decimal(str(amount)))


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def run(tmp_path, period, payments_body=None, extra=()):
    """Run the program with the demo employees and files kept in tmp_path."""
    args = ["--period", period, "--employees", str(EMPLOYEES_PATH), "--config", str(CONFIG_PATH),
            "--leave-history", str(tmp_path / "leave_history.csv"),
            "--balances", str(tmp_path / "balances.csv"),
            "--attendance", str(tmp_path / "no_attendance.csv"),
            "--data-dir", str(tmp_path), "--output-dir", str(tmp_path / "out")]
    (tmp_path / "no_attendance.csv").write_text("employee_id,leave_date,leave_type,days,note\n", encoding="utf-8")
    if payments_body is not None:
        p = tmp_path / f"payments_{period}.csv"
        p.write_text("employee_id,pay_item,amount,note,relates_to\n" + payments_body, encoding="utf-8")
        args += ["--payments", str(p)]
    main(args + list(extra))
    out = tmp_path / "out"
    register = read_csv(out / f"payroll_register_{period}.csv")
    return {
        "register": {r["員工編號 Employee ID"]: r for r in register},
        "out_dir": out,
        "balances": {r["員工編號 Employee ID"]: r for r in read_csv(out / f"outstanding_balances_{period}.csv")},
    }


# ---------- employee who left: payment instruction -> paid, else left out ----------

def test_e011_left_in_december_january_bonus_is_paid(tmp_path):
    # E011 left 2026-12-15. January: bonus 20000 -> paid, no salary, marked 離職後付款.
    result = run(tmp_path, "2027-01", "E011,BONUS,20000,年終獎金\n")
    e011 = result["register"]["E011"]
    assert e011["計薪天數 Paid Days"] == "0"
    assert e011["本薪 Base Salary"] == "0"
    assert e011["獎金 Bonus"] == "20000"
    assert e011["應發合計 Gross Pay"] == "20000"
    assert e011["實發金額 Net Pay"] == "20000"
    assert e011["備註 Remarks"] == "離職後付款"
    # Total: E001-E010 full month 583833 + E011 bonus 20000 = 603833
    assert result["register"]["合計 Total"]["實發金額 Net Pay"] == "603833"


def test_demo_january_payment_file(tmp_path, config):
    ids = {f"E{n:03d}" for n in range(1, 12)}
    payments = load_payments(JAN_PAYMENTS_PATH, ids, config)
    assert payments["E011"][0].amount == Decimal("20000")


def test_e011_without_payment_is_left_out_with_no_report(tmp_path):
    result = run(tmp_path, "2027-01", "")
    assert "E011" not in result["register"]
    # No skipped-employees report any more (PR #2 review)
    assert not list(result["out_dir"].glob("skipped_employees_*"))


def test_former_employees_without_payment_are_left_out(config):
    employees = [emp(30000, emp_id="A"),
                 emp(30000, emp_id="B", term="2026-11-30"),
                 emp(30000, emp_id="C", term="2020-05-31"),
                 emp(30000, emp_id="D", term="2026-10-31")]
    payments = {"D": [pay("BONUS", 1000, "D")]}
    lines = calculate_payroll(employees, "2026-12", config, payments=payments)
    assert [ln.employee.employee_id for ln in lines] == ["A", "D"]
    assert lines[1].remarks == ("離職後付款",)


def test_left_in_same_month_is_not_post_termination(config):
    # Left 12-15 and paid in December: normal prorated pay, no 離職後付款 remark.
    line = calculate_employee(emp(36000, term="2026-12-15"), "2026-12", config, payments=[pay("BONUS", 1000)])
    assert line.base_salary == Decimal("18000")
    assert line.gross_pay == Decimal("19000")
    assert line.remarks == ()


def test_post_termination_several_payments_including_negative(config):
    # 20000 bonus + (-500) back pay correction = 19500
    line = calculate_employee(emp(36000, term="2026-12-15"), "2027-01", config,
                              payments=[pay("BONUS", 20000), pay("BACK_PAY", -500)])
    assert line.paid_days == 0
    assert line.base_salary == Decimal("0")
    assert line.payment_amounts == {"BONUS": Decimal("20000"), "BACK_PAY": Decimal("-500")}
    assert line.net_pay == Decimal("19500")
    assert line.post_termination


def test_left_employee_without_payment_rejected_when_calculated_alone(config):
    with pytest.raises(PayrollDataError, match="冇付款指令"):
        calculate_employee(emp(36000, term="2026-12-15"), "2027-01", config)


def test_left_employee_with_leave_rejected(config):
    employees = [emp(36000, emp_id="B", term="2026-11-30")]
    from payroll.leave import LeaveRecord
    leave = LeaveRecord("B", date(2026, 12, 3), "sick", Decimal(1), "2026-12")
    with pytest.raises(PayrollDataError, match="請假紀錄"):
        calculate_payroll(employees, "2026-12", config, {"B": [leave]}, payments={"B": [pay("BONUS", 1, "B")]})


# ---------- payment instructions for employees still working ----------

def test_bonus_added_to_gross(config):
    line = calculate_employee(emp(42000), "2026-12", config, payments=[pay("BONUS", 5000)])
    assert line.gross_pay == Decimal("47000")
    assert line.net_pay == Decimal("47000")


def test_negative_back_pay_reduces_gross(config):
    line = calculate_employee(emp(42000), "2026-12", config, payments=[pay("BACK_PAY", -2000)])
    assert line.gross_pay == Decimal("40000")
    assert line.net_pay == Decimal("40000")


def test_two_rows_same_item_are_added(config):
    line = calculate_employee(emp(42000), "2026-12", config, payments=[pay("BONUS", 1000), pay("BONUS", 2500)])
    assert line.payment_amounts["BONUS"] == Decimal("3500")
    assert line.net_pay == Decimal("45500")


def test_register_has_a_column_per_payment_item(tmp_path, config):
    lines = [calculate_employee(emp(42000), "2026-12", config, payments=[pay("BONUS", 5000)])]
    out = tmp_path / "r.csv"
    write_register(lines, out, config)
    rows = read_csv(out)
    assert rows[0]["獎金 Bonus"] == "5000"
    assert rows[0]["補發 Back Pay"] == "0"
    assert rows[0]["扣回待扣餘額 Recovery of Outstanding Balance"] == "0"
    assert rows[-1]["獎金 Bonus"] == "5000"  # total row


# ---------- negative net pay -> shown, and stored as an outstanding balance on close ----------

def test_zero_net_pay_is_allowed(config):
    line = calculate_employee(emp(42000), "2026-12", config, payments=[pay("BACK_PAY", -42000)])
    assert line.net_pay == Decimal("0")
    assert line.remarks == ()


def test_negative_net_pay_is_shown_with_remark(config):
    # Hired 12-29: base 30000 / 30 * 3 = 3000; back pay correction -5000 -> net -2000
    line = calculate_employee(emp(30000, hire="2026-12-29"), "2026-12", config, payments=[pay("BACK_PAY", -5000)])
    assert line.net_pay == Decimal("-2000")
    assert line.remarks == ("負數實發，記入待扣餘額",)


def test_negative_net_recorded_on_close_not_recovered_automatically(tmp_path):
    # January: E011 (left) is asked to return 3000 overpaid -> net -3000
    jan = run(tmp_path, "2027-01", "E011,BACK_PAY,-3000,多發 12 月薪資 員工同意 人手核對,2026-12\n", extra=["--close"])
    assert jan["register"]["E011"]["實發金額 Net Pay"] == "-3000"
    assert jan["register"]["E011"]["備註 Remarks"] == \
        "離職後付款；負數實發，記入待扣餘額；扣回已發工資（員工同意） 2026-12 BACK_PAY -3000"
    assert jan["balances"]["E011"]["期末待扣餘額 Closing Balance"] == "3000"
    saved = load_balances(tmp_path / "balances.csv")
    assert [(b.employee_id, b.period, b.amount) for b in saved] == [("E011", "2027-01", Decimal("3000"))]

    # February: a bonus of 5000, no recovery instruction -> paid in full, balance stays 3000
    feb = run(tmp_path, "2027-02", "E011,BONUS,5000,補發獎金\n")
    assert feb["register"]["E011"]["實發金額 Net Pay"] == "5000"
    assert feb["register"]["E011"]["扣回待扣餘額 Recovery of Outstanding Balance"] == "0"
    assert feb["balances"]["E011"]["期初待扣餘額 Opening Balance"] == "3000"
    assert feb["balances"]["E011"]["期末待扣餘額 Closing Balance"] == "3000"


def test_client_asks_to_offset_balance_against_later_bonus(tmp_path):
    run(tmp_path, "2027-01", "E011,BACK_PAY,-3000,員工同意 人手核對,2026-12\n", extra=["--close"])
    # March: bonus 20000, recover the 3000 -> net 17000, balance 0 after close
    mar = run(tmp_path, "2027-03", "E011,BONUS,20000,\nE011,OFFSET_BALANCE,-3000,與獎金互抵\n", extra=["--close"])
    e011 = mar["register"]["E011"]
    assert e011["獎金 Bonus"] == "20000"
    assert e011["扣回待扣餘額 Recovery of Outstanding Balance"] == "3000"
    assert e011["扣項合計 Total Deductions"] == "3000"
    assert e011["實發金額 Net Pay"] == "17000"
    assert e011["備註 Remarks"] == "離職後付款；扣回待扣餘額"
    assert mar["balances"]["E011"]["本月扣回 Recovered This Period"] == "3000"
    assert mar["balances"]["E011"]["期末待扣餘額 Closing Balance"] == "0"
    saved = load_balances(tmp_path / "balances.csv")
    assert sum(b.amount for b in saved if b.employee_id == "E011") == 0


def test_partial_offset(config):
    line = calculate_employee(emp(42000), "2026-12", config,
                              payments=[pay("OFFSET_BALANCE", -1000)], balance_before=Decimal("3000"))
    assert line.balance_recovered == Decimal("1000")
    assert line.net_pay == Decimal("41000")


def test_offset_more_than_balance_rejected(config):
    with pytest.raises(PayrollDataError, match="多過現有待扣餘額"):
        calculate_employee(emp(42000), "2026-12", config,
                           payments=[pay("OFFSET_BALANCE", -4000)], balance_before=Decimal("3000"))


def test_offset_with_no_balance_rejected(config):
    with pytest.raises(PayrollDataError, match="多過現有待扣餘額"):
        calculate_employee(emp(42000), "2026-12", config, payments=[pay("OFFSET_BALANCE", -100)])


def test_offset_making_net_negative_rejected(config):
    # Left employee: bonus 1000, recover 2000 of a 3000 balance -> net -1000: not allowed
    with pytest.raises(PayrollDataError, match="實發變成負數"):
        calculate_employee(emp(36000, term="2026-12-15"), "2027-01", config,
                           payments=[pay("BONUS", 1000), pay("OFFSET_BALANCE", -2000)],
                           balance_before=Decimal("3000"))


def test_closing_twice_does_not_duplicate_balance(tmp_path):
    run(tmp_path, "2027-01", "E011,BACK_PAY,-3000,員工同意 人手核對,2026-12\n", extra=["--close"])
    run(tmp_path, "2027-01", "E011,BACK_PAY,-3000,員工同意 人手核對,2026-12\n", extra=["--close"])
    saved = load_balances(tmp_path / "balances.csv")
    assert sum(b.amount for b in saved) == Decimal("3000")


def test_balance_before_uses_earlier_periods_only(tmp_path):
    p = tmp_path / "b.csv"
    p.write_text("employee_id,period,amount,note\nE1,2027-01,3000,\nE1,2027-03,-3000,\n", encoding="utf-8")
    entries = load_balances(p)
    assert balances_before(entries, "2027-01") == {}
    assert balances_before(entries, "2027-02") == {"E1": Decimal("3000")}
    assert balances_before(entries, "2027-04") == {"E1": Decimal("0")}


# ---------- payment instruction sheet: bad data ----------

def write_payments(tmp_path, body):
    p = tmp_path / "pay.csv"
    p.write_text("employee_id,pay_item,amount,note,relates_to\n" + body, encoding="utf-8")
    return p


@pytest.mark.parametrize("row, message", [
    ("X999,BONUS,100,", "不在員工主檔"),
    (",BONUS,100,", "員工編號空白"),
    ("T001,BASE,100,", "不可用於付款指令"),
    ("T001,OVERTIME,100,", "不可用於付款指令"),
    ("T001,BONUS,0,", "不可以是 0"),
    ("T001,BONUS,abc,", "不是數字"),
    ("T001,BONUS,100.5,", "小數位"),
    ("T001,OFFSET_BALANCE,100,", "必須是負數"),
])
def test_bad_payment_rows_rejected(tmp_path, config, row, message):
    with pytest.raises(PayrollDataError, match=message):
        load_payments(write_payments(tmp_path, row + "\n"), {"T001"}, config)


# Duplicate check (PR #2 review): same employee + pay item + amount more than once
# stops the run, unless every such row has its own note.

def test_exact_duplicate_payment_rejected_with_line_numbers(tmp_path, config):
    p = write_payments(tmp_path, "T001,BACK_PAY,1500,補發\nT001,BONUS,800,\nT001,BACK_PAY,1500,補發\n")
    with pytest.raises(PayrollDataError, match="第 2、4 行") as err:
        load_payments(p, {"T001"}, config)
    assert "T001 BACK_PAY 1500" in str(err.value)


def test_duplicate_with_blank_notes_rejected(tmp_path, config):
    p = write_payments(tmp_path, "T001,BONUS,1000,\nT001,BONUS,1000,\n")
    with pytest.raises(PayrollDataError, match="重複"):
        load_payments(p, {"T001"}, config)


def test_duplicate_with_one_blank_note_rejected(tmp_path, config):
    p = write_payments(tmp_path, "T001,BONUS,1000,12 月獎金\nT001,BONUS,1000,\n")
    with pytest.raises(PayrollDataError, match="重複"):
        load_payments(p, {"T001"}, config)


def test_duplicate_with_different_notes_is_paid(tmp_path, config):
    p = write_payments(tmp_path, "T001,BACK_PAY,1500,12 月補發\nT001,BACK_PAY,1500,11 月補發\n")
    payments = load_payments(p, {"T001"}, config)
    assert len(payments["T001"]) == 2
    line = calculate_employee(emp(42000), "2026-12", config, payments=payments["T001"])
    assert line.payment_amounts["BACK_PAY"] == Decimal("3000")
    assert line.net_pay == Decimal("45000")


def test_three_rows_two_notes_the_same_rejected(tmp_path, config):
    p = write_payments(tmp_path, "T001,BONUS,500,A\nT001,BONUS,500,B\nT001,BONUS,500,A\n")
    with pytest.raises(PayrollDataError, match="第 2、3、4 行"):
        load_payments(p, {"T001"}, config)


def test_same_amount_for_different_employees_or_items_is_fine(tmp_path, config):
    p = write_payments(tmp_path, "T001,BONUS,1000,\nT002,BONUS,1000,\nT001,BACK_PAY,1000,\n")
    payments = load_payments(p, {"T001", "T002"}, config)
    assert len(payments["T001"]) == 2


def test_disabled_payment_item_rejected(tmp_path, config):
    cfg = copy.deepcopy(config)
    for item in cfg["pay_items"]:
        if item["code"] == "BONUS":
            item["enabled"] = False
    with pytest.raises(PayrollDataError, match="未啟用"):
        load_payments(write_payments(tmp_path, "T001,BONUS,100,\n"), {"T001"}, cfg)


def test_payment_missing_column_rejected(tmp_path, config):
    p = tmp_path / "pay.csv"
    p.write_text("employee_id,amount\nT001,100\n", encoding="utf-8")
    with pytest.raises(PayrollDataError, match="pay_item"):
        load_payments(p, {"T001"}, config)


# ---------- config ----------

def write_config(tmp_path, cfg):
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return p


def test_missing_outstanding_balance_config_rejected(tmp_path, config):
    cfg = copy.deepcopy(config)
    del cfg["outstanding_balance"]
    with pytest.raises(PayrollDataError, match="offset_pay_item"):
        load_config(write_config(tmp_path, cfg))


def test_offset_item_must_be_deduction(tmp_path, config):
    cfg = copy.deepcopy(config)
    cfg["outstanding_balance"]["offset_pay_item"] = "BONUS"
    with pytest.raises(PayrollDataError, match="deduction"):
        load_config(write_config(tmp_path, cfg))
