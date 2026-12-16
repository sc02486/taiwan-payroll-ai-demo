"""勞保、就保、職災、墊償基金、勞退 with the real 2026 / 2027 official rates.

Expected amounts follow the test-designer's hand-worked plan for roadmap item 3.
Formula: insured x rate x share x days / 30, cut to 4 decimals, rounded half up;
above 0 but below 1 becomes 1.
"""

import csv
import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payroll.calculate import Employee, PayrollDataError, load_config, main
from helpers import NO_TAX_CONFIG
from payroll.insurance import compute_insurance, days_covered, grade, tables_for

ROOT = Path(__file__).resolve().parent.parent
D = Decimal
CONFIG_PATH = NO_TAX_CONFIG  # real insurance rates, withholding tax 0: see tests/helpers.py
DATA = ROOT / "data"

EMP_HEADER = "employee_id,name,hire_date,termination_date,monthly_salary,bank_account,pension_voluntary_rate\n"
NET = "實發金額 Net Pay"
EE_LABOR = "勞保自付額 Labor Insurance (EE)"
EE_EMP = "就保自付額 Employment Insurance (EE)"
EE_VOL = "勞退自提 Voluntary Pension (EE)"
ER_LABOR = "雇主負擔勞保 ER Labor Insurance"
ER_EMP = "雇主負擔就保 ER Employment Insurance"
ER_OCC = "雇主負擔職災保險 ER Occupational Accident Insurance"
ER_ARR = "積欠工資墊償基金 ER Wage Arrears Fund"
ER_PEN = "雇主提繳勞退 ER Pension"
LABOR_WAGE = "勞保投保薪資 Labor Insured Salary"
OCC_WAGE = "職災投保薪資 Occupational Insured Salary"
PEN_WAGE = "勞退月提繳工資 Pension Wage"


@pytest.fixture(scope="module")
def config():
    return load_config(CONFIG_PATH)


def emp(salary, hire="2020-01-01", term=None, vol="0"):
    return Employee("T", "測試", date.fromisoformat(hire), Decimal(salary), "x",
                    date.fromisoformat(term) if term else None, Decimal(vol) / 100)


def amounts(ins):
    return (ins.ee_labor, ins.ee_employment, ins.er_labor, ins.er_employment,
            ins.er_occupational, ins.er_arrears, ins.er_pension)


def ins(config, salary, period, **kw):
    e = emp(salary, **kw)
    return compute_insurance(e, period, Decimal(salary), config)


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class Client:
    """Data folder in tmp_path; config is the real demo config unless edited."""

    def __init__(self, tmp_path, employees=None):
        self.dir = tmp_path / "data"
        self.dir.mkdir()
        self.out = tmp_path / "out"
        self.root = tmp_path
        self.config_path = CONFIG_PATH
        if employees is None:
            shutil.copy(DATA / "employees.csv", self.dir / "employees.csv")
        else:
            (self.dir / "employees.csv").write_text(EMP_HEADER + employees, encoding="utf-8")

    def edit_config(self, change):
        folder = self.root / "cfg"
        if not folder.exists():
            shutil.copytree(CONFIG_PATH.parent / "calendars", folder / "calendars")
            shutil.copytree(CONFIG_PATH.parent / "statutory", folder / "statutory")
            shutil.copy(CONFIG_PATH, folder / "client_demo.json")
        self.config_path = folder / "client_demo.json"
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        change(cfg)
        self.config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def write(self, name, text):
        (self.dir / name).write_text(text, encoding="utf-8")

    def payments(self, period, body):
        self.write(f"payments_{period}.csv", "employee_id,pay_item,amount,note,relates_to\n" + body)

    def attendance(self, period, body):
        self.write(f"attendance_{period}.csv", "employee_id,leave_date,leave_type,days,note\n" + body)

    def insured(self, body):
        self.write("insured_salary.csv", "employee_id,effective_from,insured_wage,source,note\n" + body)

    def insured_rows(self):
        path = self.dir / "insured_salary.csv"
        return [(r["employee_id"], r["effective_from"], r["insured_wage"], r["source"])
                for r in read_csv(path)] if path.exists() else []

    def run(self, period, close=False):
        main(["--period", period, "--config", str(self.config_path), "--data-dir", str(self.dir),
              "--output-dir", str(self.out)] + (["--close"] if close else []))
        return {r["員工編號 Employee ID"]: r for r in read_csv(self.out / f"payroll_register_{period}.csv")}

    def review_report(self, period):
        return {r["員工編號 Employee ID"]: r for r in read_csv(self.out / f"insured_wage_review_{period}.csv")}


def cols(row, *names):
    return tuple(row[n] for n in names)


# ---------- A. grade tables ----------

