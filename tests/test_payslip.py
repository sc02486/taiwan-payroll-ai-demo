"""Payslips (工資明細 PDF): content, amounts, masking, watermark and files.

E901 is a test employee (salary 30,300, hired 2020-01-01, no leave); with the real 2026 rates:
EE labour 697, employment 61, health 470 (total 1,228, net 29,072); employer labour 2,439,
employment 212, occupational 45, arrears fund 8, pension 1,818, health 1,466 (total 5,988).
"""

import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pypdf import PdfReader

from helpers import REAL_CONFIG_COPY
from payroll.calculate import Employee, PayLine, load_config, main
from payroll.common import PayrollDataError
from payroll.insurance import Insurance
from payroll.payslip import build_payslips, mask_account

ROOT = Path(__file__).resolve().parent.parent
D = Decimal
E901 = "E901,測試員工,2020-01-01,,30300,999-0001-000000009901,OPS\n"


def run(tmp_path, employees="", payments=None, periods=None, close=False, config=REAL_CONFIG_COPY,
        period="2026-12", extra_args=()):
    data = tmp_path / "data"
    if not data.exists():
        shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("snapshots", "__pycache__"))
        with open(data / "employees.csv", "a", encoding="utf-8") as f:
            f.write(employees)
        if payments is not None:
            (data / f"payments_{period}.csv").write_text("employee_id,pay_item,amount,note,relates_to\n" + payments,
                                                         encoding="utf-8")
        if periods is not None:
            (data / "employment_periods.csv").write_text(
                "employee_id,hire_date,termination_date,termination_reason,seniority,seniority_note\n" + periods,
                encoding="utf-8")
    out = tmp_path / "out"
    main(["--period", period, "--config", str(config), "--data-dir", str(data), "--output-dir", str(out),
          *(["--close"] if close else []), *extra_args])
    return out / f"payslips_{period}"


def text(folder, emp_id):
    return "\n".join(p.extract_text() for p in PdfReader(folder / f"{emp_id}.pdf").pages)


def value(txt, label):
    """The text on the line after the last line that starts with `label` (the amount column;
    the last, as a section heading can have the same words as its row)."""
    lines = txt.splitlines()
    for i in range(len(lines) - 2, -1, -1):
        if lines[i].strip().startswith(label):
            return lines[i + 1].strip()
    raise AssertionError(f"{label} not in payslip:\n{txt}")


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    """One trial run of the demo data with E901 added."""
    return run(tmp_path_factory.mktemp("demo"), E901)


# ---------- A. content and amounts ----------

def test_full_month_lines_and_totals(demo):
    t = text(demo, "E901")
    assert value(t, "本薪 Base Salary") == "30,300"
    assert value(t, "應發合計 Gross Pay") == "30,300"
    assert value(t, "勞保自付額 Labor Insurance (EE)") == "697"
    assert value(t, "就保自付額 Employment Insurance (EE)") == "61"
    assert value(t, "健保自付額 Health Insurance (EE)") == "470"
    assert value(t, "扣項合計 Total Deductions") == "1,228"
    assert value(t, "實發金額 Net Pay") == "29,072"
    assert value(t, "月薪 Monthly Salary") == "30,300"
    assert value(t, "計薪天數 Paid Days") == "全月 Full month"


def test_employer_contributions_listed_and_not_deducted(demo):
    t = text(demo, "E901")
    assert value(t, "勞保（雇主負擔）ER Labor Insurance") == "2,439"
    assert value(t, "就保（雇主負擔）ER Employment Insurance") == "212"
    assert value(t, "職災保險 ER Occupational Accident Insurance") == "45"
    assert value(t, "積欠工資墊償基金 ER Wage Arrears Fund") == "8"
    assert value(t, "勞退雇主提繳 ER Pension") == "1,818"
    assert value(t, "健保（雇主負擔）ER Health Insurance") == "1,466"
    assert value(t, "雇主負擔合計 Employer Total") == "5,988"
    assert "不自實發金額扣除 Paid by the employer, not deducted from net pay" in t
    assert "29,072" in t and "23,084" not in t


def test_insurance_info(demo):
    t = text(demo, "E901")
    assert value(t, "勞保投保薪資 Labor Insured Salary") == "30,300"
    assert value(t, "健保投保金額 Health Insured Amount") == "30,300"
    assert value(t, "勞退月提繳工資 Pension Wage") == "30,300"
    assert value(t, "勞退自提率 Voluntary Pension Rate") == "0%"
    assert value(t, "健保眷屬人數 NHI Dependants") == "0"
    assert "勞退自提 Voluntary Pension (EE)" not in t


