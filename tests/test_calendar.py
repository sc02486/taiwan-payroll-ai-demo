"""Company work calendar: leave may only be taken on the client's working days.

Test cases follow the test-designer's plan for roadmap item 2.
Shared employee T001: hired 2020-01-01, salary 30000 -> one day = 30000 / 30 = 1000.
"""

import csv
import json
import shutil
from pathlib import Path

import pytest

from helpers import ZERO_PREMIUM_CONFIG
from payroll.calculate import PayrollDataError, main

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ZERO_PREMIUM_CONFIG  # insurance rates 0: see tests/helpers.py
CALENDAR_DIR = ROOT / "config" / "calendars"
DATA = ROOT / "data"

EMP_HEADER = "employee_id,name,hire_date,termination_date,monthly_salary,bank_account\n"
EMPLOYEES = EMP_HEADER + (
    "T001,測試一,2020-01-01,,30000,000-TEST-9000001\n"
    "T002,測試二,2026-12-25,,30000,000-TEST-9000002\n"
    "T003,測試三,2020-01-01,2026-12-19,30000,000-TEST-9000003\n"
)
ATT_HEADER = "employee_id,leave_date,leave_type,days,note\n"
ADJ_HEADER = "employee_id,leave_date,leave_type,old_days,new_days,note\n"
CAL_HEADER = "date,type,name\n"
NET = "實發金額 Net Pay"


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class Client:
    """A client folder in tmp_path: config + calendars beside it, data in data/."""

    def __init__(self, tmp_path, employees=EMPLOYEES):
        self.root = tmp_path
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.config_path = tmp_path / "client.json"
        self.config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        self.save_config()
        shutil.copytree(CALENDAR_DIR, tmp_path / "calendars")
        shutil.copytree(CONFIG_PATH.parent / "statutory", tmp_path / "statutory")
        if employees is not None:
            (self.data / "employees.csv").write_text(employees, encoding="utf-8")

    def save_config(self):
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")

    def calendar_file(self, year):
        return self.root / "calendars" / f"client_demo_{year}.csv"

    def edit_calendar(self, year, drop=(), add=""):
        path = self.calendar_file(year)
        lines = path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
        kept = [ln for ln in lines if not any(ln.startswith(d) for d in drop)]
        path.write_text("".join(kept) + add, encoding="utf-8")

    def attendance(self, period, body):
        (self.data / f"attendance_{period}.csv").write_text(ATT_HEADER + body, encoding="utf-8")

    def adjustments(self, period, body):
        (self.data / f"leave_adjustments_{period}.csv").write_text(ADJ_HEADER + body, encoding="utf-8")

    def run(self, period, close=False):
        out = self.root / "out"
        main(["--period", period, "--config", str(self.config_path), "--data-dir", str(self.data),
              "--output-dir", str(out)] + (["--close"] if close else []))
        return {r["員工編號 Employee ID"]: r for r in read_csv(out / f"payroll_register_{period}.csv")}


@pytest.fixture
def client(tmp_path):
    return Client(tmp_path)


# ---------- A. demo data still passes ----------

def run_demo(tmp_path, drop_2027=False):
    c = Client(tmp_path, employees=None)
    for name in ["employees.csv", "attendance_2026-12.csv"]:
        shutil.copy(DATA / name, c.data / name)
    if drop_2027:
        c.calendar_file(2027).unlink()
    reg = c.run("2026-12")
    return int(reg["合計 Total"][NET])


def test_demo_dec_2026_still_passes_with_calendar(tmp_path):
    # Leave dates 12-03, 12-04, 12-10, 12-18, 12-22 are all working days.
    assert run_demo(tmp_path) == 577516


def test_dec_2026_does_not_need_2027_file(tmp_path):
    assert run_demo(tmp_path, drop_2027=True) == 577516


def test_real_demo_config_runs_with_its_own_calendar_folder(tmp_path):
    main(["--period", "2026-12", "--config", str(CONFIG_PATH), "--data-dir", str(DATA),
          "--output-dir", str(tmp_path), "--balances", str(tmp_path / "b.csv")])
    rows = read_csv(tmp_path / "payroll_register_2026-12.csv")
    assert [r[NET] for r in rows if r["員工編號 Employee ID"] == "合計 Total"] == ["577516"]


# ---------- B. attendance sheet ----------