def test_grade_labor_2026_boundaries(config):
    g = tables_for(config, date(2026, 12, 1)).labor["grades"]
    assert [grade(Decimal(w), g) for w in (29500, 29501, 30300, 30301, 43900, 43901, 120000)] == \
        [29500, 30300, 30300, 31800, 43900, 45800, 45800]


def test_grade_2027_merged_bottom(config):
    t = tables_for(config, date(2027, 1, 1))
    for grades in (t.labor["grades"], t.occ_grades):
        assert [grade(Decimal(w), grades) for w in (29500, 30900, 30901)] == [30900, 30900, 31800]
    # 勞退 keeps its 29,500 level (28,591-29,500); 29,501-30,900 -> 30,900
    assert [grade(Decimal(w), t.pension["grades"]) for w in (29500, 29501, 30900, 30901)] == \
        [29500, 30900, 30900, 31800]
    assert len(t.pension["grades"]) == 62


def test_grade_occupational_and_pension_above_labor_cap(config):
    t = tables_for(config, date(2027, 1, 1))
    assert [grade(Decimal(w), t.occ_grades) for w in (45800, 45801, 72800, 72801)] == [45800, 48200, 72800, 72800]
    assert [grade(Decimal(w), t.pension["grades"]) for w in (72801, 147900, 147901, 200000)] == \
        [76500, 147900, 150000, 150000]


def test_year_without_tables_stops(config):
    with pytest.raises(PayrollDataError, match="2028 年未確認"):
        ins(config, 42000, "2028-01")


def test_each_table_checked_for_the_year(tmp_path):
    # Only the 勞保 table gets a 2028 entry: the run must still stop for 勞退.
    c = Client(tmp_path)

    def add_2028_labor(cfg):
        path = c.root / "cfg" / "statutory" / "tw_labor_insurance.json"
        st = json.loads(path.read_text(encoding="utf-8"))
        st["labor_insurance"].append(dict(st["labor_insurance"][-1], effective_from="2028-01-01"))
        path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        cfg["withholding"]["pay_date"]["non_working_day"] = "none"  # no 2028 calendar
    c.edit_config(add_2028_labor)
    with pytest.raises(PayrollDataError, match="勞退月提繳分級表最新只到 2027 年"):
        c.run("2028-01")


# ---------- B. full-month premiums ----------

@pytest.mark.parametrize("salary,period,expected", [
    # (EE 勞保, EE 就保, ER 勞保, ER 就保, 職災, 墊償, 勞退)
    (52000, "2026-12", (1053, 92, 3687, 321, 80, 11, 3180)),
    (38500, "2026-12", (922, 80, 3228, 281, 60, 10, 2406)),
    (29500, "2026-12", (679, 59, 2375, 207, 44, 7, 1770)),  # .5 rounds up
    (33333, "2026-12", (800, 70, 2801, 244, 52, 9, 2088)),
    (120000, "2026-12", (1053, 92, 3687, 321, 109, 11, 7254)),  # 勞保/職災 caps; 勞退 120,900
    (160000, "2026-12", (1053, 92, 3687, 321, 109, 11, 9000)),  # 勞退 cap 150,000
    (29500, "2027-01", (742, 62, 2596, 216, 46, 8, 1770)),  # 勞保/職災 30,900; 勞退 stays 29,500
    (120000, "2027-01", (1099, 92, 3847, 321, 109, 11, 7254)),
    (42000, "2027-01", (1008, 84, 3528, 294, 63, 11, 2520)),
])
def test_full_month_premiums(config, salary, period, expected):
    assert amounts(ins(config, salary, period)) == tuple(Decimal(x) for x in expected)


def test_official_share_table_30900(config):
    # 勞保局 116 年保險費分擔金額表: 30,900 -> 勞工 804, 單位 2812
    i = ins(config, 30900, "2027-01")
    assert i.ee_labor + i.ee_employment == 804
    assert i.er_labor + i.er_employment == 2812


# ---------- C. days covered ----------

@pytest.mark.parametrize("hire,term,period,days", [
    ("2026-12-16", None, "2026-12", 15),
    ("2020-01-01", "2026-12-15", "2026-12", 15),
    ("2027-01-15", None, "2027-01", 16),
    ("2027-01-30", None, "2027-01", 1),
    ("2027-01-31", None, "2027-01", 1),
    ("2027-02-28", None, "2027-02", 3),
    ("2020-01-01", "2027-01-31", "2027-01", 30),
    ("2020-01-01", "2027-02-28", "2027-02", 28),  # not a full month, unlike salary
    ("2027-01-20", "2027-01-31", "2027-01", 11),
])
def test_days_covered(hire, term, period, days):
    assert days_covered(date.fromisoformat(hire), date.fromisoformat(term) if term else None, period) == days