def test_header_e002(demo):
    t = text(demo, "E002")
    assert "示範客戶股份有限公司" in t and "工資明細 Payslip 2026-12" in t
    assert value(t, "計薪月份 Pay Period") == "2026-12"
    assert value(t, "發薪日 Pay Date") == "2026-12-31"
    assert value(t, "員工編號 Employee ID") == "E002"
    assert value(t, "姓名 Name") == "林雅婷"
    assert value(t, "到職日 Hire Date") == "2020-07-15"
    assert value(t, "離職日 Termination Date") == "—"


def test_personal_leave_with_days_and_thousands_separator(demo):
    t = text(demo, "E002")
    assert value(t, "本薪 Base Salary") == "45,000"
    assert value(t, "事假扣款 Personal Leave Deduction（1 日 days）") == "1,500"
    assert value(t, "事假日數 Personal Leave Days") == "1"
    assert "45000" not in t and "1500" not in t


def test_sick_half_pay_and_year_to_date(demo):
    t = text(demo, "E005")
    assert value(t, "病假扣款（半薪） Sick Leave Deduction (Half Pay)（2 日 days）") == "983"
    assert value(t, "病假年度累計日數（含本月）") == "2"
    assert "病假扣款（無薪）" not in t


def test_half_days_rounded_per_item(demo):
    t = text(demo, "E008")
    assert value(t, "事假扣款 Personal Leave Deduction（0.5 日 days）") == "556"
    assert value(t, "病假扣款（半薪） Sick Leave Deduction (Half Pay)（0.5 日 days）") == "278"
    assert value(t, "月薪 Monthly Salary") == "33,333"


# ---------- B. hire, termination, rehire ----------

def test_mid_month_hire(demo):
    t = text(demo, "E010")
    assert value(t, "到職日 Hire Date") == "2026-12-16"
    assert value(t, "計薪天數 Paid Days") == "16 日 days"
    assert value(t, "月薪 Monthly Salary") == "42,000"
    assert value(t, "本薪 Base Salary") == "22,400"
    assert value(t, "事假扣款 Personal Leave Deduction（1 日 days）") == "1,400"


def test_mid_month_termination_no_health(demo):
    t = text(demo, "E011")
    assert value(t, "離職日 Termination Date") == "2026-12-15"
    assert value(t, "計薪天數 Paid Days") == "15 日 days"
    assert value(t, "本薪 Base Salary") == "18,000"
    assert value(t, "勞保自付額 Labor Insurance (EE)") == "417"
    assert value(t, "就保自付額 Employment Insurance (EE)") == "36"
    assert "健保自付額" not in t and "ER Health Insurance" not in t
    assert value(t, "健保投保金額 Health Insured Amount") == "本月不計 None this month"


def test_rehire_same_month_lists_all_dates(tmp_path):
    folder = run(tmp_path, "E902,再入職員工,2026-12-21,,30000,999-0001-000000009902,OPS\n",
                 periods="E902,2026-01-05,2026-12-04,,,\nE902,2026-12-21,,,,\n")
    t = text(folder, "E902")
    assert value(t, "到職日 Hire Date") == "2026-01-05、2026-12-21"
    assert value(t, "離職日 Termination Date") == "2026-12-04"
    assert value(t, "計薪天數 Paid Days") == "15 日 days"
    assert value(t, "本薪 Base Salary") == "15,000"


# ---------- C. special amounts ----------

def test_negative_net_note_and_outstanding_balance(tmp_path):
    folder = run(tmp_path, "E903,已離職員工,2020-01-01,2026-11-30,30000,999-0001-000000009903,OPS\n",
                 payments="E903,BACK_PAY,-1000,員工同意多發扣回 人手核對,2026-11\n")
    t = text(folder, "E903")
    assert value(t, "補發 Back Pay") == "-1,000"
    assert value(t, "應發合計 Gross Pay") == "-1,000"
    assert value(t, "扣項合計 Total Deductions") == "0"
    assert value(t, "實發金額 Net Pay") == "-1,000"
    assert "實發金額為負數：公司先墊，計入待扣餘額" in t
    assert value(t, "本月後尚欠公司 Owed to the company after this pay") == "1,000"
    assert "離職後付款" in t and "本薪 Base Salary" not in t
    assert value(t, "計薪天數 Paid Days").startswith("0 日 days")
    assert value(t, "本月未投保 Not insured this month") == "—"
    assert value(t, "雇主負擔合計 Employer Total") == "0"


