"""全民健保 premiums and 二代健保 supplementary premiums with the official 2026 figures.

Expected amounts follow the test-designer's hand-worked plan for roadmap item 4
(health part). Health premium: employee = half-up(insured x 5.17% x 30%) x (1 +
dependants, at most 3); employer = half-up(insured x 5.17% x 60% x 1.56); the whole
month if employed on the last day of the month. 二代健保: 2.11%, half up.
"""

import csv
import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payroll.calculate import Employee, PayrollDataError, calculate_employee, load_config, main, parse_employee
from payroll.insurance import compute_insurance, health_charged
from payroll.leave import LeaveRecord
from payroll.nhi_supplementary import compute_employer_supplementary, year_to_date
from payroll.payments import Payment

ROOT = Path(__file__).resolve().parent.parent
from helpers import REAL_CONFIG_COPY  # noqa: E402
CONFIG_PATH = REAL_CONFIG_COPY  # real config without version history: see tests/helpers.py
DATA = ROOT / "data"
D = Decimal
EE_HEALTH = "健保自付額 Health Insurance (EE)"
ER_HEALTH = "雇主負擔健保 ER Health Insurance"
HEALTH_WAGE = "健保投保金額 Health Insured Amount"
SUPP = "二代健保補充保費 NHI Supplementary Premium"
NET = "實發金額 Net Pay"
DEC31 = date(2026, 12, 31)
EMP_HEADER = "employee_id,name,hire_date,termination_date,monthly_salary,bank_account,nhi_dependants\n"


@pytest.fixture(scope="module")
def config():
    return load_config(CONFIG_PATH)


def emp(salary, hire="2020-01-01", term=None, dependants=0, emp_id="T"):
    return Employee(emp_id, "測試", date.fromisoformat(hire), D(salary), "x",
                    date.fromisoformat(term) if term else None, nhi_dependants=dependants)


def health(config, salary, period="2026-12", **kw):
    ins = compute_insurance(emp(salary, **kw), period, D(salary), config)
    return ins.health_wage, ins.ee_health, ins.er_health


# ---------- A. grading ----------

@pytest.mark.parametrize("salary,expected", [
    (42000, (42000, 651, 2032)),  # exact level
    (30000, (30300, 470, 1466)),  # between levels
    (28000, (29500, 458, 1428)),  # below the minimum
    (400000, (313000, 4855, 15146)),  # above the top level
    (74500, (76500, 1187, 3702)),
    (52000, (53000, 822, 2565)),
    (120000, (120900, 1875, 5850)),
    (45800, (45800, 710, 2216)),  # labour insurance top level; health goes higher
    (46000, (48200, 748, 2332)),
])
def test_grade_and_premiums(config, salary, expected):
    assert health(config, salary) == tuple(D(x) for x in expected)


# ---------- B. dependants ----------

@pytest.mark.parametrize("dependants,employee", [(0, 458), (1, 916), (2, 1374), (3, 1832), (4, 1832), (5, 1832)])
def test_dependants_capped_at_three(config, dependants, employee):
    assert health(config, 29500, dependants=dependants) == (D(29500), D(employee), D(1428))


def test_dependants_column_blank_is_zero():
    row = {"employee_id": "T", "name": "x", "hire_date": "2020-01-01", "monthly_salary": "30000",
           "bank_account": "x", "nhi_dependants": ""}
    assert parse_employee(row, 2).nhi_dependants == 0
    row["nhi_dependants"] = "2"
    assert parse_employee(row, 2).nhi_dependants == 2


@pytest.mark.parametrize("value", ["-1", "1.5", "abc"])
def test_dependants_invalid(value):
    row = {"employee_id": "T", "name": "x", "hire_date": "2020-01-01", "monthly_salary": "30000",
           "bank_account": "x", "nhi_dependants": value}
    with pytest.raises(PayrollDataError, match="nhi_dependants"):
        parse_employee(row, 2)


# ---------- C. month rule ----------

FULL = (D(42000), D(651), D(2032))
NONE = (D(0), D(0), D(0))


