"""Tests for prior-period adjustments (前期調整).

Each test runs whole pay months with --close in its own temporary data
folder, using the demo employees. Expected values are worked out by hand:
  E001 52000: half-pay sick day = 52000 / 30 * 0.5 = 866.67 -> 867
  E002 45000: personal leave day = 45000 / 30 = 1500
  E003 88000: half-pay sick day = 88000 / 30 * 0.5 = 1466.67 -> 1467
              unpaid sick day   = 88000 / 30       = 2933.33 -> 2933
  E011 36000 (left 2026-12-15): half-pay sick day = 600, personal day = 1200
"""

import csv
import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from helpers import ZERO_PREMIUM_CONFIG
from payroll.calculate import PayrollDataError, main

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ZERO_PREMIUM_CONFIG  # insurance rates 0: see tests/helpers.py
EMPLOYEES_PATH = ROOT / "data" / "employees.csv"

ATT_HEADER = "employee_id,leave_date,leave_type,days,note\n"
ADJ_HEADER = "employee_id,leave_date,leave_type,old_days,new_days,note\n"
HIST_HEADER = "employee_id,leave_date,leave_type,days,source,note\n"


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class Payroll:
    """A client's data folder in tmp_path, run month by month."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.out = tmp_path / "out"
        (tmp_path / "employees.csv").write_text(EMPLOYEES_PATH.read_text(encoding="utf-8"), encoding="utf-8")

    def write(self, name, header, body):
        (self.dir / name).write_text(header + body, encoding="utf-8")

    def opening(self, body):
        self.write("leave_history.csv", HIST_HEADER, body)

    def attendance(self, period, body):
        self.write(f"attendance_{period}.csv", ATT_HEADER, body)

    def adjustments(self, period, body):
        self.write(f"leave_adjustments_{period}.csv", ADJ_HEADER, body)

    def set_salary(self, emp_id, new_salary):
        path = self.dir / "employees.csv"
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            parts = line.split(",")
            if parts[0] == emp_id:
                parts[4] = str(new_salary)
                lines[i] = ",".join(parts)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run(self, period, close=True, config=CONFIG_PATH):
        args = ["--period", period, "--config", str(config), "--data-dir", str(self.dir),
                "--output-dir", str(self.out)]
        main(args + (["--close"] if close else []))
        register = {r["員工編號 Employee ID"]: r for r in read_csv(self.out / f"payroll_register_{period}.csv")}
        report = read_csv(self.out / f"prior_adjustments_{period}.csv")
        return register, report


def adj_rows(report, emp_id):
    return [(r["調整月份 Adjusted Period"], r["項目 Item"], r["已扣金額 Deducted Before"],
             r["更正後扣款 Deduction After"], r["前期調整 Adjustment (+補發 / -扣回)"])
            for r in report if r["員工編號 Employee ID"] == emp_id]


ADJ_COL = "前期調整 Prior Period Adjustment"
NET = "實發金額 Net Pay"
REMARKS = "備註 Remarks"


# ---------- the three cases asked for ----------

def test_november_sick_leave_reported_in_december(tmp_path):
    # November closed with no leave. In December, a sick day on 11-10 is reported late.
    # November recalculated: half pay 867 deducted instead of 0 -> recover 867 in December.
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,遲報病假\n")
    reg, report = p.run("2026-12")
    e001 = reg["E001"]
    assert e001[ADJ_COL] == "-867"
    assert e001["應發合計 Gross Pay"] == "51133"
    assert e001[NET] == "51133"
    assert e001[REMARKS] == "前期調整（2026-11）"
    assert adj_rows(report, "E001") == [("2026-11", "病假扣款（半薪）", "0", "867", "-867")]
    assert "遲報病假" in report[0]["原因 Reason"]


def test_cancel_one_day_of_personal_leave_already_deducted(tmp_path):
    # November: E002 personal leave on 11-10, 1500 deducted and closed.
    # December: the leave is cancelled -> pay back 1500.
    p = Payroll(tmp_path)
    p.attendance("2026-11", "E002,2026-11-10,personal,1,\n")
    reg_nov, _ = p.run("2026-11")
    assert reg_nov["E002"]["事假扣款 Personal Leave Deduction"] == "1500"
    p.adjustments("2026-12", "E002,2026-11-10,personal,1,0,HR 更正：當日有返工\n")
    reg, report = p.run("2026-12")
    assert reg["E002"][ADJ_COL] == "1500"
    assert reg["E002"][NET] == "46500"
    assert adj_rows(report, "E002") == [("2026-11", "事假扣款", "1500", "0", "1500")]


def test_late_report_pushes_a_later_closed_month_over_the_cap(tmp_path):
    # E003 hired 2018-01-02 -> sick leave year from 2026-01-02; 28 days used before October.
    # October closed: 10-05 = day 29, half pay 1467.
    # November closed: 11-05 = day 30, half pay 1467.
    # December: a sick day on 10-20 is reported late.
    #   October now: 10-05 day 29 + 10-20 day 30, both half pay = 88000/30*2*0.5 = 2933 -> recover 1466
    #   November now: 11-05 is day 31 -> unpaid 2933 instead of half pay 1467
    #     half pay: +1467 back; unpaid: -2933 -> November total -1466
    #   Total -1466 + 1467 - 2933 = -2932; December net 88000 - 2932 = 85068
    p = Payroll(tmp_path)
    p.opening("E003,2026-06-01,sick,28,opening,上線前\n")
    p.attendance("2026-10", "E003,2026-10-05,sick,1,\n")
    p.run("2026-10")
    p.attendance("2026-11", "E003,2026-11-05,sick,1,\n")
    reg_nov, _ = p.run("2026-11")
    assert reg_nov["E003"]["病假扣款（半薪）Sick Leave Deduction (Half Pay)"] == "1467"

    p.adjustments("2026-12", "E003,2026-10-20,sick,0,1,遲報\n")
    reg, report = p.run("2026-12")
    assert adj_rows(report, "E003") == [
        ("2026-10", "病假扣款（半薪）", "1467", "2933", "-1466"),
        ("2026-11", "病假扣款（半薪）", "1467", "0", "1467"),
        ("2026-11", "病假扣款（無薪）", "0", "2933", "-2933"),
    ]
    nov_reason = [r["原因 Reason"] for r in report if r["調整月份 Adjusted Period"] == "2026-11"][0]
    assert "病假年度累計" in nov_reason
    assert reg["E003"][ADJ_COL] == "-2932"
    assert reg["E003"][NET] == "85068"
    assert reg["E003"][REMARKS] == "前期調整（2026-10、2026-11）"


# ---------- the current month uses the corrected records ----------

def test_late_report_moves_current_month_over_the_cap(tmp_path):
    # 28 used; October closed with 10-05 (day 29). December: 12-03 sick would be day 30 (half pay),
    # but the late-reported 10-20 makes it day 31 -> unpaid 2933.
    p = Payroll(tmp_path)
    p.opening("E003,2026-06-01,sick,28,opening,\n")
    p.attendance("2026-10", "E003,2026-10-05,sick,1,\n")
    p.run("2026-10")
    p.run("2026-11")
    p.attendance("2026-12", "E003,2026-12-03,sick,1,\n")
    p.adjustments("2026-12", "E003,2026-10-20,sick,0,1,\n")
    reg, report = p.run("2026-12")
    assert adj_rows(report, "E003") == [("2026-10", "病假扣款（半薪）", "1467", "2933", "-1466")]
    assert reg["E003"]["病假扣款（無薪）Sick Leave Deduction (Unpaid)"] == "2933"
    assert reg["E003"]["病假扣款（半薪）Sick Leave Deduction (Half Pay)"] == "0"
    assert reg["E003"]["病假年度累計日數 Sick Leave Days This Leave Year"] == "31"
    assert reg["E003"][NET] == str(88000 - 1466 - 2933)


def test_corrected_record_counts_in_later_months(tmp_path):
    # Late report closed in December; January sees 2 sick days in E001's sick leave year.
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,\n")
    p.run("2026-12")
    p.attendance("2027-01", "E001,2027-01-05,sick,1,\n")
    reg, report = p.run("2027-01")
    assert reg["E001"]["病假年度累計日數 Sick Leave Days This Leave Year"] == "2"
    assert report == []  # nothing more to adjust


# ---------- changes and later corrections ----------

def test_change_full_day_to_half_day(tmp_path):
    # Nov: 1 sick day, 867 deducted. Dec: it was only half a day -> 52000/30*0.5*0.5 = 433.33 -> 433; pay back 434
    p = Payroll(tmp_path)
    p.attendance("2026-11", "E001,2026-11-10,sick,1,\n")
    p.run("2026-11")
    p.adjustments("2026-12", "E001,2026-11-10,sick,1,0.5,只係半日\n")
    reg, report = p.run("2026-12")
    assert adj_rows(report, "E001") == [("2026-11", "病假扣款（半薪）", "867", "433", "434")]
    assert reg["E001"][NET] == "52434"


def test_second_correction_compares_with_what_was_already_adjusted(tmp_path):
    # Dec: late report of Nov sick day -> -867 (closed). Jan: it is cancelled after all.
    # Already deducted for November = snapshot 0 + December adjustment 867 -> pay back 867.
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,\n")
    p.run("2026-12")
    p.adjustments("2027-01", "E001,2026-11-10,sick,1,0,取消\n")
    reg, report = p.run("2027-01")
    assert adj_rows(report, "E001") == [("2026-11", "病假扣款（半薪）", "867", "0", "867")]
    assert reg["E001"][NET] == "52867"


def test_closing_the_same_month_twice_does_not_double_count(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,\n")
    p.run("2026-12")
    reg, report = p.run("2026-12")  # closed again with the same sheet
    assert reg["E001"][ADJ_COL] == "-867"
    ledger = read_csv(tmp_path / "prior_adjustments.csv")
    assert len(ledger) == 1
    log = read_csv(tmp_path / "leave_adjustment_log.csv")
    assert len(log) == 1
    # January: no new correction, nothing more to adjust
    _, jan_report = p.run("2027-01")
    assert jan_report == []


def test_uses_salary_of_the_month_being_corrected(tmp_path):
    # November closed at 52000. E001 gets a raise to 60000 in December.
    # The November correction uses 52000 (867), not 60000 (1000).
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.set_salary("E001", 60000)
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,\n")
    reg, report = p.run("2026-12")
    assert adj_rows(report, "E001") == [("2026-11", "病假扣款（半薪）", "0", "867", "-867")]
    assert reg["E001"]["本薪 Base Salary"] == "60000"
    assert reg["E001"][NET] == "59133"


# ---------- employee who has left ----------

def test_left_employee_gets_adjustment_paid_after_leaving(tmp_path):
    # E011 left 12-15; December closed with a personal leave on 12-10 (1200 deducted).
    # January: the leave is cancelled -> 1200 paid, marked 離職後付款.
    p = Payroll(tmp_path)
    p.attendance("2026-12", "E011,2026-12-10,personal,1,\n")
    p.run("2026-12")
    p.adjustments("2027-01", "E011,2026-12-10,personal,1,0,\n")
    reg, _ = p.run("2027-01")
    assert reg["E011"][ADJ_COL] == "1200"
    assert reg["E011"][NET] == "1200"
    assert reg["E011"][REMARKS] == "離職後付款；前期調整（2026-12）"


def test_left_employee_recovery_becomes_outstanding_balance(tmp_path):
    # January: a December sick day of E011 is reported late -> recover 600 with no pay to take it from.
    p = Payroll(tmp_path)
    p.run("2026-12")
    p.adjustments("2027-01", "E011,2026-12-03,sick,0,1,\n")
    reg, _ = p.run("2027-01")
    assert reg["E011"][NET] == "-600"
    assert reg["E011"][REMARKS] == "離職後付款；前期調整（2026-12）；負數實發，記入待扣餘額"
    balances = read_csv(tmp_path / "outstanding_balances.csv")
    assert [(b["employee_id"], b["amount"]) for b in balances] == [("E011", "600")]


# ---------- snapshots ----------

def test_close_saves_snapshot_of_what_was_paid(tmp_path):
    p = Payroll(tmp_path)
    p.attendance("2026-11", "E002,2026-11-10,personal,1,\n")
    p.run("2026-11")
    snap = {r["employee_id"]: r for r in read_csv(tmp_path / "snapshots" / "payroll_2026-11.csv")}
    assert snap["E002"]["monthly_salary"] == "45000"
    assert snap["E002"]["deduction_PERSONAL_LEAVE"] == "1500"
    assert snap["E002"]["net_pay"] == "43500"
    assert snap["E001"]["deduction_SICK_LEAVE_HALF"] == "0"


def test_trial_run_saves_nothing(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,\n")
    p.run("2026-12", close=False)
    assert not (tmp_path / "snapshots" / "payroll_2026-12.csv").exists()
    assert read_csv(tmp_path / "leave_adjustment_log.csv") == []  # only November's (empty) close
    assert read_csv(tmp_path / "prior_adjustments.csv") == []


def test_closed_month_register_is_not_changed(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    snapshot = (tmp_path / "snapshots" / "payroll_2026-11.csv").read_bytes()
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,\n")
    p.run("2026-12")
    assert (tmp_path / "snapshots" / "payroll_2026-11.csv").read_bytes() == snapshot


# ---------- bad adjustment rows ----------

@pytest.mark.parametrize("row, message", [
    ("E001,2026-11-10,sick,0,1,", "未入帳"),                 # November never closed
])
def test_adjusting_a_month_that_was_never_closed_rejected(tmp_path, row, message):
    p = Payroll(tmp_path)
    p.adjustments("2026-12", row + "\n")
    with pytest.raises(PayrollDataError, match=message):
        p.run("2026-12")


@pytest.mark.parametrize("row, message", [
    ("E001,2026-12-03,sick,0,1,", "當月或之後"),
    ("E001,2027-01-03,sick,0,1,", "當月或之後"),
    ("E001,2026-11-10,sick,1,0,", "紀錄上係 0 日"),
    ("E001,2026-11-10,sick,1,1,", "冇嘢要更正"),
    ("E001,2026-11-10,sick,0,1.5,", "0 至 1"),
    ("E001,2026-11-10,sick,0,0.3,", "倍數"),
    ("E001,2026-11-10,annual,0,1,", "假別"),
    ("X999,2026-11-10,sick,0,1,", "不在員工主檔"),
    ("E010,2026-11-10,sick,0,1,", "在職期間"),       # E010 hired 2026-12-16
    ("E001,2026/11/10,sick,0,1,", "日期格式"),
])
def test_bad_adjustment_rows_rejected(tmp_path, row, message):
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.adjustments("2026-12", row + "\n")
    with pytest.raises(PayrollDataError, match=message):
        p.run("2026-12")


def test_same_leave_corrected_twice_in_one_sheet_rejected(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,\nE001,2026-11-10,sick,0,0.5,\n")
    with pytest.raises(PayrollDataError, match="合併成一行"):
        p.run("2026-12")


def test_correction_making_more_than_one_day_on_a_date_rejected(tmp_path):
    p = Payroll(tmp_path)
    p.attendance("2026-11", "E002,2026-11-10,personal,1,\n")
    p.run("2026-11")
    p.adjustments("2026-12", "E002,2026-11-10,sick,0,0.5,\n")
    with pytest.raises(PayrollDataError, match="超過 1 日"):
        p.run("2026-12")


def test_no_adjustment_sheet_means_no_adjustments(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    reg, report = p.run("2026-12")
    assert report == []
    assert reg["E001"][ADJ_COL] == "0"
    # December net total unchanged from the demo without leave: 583833 - 36000 + 18000 (E011 left 12-15)
    # and E010 hired 12-16: 541833 + 22400 + 18000 = 582233
    assert reg["合計 Total"][NET] == "582233"


# ---------- a month cannot be closed again once a later month is closed ----------

def test_closing_an_earlier_month_after_a_later_one_rejected(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.run("2026-12")
    snapshot = (tmp_path / "snapshots" / "payroll_2026-11.csv").read_bytes()
    with pytest.raises(PayrollDataError, match="2026-12 已經入帳，唔可以再入帳較早嘅 2026-11"):
        p.run("2026-11")
    assert (tmp_path / "snapshots" / "payroll_2026-11.csv").read_bytes() == snapshot


def test_trial_run_of_an_earlier_month_still_allowed(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.run("2026-12")
    reg, _ = p.run("2026-11", close=False)
    assert reg["E001"][NET] == "52000"


def test_closing_the_latest_month_again_allowed(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    p.run("2026-11")


# ---------- closed months are recalculated with the rules used at the time ----------

def test_closed_month_recalculated_with_its_own_config(tmp_path):
    # November closed with sick leave at half pay (deduct 0.5 day).
    # From December the client deducts 0.6 day. A late-reported November sick day
    # still uses November's rule: 52000/30*0.5 = 867, not 52000/30*0.6 = 1040.
    # December's own sick day uses the new rule: 1040.
    p = Payroll(tmp_path)
    p.run("2026-11")
    new_config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    new_config["leave"]["sick_leave"]["deduction_ratio_within_cap"] = "0.6"
    new_config_path = tmp_path / "config_new.json"
    new_config_path.write_text(json.dumps(new_config, ensure_ascii=False), encoding="utf-8")
    shutil.copytree(CONFIG_PATH.parent / "calendars", tmp_path / "calendars")  # calendar files sit beside the config
    shutil.copytree(CONFIG_PATH.parent / "statutory", tmp_path / "statutory")
    assert json.loads((tmp_path / "snapshots" / "config_2026-11.json").read_text(encoding="utf-8")) \
        ["leave"]["sick_leave"]["deduction_ratio_within_cap"] == "0.5"

    p.attendance("2026-12", "E001,2026-12-03,sick,1,\n")
    p.adjustments("2026-12", "E001,2026-11-10,sick,0,1,\n")
    reg, report = p.run("2026-12", config=new_config_path)
    assert adj_rows(report, "E001") == [("2026-11", "病假扣款（半薪）", "0", "867", "-867")]
    assert reg["E001"]["病假扣款（半薪）Sick Leave Deduction (Half Pay)"] == "1040"


def test_snapshot_without_its_config_rejected(tmp_path):
    p = Payroll(tmp_path)
    p.run("2026-11")
    (tmp_path / "snapshots" / "config_2026-11.json").unlink()
    with pytest.raises(PayrollDataError, match="缺少入帳時的設定檔"):
        p.run("2026-12")