def test_balance_recovered_shows_remaining(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("snapshots", "__pycache__"))
    (data / "outstanding_balances.csv").write_text("employee_id,period,amount,note\nE002,2026-10,5000,負數實發\n",
                                                   encoding="utf-8")
    (data / "payments_2026-12.csv").write_text("employee_id,pay_item,amount,note,relates_to\nE002,OFFSET_BALANCE,-2000,扣回\n",
                                               encoding="utf-8")
    t = text(run(tmp_path), "E002")
    assert value(t, "扣回待扣餘額 Recovery of Outstanding Balance") == "2,000"
    assert value(t, "本月後尚欠公司 Owed to the company after this pay") == "3,000"
    t1 = text(tmp_path / "out" / "payslips_2026-12", "E001")
    assert "待扣餘額 Outstanding Balance" not in t1


def test_bonus_tax_and_nhi_supplementary(tmp_path):
    t = text(run(tmp_path, E901, payments="E901,BONUS,150000,年終\n"), "E901")
    assert value(t, "獎金 Bonus") == "150,000"
    assert value(t, "應發合計 Gross Pay") == "180,300"
    assert value(t, "所得稅 Income Tax Withheld") == "7,500"
    assert value(t, "二代健保補充保費 NHI Supplementary Premium") == "608"
    assert value(t, "扣項合計 Total Deductions") == "9,336"
    assert value(t, "實發金額 Net Pay") == "170,964"
    assert value(t, "雇主負擔合計 Employer Total") == "5,988"


def test_zero_items_not_shown(demo):
    t = text(demo, "E901")
    for label in ("獎金", "補發", "前期調整", "前期保費調整", "事假扣款", "病假扣款", "加班費", "伙食",
                  "勞退自提 Voluntary", "所得稅", "二代健保補充保費", "扣回待扣餘額", "待扣餘額 Outstanding"):
        assert label not in t, label


def test_negative_deduction_item_shown_with_minus():
    cfg = load_config(REAL_CONFIG_COPY)
    ln = line(premium_deduction=-100, total_deductions=1128, net=29172)
    slip = build_payslips([ln], cfg, date(2026, 12, 31))[0]
    deductions = dict(next(rows for name, rows, _ in slip.sections if name == "扣除項目 Deductions"))
    assert deductions["前期保費調整 Prior Insurance Adjustment"] == "-100"
    assert deductions["扣項合計 Total Deductions"] == "1,128"


# ---------- D. format, files, protection ----------

def test_bank_account_masked(demo):
    t = text(demo, "E002")
    assert "***-****-********0002" in t
    for secret in ("999-0001-000000000002", "000000000002", "999-0001"):
        assert secret not in t


@pytest.mark.parametrize("account, shown", [
    ("999-0001-000000000002", "***-****-********0002"),
    ("12345", "*2345"),
    ("123", "123"),
    ("", ""),
])
def test_mask_account(account, shown):
    assert mask_account(account) == shown


def test_watermark_trial_only(tmp_path):
    trial = text(run(tmp_path, E901), "E901")
    closed = text(run(tmp_path, close=True), "E901")
    assert "試算 DRAFT" in trial
    assert "試算" not in closed and "DRAFT" not in closed
    assert trial.replace("試算 DRAFT\n", "").replace("試算 DRAFT", "") == closed


def test_one_file_per_employee_and_old_files_removed(tmp_path):
    folder = tmp_path / "out" / "payslips_2026-12"
    folder.mkdir(parents=True)
    (folder / "E999.pdf").write_text("old")
    (folder / "old.txt").write_text("old")
    run(tmp_path)
    files = sorted(p.name for p in folder.iterdir())
    assert files == [f"E{n:03d}.pdf" for n in range(1, 12)]
    names = {"E001": "陳志明", "E002": "林雅婷"}
    t1 = text(folder, "E001")
    assert "E001" in t1 and "E002" not in t1 and names["E002"] not in t1
    assert not (tmp_path / "out" / ".payslips_2026-12.tmp").exists()


def test_fonts_embedded(demo):
    reader = PdfReader(demo / "E002.pdf")
    fonts = reader.pages[0]["/Resources"]["/Font"]
    for ref in fonts.values():
        f = ref.get_object()
        desc = f["/DescendantFonts"][0].get_object()["/FontDescriptor"] if "/DescendantFonts" in f else f.get("/FontDescriptor")
        if desc is not None:
            assert "/FontFile2" in desc.get_object()


