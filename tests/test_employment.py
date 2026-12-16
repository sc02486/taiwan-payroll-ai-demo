"""任職期間 (rehire). Expected amounts follow the test-designer's hand-worked plan for roadmap item 5.

Salary 30,000 -> labour insured 30,300: labour 696.9 / month, employment 60.6 / month (x days / 30,
cut to 4 decimals, rounded half up); health 470 / employer 1,466 for the whole month.
"""

import copy
import csv
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from payroll.calculate import Employee, PayrollDataError, calculate_employee, load_config, load_employees, main
from payroll.employment import (
    Period, attach_periods, load_periods, national_id_hash, three_month_limit, with_seniority,
)
from payroll.leave import LeaveRecord

ROOT = Path(__file__).resolve().parent.parent
from helpers import REAL_CONFIG_COPY  # noqa: E402
CONFIG_PATH = REAL_CONFIG_COPY  # real config without version history: see tests/helpers.py
D = Decimal
EMP_HEADER = "employee_id,name,hire_date,termination_date,monthly_salary,bank_account\n"
PERIOD_HEADER = "employee_id,hire_date,termination_date,termination_reason,seniority,seniority_note\n"
BASE = "本薪 Base Salary"
DAYS = "保險計費日數 Insured Days"
EE_LABOR = "勞保自付額 Labor Insurance (EE)"
EE_EMP = "就保自付額 Employment Insurance (EE)"
EE_HEALTH = "健保自付額 Health Insurance (EE)"
ER_HEALTH = "雇主負擔健保 ER Health Insurance"
REMARKS = "備註 Remarks"
HIRE = "到職日 Hire Date"
SUPP = "二代健保補充保費 NHI Supplementary Premium"
PRIOR_INS = "前期保費調整 Prior Insurance Adjustment"


@pytest.fixture(scope="module")
def config():
    return load_config(CONFIG_PATH)


def P(hire, term=None, seniority="auto", note=""):
    return Period(date.fromisoformat(hire), date.fromisoformat(term) if term else None, "", seniority, note)


def employee(*periods, salary=30000):
    latest = periods[-1]
    e = Employee("T", "測試", latest.hire_date, D(salary), "x", latest.termination_date)
    return attach_periods([e], {"T": list(periods)})[0]


# ---------- 1. validation ----------

def write_periods(tmp_path, body):
    path = tmp_path / "employment_periods.csv"
    path.write_text(PERIOD_HEADER + body, encoding="utf-8")
    return path


@pytest.mark.parametrize("body,message", [
    ("T,2025-01-01,2026-03-31,,,\nT,2026-03-31,,,,\n", "重疊"),
    ("T,2026-05-10,2026-05-01,,,\n", "早過到職日"),
    ("T,2025-01-01,,,,\nT,2026-05-01,2026-08-31,,,\n", "未填離職日，但之後仲有"),
    ("T,2025-01-01,,,,\nT,2026-05-01,,,,\n", "未填離職日，但之後仲有"),
    ("T,2025-01-01,2026-03-31,,,\nT,2026-04-15,,,merge,\n", "seniority_note"),
    ("T,2025-01-01,2026-03-31,,,\nT,2026-04-15,,,separate,\n", "seniority_note"),
    ("T,2025-01-01,2026-03-31,,,\nT,2026-04-15,,,sometimes,x\n", "seniority 'sometimes' 不明"),
])
def test_period_file_errors(tmp_path, body, message):
    with pytest.raises(PayrollDataError, match=message):
        load_periods(write_periods(tmp_path, body))


def test_rehire_next_day_and_auto_with_blank_note_accepted(tmp_path):
    periods = load_periods(write_periods(tmp_path, "T,2025-01-01,2026-03-31,,,\nT,2026-04-01,,,auto,\n"))
    assert [p.hire_date for p in periods["T"]] == [date(2025, 1, 1), date(2026, 4, 1)]