@pytest.mark.parametrize("salary,period,kw,expected", [
    (42000, "2026-12", {"hire": "2026-12-16"}, (483, 42, 1691, 147, 32, 5, 1260)),
    # per item: 417 + 36 = 453 (rounding the sum would give 454)
    (36000, "2026-12", {"term": "2026-12-15"}, (417, 36, 1461, 127, 27, 5, 1089)),
    (30900, "2027-02", {"hire": "2027-02-28"}, (74, 6, 260, 22, 5, 1, 185)),
    (30900, "2027-02", {"term": "2027-02-28"}, (692, 58, 2423, 202, 43, 7, 1730)),
    (42000, "2027-01", {"hire": "2027-01-31"}, (34, 3, 118, 10, 2, 1, 84)),  # 墊償 0.35 -> 1
    (30900, "2027-01", {"hire": "2027-01-20", "term": "2027-01-31"}, (272, 23, 952, 79, 17, 3, 680)),
    (29500, "2026-12", {"hire": "2026-12-31"}, (23, 2, 79, 7, 1, 1, 59)),  # 墊償 0.2458 -> 1
])
def test_partial_month_premiums(config, salary, period, kw, expected):
    assert amounts(ins(config, salary, period, **kw)) == tuple(Decimal(x) for x in expected)


# ---------- D. voluntary pension ----------

@pytest.mark.parametrize("salary,period,vol,kw,expected", [
    (30900, "2027-01", "2.5", {}, 773),  # 30900 x 2.5% = 772.5 -> 773
    (29500, "2026-12", "2.5", {}, 738),
    (52000, "2026-12", "6", {}, 3180),
    (42000, "2026-12", "6", {"hire": "2026-12-16"}, 1260),
    (30900, "2027-01", "0.1", {}, 31),
    (30900, "2027-01", "0", {}, 0),  # 0 stays 0, the 1-yuan minimum only applies above 0
])
def test_voluntary_pension(config, salary, period, vol, kw, expected):
    assert ins(config, salary, period, vol=vol, **kw).ee_pension == expected


@pytest.mark.parametrize("value,message", [
    ("7", "超過上限"), ("2.55", "最多一位小數"), ("abc", "不是數字"), ("-1", "負數"),
])
def test_invalid_voluntary_rate(tmp_path, value, message):
    c = Client(tmp_path, f"T001,測試,2020-01-01,,30900,000-TEST-1,{value}\n")
    with pytest.raises(PayrollDataError, match=message):
        c.run("2027-01")


def test_voluntary_pension_reduces_net(tmp_path):
    c = Client(tmp_path, "T001,測試,2020-01-01,,52000,000-TEST-1,6\n")
    row = c.run("2026-12")["T001"]
    assert cols(row, EE_VOL, ER_PEN, NET) == ("3180", "3180", "47675")  # 52000 - 1145 - 3180


# ---------- E. register and net pay ----------

def test_december_2026_demo(tmp_path):
    c = Client(tmp_path)
    shutil.copy(DATA / "attendance_2026-12.csv", c.dir)
    reg = c.run("2026-12")
    total = reg["合計 Total"]
    assert total[NET] == "567058"  # 577516 before insurance - 10458 employee premiums
    assert cols(total, EE_LABOR, EE_EMP, ER_LABOR, ER_EMP, ER_OCC, ER_ARR, ER_PEN) == \
        ("9619", "839", "33678", "2932", "787", "102", "35739")
    assert [reg[f"E{n:03d}"][ER_OCC] for n in range(1, 12)] == \
        ["80", "69", "109", "60", "44", "109", "96", "52", "109", "32", "27"]
    e001 = reg["E001"]
    assert cols(e001, LABOR_WAGE, OCC_WAGE, PEN_WAGE) == ("45800", "53000", "53000")
    assert e001[NET] == "50855"  # employer costs (7279) do not reduce net pay
    assert e001["雇主負擔合計 ER Total"] == "7279"
    assert reg["E002"][EE_LABOR] == "1053"  # 1 personal leave day does not change insurance
    assert reg["E005"][NET] == "27779"
    assert reg["E010"][NET] == "20475" and reg["E011"][NET] == "17547"


def test_post_termination_payment_has_no_insurance(tmp_path):
    c = Client(tmp_path)
    c.payments("2027-01", "E011,BONUS,20000,\n")
    row = c.run("2027-01")["E011"]
    assert cols(row, EE_LABOR, EE_EMP, EE_VOL, ER_LABOR, ER_OCC, ER_PEN) == ("0",) * 6
    assert cols(row, LABOR_WAGE, OCC_WAGE, PEN_WAGE) == ("", "", "")
    assert row[NET] == "20000" and "離職後付款" in row["備註 Remarks"]