def test_special_characters_in_name(tmp_path):
    t = text(run(tmp_path, "E904,A&B <測試>,2020-01-01,,30000,999-0001-000000009904,OPS\n"), "E904")
    assert value(t, "姓名 Name") == "A&B <測試>"


# ---------- totals check ----------

def line(premium_deduction=0, total_deductions=1228, net=29072, gross=30300):
    e = Employee("E901", "測試員工", date(2020, 1, 1), D(30300), "999-0001-000000009901")
    ins = Insurance(days=30, labor_wage=D(30300), ee_labor=D(697), ee_employment=D(61), ee_health=D(470),
                    health_wage=D(30300))
    return PayLine("2026-12", e, None, D(30300), D(gross), D(total_deductions), D(net),
                   insurance=ins, premium_deduction=D(premium_deduction))


def test_totals_mismatch_stops_and_writes_nothing(tmp_path):
    cfg = load_config(REAL_CONFIG_COPY)
    with pytest.raises(PayrollDataError, match=r"E901.*差 72"):
        build_payslips([line(net=29000)], cfg, date(2026, 12, 31))
    with pytest.raises(PayrollDataError, match="E901.*扣除項目合計 1228 ≠ 扣項合計 1300"):
        build_payslips([line(total_deductions=1300, net=29000)], cfg, date(2026, 12, 31))
    assert not (tmp_path / "payslips_2026-12").exists()


def test_run_that_stops_leaves_no_old_payslips(tmp_path):
    folder = run(tmp_path)
    assert folder.exists()
    # an unknown cost centre stops the run at the GL journal, after the old outputs are removed
    with open(tmp_path / "data" / "employees.csv", "a", encoding="utf-8") as f:
        f.write("E905,打錯成本中心,2020-01-01,,30000,999-0001-000000009905,NOPE\n")
    with pytest.raises(PayrollDataError, match="成本中心"):
        run(tmp_path)
    assert not folder.exists()


def test_pay_date_moved_before_holiday(tmp_path):
    cfg_dir = tmp_path / "cfg"
    shutil.copytree(REAL_CONFIG_COPY.parent, cfg_dir)
    path = cfg_dir / REAL_CONFIG_COPY.name
    c = json.loads(path.read_text(encoding="utf-8"))
    c["withholding"]["pay_date"]["day"] = 25
    path.write_text(json.dumps(c, ensure_ascii=False, indent=2), encoding="utf-8")
    t = text(run(tmp_path, config=path), "E002")
    assert value(t, "發薪日 Pay Date") == "2026-12-24"
    assert "2026-12-25" not in t


def test_prior_adjustment_and_employer_prior_premium_lines():
    cfg = load_config(REAL_CONFIG_COPY)
    from dataclasses import replace
    ln = replace(line(gross=30800, net=29572), prior_adjustment=D(500), premium_employer_adjustment=D(-120),
                 remarks=("前期調整 2026-10",))
    slip = build_payslips([ln], cfg, date(2026, 12, 31))[0]
    sections = {name: dict(rows) for name, rows, _ in slip.sections}
    assert sections["收入項目 Earnings"]["前期調整 Prior Period Adjustment"] == "500"
    assert sections["收入項目 Earnings"]["應發合計 Gross Pay"] == "30,800"
    employer = sections["雇主負擔 Employer Contributions"]
    assert employer["前期保費調整（雇主）ER Prior Insurance Adjustment"] == "-120"
    assert employer["雇主負擔合計 Employer Total"] == "-120"  # no employer premiums in this test line
    assert "前期調整 2026-10" in sections["備註 Remarks"]


def test_post_termination_header_shows_last_termination_date(tmp_path):
    folder = run(tmp_path, "E906,離職員工,2020-01-01,2026-11-20,30000,999-0001-000000009906,OPS\n",
                 payments="E906,BONUS,20000,年終\n")
    t = text(folder, "E906")
    assert value(t, "離職日 Termination Date") == "2026-11-20"
    assert value(t, "到職日 Hire Date") == "2020-01-01"


def test_no_transfer_when_net_not_positive(tmp_path):
    folder = run(tmp_path, "E903,已離職員工,2020-01-01,2026-11-30,30000,999-0001-000000009903,OPS\n",
                 payments="E903,BACK_PAY,-1000,員工同意多發扣回 人手核對,2026-11\n")
    t = text(folder, "E903")
    assert "本月不轉帳 No transfer this month" in t and "9903" not in t