@pytest.mark.parametrize("hire,term", [("2025-01-01", None), ("2026-05-01", "2026-08-31")])
def test_master_dates_must_match_latest_period(hire, term):
    e = Employee("T", "測試", date.fromisoformat(hire), D(30000), "x", date.fromisoformat(term) if term else None)
    with pytest.raises(PayrollDataError, match="唔一致"):
        attach_periods([e], {"T": [P("2025-01-01", "2026-03-31"), P("2026-05-01")]})


def test_period_for_unknown_employee_stops():
    e = Employee("T", "測試", date(2025, 1, 1), D(30000), "x")
    with pytest.raises(PayrollDataError, match="員工主檔冇嘅員工編號：X"):
        attach_periods([e], {"X": [P("2025-01-01")]})


def employees_with_hash(tmp_path, *hashes):
    path = tmp_path / "employees.csv"
    rows = "".join(f"E00{i},x,2020-01-01,,30000,x,{h}\n" for i, h in enumerate(hashes, start=1))
    path.write_text(EMP_HEADER.strip() + ",national_id_hash\n" + rows, encoding="utf-8")
    return load_employees(path)


@pytest.mark.parametrize("value", ["a" * 63, "g" * 64])
def test_bad_hash_stops(tmp_path, value):
    with pytest.raises(PayrollDataError, match="national_id_hash 格式錯誤"):
        employees_with_hash(tmp_path, value)


def test_duplicate_hash_stops(tmp_path):
    h = national_id_hash("A123456789", "test-key")
    with pytest.raises(PayrollDataError, match="E001 同 E002 係同一人.*請客戶合併成一個員工編號"):
        employees_with_hash(tmp_path, h, h.upper())


def test_hash_is_keyed_and_normalised():
    assert national_id_hash(" a123456789 ", "k") == national_id_hash("A123456789", "k")
    assert national_id_hash("A123456789", "k") != national_id_hash("A123456789", "other")
    assert len(national_id_hash("A123456789", "k")) == 64
    with pytest.raises(PayrollDataError, match="PAYROLL_ID_KEY"):
        national_id_hash("A123456789", "")


# ---------- 2. seniority (勞基法第 10 條, 民法第 121 條) ----------

@pytest.mark.parametrize("term,limit", [
    ("2026-03-31", "2026-07-01"), ("2026-01-15", "2026-04-16"),
    ("2026-11-28", "2027-03-01"),  # no 29 Feb: the period ends 28 Feb (民法第 121 條)
    ("2026-11-30", "2027-03-01"),
])
def test_three_month_limit(term, limit):
    assert three_month_limit(date.fromisoformat(term)) == date.fromisoformat(limit)


@pytest.mark.parametrize("first,term,rehire,start", [
    ("2024-07-01", "2026-03-31", "2026-06-30", "2024-07-01"),
    ("2024-07-01", "2026-03-31", "2026-07-01", "2026-07-01"),
    ("2024-07-01", "2026-01-15", "2026-04-15", "2024-07-01"),
    ("2024-07-01", "2026-01-15", "2026-04-16", "2026-04-16"),
    ("2024-07-01", "2026-11-28", "2027-02-28", "2024-07-01"),
    ("2024-07-01", "2026-11-28", "2027-03-01", "2027-03-01"),
])
def test_auto_merge(first, term, rehire, start):
    periods = with_seniority([P(first, term), P(rehire)])
    assert periods[-1].seniority_start == date.fromisoformat(start)


def test_chained_merge_and_override():
    chain = [P("2024-01-01", "2025-06-30"), P("2025-08-01", "2026-03-31"), P("2026-05-01")]
    assert with_seniority(chain)[-1].seniority_start == date(2024, 1, 1)
    chain[1] = P("2025-08-01", "2026-03-31", "separate", "新合約")
    assert with_seniority(chain)[-1].seniority_start == date(2025, 8, 1)