def test_negative_net_from_insurance_becomes_balance(tmp_path):
    c = Client(tmp_path, "T001,測試,2020-01-01,,30900,000-TEST-1,\n")
    c.payments("2027-01", "T001,BACK_PAY,-30500,員工同意扣回 人手核對,2026-12\n")
    row = c.run("2027-01", close=True)["T001"]
    assert row[NET] == "-404"  # 30900 - 30500 - 804
    balances = read_csv(c.dir / "outstanding_balances.csv")
    assert [(b["employee_id"], b["amount"]) for b in balances] == [("T001", "404")]


# ---------- F. insured_salary.csv ----------

def test_close_saves_opening_and_hire_rows(tmp_path):
    c = Client(tmp_path)
    c.run("2026-12")
    assert c.insured_rows() == []  # trial run saves nothing
    c.run("2026-12", close=True)
    rows = c.insured_rows()
    assert ("E001", "2026-12-01", "52000", "opening") in rows
    assert ("E010", "2026-12-16", "42000", "hire") in rows
    assert ("E011", "2026-12-01", "36000", "opening") in rows
    assert len(rows) == 11
    c.run("2027-01", close=True)
    assert len(c.insured_rows()) == 11  # no duplicates
    # E005 moves to 30,900 in January with no new row (new minimum wage table).
    assert c.run("2027-01")["E005"][LABOR_WAGE] == "30900"


def test_closing_again_uses_corrected_master_salary(tmp_path):
    c = Client(tmp_path)
    c.run("2026-12", close=True)
    assert ("E010", "2026-12-16", "42000", "hire") in c.insured_rows()
    path = c.dir / "employees.csv"
    path.write_text(path.read_text(encoding="utf-8").replace("2026-12-16,,42000", "2026-12-16,,44000"),
                    encoding="utf-8")
    row = c.run("2026-12", close=True)["E010"]
    assert ("E010", "2026-12-16", "44000", "hire") in c.insured_rows()
    assert cols(row, LABOR_WAGE, EE_LABOR) == ("45800", "527")  # 44000 -> 45800; 45800 x 11.5% x 20% x 15/30 = 526.7
    assert len(c.insured_rows()) == 11


def test_manual_override(tmp_path):
    c = Client(tmp_path)
    c.insured("E004,2027-01-01,40500,manual,調薪\nE004,2027-02-01,52000,manual,\n")
    assert c.run("2026-12")["E004"][LABOR_WAGE] == "40100"
    jan = c.run("2027-01")["E004"]
    assert cols(jan, LABOR_WAGE, EE_LABOR, EE_EMP) == ("42000", "1008", "84")  # February row not yet


@pytest.mark.parametrize("row,message", [
    ("E004,2027-01-15,40500,manual,", "必須係每月 1 日"),
    ("E004,2027/01/01,40500,manual,", "格式錯誤"),
    ("E004,2027-01-01,0,manual,", "必須大於 0"),
    ("E004,2027-01-01,40500,guess,", "source 'guess'"),
    ("X999,2027-01-01,40500,manual,", "不在員工主檔"),
    ("E010,2026-11-01,40500,manual,", "早過到職月份"),
    ("E004,2027-01-01,40500,manual,\nE004,2027-01-01,41000,manual,", "重複"),
])
def test_bad_insured_rows(tmp_path, row, message):
    c = Client(tmp_path)
    c.insured(row + "\n")
    with pytest.raises(PayrollDataError, match=message):
        c.run("2027-01")


# ---------- G. twice-yearly review ----------

def close_dec_and_jan(c, jan_payments=""):
    shutil.copy(DATA / "attendance_2026-12.csv", c.dir)
    c.run("2026-12", close=True)
    c.payments("2027-01", "E011,BONUS,20000,\n" + jan_payments)
    c.run("2027-01", close=True)


def test_february_review(tmp_path):
    c = Client(tmp_path)
    close_dec_and_jan(c)
    report_rows_before = list(c.insured_rows())
    c.run("2027-02")  # trial run: report only
    assert c.insured_rows() == report_rows_before
    report = c.review_report("2027-02")
    # E008: Dec 33333 - 556 personal (sick 278 not subtracted) = 32777; Jan 33333; Nov not in system.
    assert cols(report["E008"], "平均月薪資總額 Average", "新勞保 New Labor", "結果 Outcome") == ("33055", "33300", "調整")
    # E002: (43500 + 45000) / 2 = 44250 -> still 45800
    assert report["E002"]["結果 Outcome"] == "級距不變"
    # E010: December was a partial hire month, so only January counts: 42000, same grade.
    assert cols(report["E010"], "計算月份 Months Used", "平均月薪資總額 Average") == ("2027-01", "42000")
    assert "E011" not in report  # left before the review month

    c.run("2027-02", close=True)
    review_rows = [r for r in c.insured_rows() if r[3] == "review"]
    assert review_rows == [("E008", "2027-03-01", "33055", "review")]
    mar = c.run("2027-03")["E008"]
    assert cols(mar, LABOR_WAGE, EE_LABOR, EE_EMP, ER_OCC, ER_PEN) == ("33300", "799", "67", "50", "1998")


