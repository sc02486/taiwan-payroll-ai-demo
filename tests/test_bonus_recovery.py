"""Recovering wages already paid (用戶決定, final review).

- 二代健保: a bonus recovered (negative BONUS with relates_to) reduces the bonus of that month;
  the year is recalculated payment by payment and the premium no longer due is refunded in this
  run, for deductions within the last 6 months (扣取及繳納補充保險費辦法第 9 條); older ones get a
  remark (the employee applies to 健保署).
- 扣繳: a recovery does not reduce this run's withholding; the report says same year (refund or
  keep) or earlier year (correct that year's 扣繳憑單).
- 勞基法第 22 條: a negative earning needs 「員工同意」 in the note.
Health insured amount 45,800 -> threshold 183,200; rate 2.11%, half up. Hand-worked by the
test-designer (cases B1-B11, C1-C9, D1-D8).
"""

import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payroll.calculate import PayrollDataError, load_config, main
from payroll.nhi_supplementary import NhiHistory, recovery_refund
from payroll.payments import has_consent, load_payments

from helpers import REAL_CONFIG_COPY

D = Decimal
SUPP = "二代健保補充保費 NHI Supplementary Premium"
NET = "實發金額 Net Pay"
REMARKS = "備註 Remarks"
EMP_HEADER = "employee_id,name,hire_date,termination_date,monthly_salary,bank_account,nhi_dependants\n"
PAY_HEADER = "employee_id,pay_item,amount,note,relates_to\n"


@pytest.fixture(scope="module")
def config():
    return load_config(REAL_CONFIG_COPY)


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class Client:
    def __init__(self, tmp_path, salary=45800):
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.out = tmp_path / "out"
        (self.data / "employees.csv").write_text(EMP_HEADER + f"T001,獎金,2020-01-01,,{salary},x,\n",
                                                 encoding="utf-8")

    def run(self, period, payments="", close=True):
        path = self.data / f"payments_{period}.csv"
        if payments:
            path.write_text(PAY_HEADER + payments, encoding="utf-8")
        main(["--period", period, "--config", str(REAL_CONFIG_COPY), "--data-dir", str(self.data),
              "--output-dir", str(self.out)] + (["--close"] if close else []))
        return read_csv(self.out / f"payroll_register_{period}.csv")[0]

    def snapshot(self, period):
        return read_csv(self.data / "snapshots" / f"payroll_{period}.csv")[0]


def remarks(row):
    return next((v for k, v in row.items() if k.startswith("備註")), "")


# ---------- B. 二代健保 refund ----------

def test_user_example_split_by_month(tmp_path):
    # Jan 200,000 (354); Mar 50,000 (1,055); May recovers 50,000 of March and 10,000 of January.
    c = Client(tmp_path)
    assert c.run("2026-01", "T001,BONUS,200000,,\n")[SUPP] == "354"
    assert c.run("2026-03", "T001,BONUS,50000,,\n")[SUPP] == "1055"
    no_recovery = c.run("2026-05", close=False)
    row = c.run("2026-05", "T001,BONUS,-50000,員工同意追回 3 月獎金,2026-03\n"
                           "T001,BONUS,-10000,員工同意追回 1 月獎金,2026-01\n", close=False)
    # Jan 190,000 -> 6,800 x 2.11% = 143; Mar 0. 1,409 - 143 = 1,266 back.
    assert row[SUPP] == "-1266"
    assert D(row[NET]) == D(no_recovery[NET]) - 60000 + 1266
    assert "退還多扣二代健保補充保費" in remarks(row)