def test_manual_overrides():
    assert with_seniority([P("2020-01-01", "2025-03-31"), P("2026-05-01", None, "merge", "客戶同意")]
                          )[-1].seniority_start == date(2020, 1, 1)
    assert with_seniority([P("2020-01-01", "2026-03-31"), P("2026-04-15", None, "separate", "資遣後重聘")]
                          )[-1].seniority_start == date(2026, 4, 15)


# ---------- 3. same-month leave and rehire ----------

def test_same_month_rehire(config):
    e = employee(P("2025-01-01", "2026-12-10"), P("2026-12-20"))
    ln = calculate_employee(e, "2026-12", config)
    assert (ln.paid_days, ln.base_salary, ln.insurance.days) == (22, D(22000), 21)
    assert (ln.insurance.ee_labor, ln.insurance.ee_employment) == (D(488), D(42))
    assert (ln.insurance.ee_health, ln.insurance.er_health) == (D(470), D(1466))
    assert "同月離職再入職（12/01–12/10、12/20–12/31）" in ln.remarks


def test_same_month_salary_rounded_once(config):
    e = employee(P("2025-01-01", "2026-12-02"), P("2026-12-30"), salary=31000)
    ln = calculate_employee(e, "2026-12", config)
    assert (ln.paid_days, ln.base_salary, ln.insurance.days) == (4, D(4133), 3)


def test_rehire_on_last_day(config):
    e = employee(P("2025-01-01", "2026-12-10"), P("2026-12-31"))
    ln = calculate_employee(e, "2026-12", config)
    assert (ln.base_salary, ln.insurance.days, ln.insurance.ee_labor, ln.insurance.ee_employment) == \
        (D(11000), 11, D(256), D(22))


def test_rehire_next_day_is_a_full_month(config):
    e = employee(P("2025-01-01", "2026-12-10"), P("2026-12-11"))
    ln = calculate_employee(e, "2026-12", config)
    assert (ln.paid_days, ln.base_salary, ln.insurance.days) == (None, D(30000), 30)
    assert (ln.insurance.ee_labor, ln.insurance.ee_employment, ln.insurance.ee_health) == (D(697), D(61), D(470))


def test_leave_in_same_month_gap_stops(config):
    e = employee(P("2025-01-01", "2026-12-10"), P("2026-12-20"))
    with pytest.raises(PayrollDataError, match="不在當月在職期間 12/01–12/10、12/20–12/31"):
        calculate_employee(e, "2026-12", config, leaves=[LeaveRecord("T", date(2026, 12, 15), "personal", D(1))])


# ---------- 4. rehire in a later month ----------

def test_months_before_gap_and_after_rehire(config):
    e = employee(P("2025-01-01", "2026-03-31"), P("2026-06-15"))
    march = calculate_employee(e, "2026-03", config)
    assert (march.base_salary, march.insurance.ee_labor, march.insurance.ee_health) == (D(30000), D(697), D(470))
    june = calculate_employee(e, "2026-06", config)
    assert (june.base_salary, june.insurance.ee_labor, june.insurance.ee_employment, june.insurance.ee_health) == \
        (D(16000), D(372), D(32), D(470))


def test_gap_month_needs_a_payment(config):
    from payroll.calculate import is_paid_this_period
    from payroll.payments import Payment
    e = employee(P("2025-01-01", "2026-03-31"), P("2026-08-03"))
    assert not is_paid_this_period(e, "2026-05")
    with pytest.raises(PayrollDataError, match="之前離職.*冇付款指令"):
        calculate_employee(e, "2026-05", config)
    ln = calculate_employee(e, "2026-05", config, payments=[Payment("T", "BONUS", D(5000))])
    assert ln.post_termination and ln.base_salary == 0 and ln.insurance.days == 0
    assert (ln.insurance.ee_health, ln.supplementary.premium) == (D(0), D(0))
    assert "離職後付款" in ln.remarks


