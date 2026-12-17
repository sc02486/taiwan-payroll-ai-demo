"""薪資所得扣繳 with the official 115年 (2026) figures.

Expected amounts follow the test-designer's hand-worked plan for roadmap item 4
(withholding part). The withholding table was checked cell by cell against the
table's own formula when it was entered (band lower bound, annual tax / 12,
rounded down to 10, 2,000 or less -> 0).
"""

import csv
import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payroll.calculate import Employee, PayrollDataError, calculate_employee, load_config, main, parse_employee
from payroll.leave import LeaveRecord
from payroll.payments import Payment
from payroll.withholding import TaxProfile, compute_withholding, pay_date, payment_deadline, table_tax

ROOT = Path(__file__).resolve().parent.parent
from helpers import REAL_CONFIG_COPY  # noqa: E402
CONFIG_PATH = REAL_CONFIG_COPY  # real config without version history: see tests/helpers.py
DATA = ROOT / "data"
TAX = "所得稅 Income Tax Withheld"
NET = "實發金額 Net Pay"
D = Decimal


@pytest.fixture(scope="module")
def config():
    return load_config(CONFIG_PATH)


@pytest.fixture(scope="module")
def rules(config):
    return config["withholding"]["_statutory"]["years"]["2026"]


FLAT = TaxProfile()
NON_RES = TaxProfile("non_resident")


def table(n):
    return TaxProfile("resident", "table", n)


def tax(config, profile, monthly, non_monthly=0, period="2026-12"):
    return compute_withholding(profile, period, D(monthly), D(non_monthly), config).total


# ---------- A. resident, flat 5% ----------

@pytest.mark.parametrize("monthly,expected", [
    (40000, 0),  # exactly 2,000: not withheld
    (40019, 0),  # 2,000.95 -> 2,000: not withheld
    (40020, 2001),
    (40039, 2001),  # rounded down, not half up
    (52000, 2600), (88000, 4400), (120000, 6000),
    (22400, 0), (18000, 0),
])
def test_flat(config, monthly, expected):
    assert tax(config, FLAT, monthly) == expected


# ---------- B. resident, table ----------

@pytest.mark.parametrize("monthly,n,expected", [
    (80000, 0, 0), (80001, 0, 0),
    (90500, 0, 0),  # 2,000.05 -> 2,000 after rounding to 10: not withheld
    (90600, 0, 2020), (90501, 0, 2020), (90600, 1, 0),
    (99200, 0, 2450), (99200, 1, 2020), (99200, 3, 0),
    (120000, 0, 4780), (120000, 1, 3770), (120000, 3, 2210), (120001, 0, 4840),
    (500000, 0, 100700),
    (250000, 11, 9270),
    # above the table / more than 11 people: formula with the actual pay, rounded down to the yuan
    (500001, 0, 100908), (600000, 0, 140908), (250000, 12, 8321), (120000, 12, 0),
])
def test_table(config, monthly, n, expected):
    assert tax(config, table(n), monthly) == expected


def test_table_pay_with_cents_uses_its_whole_yuan_band(config, rules):
    assert table_tax(D("90500.5"), 0, rules, config) == 0  # band 90,001 - 90,500
    assert table_tax(D("90501.4"), 0, rules, config) == 2020


# ---------- D. non-monthly pay ----------

@pytest.mark.parametrize("profile,monthly,non_monthly,expected", [
    (FLAT, 0, 90500, 0),
    (FLAT, 0, 90501, 4525),
    (FLAT, 0, 100000, 5000),  # bonus 60,000 + back pay 40,000: one payment
    (FLAT, 0, 90000, 0),  # bonus 100,000 - leave correction 10,000
    (FLAT, 0, 93000, 4650),
    (FLAT, 52000, -3000, 2600),  # negative non-monthly total: 0, monthly unaffected
    (FLAT, 52000, 1400, 2600),
    (FLAT, 52000, 100000, 7600),
    (table(0), 120000, 200000, 14780),
    (FLAT, 40000, 90501, 4525),
])
def test_non_monthly(config, profile, monthly, non_monthly, expected):
    assert tax(config, profile, monthly, non_monthly) == expected


# ---------- F. non-residents ----------

@pytest.mark.parametrize("monthly,non_monthly,expected", [
    (44250, 0, 2655),  # 6%
    (44251, 0, 7965),  # 18%: 7,965.18 -> 7,965
    (30000, 0, 1800),  # no 2,000 exemption
    (40000, 5000, 8100),  # bonus pushes the month over 44,250
    (0, 90500, 16290),  # no 90,501 threshold
    (43500, 0, 2610),
    (46000, -2000, 2640),
    (0, -3000, 0),
])
def test_non_resident(config, monthly, non_monthly, expected):
    assert tax(config, NON_RES, monthly, non_monthly) == expected