def test_no_transfer_reason_when_bank_file_leaves_out(tmp_path):
    folder = run(tmp_path, "E907,同公司帳號,2020-01-01,,30000,999-0009-000000000001,OPS\n")
    t = text(folder, "E907")
    flat = t.replace("\n", "").replace(" ", "")
    assert "本月不轉帳Notransferthismonth（公司另行安排付款" in flat
    assert "000000000001" not in t and "要人手處理" not in flat


def test_every_run_kept_as_a_version_with_log(tmp_path):
    run(tmp_path)
    run(tmp_path, close=True)
    run(tmp_path)  # a trial run after closing keeps the closed payslips
    root = tmp_path / "out" / "versions_2026-12"
    assert sorted(p.name for p in root.iterdir() if p.is_dir()) == ["v0001_試算", "v0002_入帳", "v0003_試算"]
    closed = text(root / "v0002_入帳" / "payslips_2026-12", "E002")
    assert "DRAFT" not in closed
    assert "試算 DRAFT" in text(root / "v0003_試算" / "payslips_2026-12", "E002")
    files = {p.name for p in (root / "v0002_入帳").iterdir()}
    assert {"payslips_2026-12", "bank_2026-12.txt", "bank_2026-12.xml", "bank_summary_2026-12.csv",
            "gl_journal_2026-12.csv", "manifest.csv"} <= files
    import csv, hashlib
    with open(root / "v0002_入帳" / "manifest.csv", encoding="utf-8-sig") as f:
        manifest = list(csv.DictReader(f))
    row = next(r for r in manifest if r["file"] == "payslips_2026-12/E002.pdf")
    assert row["sha256"] == hashlib.sha256((root / "v0002_入帳" / "payslips_2026-12" / "E002.pdf").read_bytes()).hexdigest()
    with open(root / "log.csv", encoding="utf-8-sig") as f:
        log = list(csv.DictReader(f))
    assert [r["version"] for r in log] == ["1", "2", "3"]
    assert [r["run_type"] for r in log] == ["試算", "入帳", "試算"]
    assert log[0]["previous_row_sha256"] == "" and log[1]["previous_row_sha256"] == log[0]["row_sha256"]


def test_close_that_fails_while_saving_leaves_no_official_payslips(tmp_path, monkeypatch):
    run(tmp_path)
    import payroll.calculate as calc

    def broken(*args, **kwargs):
        raise PayrollDataError("快照寫唔到")
    monkeypatch.setattr(calc, "write_snapshot", broken)
    with pytest.raises(PayrollDataError, match="快照"):
        run(tmp_path, close=True)
    assert not (tmp_path / "out" / "payslips_2026-12").exists()
    assert not any("入帳" in p.name for p in (tmp_path / "out" / "versions_2026-12").iterdir())
    out = tmp_path / "out"
    for name in ("bank_2026-12.txt", "bank_2026-12.xml", "bank_summary_2026-12.csv", "gl_journal_2026-12.csv",
                 ".payslips_2026-12.tmp", "versions_2026-12/.staging"):
        assert not (out / name).exists(), name