def test_recovery_more_than_that_months_bonus(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")
    c.run("2026-03", "T001,BONUS,50000,,\n")
    # March paid 95,800 in all (salary + bonus): within the cap (用戶決定: check against the month's gross).
    # 二代健保: March's bonus back to 0; the other 10,000 is not guessed
    row = c.run("2026-05", "T001,BONUS,-60000,員工同意追回,2026-03\n", close=False)
    assert row[SUPP] == "-1055"
    assert "2026-03 獎金 10000 超過" in remarks(row)
    # more than March paid in all: stops
    with pytest.raises(PayrollDataError, match="2026-03 實際發放工資 95800"):
        c.run("2026-05", "T001,BONUS,-95801,員工同意追回,2026-03\n", close=False)


def test_rounding_and_second_recovery(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")
    # 188,200: 5,000 x 2.11% = 105.5 -> 106; 354 - 106 = 248
    assert c.run("2026-04", "T001,BONUS,-11800,員工同意,2026-01\n")[SUPP] == "-248"
    assert c.snapshot("2026-04")["nhi_recovered"] == "2026-01:11800"
    # 183,200: 0 due; 106 still charged -> 106 back
    assert c.run("2026-05", "T001,BONUS,-5000,員工同意,2026-01\n")[SUPP] == "-106"
    assert c.run("2026-06", "T001,BONUS,-1000,員工同意,2026-01\n")[SUPP] == "0"  # nothing left to refund


def test_later_bonus_counts_net_year_to_date(tmp_path):
    c = Client(tmp_path)
    assert c.run("2026-01", "T001,BONUS,190000,,\n")[SUPP] == "143"
    assert c.run("2026-03", "T001,BONUS,-20000,員工同意,2026-01\n")[SUPP] == "-143"
    # year to date 170,000: 190,000 - 183,200 = 6,800 -> 143 (not 20,000 x 2.11% = 422)
    assert c.run("2026-06", "T001,BONUS,20000,,\n")[SUPP] == "143"


def test_bonus_and_recovery_in_same_run(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")  # 354
    row = c.run("2026-05", "T001,BONUS,30000,,\nT001,BONUS,-20000,員工同意,2026-01\n")
    # Jan 180,000 -> 0 (354 back); May 30,000 on 180,000: 26,800 x 2.11% = 565.48 -> 565
    assert row[SUPP] == str(565 - 354)


@pytest.mark.parametrize("month,supp,note", [
    ("2026-07", "-354", ""),  # 6th month after January: still refunded
    ("2026-08", "0", "員工要自己向健保署申請退費"),
])
def test_six_month_window(tmp_path, month, supp, note):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")
    row = c.run(month, "T001,BONUS,-20000,員工同意,2026-01\n", close=False)
    assert row[SUPP] == supp
    assert note in remarks(row)
    if note:
        assert "多扣 354" in remarks(row)


def test_mixed_window_split_per_payment(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")
    c.run("2026-03", "T001,BONUS,50000,,\n")
    row = c.run("2026-08", "T001,BONUS,-50000,員工同意,2026-03\nT001,BONUS,-10000,員工同意,2026-01\n", close=False)
    assert row[SUPP] == "-1055"  # March deduction within Apr-Sep
    assert "2026-01 扣嘅補充保費多扣 211" in remarks(row)  # January: Feb-Jul has passed


def test_no_premium_no_refund(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,100000,,\n")
    row = c.run("2026-03", "T001,BONUS,-10000,員工同意,2026-01\n", close=False)
    assert row[SUPP] == "0"
    assert "二代健保" not in remarks(row)


def test_no_bonus_on_record_for_that_month(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")
    with pytest.raises(PayrollDataError, match="系統冇 2026-02 嘅入帳紀錄"):
        c.run("2026-03", "T001,BONUS,-10000,員工同意,2026-02\n", close=False)
    # checked by hand (paid before this system): runs; 二代健保 cannot find the bonus, so by hand
    row = c.run("2026-03", "T001,BONUS,-10000,員工同意 人手核對,2026-02\n", close=False)
    assert row[SUPP] == "0" and "2026-02 獎金 10000 超過系統紀錄" in remarks(row)


def test_recovery_reduces_employer_salary(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")
    c.run("2026-03", "T001,BONUS,-20000,員工同意,2026-01\n", close=False)
    company = {r["員工編號 Employee ID"]: r["姓名 Name"] for r in read_csv(c.out / "nhi_supplementary_2026-03.csv")
               if r["員工編號 Employee ID"]}
    assert company["薪資總額 Salary Total"] == str(45800 - 20000)


def test_previous_year_bonus_uses_that_years_payments(config):
    history = NhiHistory([("2026-12", "T", date(2026, 12, 31), D(200000))], {}, [],
                         {("2026-12", "T"): D(183200)}, [])
    assert recovery_refund(history, "T", "2027-01", [("2026-12", D(20000))], config) == (D(354), [])


def test_threshold_of_original_payment(config):
    # Mar charged with threshold 160,400 (insured 40,100); May's threshold does not matter
    history = NhiHistory([("2026-01", "T", date(2026, 1, 30), D(100000)),
                          ("2026-03", "T", date(2026, 3, 31), D(100000))], {}, [],
                         {("2026-01", "T"): D(183200), ("2026-03", "T"): D(160400)}, [])
    # before: 39,600 -> 836; after Mar 70,000: 9,600 -> 203
    assert recovery_refund(history, "T", "2026-05", [("2026-03", D(30000))], config) == (D(633), [])


def test_old_snapshot_without_threshold_uses_insured_amount(config):
    history = NhiHistory([("2026-01", "T", date(2026, 1, 30), D(200000))],
                         {("2026-01", "T"): D(45800)}, [], {}, [])
    assert recovery_refund(history, "T", "2026-03", [("2026-01", D(20000))], config) == (D(354), [])
    history = NhiHistory([("2026-01", "T", date(2026, 1, 30), D(200000))], {}, [], {}, [])
    refund, notes = recovery_refund(history, "T", "2026-03", [("2026-01", D(20000))], config)
    assert refund == 0 and "冇記低補充保費門檻" in notes[0]


# ---------- C. withholding report ----------

def test_withholding_note_same_year(tmp_path):
    c = Client(tmp_path, salary=50000)
    c.run("2026-03", "T001,BACK_PAY,5000,\n")
    c.run("2026-05", "T001,BACK_PAY,-5000,多發 3 月薪 員工同意扣回,2026-03\n", close=False)
    row = read_csv(c.out / "withholding_2026-05.csv")[0]
    assert row["追回已發薪資 Wages Recovered"] == "BACK_PAY -5000（2026-03 發）：同年度：年底扣繳憑單填淨額，多扣嘅稅要人手處理"
    assert row["扣繳合計 Total Tax"] == "2500"  # 50,000 x 5%: the recovery does not reduce it


def test_withholding_note_earlier_year(tmp_path):
    c = Client(tmp_path, salary=50000)
    c.run("2026-01", "T001,BACK_PAY,-5000,員工同意 人手核對,2025-12\nT001,BACK_PAY,-3000,員工同意 人手核對,2025-11\n",
          close=False)
    row = read_csv(c.out / "withholding_2026-01.csv")[0]
    assert row["追回已發薪資 Wages Recovered"].count("要更正 2025 年度扣繳憑單") == 2


def test_offset_balance_not_in_withholding_note(tmp_path):
    c = Client(tmp_path, salary=50000)
    (c.data / "outstanding_balances.csv").write_text("employee_id,period,amount,note\nT001,2026-04,1000,\n",
                                                     encoding="utf-8")
    c.run("2026-05", "T001,OFFSET_BALANCE,-1000,,\n", close=False)
    assert read_csv(c.out / "withholding_2026-05.csv")[0]["追回已發薪資 Wages Recovered"] == ""


# ---------- C/D. payment file rules ----------

def load(tmp_path, config, body, period="2026-05"):
    path = Path(tmp_path) / "payments.csv"
    path.write_text(PAY_HEADER + body, encoding="utf-8")
    return load_payments(path, {"T001"}, config, period)


@pytest.mark.parametrize("body", [
    "T001,BACK_PAY,-5000,員工同意扣回 3 月多發,2026-03\n",
    "T001,BACK_PAY,5000,,\n",  # positive: nothing needed
    "T001,OFFSET_BALANCE,-1000,,\n",  # a deduction, not wages recovered
    "T001,BACK_PAY,-5000,員工同意 3月,2026-03\nT001,BACK_PAY,-5000,員工同意 4月,2026-04\n",
])
def test_payment_rows_accepted(tmp_path, config, body):
    load(tmp_path, config, body)


@pytest.mark.parametrize("body,message", [
    ("T001,BACK_PAY,-5000,扣回3月多發,2026-03\n", "勞基法第 22 條"),
    ("T001,BACK_PAY,-5000,,2026-03\n", "員工同意"),
    ("T001,BONUS,-60000,,2026-03\n", "員工同意"),
    ("T001,BACK_PAY,-5000,未經員工同意,2026-03\n", "員工同意"),
    ("T001,BACK_PAY,-5000,員工同意？待確認,2026-03\n", "員工同意"),
    ("T001,BACK_PAY,-5000,員工同意,\n", "relates_to"),
    ("T001,BONUS,-60000,員工同意,\n", "relates_to"),
    ("T001,BACK_PAY,-5000,員工同意,2026/03\n", "YYYY-MM"),
    ("T001,BACK_PAY,-5000,員工同意,2026-3\n", "YYYY-MM"),
    ("T001,BACK_PAY,-5000,員工同意,2026-13\n", "YYYY-MM"),
    ("T001,BACK_PAY,-5000,員工同意,202603\n", "YYYY-MM"),
    ("T001,BACK_PAY,-5000,員工同意,2026-06\n", "要早過今個計薪月份"),
    ("T001,BACK_PAY,-5000,員工同意,2026-05\n", "要早過今個計薪月份"),
    ("T001,BACK_PAY,-5000,員工同意,2026-03\nT001,BACK_PAY,-5000,員工同意,2026-03\n", "重複"),
])
def test_payment_rows_refused(tmp_path, config, body, message):
    with pytest.raises(PayrollDataError, match=message):
        load(tmp_path, config, body)


@pytest.mark.parametrize("note,ok", [
    ("員工同意扣回", True), ("經員工同意", True), ("员工同意", True), ("員工已同意", True), ("主管同意扣回", False),
    ("經理已同意，員工不知情", False), ("員工不同意", False),
    ("員工未同意", False), ("冇員工同意", False), ("同意", False), ("員工同意?", False),
    ("主管同意，非員工同意", False), ("員工反對，不是員工同意", False), ("員工同意書未簽", False), ("員工拒絕", False),
])
def test_consent_words(note, ok):
    assert has_consent(note) is ok


# ---------- payroll-reviewer findings ----------

def test_report_shows_charge_and_refund(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")
    c.run("2026-05", "T001,BONUS,30000,,\nT001,BONUS,-20000,員工同意,2026-01\n", close=False)
    row = read_csv(c.out / "nhi_supplementary_2026-05.csv")[0]
    assert (row["本次應扣 Charge"], row["退還（追回獎金）Refund"], row["個人補充保費 Individual Premium"]) == \
        ("565", "354", "211")


def test_employer_overpaid_when_difference_already_zero(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")  # employer: (245,800 - 45,800) x 2.11% = 4,220
    c.run("2026-03", "T001,BONUS,-20000,員工同意,2026-01\n", close=False)
    company = {r["員工編號 Employee ID"]: r["姓名 Name"] for r in read_csv(c.out / "nhi_supplementary_2026-03.csv")
               if r["員工編號 Employee ID"]}
    assert company["雇主負擔補充保費 Employer Premium"] == "0"
    assert company["原本月份有繳嘅部分 Charged Earlier"] == "20000"  # January difference 200,000 > 0
    assert company["本月已抵 Offset This Month"] == "0"
    assert company["之前多繳（要人手向健保署處理）Overpaid Earlier"] == "422"  # 20,000 x 2.11%


def test_same_recovery_again_in_later_month_stops(tmp_path):
    c = Client(tmp_path)
    c.run("2026-01", "T001,BONUS,200000,,\n")
    c.run("2026-05", "T001,BONUS,-20000,員工同意,2026-01\n")
    with pytest.raises(PayrollDataError, match="已經喺 2026-05 扣回過"):
        c.run("2026-06", "T001,BONUS,-20000,員工同意,2026-01\n", close=False)
    c.run("2026-06", "T001,BONUS,-20000,員工同意 非重複：另一筆多發,2026-01\n", close=False)


def test_monthly_item_recovery_does_not_reduce_withholding(tmp_path):
    from payroll.calculate import Employee, calculate_employee
    from payroll.payments import Payment
    import json, shutil
    folder = tmp_path / "cfg"
    shutil.copytree(REAL_CONFIG_COPY.parent / "calendars", folder / "calendars")
    shutil.copytree(REAL_CONFIG_COPY.parent / "statutory", folder / "statutory")
    cfg = json.loads(REAL_CONFIG_COPY.read_text(encoding="utf-8"))
    cfg["pay_item_classification"]["items"]["BACK_PAY"]["withholding"] = "MONTHLY"
    (folder / "c.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    config = load_config(folder / "c.json")
    e = Employee("T", "測試", date(2020, 1, 1), D(50000), "x")
    plain = calculate_employee(e, "2026-05", config)
    back = calculate_employee(e, "2026-05", config, payments=[Payment("T", "BACK_PAY", D(-5000), "員工同意", "2026-03")])
    assert back.withholding.total == plain.withholding.total == 2500  # 50,000 x 5%, not 45,000
    assert back.insurable_pay == plain.insurable_pay  # the review adds it to March instead
    assert back.net_pay == plain.net_pay - 5000


def test_review_counts_recovery_in_month_first_paid(config):
    from payroll.insurance import add_back_recoveries
    pay = {("2026-03", "T"): D(55000), ("2026-05", "T"): D(50000)}
    out = add_back_recoveries(pay, [("T", "BACK_PAY", "2026-03", D(-5000)), ("T", "BONUS", "2026-03", D(-9))], config)
    assert out == {("2026-03", "T"): D(50000), ("2026-05", "T"): D(50000)}  # BONUS is not in the insured wage


def test_year_from_recorded_pay_date(config):
    from payroll.withholding import recovery_notes
    # December paid on 2027-01-05 when closed (pay next month then); same tax year as a March 2027 run
    notes = recovery_notes([("BACK_PAY", D(-5000), "2026-12")], date(2027, 3, 31), config,
                           {"2026-12": date(2027, 1, 5)})
    assert "同年度" in notes[0]
    # no calendar for 2024: no crash, asks for a check
    notes = recovery_notes([("BACK_PAY", D(-5000), "2024-12")], date(2026, 5, 29), config)
    assert "搵唔到嗰個月嘅出糧日" in notes[0]
    assert recovery_notes([("OFFSET_BALANCE", D(-1000), "2026-03")], date(2026, 5, 29), config) == []


def test_window_counts_from_pay_dates(config):
    history = NhiHistory([("2026-01", "T", date(2026, 2, 5), D(200000))], {}, [], {("2026-01", "T"): D(183200)}, [])
    # deducted Feb (paid 2/5): Mar-Aug; a July payroll paid 8/5 is still inside, paid 9/5 is not
    assert recovery_refund(history, "T", "2026-07", [("2026-01", D(20000))], config, date(2026, 8, 5)) == (D(354), [])
    refund, notes = recovery_refund(history, "T", "2026-08", [("2026-01", D(20000))], config, date(2026, 9, 5))
    assert refund == 0 and "健保署" in notes[0]


def test_employer_charged_then_offset_now(tmp_path):
    # March charged employer premium on the 5,000; April's positive difference takes it back: nothing to do
    c = Client(tmp_path, salary=45800)
    c.run("2026-03", "T001,BACK_PAY,5000,\n")  # 50,800 - 45,800 = 5,000 > 0: charged 5,000
    c.run("2026-04", "T001,BONUS,100000,,\nT001,BACK_PAY,-5000,員工同意,2026-03\n", close=False)
    company = {r["員工編號 Employee ID"]: r["姓名 Name"] for r in read_csv(c.out / "nhi_supplementary_2026-04.csv")
               if r["員工編號 Employee ID"]}
    assert (company["原本月份有繳嘅部分 Charged Earlier"], company["本月已抵 Offset This Month"],
            company["之前多繳（要人手向健保署處理）Overpaid Earlier"],
            company["本月少繳（要人手向健保署處理）Underpaid This Month"]) == ("5000", "5000", "0", "0")


def test_employer_underpaid_when_original_month_charged_nothing(tmp_path):
    from payroll.nhi_supplementary import compute_employer_supplementary

    class Ins:
        health_wage = D(45800)

    class Line:  # this month: 145,800 paid (after a 20,000 recovery) against 45,800 insured
        salary_paid, insurance, recoveries = D(145800), Ins(), (("BACK_PAY", D(-20000), "2026-05"),)
    r = compute_employer_supplementary([Line()], "2026-06", config_for_test(), date(2026, 6, 30),
                                       {"2026-05": D(-7480)})  # May: nothing charged
    assert (r.charged_earlier, r.offset_now, r.overpaid, r.underpaid) == (D(0), D(20000), D(0), D(422))
    assert "本月少繳約 422" in r.notes[0]


def config_for_test():
    return load_config(REAL_CONFIG_COPY)


def test_recovery_remark_and_review_reminder(tmp_path):
    c = Client(tmp_path)
    c.run("2026-05", "T001,BACK_PAY,20000,\n")
    c.run("2026-08")  # August review used May-July
    row = c.run("2026-09", "T001,BACK_PAY,-20000,員工同意扣回 5 月多發,2026-05\n", close=False)
    assert "扣回已發工資（員工同意） 2026-05 BACK_PAY -20000" in remarks(row)
    assert "2026-05 已用喺 2026-08 投保薪資定期檢討" in remarks(row)


def test_two_rows_share_what_was_paid(tmp_path):
    c = Client(tmp_path)
    c.run("2026-03", "T001,BACK_PAY,5000,\n")
    # March paid 45,800 + 5,000 = 50,800 in all
    with pytest.raises(PayrollDataError, match="最多可以扣回 20800"):
        c.run("2026-05", "T001,BACK_PAY,-30000,員工同意 一,2026-03\nT001,BACK_PAY,-30000,員工同意 二,2026-03\n",
              close=False)


def test_overpaid_salary_taken_back_as_negative_back_pay(tmp_path):
    # December salary overpaid; nothing but salary was paid that month (reviewer: this was blocked)
    c = Client(tmp_path, salary=30900)
    c.run("2026-03")
    row = c.run("2026-04", "T001,BACK_PAY,-3000,多發 3 月薪資 員工同意扣回,2026-03\n", close=False)
    assert "扣回已發工資（員工同意） 2026-03 BACK_PAY -3000" in remarks(row)


def test_closed_month_without_the_employee_always_stops(tmp_path):
    c = Client(tmp_path)
    (c.data / "employees.csv").write_text(EMP_HEADER + "T001,獎金,2020-01-01,,45800,x,\nT002,新人,2026-04-01,,40000,y,\n",
                                         encoding="utf-8")
    c.run("2026-03")  # T002 not employed yet
    with pytest.raises(PayrollDataError, match="2026-03 已入帳但冇發過錢俾呢位員工"):
        c.run("2026-04", "T002,BACK_PAY,-1000,員工同意 人手核對,2026-03\n", close=False)


def test_deduction_with_relates_to_is_not_a_recovery(tmp_path):
    c = Client(tmp_path)
    (c.data / "outstanding_balances.csv").write_text("employee_id,period,amount,note\nT001,2026-02,1000,\n",
                                                     encoding="utf-8")
    c.run("2026-03", "T001,OFFSET_BALANCE,-1000,與獎金互抵,2026-01\n", close=False)  # no check, no stop


def test_employer_counts_earlier_recoveries_of_same_month(config):
    from payroll.nhi_supplementary import compute_employer_supplementary

    class Ins:
        health_wage = D(0)

    class Line:  # November: 200,000 difference before an 80,000 recovery of September
        salary_paid, insurance, recoveries = D(120000), Ins(), (("BACK_PAY", D(-80000), "2026-09"),)
    # September's difference 100,000; October already took back 80,000 of it -> only 20,000 left charged
    r = compute_employer_supplementary([Line()], "2026-11", config, date(2026, 11, 30), {"2026-09": D(100000)},
                                       [("2026-10", "T", "BACK_PAY", "2026-09", D(-80000))])
    assert (r.charged_earlier, r.offset_now, r.underpaid) == (D(20000), D(80000), D(1266))  # 60,000 x 2.11%


def test_employer_unknown_month_gives_no_figures(config):
    from payroll.nhi_supplementary import compute_employer_supplementary

    class Ins:
        health_wage = D(0)

    class Line:
        salary_paid, insurance, recoveries = D(100000), Ins(), (("BONUS", D(-50000), "2025-06"),)
    r = compute_employer_supplementary([Line()], "2026-11", config, date(2026, 11, 30), {}, [])
    assert (r.overpaid, r.underpaid) == (D(0), D(0))
    assert len(r.notes) == 1 and "2025-06 冇記低當月雇主差額" in r.notes[0]


# ---------- cap = wages the month itself paid (用戶決定: after leave, not affected by other months) ----------

def test_cap_not_lowered_by_recovery_of_another_month(tmp_path):
    c = Client(tmp_path, salary=50000)
    c.run("2026-01", "T001,BACK_PAY,10000,\n")
    c.run("2026-02", "T001,BACK_PAY,-10000,員工同意扣回 1 月,2026-01\n")  # February's gross 40,000
    # February itself paid 50,000 salary: taking back 45,000 of it is within the cap
    c.run("2026-03", "T001,BACK_PAY,-45000,員工同意扣回 2 月多發,2026-02\n", close=False)


def test_cap_less_leave_deduction(tmp_path):
    c = Client(tmp_path, salary=30000)
    days = [f"2026-03-{d:02d}" for d in (2, 3, 4, 5, 6, 9, 10, 11, 12, 13, 16, 17, 18, 19, 20)]
    (c.data / "attendance_2026-03.csv").write_text(
        "employee_id,leave_date,leave_type,days,note\n" + "".join(f"T001,{d},personal,1,\n" for d in days),
        encoding="utf-8")
    c.run("2026-03")  # 15 days personal leave: 30,000 - 15,000 = 15,000 paid
    with pytest.raises(PayrollDataError, match="2026-03 實際發放工資 15000"):
        c.run("2026-04", "T001,BACK_PAY,-15001,員工同意,2026-03\n", close=False)
    c.run("2026-04", "T001,BACK_PAY,-15000,員工同意,2026-03\n", close=False)


def late_leave(c, period, day):
    (c.data / f"leave_adjustments_{period}.csv").write_text(
        f"employee_id,leave_date,leave_type,old_days,new_days\nT001,{day},personal,0,1\n", encoding="utf-8")


def test_cap_after_later_leave_correction(tmp_path):
    from payroll.adjustments import load_prior_ledger, load_snapshot_wages
    c = Client(tmp_path, salary=30000)
    c.run("2026-03")
    late_leave(c, "2026-04", "2026-03-02")  # April takes back 1,000 for a March day reported late
    c.run("2026-04")
    assert c.snapshot("2026-04")["gross_pay"] == "29000"
    wages = load_snapshot_wages(c.data / "snapshots", load_prior_ledger(c.data / "prior_adjustments.csv"), "2026-05")
    assert wages["2026-03"]["T001"] == 29000  # March paid 30,000, 1,000 taken back in April
    assert wages["2026-04"]["T001"] == 30000  # April's own pay: the March correction is March's
    with pytest.raises(PayrollDataError, match="最多可以扣回 29000"):
        c.run("2026-05", "T001,BACK_PAY,-29001,員工同意,2026-03\n", close=False)


def test_cap_counts_leave_correction_of_the_same_run(tmp_path):
    c = Client(tmp_path, salary=30000)
    c.run("2026-03")
    late_leave(c, "2026-04", "2026-03-02")  # worked out in the April run itself
    with pytest.raises(PayrollDataError, match="2026-03 實際發放工資 29000"):
        c.run("2026-04", "T001,BACK_PAY,-30000,員工同意,2026-03\n", close=False)
    c.run("2026-04", "T001,BACK_PAY,-29000,員工同意,2026-03\n", close=False)


def test_employer_no_figures_when_order_depends_on_unknown_month(config):
    from payroll.nhi_supplementary import compute_employer_supplementary

    class Ins:
        health_wage = D(20000)

    class Line:  # difference -20,000 after recovering 30,000 of September and 30,000 of 2025-06
        salary_paid, insurance = D(0), Ins()
        recoveries = (("BACK_PAY", D(-30000), "2026-09"), ("BONUS", D(-30000), "2025-06"))
    r = compute_employer_supplementary([Line()], "2026-11", config, date(2026, 11, 30), {"2026-09": D(100000)}, [])
    assert (r.overpaid, r.underpaid, r.charged_earlier, r.offset_now) == (D(0),) * 4
    assert any("未定" in n and "2026-09" in n for n in r.notes)


def test_employer_known_month_figured_with_unknown_one(config):
    from payroll.nhi_supplementary import compute_employer_supplementary

    class Ins:
        health_wage = D(0)

    class Line:  # 50,000 after recovering 80,000 of September and 50,000 of 2025-06 (before the system)
        salary_paid, insurance = D(50000), Ins()
        recoveries = (("BACK_PAY", D(-80000), "2026-09"), ("BONUS", D(-50000), "2025-06"))
    r = compute_employer_supplementary([Line()], "2026-11", config, date(2026, 11, 30), {"2026-09": D(100000)}, [])
    # September: charged 80,000; it lowers this month from 130,000 to 50,000: 80,000 offset, nothing to do
    assert (r.charged_earlier, r.offset_now, r.overpaid, r.underpaid) == (D(80000), D(80000), D(0), D(0))
    assert len(r.notes) == 1 and "2025-06" in r.notes[0] and "其中 50000" in r.notes[0]
