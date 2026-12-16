"""Mid-month salary change (月中調薪, 30-day rule, user decision). Expected values worked out by hand
(test-designer cases): earlier salary ÷ 30 × days under it + last salary ÷ 30 × (paid days − earlier days)."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from helpers import ZERO_PREMIUM_CONFIG
from payroll.calculate import Employee, PayrollDataError, calculate_employee, load_config
from payroll.employment import attach_salary_changes, load_salary_changes, parse_effective
from payroll.leave import LeaveRecord


@pytest.fixture
def config():
    return load_config(ZERO_PREMIUM_CONFIG)


def emp(salary, *changes, hire="2020-07-15", term=None):
    e = Employee("T01", "測試", date.fromisoformat(hire), D(salary), "000-0000-0000000001",
                 date.fromisoformat(term) if term else None)
    return attach_salary_changes([e], {"T01": [(parse_effective(d), D(s)) for d, s in changes]})[0]


def base(config, e, period):
    return calculate_employee(e, period, config).base_salary


@pytest.mark.parametrize("changes, period, expected", [
    ([("2026-12-16", 50000)], "2026-12", 47500),           # 45000/30*15 + 50000/30*15
    ([("2027-01", 50000)], "2026-12", 45000),              # future change ignored
    ([("2027-01", 50000)], "2027-01", 50000),
    ([("2027-01-01", 50000)], "2027-01", 50000),           # YYYY-MM-01 same as YYYY-MM
    ([("2026-12-31", 50000)], "2026-12", 45000),           # old 30 days, new 0 (30-day rule)
    ([("2026-12-31", 50000)], "2027-01", 50000),
    ([("2027-02-15", 51000)], "2027-02", 48200),           # 1500*14 + 1700*16
    ([("2027-02-28", 51000)], "2027-02", 45600),           # 1500*27 + 1700*3
    ([("2028-02-29", 51000)], "2028-02", 45400),           # 1500*28 + 1700*2
    ([("2026-12-16", 45000)], "2026-12", 45000),
])
def test_base_full_month(config, changes, period, expected):
    assert base(config, emp(45000, *changes), period) == D(expected)


def test_one_rounding_on_total(config):
    assert base(config, emp(45001, ("2026-12-16", 50001)), "2026-12") == D(47501)  # 22500.5 + 25000.5
    assert base(config, emp(45000, ("2026-12-16", 50001)), "2026-12") == D(47501)  # 47500.5 half up


def test_two_changes_and_pay_cut(config):
    assert base(config, emp(30000, ("2026-12-11", 36000), ("2026-12-21", 45000)), "2026-12") == D(37000)
    assert base(config, emp(50000, ("2026-12-16", 45000)), "2026-12") == D(47500)


@pytest.mark.parametrize("hire, term, changes, period, expected", [
    ("2026-12-10", None, [("2026-12-16", 50000)], "2026-12", 35667),   # 1500*6 + 50000/30*16
    ("2026-12-10", None, [("2026-12-10", 50000)], "2026-12", 36667),   # 50000/30*22
    ("2027-02-10", None, [("2027-02-20", 51000)], "2027-02", 33700),   # 1500*10 + 1700*11
    ("2020-01-01", "2026-12-10", [("2026-12-16", 50000)], "2026-12", 15000),
    ("2020-01-01", "2026-12-20", [("2026-12-16", 50000)], "2026-12", 30833),
    ("2020-01-01", "2027-02-27", [("2027-02-15", 51000)], "2027-02", 43100),
    ("2020-01-01", "2027-02-28", [("2027-02-15", 51000)], "2027-02", 48200),
])
def test_base_part_month(config, hire, term, changes, period, expected):
    assert base(config, emp(45000, *changes, hire=hire, term=term), period) == D(expected)


def test_register_salary_is_last_employed_day(config):
    assert calculate_employee(emp(45000, ("2026-12-16", 50000)), "2026-12", config).employee.monthly_salary == 50000
    assert calculate_employee(emp(45000, ("2026-12-31", 50000)), "2026-12", config).employee.monthly_salary == 50000
    left = emp(45000, ("2026-12-16", 50000), hire="2020-01-01", term="2026-12-10")
    assert calculate_employee(left, "2026-12", config).employee.monthly_salary == 45000


def leave(day, kind, days):
    return LeaveRecord("T01", date.fromisoformat(day), kind, D(days), "2026-12")


def test_leave_uses_salary_of_leave_day(config):
    e = emp(45000, ("2026-12-16", 50000))
    ln = calculate_employee(e, "2026-12", config,
                            leaves=[leave("2026-12-15", "personal", "1"), leave("2026-12-17", "personal", "1")])
    assert ln.personal_leave_deduction == D(3167)  # 1500 + 1666.67
    ln = calculate_employee(e, "2026-12", config, leaves=[leave("2026-12-16", "personal", "1")])
    assert ln.personal_leave_deduction == D(1667)
    ln = calculate_employee(e, "2026-12", config, leaves=[leave("2026-12-17", "sick", "0.5")])
    assert ln.sick_half_pay_deduction == D(417)
    ln = calculate_employee(e, "2026-12", config,
                            leaves=[leave("2026-12-15", "sick", "0.5"), leave("2026-12-17", "sick", "0.5")])
    assert ln.sick_half_pay_deduction == D(792)  # 375 + 416.67, one rounding


def test_leave_one_rounding_per_item(config):
    e = emp(45030, ("2026-12-16", 50010))
    ln = calculate_employee(e, "2026-12", config,
                            leaves=[leave("2026-12-15", "personal", "0.5"), leave("2026-12-17", "personal", "0.5")])
    assert ln.base_salary == D(47520) and ln.personal_leave_deduction == D(1584)  # 750.5 + 833.5


def test_sick_cap_crossed_after_change(config):
    e = emp(45000, ("2026-12-16", 50000))
    history = [LeaveRecord("T01", date(2026, 8, 3), "sick", D("29.5"), "opening")]
    ln = calculate_employee(e, "2026-12", config, leaves=[leave("2026-12-17", "sick", "1")], history=history)
    assert (ln.sick_half_pay_deduction, ln.sick_unpaid_deduction) == (D(417), D(833))


@pytest.mark.parametrize("row, word", [
    ("T01,2026/12/16,50000,", "格式"), ("T01,2026-12-32,50000,", "格式"), ("T01,2027-02-29,50000,", "格式"),
    ("T01,,50000,", "格式"), ("T01,2026-12-16,-1000,", "大過 0"), ("T01,2026-12-16,abc,", "數字"),
    ("T01,2027-01,50000,\nT01,2027-01-01,50000,", "已經有一筆"),
])
def test_salary_change_file_errors(tmp_path, row, word):
    path = tmp_path / "salary_changes.csv"
    path.write_text("employee_id,effective_from,monthly_salary,note\n" + row + "\n", encoding="utf-8")
    with pytest.raises(PayrollDataError, match=word):
        load_salary_changes(path, {"T01"})


def test_no_change_file_keeps_master(config, tmp_path):
    assert load_salary_changes(tmp_path / "none.csv", {"T01"}) == {}
    e = emp(45000)
    assert base(config, replace(e, salary_history=()), "2026-12") == D(45000)


def test_prior_correction_in_month_with_change_uses_each_day_salary(tmp_path):
    import csv
    import shutil
    from pathlib import Path
    from helpers import REAL_CONFIG_COPY
    from payroll.calculate import main
    root = Path(__file__).resolve().parent.parent
    data = tmp_path / "data"
    shutil.copytree(root / "data", data, ignore=shutil.ignore_patterns("snapshots"))
    (data / "salary_changes.csv").write_text("employee_id,effective_from,monthly_salary,note\n"
                                             "E002,2026-11-16,50000,\nE002,2026-12,55000,\n", encoding="utf-8")
    args = ["--config", str(REAL_CONFIG_COPY), "--data-dir", str(data), "--output-dir", str(tmp_path / "out")]
    main(["--period", "2026-11", "--close", *args])
    with open(tmp_path / "out" / "payroll_register_2026-11.csv", encoding="utf-8-sig") as f:
        reg = {r["員工編號 Employee ID"]: r for r in csv.DictReader(f)}
    assert reg["E002"]["月薪 Monthly Salary"] == "50000"
    (data / "leave_adjustments_2026-12.csv").write_text(
        "employee_id,leave_date,leave_type,old_days,new_days,note\nE002,2026-11-17,personal,0,1,遲報\n"
        "E002,2026-11-13,personal,0,1,遲報\n", encoding="utf-8")
    main(["--period", "2026-12", *args])
    with open(tmp_path / "out" / "prior_adjustments_2026-12.csv", encoding="utf-8-sig") as f:
        adj = list(csv.DictReader(f))
    # 11/13 at 45000 (1500) + 11/17 at 50000 (1666.67) = 3167, not the December 55000
    assert [(a["調整月份 Adjusted Period"], a["已扣金額 Deducted Before"], a["更正後扣款 Deduction After"])
            for a in adj if a["調整月份 Adjusted Period"]] == [("2026-11", "0", "3167")]


def test_insured_wage_of_new_hire_uses_salary_at_hire(config):
    e = emp(40000, ("2026-12-20", 50000), hire="2026-12-10")
    from payroll.employment import salary_for_insurance
    assert salary_for_insurance(e, "2026-12") == D(40000)
    assert salary_for_insurance(emp(45000, ("2026-12-16", 50000)), "2026-12") == D(45000)
    assert salary_for_insurance(emp(45000, ("2026-12-16", 50000)), "2027-01") == D(50000)
    real = load_config(__import__("helpers").REAL_CONFIG_COPY)
    ln = calculate_employee(e, "2026-12", real)
    assert ln.insurance.insured_wage == calculate_employee(emp(40000, hire="2026-12-10"), "2026-12",
                                                           real).insurance.insured_wage


def test_salary_change_into_closed_month_stops_payroll(tmp_path):
    import shutil
    from pathlib import Path
    from helpers import REAL_CONFIG_COPY
    from payroll.calculate import main
    root = Path(__file__).resolve().parent.parent
    data = tmp_path / "data"
    shutil.copytree(root / "data", data, ignore=shutil.ignore_patterns("snapshots"))
    args = ["--config", str(REAL_CONFIG_COPY), "--data-dir", str(data), "--output-dir", str(tmp_path / "out")]
    main(["--period", "2026-11", "--close", *args])
    (data / "salary_changes.csv").write_text("employee_id,effective_from,monthly_salary,note\n"
                                             "E002,2026-11-16,50000,\n", encoding="utf-8")
    with pytest.raises(PayrollDataError, match="已入帳月份唔可以追溯調薪"):
        main(["--period", "2026-12", *args])
    (data / "salary_changes.csv").write_text("employee_id,effective_from,monthly_salary,note\n"
                                             "E002,2026-12-16,50000,\n", encoding="utf-8")
    main(["--period", "2026-12", *args])


def test_closed_month_before_first_change_not_compared():
    from payroll.adjustments import SnapshotRow
    from payroll.calculate import check_salary_changes_against_closed
    e = emp(42000, ("2026-06", 45000), hire="2020-01-01")
    snaps = {("2026-03", "T01"): SnapshotRow("2026-03", "T01", D(40000), {}),  # master edited by hand later
             ("2026-06", "T01"): SnapshotRow("2026-06", "T01", D(45000), {})}
    check_salary_changes_against_closed({"T01": e}, snaps)
    snaps[("2026-06", "T01")] = SnapshotRow("2026-06", "T01", D(42000), {})
    with pytest.raises(PayrollDataError, match="追溯調薪"):
        check_salary_changes_against_closed({"T01": e}, snaps)