def test_review_counts_back_pay_not_bonus(tmp_path):
    c = Client(tmp_path)
    close_dec_and_jan(c, "E001,BACK_PAY,6000,\nE001,BONUS,100000,\n")
    c.run("2027-02", close=True)
    # (52000 + 58000) / 2 = 55000: 職災 53000 -> 55400
    assert ("E001", "2027-03-01", "55000", "review") in c.insured_rows()


def test_review_counts_overtime_when_mapped(tmp_path):
    c = Client(tmp_path)

    def enable_overtime(cfg):
        for item in cfg["pay_items"]:
            if item["code"] == "OVERTIME":
                item.update(enabled=True, input="payment_instruction")
    c.edit_config(enable_overtime)
    shutil.copy(DATA / "attendance_2026-12.csv", c.dir)
    c.payments("2026-12", "E004,OVERTIME,3000,\n")
    c.run("2026-12", close=True)
    c.payments("2027-01", "E004,OVERTIME,3000,\nE011,BONUS,20000,\n")
    c.run("2027-01", close=True)
    c.run("2027-02", close=True)
    assert ("E004", "2027-03-01", "41500", "review") in c.insured_rows()  # 40100 -> 42000


def test_review_zero_pay_month_counts():
    # January recorded with 0 pay (e.g. unpaid all month) -> January counts as 0.
    from payroll.insurance import review
    config = load_config(CONFIG_PATH)
    e = Employee("T001", "測試", date(2020, 1, 1), D(45000), "x")
    pay = {("2026-12", "T001"): D(45000), ("2027-01", "T001"): D(0)}
    [r] = review([e], "2027-02", pay, [], config)
    assert r.average == D(22500)  # (45000 + 0) / 2


def test_review_counts_recovered_back_pay_in_month_first_paid(tmp_path):
    # December paid back pay 45,000 by mistake; January takes it back: December counts 45,000, not 90,000,
    # and January is not lowered (用戶決定)
    c = Client(tmp_path, "T001,測試,2020-01-01,,45000,000-TEST-1,\n")
    c.payments("2026-12", "T001,BACK_PAY,45000,\n")
    c.run("2026-12", close=True)
    c.payments("2027-01", "T001,BACK_PAY,-45000,員工同意 扣回 12 月多發,2026-12\n")
    c.run("2027-01", close=True)
    c.run("2027-02")
    assert c.review_report("2027-02")["T001"]["平均月薪資總額 Average"] == "45000"


def test_review_average_rounds_half_up(tmp_path):
    c = Client(tmp_path, "T001,測試,2020-01-01,,33333,000-TEST-1,\n")
    c.run("2026-12", close=True)
    c.payments("2027-01", "T001,BACK_PAY,1,\n")
    c.run("2027-01", close=True)
    c.run("2027-02")
    assert c.review_report("2027-02")["T001"]["平均月薪資總額 Average"] == "33334"  # 66667 / 2


def test_review_with_no_closed_months_changes_nothing(tmp_path):
    c = Client(tmp_path)
    c.run("2027-02", close=True)
    assert [r for r in c.insured_rows() if r[3] == "review"] == []
    assert c.review_report("2027-02")["E001"]["結果 Outcome"] == "冇可用月份，不變"


def test_manual_row_wins_over_review(tmp_path):
    c = Client(tmp_path)
    close_dec_and_jan(c)
    with open(c.dir / "insured_salary.csv", "a", encoding="utf-8") as f:
        f.write("E008,2027-03-01,40000,manual,HR 指定\n")
    c.run("2027-02", close=True)
    assert c.review_report("2027-02")["E008"]["結果 Outcome"] == "已有人手紀錄，保留人手"
    assert ("E008", "2027-03-01", "40000", "manual") in c.insured_rows()
    assert not [r for r in c.insured_rows() if r[3] == "review"]


def test_manual_row_added_after_review_wins(tmp_path):
    c = Client(tmp_path)
    close_dec_and_jan(c)
    c.run("2027-02", close=True)
    with open(c.dir / "insured_salary.csv", "a", encoding="utf-8") as f:
        f.write("E008,2027-03-01,40000,manual,HR 指定\n")
    assert c.run("2027-03")["E008"][LABOR_WAGE] == "40100"