def test_non_resident_ignores_method_and_dependants(config):
    assert tax(config, TaxProfile("non_resident", "table", 3), 44250) == 2655


# ---------- pay items, leave, voluntary pension (through the payroll calculation) ----------

def emp(salary, vol="0", profile=FLAT, hire="2020-01-01", term=None):
    return Employee("T", "測試", date.fromisoformat(hire), D(salary), "x",
                    date.fromisoformat(term) if term else None, D(vol) / 100, profile)


def line_tax(config, e, period="2026-12", leaves=None, payments=None, balance=D(0)):
    ln = calculate_employee(e, period, config, leaves=leaves, payments=payments, balance_before=balance)
    return ln.withholding


def pays(*items):
    return [Payment("T", code, D(amount)) for code, amount in items]


def test_payment_items_by_category(config):
    w = line_tax(config, emp(52000), payments=pays(("BONUS", 60000), ("BACK_PAY", 40000)))
    assert (w.monthly_pay, w.monthly_tax, w.non_monthly_pay, w.non_monthly_tax) == (52000, 2600, 100000, 5000)


def test_offset_balance_is_not_taxable(config):
    w = line_tax(config, emp(52000), payments=pays(("OFFSET_BALANCE", -5000)), balance=D(5000))
    assert (w.monthly_pay, w.total) == (52000, 2600)


def test_personal_leave_reduces_monthly_pay(config):
    # 1 day personal leave: 42,000 / 30 = 1,400 -> 40,600 x 5% = 2,030
    leave = [LeaveRecord("T", date(2026, 12, 8), "personal", D(1))]
    w = line_tax(config, emp(42000), leaves=leave)
    assert (w.monthly_pay, w.total) == (40600, 2030)


def test_voluntary_pension_drops_below_exemption(config):
    # 6% of the 42,000 pension grade = 2,520: 42,000 - 2,520 = 39,480 x 5% = 1,974 -> not withheld
    w = line_tax(config, emp(42000, vol="6"))
    assert (w.monthly_pay, w.total) == (39480, 0)


def test_employee_insurance_is_not_deducted(config):
    assert line_tax(config, emp(52000)).monthly_pay == 52000


def test_leave_moves_table_band_down(config):
    assert line_tax(config, emp(93000, profile=table(0))).total == 2120
    leave = [LeaveRecord("T", date(2026, 12, 8), "personal", D(1))]  # 3,100
    w = line_tax(config, emp(93000, profile=table(0)), leaves=leave)
    assert (w.monthly_pay, w.total) == (89900, 0)


def test_mid_month_termination_taxed_on_prorated_pay(config):
    w = line_tax(config, emp(36000, term="2026-12-15"))
    assert (w.monthly_pay, w.total) == (18000, 0)


@pytest.mark.parametrize("profile,bonus,expected", [(FLAT, 100000, 5000), (FLAT, 50000, 0), (NON_RES, 50000, 9000)])
def test_post_termination_bonus(config, profile, bonus, expected):
    w = line_tax(config, emp(52000, profile=profile, term="2026-10-31"), payments=pays(("BONUS", bonus)))
    assert (w.monthly_pay, w.total) == (0, expected)


# ---------- H. pay date ----------

def with_pay_date(config, month, day):
    cfg = json.loads(json.dumps({k: v for k, v in config.items() if k != "withholding"}))
    cfg["withholding"] = dict(config["withholding"], pay_date={"month": month, "day": day})
    return cfg


@pytest.mark.parametrize("period,month,day,paid,deadline,non_res_deadline", [
    ("2026-12", "same", "last", date(2026, 12, 31), date(2027, 1, 10), date(2027, 1, 9)),
    ("2026-02", "same", "last", date(2026, 2, 28), date(2026, 3, 10), date(2026, 3, 9)),
    ("2026-11", "next", 5, date(2026, 12, 5), date(2027, 1, 10), date(2026, 12, 14)),
    ("2026-11", "next", "last", date(2026, 12, 31), date(2027, 1, 10), date(2027, 1, 9)),
])
def test_pay_date(config, period, month, day, paid, deadline, non_res_deadline):
    # residents: the 10th of the next month; non-residents: within 10 days, the pay date is day 1 (所得稅法 §92)
    cfg = with_pay_date(config, month, day)
    assert pay_date(period, cfg) == paid
    assert payment_deadline(paid, "resident", cfg) == deadline
    assert payment_deadline(paid, "non_resident", cfg) == non_res_deadline