@pytest.mark.parametrize("kw,period,expected", [
    ({"hire": "2026-12-01"}, "2026-12", FULL),
    ({"hire": "2026-12-16"}, "2026-12", FULL),
    ({"hire": "2026-12-31"}, "2026-12", FULL),
    ({"term": "2026-12-15"}, "2026-12", NONE),
    ({"term": "2026-12-31"}, "2026-12", FULL),
    ({"term": "2026-11-30"}, "2026-11", FULL),
    ({"term": "2026-11-29"}, "2026-11", NONE),
    ({"hire": "2026-12-01", "term": "2026-12-15"}, "2026-12", NONE),
    ({"hire": "2026-12-16", "term": "2026-12-31"}, "2026-12", FULL),
    ({"term": "2026-02-28"}, "2026-02", FULL),  # last day of February
])
def test_month_rule(config, kw, period, expected):
    assert health(config, 42000, period, **kw) == expected


def test_health_charged_helper():
    assert health_charged(date(2026, 12, 31), None, "2026-12")
    assert not health_charged(date(2020, 1, 1), date(2026, 12, 30), "2026-12")


def test_2027_period_stops(config):
    with pytest.raises(PayrollDataError, match="健保投保金額分級表.*2027"):
        compute_insurance(emp(42000), "2027-01", D(42000), config)


def test_health_is_deducted_from_net(config):
    line = calculate_employee(emp(52000), "2026-12", config)
    assert line.insurance.ee_health == 822
    assert line.insurance.employee_total == line.insurance.ee_labor + line.insurance.ee_employment + 822
    assert line.total_deductions == line.insurance.employee_total + line.withholding.total
    assert line.insurance.employer_total - line.insurance.er_health == (
        line.insurance.er_labor + line.insurance.er_employment + line.insurance.er_occupational
        + line.insurance.er_arrears + line.insurance.er_pension)


# ---------- D. individual supplementary premium ----------

def bonus_line(config, ytd, *amounts, salary=52000, item="BONUS", **kw):
    e = emp(salary, **kw)
    payments = [Payment("T", item, D(a)) for a in amounts]
    return calculate_employee(e, "2026-12", config, payments=payments, bonus_year_to_date=D(ytd))


@pytest.mark.parametrize("ytd,amounts,base,premium", [
    (0, (100000,), 0, 0),  # below 212,000
    (200000, (50000,), 38000, 802),  # crossing: 801.8 -> 802
    (250000, (10000,), 10000, 211),  # already over
    (200000, (12000,), 0, 0),  # exactly reaches the threshold
    (200000, (30000, 20000), 38000, 802),  # two bonuses in one run: one payment
    (200000, (50000, -10000), 38000, 802),  # negative bonus ignored
    (212000, (5000,), 5000, 106),  # 105.5 -> 106
    (212000, (15000,), 15000, 317),  # 316.5 -> 317
])
def test_individual_supplementary(config, ytd, amounts, base, premium):
    s = bonus_line(config, ytd, *amounts).supplementary
    assert (s.insured_amount, s.threshold, s.base, s.premium) == (D(53000), D(212000), D(base), D(premium))
    assert s.bonus == sum(D(a) for a in amounts if a > 0)


def test_supplementary_is_deducted(config):
    line = bonus_line(config, 200000, 50000)
    without = bonus_line(config, 0, 50000)
    assert line.supplementary.premium == 802 and without.supplementary.premium == 0
    assert line.net_pay == without.net_pay - 802


def test_back_pay_and_prior_adjustment_are_not_bonuses(config):
    line = bonus_line(config, 200000, 100000, item="BACK_PAY")
    assert (line.supplementary.bonus, line.supplementary.premium) == (D(0), D(0))


def test_after_leaving_uses_insured_amount_at_leaving(config):
    # left 2026-10-15, October insured 42,000 -> threshold 168,000
    line = calculate_employee(emp(42000, term="2026-10-15"), "2026-12", config,
                              payments=[Payment("T", "BONUS", D(200000))], leaving_insured_wage=D(42000))
    s = line.supplementary
    assert (line.insurance.ee_health, s.insured_amount, s.threshold, s.base, s.premium) == \
        (D(0), D(42000), D(168000), D(32000), D(675))


def test_leaving_this_month_uses_this_month_insured_amount(config):
    # left 12/15: no health premium in December, threshold 4 x 36,300
    line = calculate_employee(emp(36000, term="2026-12-15"), "2026-12", config,
                              payments=[Payment("T", "BONUS", D(150000))])
    s = line.supplementary
    assert (line.insurance.ee_health, s.threshold, s.base, s.premium) == (D(0), D(145200), D(4800), D(101))