def test_closing_review_month_twice_does_not_duplicate(tmp_path):
    c = Client(tmp_path)
    close_dec_and_jan(c)
    c.run("2027-02", close=True)
    c.run("2027-02", close=True)
    assert [r for r in c.insured_rows() if r[3] == "review"] == [("E008", "2027-03-01", "33055", "review")]


def test_non_review_month_has_no_review(tmp_path):
    c = Client(tmp_path)
    close_dec_and_jan(c)
    assert not (c.out / "insured_wage_review_2027-01.csv").exists()
    assert not [r for r in c.insured_rows() if r[3] == "review"]


# ---------- H. config errors ----------

def _set_category(code, value):
    def change(cfg):
        if value is None:
            del cfg["pay_item_classification"]["items"][code]
        else:
            cfg["pay_item_classification"]["items"][code]["insured"] = value
    return change


@pytest.mark.parametrize("change,message", [
    (_set_category("BACK_PAY", None), "BACK_PAY（未分類"),
    (_set_category("BACK_PAY", "FOO"), "勞健保級距 要填 true 或 false"),
    (lambda cfg: cfg["social_insurance"]["leave_in_review_average"].pop("sick"), "leave_in_review_average.sick"),
    (lambda cfg: cfg["social_insurance"].pop("leave_in_review_average"), "每個客戶要確認"),
    (lambda cfg: cfg["social_insurance"].update(occupational_industry_code="99"), "'99'"),
    (lambda cfg: cfg["social_insurance"].pop("occupational_industry_code"), "職災行業別"),
    (lambda cfg: cfg.pop("social_insurance"), "social_insurance"),
])
def test_config_errors(tmp_path, change, message):
    c = Client(tmp_path)
    c.edit_config(change)
    with pytest.raises(PayrollDataError, match=message):
        c.run("2026-12")


def test_disabled_item_needs_no_category(tmp_path):
    c = Client(tmp_path)
    c.edit_config(lambda cfg: cfg["pay_items"].append(  # disabled, no classification row
        {"code": "SHIFT_PAY", "name_zh": "輪班津貼", "name_en": "Shift Pay", "type": "earning", "enabled": False}))
    assert c.run("2026-12")["E001"][NET] == "50855"


def test_industry_choice_changes_occupational_rate(tmp_path):
    c = Client(tmp_path)
    c.edit_config(lambda cfg: cfg["social_insurance"].update(occupational_industry_code="25"))  # 建築工程業 0.57%
    assert c.run("2026-12")["E001"][ER_OCC] == "302"  # 53000 x 0.0057 = 302.1


# ---------- I. leave corrections go back to their month in the review ----------

def test_cancelled_personal_leave_counts_back_in_review(tmp_path):
    # E008's 0.5 day personal leave in December (556 deducted) is cancelled in January.
    # Review: December counts 33333 again, January 33333 -> average 33333, still 34800: no change.
    c = Client(tmp_path)
    shutil.copy(DATA / "attendance_2026-12.csv", c.dir)
    c.run("2026-12", close=True)
    c.write("leave_adjustments_2027-01.csv", "employee_id,leave_date,leave_type,old_days,new_days,note\n"
                                             "E008,2026-12-18,personal,0.5,0,取消\n")
    c.run("2027-01", close=True)
    c.run("2027-02")
    row = c.review_report("2027-02")["E008"]
    assert cols(row, "平均月薪資總額 Average", "結果 Outcome") == ("33333", "級距不變")


# ---------- J. closed months recalculated after a late termination / hire date ----------

PRIOR_INS = "前期保費調整 Prior Insurance Adjustment"
GROSS = "應發合計 Gross Pay"
TOTAL_DED = "扣項合計 Total Deductions"
ER_PRIOR = "雇主前期保費調整 ER Prior Insurance Adjustment"


def set_master(c, old, new):
    path = c.dir / "employees.csv"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def test_late_termination_refunds_premiums(tmp_path):
    # E011 was paid a full December; in January HR says E011 left on 12/15.
    c = Client(tmp_path)
    set_master(c, "2021-04-01,2026-12-15,36000", "2021-04-01,,36000")
    c.run("2026-12", close=True)
    set_master(c, "2021-04-01,,36000", "2021-04-01,2026-12-15,36000")
    row = c.run("2027-01", close=True)["E011"]
    # Charged (full month, 36300): 835 + 73. Should be (15 days): 417 + 36. Refund 455,
    # shown as a negative deduction: a refund of premiums is not pay, so gross stays 0.
    assert row[PRIOR_INS] == "-455" and row[NET] == "455"
    assert row[GROSS] == "0" and row[TOTAL_DED] == "-455"
    # Employer: 勞保 2922->1461, 就保 254->127, 職災 54->27, 墊償 9->5, 勞退 2178->1089
    assert row[ER_PRIOR] == "-2708"
    assert "前期保費調整（2026-12）" in row["備註 Remarks"]
    report = read_csv(c.out / "prior_insurance_adjustments_2027-01.csv")
    assert len(report) == 7  # no voluntary pension, so 7 items change
    # Closing January again does not refund twice; February has nothing left to adjust.
    c.run("2027-01", close=True)
    feb = c.run("2027-02")
    assert "E011" not in feb