def test_leave_in_gap_month_stops(config):
    from payroll.payments import Payment
    e = employee(P("2025-01-01", "2026-03-31"), P("2026-08-03"))
    with pytest.raises(PayrollDataError, match="請假"):
        calculate_employee(e, "2026-05", config, payments=[Payment("T", "BONUS", D(5000))],
                           leaves=[LeaveRecord("T", date(2026, 5, 12), "personal", D(1))])


# ---------- 5. sick leave cap ----------

def sick_history(dates, source):
    return [LeaveRecord("T", d, "sick", D(1), source) for d in dates]


def feb_sick():
    return [LeaveRecord("T", date(2026, 2, d), "sick", D(1)) for d in (3, 4, 5)]


EARLIER_28 = sick_history([date(2025, 4, 1 + i) for i in range(28)], "2025-04")


def test_anniversary_merged_continues_sick_year(config):
    e = employee(P("2025-03-01", "2026-01-31"), P("2026-02-02"))  # merged (limit 05-01)
    ln = calculate_employee(e, "2026-02", config, leaves=feb_sick(), history=EARLIER_28)
    assert (ln.base_salary, ln.sick_half_pay_deduction, ln.sick_unpaid_deduction) == (D(29000), D(1000), D(1000))


def test_anniversary_separate_starts_again(config):
    e = employee(P("2025-03-01", "2026-01-31"), P("2026-02-02", None, "separate", "新合約"))
    ln = calculate_employee(e, "2026-02", config, leaves=feb_sick(), history=EARLIER_28)
    assert (ln.sick_half_pay_deduction, ln.sick_unpaid_deduction) == (D(1500), D(0))


@pytest.fixture
def calendar_config(config):
    c = copy.deepcopy(config)
    c["leave"]["sick_leave"]["year_basis"] = "calendar_year"
    return c


EARLIER_2026 = sick_history([date(2026, 1, 5) + timedelta(days=i) for i in range(28)], "2026-01")


def test_calendar_year_not_merged_starts_again(calendar_config):
    e = employee(P("2025-01-01", "2026-03-31"), P("2026-08-03"))  # limit 07-01: not merged
    leaves = [LeaveRecord("T", date(2026, 8, d), "sick", D(1)) for d in (4, 5, 6)]
    ln = calculate_employee(e, "2026-08", calendar_config, leaves=leaves, history=EARLIER_2026)
    assert (ln.sick_half_pay_deduction, ln.sick_unpaid_deduction) == (D(1500), D(0))


def test_calendar_year_merged_counts_earlier_leave(calendar_config):
    e = employee(P("2025-01-01", "2026-03-31"), P("2026-06-01"))
    leaves = [LeaveRecord("T", date(2026, 6, d), "sick", D(1)) for d in (2, 3, 4)]
    ln = calculate_employee(e, "2026-06", calendar_config, leaves=leaves, history=EARLIER_2026)
    assert (ln.sick_half_pay_deduction, ln.sick_unpaid_deduction) == (D(1000), D(1000))


# ---------- runs: review, late rehire, 二代健保 ----------

def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class Client:
    def __init__(self, tmp_path, employees, periods=""):
        self.dir = tmp_path / "data"
        self.dir.mkdir()
        self.out = tmp_path / "out"
        self.write("employees.csv", EMP_HEADER + employees)
        if periods:
            self.write("employment_periods.csv", PERIOD_HEADER + periods)

    def write(self, name, text):
        (self.dir / name).write_text(text, encoding="utf-8")

    def payments(self, period, body):
        self.write(f"payments_{period}.csv", "employee_id,pay_item,amount,note\n" + body)

    def run(self, period, close=False):
        main(["--period", period, "--config", str(CONFIG_PATH), "--data-dir", str(self.dir),
              "--output-dir", str(self.out)] + (["--close"] if close else []))
        return {r["員工編號 Employee ID"]: r for r in read_csv(self.out / f"payroll_register_{period}.csv")}

    def insured_rows(self):
        return [(r["employee_id"], r["effective_from"], r["insured_wage"], r["source"])
                for r in read_csv(self.dir / "insured_salary.csv")]