def test_pay_date_in_2027_stops_without_116_table(config):
    cfg = with_pay_date(config, "next", 5)
    with pytest.raises(PayrollDataError, match="116 年度"):
        compute_withholding(FLAT, "2026-12", D(52000), D(0), cfg)


# ---------- I. bad master and config data ----------

def row(**kw):
    base = {"employee_id": "T", "name": "測試", "hire_date": "2020-01-01", "monthly_salary": "50000",
            "bank_account": "x"}
    return dict(base, **kw)


@pytest.mark.parametrize("fields,message", [
    ({"tax_residency": "foreign"}, "tax_residency 'foreign' 不明"),
    ({"withholding_method": "monthly"}, "withholding_method 'monthly' 不明"),
    ({"withholding_method": "table"}, "要填配偶及受扶養親屬人數"),
    ({"withholding_method": "table", "tax_dependants": "-1"}, "0 或以上整數"),
    ({"withholding_method": "table", "tax_dependants": "1.5"}, "0 或以上整數"),
    ({"withholding_method": "table", "tax_dependants": "abc"}, "0 或以上整數"),
])
def test_bad_master_values(fields, message):
    with pytest.raises(PayrollDataError, match=message):
        parse_employee(row(**fields), 2)


def test_master_values_ignore_case_and_spaces():
    e = parse_employee(row(tax_residency=" Resident ", withholding_method="Table", tax_dependants=" 0 "), 2)
    assert e.tax == TaxProfile("resident", "table", 0)


def test_flat_with_dependants_is_allowed():
    assert parse_employee(row(tax_dependants="2"), 2).tax == TaxProfile("resident", "flat", 2)