def test_single_payment_cap(config):
    # 健保法 §31: the part of one payment above 10,000,000 is not charged
    s = bonus_line(config, 0, 15000000).supplementary
    assert (s.base, s.premium) == (D(9788000), D(206527))


def test_left_last_year_without_record_stops_clearly(config):
    e = emp(42000, term="2025-12-20")
    with pytest.raises(PayrollDataError, match="離職時.*健保投保金額"):
        calculate_employee(e, "2026-02", config, payments=[Payment("T", "BONUS", D(300000))])


def test_left_last_year_uses_recorded_insured_amount(config):
    line = calculate_employee(emp(42000, term="2025-12-20"), "2026-02", config,
                              payments=[Payment("T", "BONUS", D(300000))], leaving_health_amount=D(42000))
    s = line.supplementary
    assert (s.threshold, s.base, s.premium) == (D(168000), D(132000), D(2785))


def test_year_to_date_by_pay_date_year():
    from payroll.nhi_supplementary import NhiHistory
    history = NhiHistory([("2025-12", "T", date(2025, 12, 31), D(300000)),
                          ("2026-06", "T", date(2026, 6, 30), D(200000)),
                          ("2026-06", "U", date(2026, 6, 30), D(999)),
                          ("2026-12", "T", date(2026, 12, 31), D(7))], {}, [])  # this month itself: not counted
    assert year_to_date(history, "T", "2026-12", date(2026, 12, 31)) == 200000
    assert year_to_date(history, "T", "2026-01", date(2026, 1, 31)) == 0


# ---------- E. employer supplementary premium ----------

def test_employer_supplementary_positive(config):
    a = calculate_employee(emp(30000, emp_id="A"), "2026-12", config)
    b = calculate_employee(emp(60000, emp_id="B"), "2026-12", config, payments=[Payment("B", "BONUS", D(100000))])
    r = compute_employer_supplementary([a, b], "2026-12", config, DEC31)
    assert (r.salary_total, r.insured_total, r.difference, r.premium) == (D(190000), D(91100), D(98900), D(2087))


def test_employer_supplementary_negative_is_zero(config):
    a = calculate_employee(emp(30000, emp_id="A"), "2026-12", config)
    r = compute_employer_supplementary([a], "2026-12", config, DEC31)
    assert (r.difference, r.premium) == (D(-300), D(0))


def test_employer_supplementary_leavers(config):
    a = calculate_employee(emp(30000, emp_id="A"), "2026-12", config)
    c = calculate_employee(emp(40000, term="2026-10-15", emp_id="C"), "2026-12", config,
                           payments=[Payment("C", "BONUS", D(50000))])
    d = calculate_employee(emp(36000, term="2026-12-15", emp_id="D"), "2026-12", config)
    assert d.base_salary == 18000 and d.insurance.health_wage == 0
    r = compute_employer_supplementary([a, c, d], "2026-12", config, DEC31)
    assert (r.salary_total, r.insured_total, r.difference, r.premium) == (D(98000), D(30300), D(67700), D(1428))


def test_employer_supplementary_items_counted(config):
    # leave deducted, negative prior adjustment counted; balance recovery is not salary
    e = emp(30000, emp_id="A")
    leave = [LeaveRecord("A", date(2026, 12, 3), "personal", D(1))]
    line = calculate_employee(e, "2026-12", config, leaves=leave, balance_before=D(5000),
                              payments=[Payment("A", "OFFSET_BALANCE", D(-2000))])
    assert line.salary_paid == 30000 - 1000


# ---------- F. runs: demo month, closed months, reports ----------

def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def run(data, out, period, close=False):
    main(["--period", period, "--config", str(CONFIG_PATH), "--data-dir", str(data), "--output-dir", str(out)]
         + (["--close"] if close else []))
    return {r["員工編號 Employee ID"]: r for r in read_csv(out / f"payroll_register_{period}.csv")}