def test_register_shows_rehire(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-12-20,,30000,x\n", "T001,2025-01-01,2026-12-10,辭職,,\nT001,2026-12-20,,,,\n")
    reg = c.run("2026-12")
    r = reg["T001"]
    assert (r[BASE], r[DAYS], r[EE_LABOR], r[EE_HEALTH]) == ("22000", "21", "488", "470")
    assert (r[HIRE], r["離職日 Termination Date"]) == ("2025-01-01、2026-12-20", "2026-12-10")
    assert "同月離職再入職（12/01–12/10、12/20–12/31）" in r[REMARKS]


def test_no_periods_file_keeps_master_dates(tmp_path):
    c = Client(tmp_path, "T001,一般,2026-12-16,,30000,x\n")
    r = c.run("2026-12")["T001"]
    assert (r[BASE], r[HIRE]) == ("16000", "2026-12-16")


def test_review_after_rehire_on_the_first(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-06-01,,30000,x\nT002,在職,2020-01-01,,40000,x\n",
               "T001,2025-01-01,2026-03-31,,,\nT001,2026-06-01,,,,\n")
    c.run("2026-06", close=True)
    c.payments("2026-07", "T001,BACK_PAY,3000,\n")
    c.run("2026-07", close=True)
    c.run("2026-08", close=True)
    rows = c.insured_rows()
    assert ("T001", "2026-06-01", "30000", "hire") in rows
    assert ("T001", "2026-09-01", "31500", "review") in rows  # (30,000 + 33,000) / 2; May not counted


def test_review_after_mid_month_rehire_skips_the_part_month(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-06-15,,30000,x\nT002,在職,2020-01-01,,40000,x\n",
               "T001,2025-01-01,2026-03-31,,,\nT001,2026-06-15,,,,\n")
    c.run("2026-06", close=True)
    c.payments("2026-07", "T001,BACK_PAY,3000,\n")
    c.run("2026-07", close=True)
    c.run("2026-08", close=True)
    assert ("T001", "2026-09-01", "33000", "review") in c.insured_rows()  # July only


def test_rehire_starts_from_salary_at_rehire(tmp_path):
    # first period insured at 45,000 by a manual row; the rehire uses the master salary at rehire
    c = Client(tmp_path, "T001,再入職,2026-06-01,,30000,x\n", "T001,2025-01-01,2026-03-31,,,\nT001,2026-06-01,,,,\n")
    c.write("insured_salary.csv", "employee_id,effective_from,insured_wage,source,note\nT001,2026-01-01,45000,manual,\n")
    r = c.run("2026-06", close=True)["T001"]
    assert r["勞保投保薪資 Labor Insured Salary"] == "30300"
    assert ("T001", "2026-06-01", "30000", "hire") in c.insured_rows()


def test_late_entered_rehire_charges_closed_month(tmp_path):
    c = Client(tmp_path, "T001,再入職,2020-01-01,2026-09-30,30000,x\nT002,在職,2020-01-01,,40000,x\n")
    c.run("2026-11", close=True)
    c.write("employees.csv", EMP_HEADER + "T001,再入職,2026-11-16,,30000,x\nT002,在職,2020-01-01,,40000,x\n")
    c.write("employment_periods.csv", PERIOD_HEADER + "T001,2020-01-01,2026-09-30,,,\nT001,2026-11-16,,,,\n")
    r = c.run("2026-12")["T001"]
    assert r[PRIOR_INS] == "848"  # November 15 days: 348 + 30 + health 470
    report = {x["項目 Item"]: x["差額 Difference"] for x in read_csv(c.out / "prior_insurance_adjustments_2026-12.csv")
              if x["員工編號 Employee ID"] == "T001"}
    assert (report["員工勞保"], report["員工就保"], report["員工健保"], report["雇主健保"]) == \
        ("348", "30", "470", "1466")


def test_nhi_year_to_date_across_periods(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-08-03,,30000,x\n", "T001,2025-01-01,2026-03-31,,,\nT001,2026-08-03,,,,\n")
    c.payments("2026-03", "T001,BONUS,100000,\n")
    assert c.run("2026-03", close=True)["T001"][SUPP] == "0"
    c.payments("2026-12", "T001,BONUS,50000,\n")
    assert c.run("2026-12")["T001"][SUPP] == "608"  # (150,000 - 121,200) x 2.11%


def test_gap_month_bonus_uses_last_insured_amount(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-08-03,,45800,x\n", "T001,2025-01-01,2026-03-31,,,\nT001,2026-08-03,,,,\n")
    c.run("2026-03", close=True)
    c.payments("2026-05", "T001,BONUS,200000,\n")
    r = c.run("2026-05")["T001"]
    assert (r[SUPP], r[EE_HEALTH], r[BASE]) == ("354", "0", "0")  # (200,000 - 183,200) x 2.11%


def test_february_same_month_rehire(config):
    e = employee(P("2025-01-01", "2026-02-10"), P("2026-02-20"))
    ln = calculate_employee(e, "2026-02", config)
    assert (ln.paid_days, ln.base_salary, ln.insurance.days, ln.insurance.ee_health) == (21, D(21000), 21, D(470))


def test_one_day_gap_in_31_day_month(config):
    # salary: 15 + 15 calendar days = 30 (a full month's pay); insurance: 15 + 14 (30-day months) = 29
    e = employee(P("2025-01-01", "2026-12-15"), P("2026-12-17"))
    ln = calculate_employee(e, "2026-12", config)
    assert (ln.paid_days, ln.base_salary, ln.insurance.days) == (30, D(30000), 29)
    assert (ln.insurance.ee_labor, ln.insurance.ee_employment) == (D(674), D(59))


def test_review_row_of_earlier_period_not_used_after_rehire(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-09-20,,30000,x\n",
               "T001,2025-01-01,2026-08-31,,,\nT001,2026-09-20,,,separate,新合約\n")
    c.write("insured_salary.csv", "employee_id,effective_from,insured_wage,source,note\n"
            "T001,2026-09-01,45000,review,2026-08 檢討\n")
    r = c.run("2026-09", close=True)["T001"]
    assert r["勞保投保薪資 Labor Insured Salary"] == "30300"
    assert ("T001", "2026-09-20", "30000", "hire") in c.insured_rows()


def test_late_old_period_and_new_period_both_get_hire_rows(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-12-05,,30000,x\nT002,在職,2020-01-01,,40000,x\n")
    c.run("2026-10", close=True)
    c.run("2026-11", close=True)
    c.write("employment_periods.csv", PERIOD_HEADER + "T001,2026-10-01,2026-10-31,,,\nT001,2026-12-05,,,,\n")
    c.run("2026-12", close=True)
    rows = c.insured_rows()
    assert ("T001", "2026-10-01", "30000", "hire") in rows
    assert ("T001", "2026-12-05", "30000", "hire") in rows


def test_seniority_change_recalculates_closed_sick_leave(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-05-01,,30000,x\n", "T001,2025-01-01,2026-03-31,,,\nT001,2026-05-01,,,,\n")
    history = "".join(f"T001,2026-01-{d:02d},sick,1,opening,\n" for d in
                      (5, 6, 7, 8, 9, 12, 13, 14, 15, 16, 19, 20, 21, 22, 23, 26, 27, 28, 29, 30))
    c.write("leave_history.csv", "employee_id,leave_date,leave_type,days,source,note\n" + history)
    june = (1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 15, 16, 17, 18, 22)
    c.write("attendance_2026-06.csv", "employee_id,leave_date,leave_type,days,note\n"
            + "".join(f"T001,2026-06-{d:02d},sick,1,\n" for d in june))
    r = c.run("2026-06", close=True)["T001"]
    assert (r["病假扣款（半薪）Sick Leave Deduction (Half Pay)"], r["病假扣款（無薪）Sick Leave Deduction (Unpaid)"]) == \
        ("5000", "5000")  # merged: 20 used, 10 days half pay, 5 unpaid
    c.write("employment_periods.csv", PERIOD_HEADER + "T001,2025-01-01,2026-03-31,,,\nT001,2026-05-01,,,separate,新合約\n")
    r = c.run("2026-07")["T001"]
    assert r["前期調整 Prior Period Adjustment"] == "2500"  # 15 days half pay: 7,500 instead of 10,000


def test_review_after_next_day_rehire_compares_with_new_period_wage(tmp_path):
    c = Client(tmp_path, "T001,甲,2025-01-01,,45000,x\n")
    for m in ("2026-05", "2026-06", "2026-07"):
        c.run(m, close=True)
    c.write("employees.csv", EMP_HEADER + "T001,甲,2026-08-01,,30000,x\n")
    c.write("employment_periods.csv", PERIOD_HEADER + "T001,2025-01-01,2026-07-31,,,\nT001,2026-08-01,,,,\n")
    c.run("2026-08", close=True)
    report = read_csv(c.out / "insured_wage_review_2026-08.csv")[0]
    assert (report["原投保薪資 Old Wage"], report["結果 Outcome"]) == ("30000", "調整")
    assert c.run("2026-09")["T001"]["勞保投保薪資 Labor Insured Salary"] == "45800"


def test_snapshot_lists_both_periods_of_the_month(tmp_path):
    c = Client(tmp_path, "T001,再入職,2026-12-20,,30000,x\n", "T001,2025-01-01,2026-12-10,辭職,,\nT001,2026-12-20,,,,\n")
    c.run("2026-12", close=True)
    row = read_csv(c.dir / "snapshots" / "payroll_2026-12.csv")[0]
    assert (row["hire_date"], row["termination_date"]) == ("2025-01-01、2026-12-20", "2026-12-10")


# ---------- salary changes with an effective month (路線圖 10) ----------

def test_salary_in_uses_latest_change_on_or_before_month(tmp_path):
    from dataclasses import replace as _replace
    from decimal import Decimal as D
    from payroll.calculate import Employee
    from payroll.employment import attach_salary_changes, load_salary_changes, salary_in
    path = tmp_path / "salary_changes.csv"
    path.write_text("employee_id,effective_from,monthly_salary,note\n"
                    "E1,2027-01,50000,\nE1,2027-04,52000,\n", encoding="utf-8")
    changes = load_salary_changes(path, {"E1"})
    emp = Employee("E1", "甲", date(2020, 1, 1), D(45000), "123-1234-123456789012")
    (emp,) = attach_salary_changes([emp], changes)
    got = [salary_in(emp, m) for m in ("2026-12", "2027-01", "2027-03", "2027-04", "2027-12")]
    assert got == [D(45000), D(50000), D(50000), D(52000), D(52000)]
    assert salary_in(_replace(emp, salary_history=()), "2027-05") == D(45000)


@pytest.mark.parametrize("row, word", [
    ("E1,2027-13,50000,", "月份"), ("E1,2027-01,0,", "大過 0"), ("E9,2027-01,50000,", "主檔"),
    ("E1,2027-01,50000,\nE1,2027-01,51000,", "已經有一筆"),
])
def test_salary_changes_file_checked(tmp_path, row, word):
    from payroll.common import PayrollDataError
    from payroll.employment import load_salary_changes
    path = tmp_path / "salary_changes.csv"
    path.write_text("employee_id,effective_from,monthly_salary,note\n" + row + "\n", encoding="utf-8")
    with pytest.raises(PayrollDataError, match=word):
        load_salary_changes(path, {"E1"})