def test_late_hire_date_charges_missing_premiums(tmp_path):
    # E010 really started on 12/10, not 12/16: 21 days instead of 15.
    c = Client(tmp_path)
    c.run("2026-12", close=True)
    assert ("E010", "2026-12-16", "42000", "hire") in c.insured_rows()
    set_master(c, "E010,鄭詩涵,2026-12-16", "E010,鄭詩涵,2026-12-10")
    row = c.run("2027-01", close=True)["E010"]
    # 勞保 966 x 21/30 = 676.2 -> 676 (charged 483): +193; 就保 84 x 21/30 = 58.8 -> 59 (charged 42): +17
    assert row[PRIOR_INS] == "210"
    assert row[NET] == str(42000 - 1092 - 210)
    # The hire row follows the corrected hire date (no error, no duplicate).
    assert [r for r in c.insured_rows() if r[0] == "E010"] == [("E010", "2026-12-10", "42000", "hire")]


def test_no_change_means_no_adjustment(tmp_path):
    c = Client(tmp_path)
    c.run("2026-12", close=True)
    reg = c.run("2027-01")
    assert all(r[PRIOR_INS] == "0" for k, r in reg.items() if k != "合計 Total")
    assert read_csv(c.out / "prior_insurance_adjustments_2027-01.csv") == []


def test_premium_adjustment_column_is_with_deductions(tmp_path):
    c = Client(tmp_path)
    headers = list(c.run("2026-12")["E001"])
    assert headers.index(EE_VOL) < headers.index(PRIOR_INS) < headers.index(TOTAL_DED)
    assert headers.index(PRIOR_INS) > headers.index(GROSS)


def test_voluntary_rate_change_is_not_applied_backwards(tmp_path):
    # T001 had 3% in December; from January 6%. December is not charged again.
    c = Client(tmp_path, "T001,測試,2020-01-01,,45000,000-TEST-1,3\n")
    assert c.run("2026-12", close=True)["T001"][EE_VOL] == "1374"  # 45800 x 3%
    set_master(c, "45000,000-TEST-1,3", "45000,000-TEST-1,6")
    row = c.run("2027-01")["T001"]
    assert row[EE_VOL] == "2748" and row[PRIOR_INS] == "0"
    assert read_csv(c.out / "prior_insurance_adjustments_2027-01.csv") == []


def test_voluntary_rate_used_when_other_change_recalculates_month(tmp_path):
    # Late termination 12/15 after the rate went 3% -> 6%: December is redone at 3% for 15 days.
    c = Client(tmp_path, "T001,測試,2020-01-01,,45000,000-TEST-1,3\n")
    c.run("2026-12", close=True)
    (c.dir / "employees.csv").write_text(EMP_HEADER + "T001,測試,2020-01-01,2026-12-15,45000,000-TEST-1,6\n",
                                         encoding="utf-8")
    c.run("2027-01")
    report = {r["項目 Item"]: r for r in read_csv(c.out / "prior_insurance_adjustments_2027-01.csv")}
    assert cols(report["員工勞退自提"], "已計 Charged Before", "應計 Should Be") == ("1374", "687")


def test_late_entered_new_hire_gets_hire_row_and_premiums(tmp_path):
    # E010 joined 12/16 but HR only tells us in January, after December was closed.
    c = Client(tmp_path)
    master = (c.dir / "employees.csv").read_text(encoding="utf-8")
    e010 = next(ln for ln in master.splitlines() if ln.startswith("E010"))
    (c.dir / "employees.csv").write_text(master.replace(e010 + "\n", ""), encoding="utf-8")
    c.run("2026-12", close=True)
    (c.dir / "employees.csv").write_text(master, encoding="utf-8")
    row = c.run("2027-01", close=True)["E010"]
    # December 15 days from the hire date: 勞保 483 + 就保 42 charged now.
    assert row[PRIOR_INS] == "525"
    assert ("E010", "2026-12-16", "42000", "hire") in c.insured_rows()
    assert not [r for r in c.insured_rows() if r[0] == "E010" and r[3] == "opening"]