def test_demo_month(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    shutil.copy(DATA / "employees.csv", data)
    shutil.copy(DATA / "attendance_2026-12.csv", data)
    reg = run(data, tmp_path / "out", "2026-12")
    expected = {"E001": ("53000", "822", "2565"), "E002": ("45800", "710", "2216"),
                "E003": ("92100", "1428", "4457"), "E004": ("40100", "622", "1940"),
                "E005": ("29500", "458", "1428"), "E006": ("120900", "1875", "5850"),
                "E007": ("63800", "990", "3087"), "E008": ("34800", "540", "1684"),
                "E009": ("76500", "1187", "3702"), "E010": ("42000", "651", "2032"),
                "E011": ("", "0", "0")}
    assert {k: (reg[k][HEALTH_WAGE], reg[k][EE_HEALTH], reg[k][ER_HEALTH]) for k in expected} == expected
    assert (reg["合計 Total"][EE_HEALTH], reg["合計 Total"][ER_HEALTH], reg["合計 Total"][SUPP]) == \
        ("9283", "28961", "0")
    rows = read_csv(tmp_path / "out" / "nhi_supplementary_2026-12.csv")
    company = {r["員工編號 Employee ID"]: r["姓名 Name"] for r in rows if r["員工編號 Employee ID"]}
    assert company["薪資總額 Salary Total"] == "577516"
    assert company["健保投保金額總額 Insured Total"] == "598500"
    assert company["差額 Difference"] == "-20984"
    assert company["雇主負擔補充保費 Employer Premium"] == "0"


def make_client(tmp_path, employees):
    data = tmp_path / "data"
    data.mkdir()
    (data / "employees.csv").write_text(EMP_HEADER + employees, encoding="utf-8")
    return data


def test_year_to_date_from_closed_months(tmp_path):
    data = make_client(tmp_path, "T001,獎金,2020-01-01,,52000,x,\n")
    out = tmp_path / "out"
    (data / "payments_2026-06.csv").write_text("employee_id,pay_item,amount,note\nT001,BONUS,200000,\n",
                                               encoding="utf-8")
    reg = run(data, out, "2026-06", close=True)
    assert reg["T001"][SUPP] == "0"
    run(data, out, "2026-11")  # trial run only: not closed
    (data / "payments_2026-12.csv").write_text("employee_id,pay_item,amount,note\nT001,BONUS,50000,\n",
                                               encoding="utf-8")
    reg = run(data, out, "2026-12", close=True)
    assert reg["T001"][SUPP] == "802"
    reg = run(data, out, "2026-12", close=True)  # closing December again: December not counted twice
    assert reg["T001"][SUPP] == "802"
    report = {r["員工編號 Employee ID"]: r for r in read_csv(out / "nhi_supplementary_2026-12.csv")}
    assert (report["T001"]["本年已發獎金 Bonus YTD Before"], report["T001"]["計費金額 Premium Base"]) == \
        ("200000", "38000")


def test_late_termination_refunds_health_with_dependants_of_that_month(tmp_path):
    data = make_client(tmp_path, "T001,健保,2020-01-01,,42000,x,1\n")
    out = tmp_path / "out"
    reg = run(data, out, "2026-11", close=True)
    assert (reg["T001"][EE_HEALTH], reg["T001"][ER_HEALTH]) == ("1302", "2032")
    # termination 11/20 entered after November was closed; dependants changed since
    (data / "employees.csv").write_text(EMP_HEADER + "T001,健保,2020-01-01,2026-11-20,42000,x,0\n",
                                        encoding="utf-8")
    (data / "payments_2026-12.csv").write_text("employee_id,pay_item,amount,note\nT001,BACK_PAY,1,\n",
                                               encoding="utf-8")
    run(data, out, "2026-12")
    report = read_csv(out / "prior_insurance_adjustments_2026-12.csv")
    health_rows = {r["項目 Item"]: r["差額 Difference"] for r in report if "健保" in r["項目 Item"]}
    assert health_rows == {"員工健保": "-1302", "雇主健保": "-2032"}


def test_old_snapshot_without_health_columns_not_recalculated(tmp_path):
    data = make_client(tmp_path, "T001,健保,2020-01-01,,42000,x,\n")
    out = tmp_path / "out"
    run(data, out, "2026-11", close=True)
    snap = data / "snapshots" / "payroll_2026-11.csv"
    rows = read_csv(snap)
    drop = {"ins_ee_health", "ins_er_health", "ins_nhi_dependants"}
    with open(snap, "w", encoding="utf-8-sig", newline="") as f:
        fields = [k for k in rows[0] if k not in drop]
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    run(data, out, "2026-12")
    report = read_csv(out / "prior_insurance_adjustments_2026-12.csv")
    assert not [r for r in report if "健保" in r["項目 Item"]]


def test_supplementary_kept_in_snapshot(tmp_path):
    data = make_client(tmp_path, "T001,獎金,2020-01-01,,52000,x,\n")
    (data / "payments_2026-12.csv").write_text("employee_id,pay_item,amount,note\nT001,BONUS,300000,\n",
                                               encoding="utf-8")
    run(data, tmp_path / "out", "2026-12", close=True)
    row = read_csv(data / "snapshots" / "payroll_2026-12.csv")[0]
    assert (row["nhi_bonus"], row["nhi_supplementary"], row["ins_ee_health"]) == ("300000", "1857", "822")


def test_missing_supplementary_config_stops(tmp_path):
    folder = tmp_path / "cfg"
    shutil.copytree(CONFIG_PATH.parent / "calendars", folder / "calendars")
    shutil.copytree(CONFIG_PATH.parent / "statutory", folder / "statutory")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    del cfg["nhi_supplementary"]
    (folder / "client_demo.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(PayrollDataError, match="nhi_supplementary"):
        load_config(folder / "client_demo.json")


def test_leaver_threshold_uses_insured_amount_recorded_at_close(tmp_path):
    data = make_client(tmp_path, "T001,離職,2020-01-01,2026-02-28,52000,x,\n")
    out = tmp_path / "out"
    run(data, out, "2026-01", close=True)
    run(data, out, "2026-02", close=True)
    # master salary changed afterwards: the threshold still uses 53,000 charged in February
    (data / "employees.csv").write_text(EMP_HEADER + "T001,離職,2020-01-01,2026-02-28,30000,x,\n", encoding="utf-8")
    (data / "payments_2026-06.csv").write_text("employee_id,pay_item,amount,note\nT001,BONUS,300000,\n",
                                               encoding="utf-8")
    reg = run(data, out, "2026-06")
    assert reg["T001"][SUPP] == "1857"  # (300,000 - 212,000) x 2.11%


def test_old_snapshot_without_bonus_columns_warns(tmp_path, capsys):
    data = make_client(tmp_path, "T001,獎金,2020-01-01,,52000,x,\n")
    out = tmp_path / "out"
    run(data, out, "2026-06", close=True)
    snap = data / "snapshots" / "payroll_2026-06.csv"
    rows = read_csv(snap)
    with open(snap, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[k for k in rows[0] if not k.startswith("nhi_")], extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    (data / "payments_2026-12.csv").write_text("employee_id,pay_item,amount,note\nT001,BONUS,50000,\n",
                                               encoding="utf-8")
    run(data, out, "2026-12")
    assert "2026-06 用舊版入帳" in capsys.readouterr().out


def test_pay_date_next_month_moves_year_to_date_to_next_year(tmp_path):
    from helpers import _zero_tax  # tax 0 in 2027 so the January pay date can run
    folder = tmp_path / "cfg"
    shutil.copytree(CONFIG_PATH.parent / "calendars", folder / "calendars")
    shutil.copytree(CONFIG_PATH.parent / "statutory", folder / "statutory")
    _zero_tax(folder)
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg["withholding"]["pay_date"] = {"month": "next", "day": 5}
    (folder / "client_demo.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    data = make_client(tmp_path, "T001,獎金,2020-01-01,,52000,x,\n")
    out = tmp_path / "out"

    def go(period, close):
        main(["--period", period, "--config", str(folder / "client_demo.json"), "--data-dir", str(data),
              "--output-dir", str(out)] + (["--close"] if close else []))
        return {r["員工編號 Employee ID"]: r for r in read_csv(out / f"payroll_register_{period}.csv")}

    (data / "payments_2026-06.csv").write_text("employee_id,pay_item,amount,note\nT001,BONUS,200000,\n",
                                               encoding="utf-8")
    go("2026-06", True)  # paid 2026-07-05
    (data / "payments_2026-12.csv").write_text("employee_id,pay_item,amount,note\nT001,BONUS,50000,\n",
                                               encoding="utf-8")
    reg = go("2026-12", False)  # paid 2027-01-05: a new year, nothing carried over
    assert reg["T001"][SUPP] == "0"
    report = {r["員工編號 Employee ID"]: r for r in read_csv(out / "nhi_supplementary_2026-12.csv")}
    assert report["T001"]["本年已發獎金 Bonus YTD Before"] == "0"