@pytest.mark.parametrize("period,row,words", [
    ("2026-12", "T001,2026-12-25,personal,1,", ["T001", "2026-12-25", "行憲紀念日"]),
    ("2026-12", "T001,2026-12-19,sick,1,", ["T001", "2026-12-19", "週六休息日"]),
    ("2026-12", "T001,2026-12-27,personal,1,", ["2026-12-27", "週日休息日"]),
    ("2026-10", "T001,2026-10-26,personal,1,", ["T001", "2026-10-26", "補假"]),
    ("2026-12", "T001,2026-12-25,personal,0.5,上午事假", ["2026-12-25", "行憲紀念日"]),
    ("2026-10", "T001,2026-10-10,personal,1,", ["2026-10-10", "週六休息日、國慶日"]),
    ("2027-01", "T001,2027-01-01,personal,1,", ["2027-01-01", "開國紀念日"]),
    ("2027-01", "T001,2027-01-02,personal,1,", ["2027-01-02", "週六休息日"]),
])
def test_leave_on_non_working_day_rejected(client, period, row, words):
    client.attendance(period, row + "\n")
    with pytest.raises(PayrollDataError) as err:
        client.run(period)
    for w in words:
        assert w in str(err.value)


def test_all_bad_dates_listed_at_once(client):
    client.attendance("2026-12", "T001,2026-12-25,personal,0.5,\nT001,2026-12-25,sick,0.5,\n"
                                 "T001,2026-12-19,personal,1,\nT001,2026-12-24,personal,1,\n")
    with pytest.raises(PayrollDataError) as err:
        client.run("2026-12")
    msg = str(err.value)
    assert "有 3 項請假日期唔係工作日" in msg
    assert "2026-12-19" in msg and msg.count("2026-12-25") == 2
    assert "2026-12-24" not in msg  # a working day is fine


def test_first_and_last_weekday_of_month_accepted(client):
    client.attendance("2026-12", "T001,2026-12-31,personal,1,\nT001,2026-12-01,personal,1,\n")
    assert client.run("2026-12")["T001"][NET] == "28000"  # 30000 - 1000 - 1000


def test_valid_weekday_leave_amounts_unchanged(client):
    client.attendance("2026-12", "T001,2026-12-24,sick,1,\n")  # Christmas Eve is a working day
    assert client.run("2026-12")["T001"][NET] == "29500"  # 30000 - 1000 * 0.5


# ---------- C. client's own calendar ----------

def test_custom_weekend_workday_accepts_leave(client):
    client.edit_calendar(2026, add="2026-12-19,workday,補班\n")
    client.attendance("2026-12", "T001,2026-12-19,personal,1,\n")
    assert client.run("2026-12")["T001"][NET] == "29000"


def test_custom_removed_holiday_accepts_leave(client):
    client.edit_calendar(2026, drop=["2026-12-25"])
    client.attendance("2026-12", "T001,2026-12-25,personal,0.5,\n")
    assert client.run("2026-12")["T001"][NET] == "29500"


def test_six_day_week_saturday_is_workday(client):
    client.config["calendar"]["weekly_days_off"] = ["Sun"]
    client.save_config()
    client.attendance("2026-12", "T001,2026-12-19,personal,1,\n")
    assert client.run("2026-12")["T001"][NET] == "29000"
    client.attendance("2026-12", "T001,2026-12-20,personal,1,\n")
    with pytest.raises(PayrollDataError, match="週日休息日"):
        client.run("2026-12")


def test_calendar_file_name_read_from_config(client):
    client.config["calendar"]["file_pattern"] = "cal/client_custom_{year}.csv"
    client.save_config()
    (client.root / "cal").mkdir()
    (client.root / "cal" / "client_custom_2026.csv").write_text(
        CAL_HEADER + "2026-12-19,workday,補班\n", encoding="utf-8")
    shutil.rmtree(client.root / "calendars")
    client.attendance("2026-12", "T001,2026-12-19,personal,1,\nT001,2026-12-25,personal,1,\n")
    assert client.run("2026-12")["T001"][NET] == "28000"  # 12-25 not a holiday in this client's file


def test_2025_government_calendar_has_make_up_workday(client):
    # 2025-02-08 (Sat) was 補行上班 in the official calendar.
    client.attendance("2025-02", "T001,2025-02-08,personal,1,\n")
    assert client.run("2025-02")["T001"][NET] == "29000"


def test_2025_labour_day_is_a_holiday_for_private_company(client):
    # Government offices worked on 2025-05-01, but private-company workers had the day off (勞基法第 37 條).
    client.attendance("2025-05", "T001,2025-05-01,personal,1,\n")
    with pytest.raises(PayrollDataError, match="勞動節"):
        client.run("2025-05")