def test_adjustment_for_employee_not_on_register_stops(tmp_path):
    # E010's hire date moved to after January: December premiums would be refunded,
    # but E010 is not paid in January, so stop instead of recording a refund nobody got.
    c = Client(tmp_path)
    c.run("2026-12", close=True)
    set_master(c, "E010,鄭詩涵,2026-12-16", "E010,鄭詩涵,2027-02-01")
    with pytest.raises(PayrollDataError, match="E010"):
        c.run("2027-01", close=True)
    assert read_csv(c.dir / "prior_insurance_adjustments.csv") == []


def test_employee_deleted_from_master_stops(tmp_path):
    c = Client(tmp_path)
    c.run("2026-12", close=True)
    set_master(c, "E001,陳志明,2019-03-01,,52000,999-0001-000000000001,ADM\n", "")
    c.insured("")  # (insured rows of a deleted employee would also stop the run)
    with pytest.raises(PayrollDataError, match=r"E001（2026-12）"):
        c.run("2027-01")


def test_review_month_with_premium_adjustment(tmp_path):
    # In February E010's hire date is corrected 12/16 -> 12/10. The premium adjustment is a
    # deduction, so it does not change February's pay counted in the review.
    c = Client(tmp_path)
    c.run("2026-12", close=True)
    c.run("2027-01", close=True)
    set_master(c, "E010,鄭詩涵,2026-12-16", "E010,鄭詩涵,2026-12-10")
    row = c.run("2027-02", close=True)["E010"]
    assert row[PRIOR_INS] == "210"
    review_row = c.review_report("2027-02")["E010"]
    # December is a partial hire month (not counted); January 42000.
    assert cols(review_row, "計算月份 Months Used", "平均月薪資總額 Average", "結果 Outcome") == \
        ("2027-01", "42000", "級距不變")
    snap = {r["employee_id"]: r for r in read_csv(c.dir / "snapshots" / "payroll_2027-02.csv")}
    assert snap["E010"]["insurable_pay"] == "42000"


def test_reclosing_month_after_adjustment_changed(tmp_path):
    # January closed with E011 leaving 12/15 (refund 455); HR then says 12/20 and January is closed again.
    c = Client(tmp_path)
    set_master(c, "2021-04-01,2026-12-15,36000", "2021-04-01,,36000")
    c.run("2026-12", close=True)
    set_master(c, "2021-04-01,,36000", "2021-04-01,2026-12-15,36000")
    c.run("2027-01", close=True)
    set_master(c, "2021-04-01,2026-12-15,36000", "2021-04-01,2026-12-20,36000")
    row = c.run("2027-01", close=True)["E011"]
    # 20 days: 勞保 835 x 20/30 = 556.6 -> 557, 就保 73 x 20/30 = 48.6 -> 49 (72.6 x 20/30 = 48.4 -> 48)
    assert row[PRIOR_INS] == "-303"  # (557 - 835) + (48 - 73)
    ledger = [r for r in read_csv(c.dir / "prior_insurance_adjustments.csv") if r["employee_id"] == "E011"]
    assert len(ledger) == 7  # replaced, not added twice
    assert {r["item"]: r["charged_after"] for r in ledger}["ee_labor"] == "557"
    assert "E011" not in c.run("2027-02")


def test_late_entered_hire_who_already_left_gets_hire_row(tmp_path):
    # E099 worked 12/5 - 12/20 but is only entered in January. December premiums are charged
    # in January and the hire row keeps December's insured wage for later corrections.
    c = Client(tmp_path)
    c.run("2026-12", close=True)
    with open(c.dir / "employees.csv", "a", encoding="utf-8") as f:
        f.write("E099,補登,2026-12-05,2026-12-20,40000,000-TEST-99\n")
    row = c.run("2027-01", close=True)["E099"]
    assert row[PRIOR_INS] == "535"  # 40100 x 11.5% x 20% x 16/30 = 491.89 -> 492; 80.2 x 16/30 = 42.77 -> 43
    assert ("E099", "2026-12-05", "40000", "hire") in c.insured_rows()


def test_late_entered_employee_hired_before_system_start_gets_opening_row(tmp_path):
    # E098 joined 11/20, before the system's first month (December), entered in January.
    c = Client(tmp_path)
    c.run("2026-12", close=True)
    with open(c.dir / "employees.csv", "a", encoding="utf-8") as f:
        f.write("E098,補登,2026-11-20,,40000,000-TEST-98\n")
    assert c.run("2027-01", close=True)["E098"][PRIOR_INS] == "1002"  # full December: 922 + 80
    assert [r for r in c.insured_rows() if r[0] == "E098"] == [("E098", "2026-12-01", "40000", "opening")]