def test_failed_pdf_leaves_no_temporary_folder(tmp_path, monkeypatch):
    import payroll.payslip as ps
    cfg = load_config(REAL_CONFIG_COPY)
    slips = build_payslips([line()], cfg, date(2026, 12, 31))
    monkeypatch.setattr(ps, "render_pdf", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        ps.write_payslips(tmp_path, "2026-12", slips, cfg, draft=True)
    assert list(tmp_path.iterdir()) == []


# ---------- version log protection ----------

def _log(tmp_path):
    return tmp_path / "out" / "versions_2026-12" / "log.csv"


def _two_runs(tmp_path):
    run(tmp_path)
    run(tmp_path, close=True)
    return tmp_path / "out" / "versions_2026-12"


def _edit_log(tmp_path, change):
    path = _log(tmp_path)
    lines = path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
    path.write_text("".join(change(lines)), encoding="utf-8-sig")


@pytest.mark.parametrize("change", [
    pytest.param(lambda ls: ls[:-1] + [ls[-1].replace(",入帳,", ",試算,")], id="last row edited"),
    pytest.param(lambda ls: ls[:-1], id="last row removed"),
    pytest.param(lambda ls: [ls[0], ls[2]], id="middle row removed"),
    pytest.param(lambda ls: [], id="emptied"),
])
def test_changed_version_log_stops(tmp_path, change):
    _two_runs(tmp_path)
    _edit_log(tmp_path, change)
    with pytest.raises(PayrollDataError, match="log.csv|版本"):
        run(tmp_path)


def test_version_files_changed_or_removed_stop(tmp_path):
    root = _two_runs(tmp_path)
    pdf = root / "v0002_入帳" / "payslips_2026-12" / "E001.pdf"
    pdf.write_bytes(b"junk")
    with pytest.raises(PayrollDataError, match="E001.pdf"):
        run(tmp_path)
    pdf.unlink()
    (root / "v0001_試算" / "extra.pdf").write_bytes(b"x")
    with pytest.raises(PayrollDataError, match="多咗冇紀錄嘅檔案 extra.pdf"):
        run(tmp_path)
    (root / "v0001_試算" / "extra.pdf").unlink()
    shutil.rmtree(root / "v0002_入帳")
    with pytest.raises(PayrollDataError, match="唔見咗"):
        run(tmp_path)


def test_log_removed_or_extra_folder_stops(tmp_path):
    root = _two_runs(tmp_path)
    (root / "v0003_試算").mkdir()
    with pytest.raises(PayrollDataError, match="冇紀錄嘅版本資料夾"):
        run(tmp_path)
    (root / "v0003_試算").rmdir()
    _log(tmp_path).unlink()
    with pytest.raises(PayrollDataError, match="冇 log.csv"):
        run(tmp_path)


def test_log_saved_in_another_encoding_stops(tmp_path):
    _two_runs(tmp_path)
    path = _log(tmp_path)
    path.write_bytes(path.read_text(encoding="utf-8-sig").encode("cp950"))
    with pytest.raises(PayrollDataError, match="UTF-8"):
        run(tmp_path)


def test_record_version_sent_to_client(tmp_path):
    from payroll.run_versions import main as versions_main, read_log
    _two_runs(tmp_path)
    out = str(tmp_path / "out")
    versions_main(["sent", "--period", "2026-12", "--version", "2", "--by", "用戶", "--note", "email 12/31",
                   "--output-dir", out])
    rows = read_log(out, "2026-12")
    assert [(r["version"], r["action"], r["run_type"], r["by"]) for r in rows][-1] == ("2", "已交客戶", "入帳", "用戶")
    with pytest.raises(PayrollDataError, match="冇第 9 版"):
        versions_main(["sent", "--period", "2026-12", "--version", "9", "--by", "用戶", "--output-dir", out])
    run(tmp_path)  # a later run continues the chain; the next version is v3
    assert (tmp_path / "out" / "versions_2026-12" / "v0003_試算").exists()


def test_close_whose_files_fail_after_locking_is_recorded(tmp_path, monkeypatch):
    from payroll.run_versions import read_log
    import payroll.calculate as calc
    run(tmp_path)

    def broken(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(calc, "publish_payslips", broken)
    with pytest.raises(PayrollDataError, match="已入帳.*請再入帳一次"):
        run(tmp_path, close=True)
    rows = read_log(tmp_path / "out", "2026-12")
    assert rows[-1]["action"] == "入帳未完成" and "disk full" in rows[-1]["note"]
    monkeypatch.undo()
    run(tmp_path, close=True)  # closing again gives the official files
    assert (tmp_path / "out" / "versions_2026-12" / "v0002_入帳").exists()
    assert "DRAFT" not in text(tmp_path / "out" / "payslips_2026-12", "E001")


def test_close_stops_before_locking_when_disk_is_short(tmp_path, monkeypatch):
    import payroll.run_versions as rv
    from collections import namedtuple
    run(tmp_path)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(rv.shutil, "disk_usage", lambda p: usage(10, 10, 1000))
    with pytest.raises(PayrollDataError, match="硬碟位唔夠.*未入帳"):
        run(tmp_path, close=True)
    assert not (tmp_path / "data" / "snapshots").exists() or not any((tmp_path / "data" / "snapshots").iterdir())
    out = tmp_path / "out"
    for name in ("bank_2026-12.txt", "bank_2026-12.xml", "bank_summary_2026-12.csv", "gl_journal_2026-12.csv",
                 ".payslips_2026-12.tmp", "versions_2026-12/.staging"):
        assert not (out / name).exists(), name


def test_zero_net_pay_shows_no_transfer():
    cfg = load_config(REAL_CONFIG_COPY)
    slip = build_payslips([line(total_deductions=30300, net=0, premium_deduction=29072)], cfg, date(2026, 12, 31))[0]
    assert dict(slip.header)["入帳銀行帳號 Bank Account"] == "本月不轉帳 No transfer this month"