@pytest.mark.parametrize("days_off,message", [
    (["Saturday"], "未知的星期"),
    ([], "weekly_days_off"),
    (["Sat", "Sat"], "重複"),
    (["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "每日"),
])
def test_bad_weekly_days_off_rejected(client, days_off, message):
    client.config["calendar"]["weekly_days_off"] = days_off
    client.save_config()
    with pytest.raises(PayrollDataError, match=message):
        client.run("2026-12")


def test_missing_calendar_config_rejected(client):
    del client.config["calendar"]
    client.save_config()
    with pytest.raises(PayrollDataError, match="calendar"):
        client.run("2026-12")


# ---------- D. year boundary / missing file ----------

def test_jan_2027_uses_2027_file(client):
    client.attendance("2027-01", "T001,2027-01-04,personal,1,\n")
    assert client.run("2027-01")["T001"][NET] == "29000"


def test_missing_2027_file_stops(client):
    client.calendar_file(2027).unlink()
    client.attendance("2027-01", "T001,2027-01-04,personal,1,\n")
    with pytest.raises(PayrollDataError, match=r"缺少 2027 年公司行事曆 .*client_demo_2027\.csv"):
        client.run("2027-01")


def test_month_without_calendar_file_stops_for_the_pay_date(client):
    # the pay date needs the calendar (a pay day on a day off moves to the working day before)
    client.calendar_file(2027).unlink()
    with pytest.raises(PayrollDataError, match="缺少 2027 年公司行事曆"):
        client.run("2027-01")


def test_month_without_leave_and_no_pay_date_shift_does_not_need_calendar_file(client):
    client.calendar_file(2027).unlink()
    client.config["withholding"]["pay_date"]["non_working_day"] = "none"
    client.save_config()
    assert client.run("2027-01")["T001"][NET] == "30000"


# ---------- E. prior-period adjustments ----------

def close_december_with_leave_on_12_25(client):
    """December closed while this client's calendar did not list 12-25 (e.g. before it was set up)."""
    client.edit_calendar(2026, drop=["2026-12-25"])
    client.attendance("2026-12", "T001,2026-12-25,personal,1,\n")
    reg = client.run("2026-12", close=True)
    assert reg["T001"][NET] == "29000"
    shutil.copy(CALENDAR_DIR / "client_demo_2026.csv", client.calendar_file(2026))  # official file again


def close_december_without_leave(client):
    client.run("2026-12", close=True)


def test_adjustment_adding_leave_on_holiday_rejected(client):
    close_december_without_leave(client)
    client.adjustments("2027-01", "T001,2026-12-25,personal,0,1,遲報\n")
    with pytest.raises(PayrollDataError) as err:
        client.run("2027-01")
    msg = str(err.value)
    assert "前期調整輸入表" in msg and "T001" in msg and "2026-12-25" in msg and "行憲紀念日" in msg


def test_adjustment_cancelling_leave_on_holiday_allowed(client):
    close_december_with_leave_on_12_25(client)
    client.adjustments("2027-01", "T001,2026-12-25,personal,1,0,12/25 係假期，取消\n")
    assert client.run("2027-01")["T001"][NET] == "31000"  # 30000 + 1000 given back


def test_adjustment_reducing_holiday_leave_to_half_rejected(client):
    # User's rule: changing to half a day = cancel the day + add half a day; the half day
    # on a holiday is still leave on a non-working day, so it is rejected with a hint.
    close_december_with_leave_on_12_25(client)
    client.adjustments("2027-01", "T001,2026-12-25,personal,1,0.5,\n")
    with pytest.raises(PayrollDataError, match="new_days 改為 0"):
        client.run("2027-01")


def test_adjustment_cancel_and_move_to_working_day(client):
    # Cancel the holiday leave and add the half day on the real date 12-24.
    close_december_with_leave_on_12_25(client)
    client.adjustments("2027-01", "T001,2026-12-25,personal,1,0,\nT001,2026-12-24,personal,0,0.5,\n")
    assert client.run("2027-01")["T001"][NET] == "30500"  # +1000 - 500


def test_adjustment_late_report_on_workday_accepted(client):
    close_december_with_leave_on_12_25(client)
    client.adjustments("2027-01", "T001,2026-12-24,personal,0,1,遲報\n")
    assert client.run("2027-01")["T001"][NET] == "29000"  # 30000 - 1000


def test_adjustment_cancel_does_not_need_year_file(client):
    close_december_with_leave_on_12_25(client)
    client.calendar_file(2026).unlink()
    client.adjustments("2027-01", "T001,2026-12-25,personal,1,0,\n")
    assert client.run("2027-01")["T001"][NET] == "31000"


def test_missing_year_file_for_adjustment_date(client):
    close_december_without_leave(client)
    client.calendar_file(2026).unlink()
    client.adjustments("2027-01", "T001,2026-12-24,personal,0,1,遲報\n")
    with pytest.raises(PayrollDataError, match=r"缺少 2026 年公司行事曆 .*client_demo_2026\.csv"):
        client.run("2027-01")


# ---------- F. opening rows are not checked ----------

def test_opening_rows_on_holiday_ignored(client):
    (client.data / "leave_history.csv").write_text(
        "employee_id,leave_date,leave_type,days,source,note\n"
        "T001,2026-02-17,sick,1,opening,\n"
        "T001,2024-03-01,sick,1,opening,\n", encoding="utf-8")  # no 2024 calendar file
    client.attendance("2026-12", "T001,2026-12-24,sick,1,\n")
    assert client.run("2026-12")["T001"][NET] == "29500"


def test_leave_after_termination_on_holiday_reports_termination(client):
    # T003 left on 12-19; leave on Saturday 12-26 must be reported as "left", not as a day off,
    # so the client is not told to move it to a working day.
    client.attendance("2026-12", "T003,2026-12-26,personal,1,\n")
    with pytest.raises(PayrollDataError) as err:
        client.run("2026-12")
    assert "唔係工作日" not in str(err.value)


def test_bad_file_pattern_rejected(client):
    client.config["calendar"]["file_pattern"] = "calendars/{client}_{year}.csv"
    client.save_config()
    with pytest.raises(PayrollDataError, match="只可以用"):
        client.run("2026-12")


# ---------- G. proration unchanged ----------

def test_hire_and_termination_proration_count_calendar_days(client):
    client.attendance("2026-12", "T003,2026-12-18,personal,1,\n")
    reg = client.run("2026-12")
    assert reg["T002"][NET] == "7000"  # hired on holiday 12-25: 30000 / 30 * 7
    assert reg["T003"][NET] == "18000"  # left on Saturday 12-19: 30000 / 30 * 19 - 1000


# ---------- H. calendar file errors ----------

@pytest.mark.parametrize("content,message", [
    (CAL_HEADER + "2026/12/25,holiday,行憲紀念日\n", "日期格式錯誤 '2026/12/25'"),
    (CAL_HEADER + "2027-01-01,holiday,開國紀念日\n", "唔係 2026 年"),
    (CAL_HEADER + "2026-12-25,off,行憲紀念日\n", "type 'off'"),
    (CAL_HEADER + "2026-12-25,holiday,a\n2026-12-25,holiday,a\n", "2026-12-25 同第 2 行重複"),
    (CAL_HEADER + "2026-12-26,holiday,a\n2026-12-26,workday,b\n", "2026-12-26 同第 2 行重複"),
    (CAL_HEADER + "2026-12-24,workday,補班\n", "本身係工作日"),
    ("date,type\n2026-12-25,holiday\n", "缺少欄位: name"),
])
def test_calendar_file_errors(client, content, message):
    client.calendar_file(2026).write_text(content, encoding="utf-8")
    client.attendance("2026-12", "T001,2026-12-24,personal,1,\n")
    with pytest.raises(PayrollDataError) as err:
        client.run("2026-12")
    assert message in str(err.value)
    assert "client_demo_2026.csv" in str(err.value)


def test_blank_name_allowed(client):
    client.edit_calendar(2026, add="2026-12-19,workday,\n")
    client.attendance("2026-12", "T001,2026-12-19,personal,1,\n")
    assert client.run("2026-12")["T001"][NET] == "29000"


def test_official_files_with_weekend_holiday_rows_are_valid(client):
    # 2026-02-28 and 10-10 fall on Saturday; listing them as holidays is fine.
    client.attendance("2026-12", "T001,2026-12-24,personal,1,\n")
    for year in (2025, 2026, 2027):
        content = client.calendar_file(year).read_text(encoding="utf-8-sig")
        assert content.startswith("date,type,name")
    assert client.run("2026-12")["T001"][NET] == "29000"