def edited_config(tmp_path, change):
    folder = tmp_path / "cfg"
    shutil.copytree(CONFIG_PATH.parent / "calendars", folder / "calendars")
    shutil.copytree(CONFIG_PATH.parent / "statutory", folder / "statutory")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    change(cfg)
    (folder / "client_demo.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return folder / "client_demo.json"


@pytest.mark.parametrize("change,message", [
    (lambda c: c["pay_item_classification"]["items"]["BACK_PAY"].pop("withholding"), "BACK_PAY（未填：扣繳（應稅／非應稅））"),
    (lambda c: c["pay_item_classification"]["items"]["BONUS"].update(withholding="SALARY"), "扣繳類別 SALARY 不明"),
    (lambda c: c["withholding"]["pay_date"].update(day=29), "pay_date.day"),
    (lambda c: c["withholding"]["pay_date"].update(day=0), "pay_date.day"),
    (lambda c: c["withholding"]["pay_date"].update(day="first"), "pay_date.day"),
    (lambda c: c["withholding"]["pay_date"].update(month="previous"), "pay_date.month"),
    (lambda c: c["withholding"].pop("pay_date"), "pay_date 未填"),
    (lambda c: c.pop("withholding"), "withholding"),
])
def test_config_errors(tmp_path, change, message):
    with pytest.raises(PayrollDataError, match=message):
        load_config(edited_config(tmp_path, change))


# ---------- J. register and report (demo data) ----------

def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def run(tmp_path, employees=None, close=False):
    data = tmp_path / "data"
    data.mkdir()
    if employees is None:
        shutil.copy(DATA / "employees.csv", data / "employees.csv")
        shutil.copy(DATA / "attendance_2026-12.csv", data)  # E002's leave: 43,500 for tax
    else:
        (data / "employees.csv").write_text(employees, encoding="utf-8")
    out = tmp_path / "out"
    main(["--period", "2026-12", "--config", str(CONFIG_PATH), "--data-dir", str(data), "--output-dir", str(out)]
         + (["--close"] if close else []))
    register = {r["員工編號 Employee ID"]: r for r in read_csv(out / "payroll_register_2026-12.csv")}
    report = {r["員工編號 Employee ID"]: r for r in read_csv(out / "withholding_2026-12.csv")}
    return register, report


def test_demo_register_and_report(tmp_path):
    register, report = run(tmp_path)
    expected = {"E001": "2600", "E002": "2175", "E003": "4400", "E004": "0", "E005": "0", "E006": "6000",
                "E007": "3050", "E008": "0", "E009": "3725", "E010": "0", "E011": "0"}
    assert {k: register[k][TAX] for k in expected} == expected
    assert register["合計 Total"][TAX] == "21950"
    # 567,058 before tax - 21,950 tax - 9,283 employee health insurance
    assert register["合計 Total"][NET] == "535825"
    r = report["E001"]
    assert (r["按月薪資 Monthly Pay"], r["扣繳合計 Total Tax"], r["發薪日 Pay Date"], r["繳稅期限 Payment Deadline"]) == \
        ("52000", "2600", "2026-12-31", "2027-01-10")
    assert report["合計 Total"]["扣繳合計 Total Tax"] == "21950"


def test_report_for_table_and_non_resident(tmp_path):
    header = ("employee_id,name,hire_date,termination_date,monthly_salary,bank_account,"
              "tax_residency,withholding_method,tax_dependants\n")
    register, report = run(tmp_path, header + "T001,查表,2020-01-01,,120000,x,,table,1\n"
                                              "T002,外籍,2026-11-01,,44000,y,non_resident,,\n")
    assert register["T001"][TAX] == "3770"
    assert register["T002"][TAX] == "2640"  # 44,000 x 6%
    assert (report["T001"]["扣繳方式 Method"], report["T001"]["配偶及受扶養人數 Dependants"]) == ("查表", "1")
    assert (report["T002"]["居住身份 Residency"], report["T002"]["扣繳方式 Method"]) == ("非居住者", "6%／18%")


def test_snapshot_keeps_withholding(tmp_path):
    run(tmp_path, close=True)
    snap = {r["employee_id"]: r for r in read_csv(tmp_path / "data" / "snapshots" / "payroll_2026-12.csv")}
    assert (snap["E001"]["tax_pay_date"], snap["E001"]["tax_monthly_pay"], snap["E001"]["tax_withheld"]) == \
        ("2026-12-31", "52000", "2600")


# ---------- review fixes: prior adjustments through the payroll calculation ----------

def prior(adjustment):
    """A leave correction of November: + pays back, - recovers."""
    from payroll.adjustments import PriorAdjustment
    before, after = (D(adjustment), D(0)) if adjustment > 0 else (D(0), -D(adjustment))
    return PriorAdjustment("T", "2026-11", "2026-12", "PERSONAL_LEAVE", before, after)


def test_prior_leave_adjustment_is_non_monthly(config):
    ln = calculate_employee(emp(52000), "2026-12", config, prior_adjustments=[prior(93000)])
    w = ln.withholding
    assert (w.monthly_tax, w.non_monthly_pay, w.non_monthly_tax) == (2600, 93000, 4650)


def test_negative_leave_correction_does_not_offset_bonus(config):
    # bonus 100,000 + leave pay recovered 10,000: the bonus is still taxed on its own (client decision)
    ln = calculate_employee(emp(52000), "2026-12", config, payments=pays(("BONUS", 100000)),
                            prior_adjustments=[prior(-10000)])
    assert (ln.withholding.non_monthly_pay, ln.withholding.non_monthly_tax) == (100000, 5000)


def test_negative_leave_correction_does_not_lower_non_resident_rate(config):
    ln = calculate_employee(emp(46000, profile=NON_RES), "2026-12", config, prior_adjustments=[prior(-2000)])
    assert ln.withholding.total == 8280  # 46,000 x 18%


def test_negative_net_still_withholds_with_remark(config):
    ln = calculate_employee(emp(52000), "2026-12", config, prior_adjustments=[prior(-60000)])
    assert ln.withholding.total == 2600 and ln.net_pay < 0
    assert any("實發負數仍照扣所得稅" in r and "2600" in r for r in ln.remarks)


def premium(item, difference):
    from payroll.insurance import PremiumAdjustment
    return PremiumAdjustment("T", "2026-11", "2026-12", item, D(0), D(difference))


def test_voluntary_pension_top_up_of_earlier_month_not_taxed(config):
    # 60,000 at 6%: December 3,648; November top-up 1,824 deducted this month too.
    # 60,000 - 3,648 - 1,824 = 54,528 x 5% = 2,726.4 -> 2,726
    ln = calculate_employee(emp(60000, vol="6"), "2026-12", config,
                            premium_adjustments=[premium("ee_pension", 1824), premium("ee_labor", 300)])
    assert (ln.withholding.monthly_pay, ln.withholding.total) == (54528, 2726)


def test_voluntary_pension_refund_of_earlier_month_is_taxed_again(config):
    # refund of 1,824 (charged before, should be 0): 60,000 - 3,648 + 1,824 = 58,176 x 5% = 2,908.8 -> 2,908
    from payroll.insurance import PremiumAdjustment
    refund = PremiumAdjustment("T", "2026-11", "2026-12", "ee_pension", D(1824), D(0))
    ln = calculate_employee(emp(60000, vol="6"), "2026-12", config, premium_adjustments=[refund])
    assert (ln.withholding.monthly_pay, ln.withholding.total) == (58176, 2908)


def test_prior_adjustment_paid_in_2027_stops_without_116_table(config):
    cfg = with_pay_date(config, "next", 5)
    with pytest.raises(PayrollDataError, match="116 年度"):
        calculate_employee(emp(52000), "2026-12", cfg, prior_adjustments=[prior(93000)])
