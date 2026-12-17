"""GL 入帳報表：按科目同成本中心嘅分錄，借貸平衡，冇個人資料。"""

import copy
import csv
import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from helpers import REAL_CONFIG_COPY
from payroll.calculate import Employee, PayLine, load_config, main
from payroll.common import PayrollDataError
from payroll.gl import allocate, build_journal, validate_gl_config, write_gl
from payroll.insurance import Insurance, PremiumAdjustment
from payroll.nhi_supplementary import EmployerSupplementary, Supplementary
from payroll.withholding import Withholding

ROOT = Path(__file__).resolve().parent.parent
D = Decimal
CONFIG = load_config(REAL_CONFIG_COPY)


def emp(emp_id, cc=""):
    return Employee(emp_id, f"員工{emp_id}", date(2020, 1, 1), D(30000), "999-0001-1", cost_centre=cc)


def pay(emp_id, cc="", base=30000, earnings=None, deductions=None, leave=(0, 0, 0), prior=0, ins=None,
        tax=0, supp=0, prior_ins=0, er_prior=(), salary_paid=None, net=None):
    earnings, deductions = earnings or {}, deductions or {}
    ins = ins or Insurance()
    payments = {**{k: D(v) for k, v in earnings.items()}, **{k: D(v) for k, v in deductions.items()}}
    gross = D(base) + sum((D(v) for v in earnings.values()), D(0)) + D(prior)
    total_ded = (sum((D(v) for v in leave), D(0)) + sum((D(v) for v in deductions.values()), D(0))
                 + ins.ee_labor + ins.ee_employment + ins.ee_pension + ins.ee_health + D(prior_ins) + D(tax) + D(supp))
    return PayLine("2026-11", emp(emp_id, cc), None, D(base), gross, total_ded,
                   gross - total_ded if net is None else D(net),
                   personal_leave_deduction=D(leave[0]), sick_half_pay_deduction=D(leave[1]),
                   sick_unpaid_deduction=D(leave[2]), payment_amounts=payments, prior_adjustment=D(prior),
                   insurance=ins, premium_deduction=D(prior_ins), premium_employer_adjustment=sum((D(v) for _, v in er_prior), D(0)),
                   premium_adjustments=tuple(PremiumAdjustment(emp_id, "2026-10", "2026-11", item, D(0), D(v))
                                             for item, v in er_prior),
                   withholding=Withholding(monthly_tax=D(tax)), supplementary=Supplementary(premium=D(supp)),
                   salary_paid=D(salary_paid if salary_paid is not None else base))


def journal(lines, supp=None):
    er = EmployerSupplementary(D(0), D(0), D(0), D(0), D(supp)) if supp else None
    return {(j.account, j.cost_centre, "D" if j.debit else "C"): j.debit or j.credit
            for j in build_journal(lines, CONFIG, er)}


def ins(**kw):
    return Insurance(**{k: D(v) for k, v in kw.items()})


# ---------- A. basic, balance, merging ----------

def test_single_employee_full_journal():
    j = journal([pay("E001", "ADM", ins=ins(ee_labor=600, ee_employment=60, ee_health=450, er_labor=2100,
                                             er_employment=210, er_occupational=45, er_arrears=7, er_health=1400,
                                             er_pension=1800))])
    assert j == {("6111", "ADM", "D"): 30000, ("2283", "", "C"): 1110, ("2191", "", "C"): 28890,
                 ("6118", "ADM", "D"): 3762, ("2192", "", "C"): 3762,
                 ("6119", "ADM", "D"): 1800, ("2193", "", "C"): 1800}


def test_cost_centres_and_blank_default():
    j = journal([pay("E001", "ADM"), pay("E002", "SALES", base=45000), pay("E003", "  ", base=60000)])
    assert j == {("6111", "ADM", "D"): 90000, ("6111", "SALES", "D"): 45000, ("2191", "", "C"): 135000}


def test_liabilities_merge_across_cost_centres():
    j = journal([pay("E001", "ADM", ins=ins(ee_labor=600, ee_employment=60, ee_health=450)),
                 pay("E002", "SALES", base=45000, ins=ins(ee_labor=900, ee_employment=90, ee_health=700), tax=500)])
    assert j == {("6111", "ADM", "D"): 30000, ("6111", "SALES", "D"): 45000, ("2283", "", "C"): 2800,
                 ("2284", "", "C"): 500, ("2191", "", "C"): 71700}


def test_earnings_merge_and_bonus():
    j = journal([pay("E002", "SALES", base=45000, earnings={"BACK_PAY": 2000, "BONUS": 10000}, prior=1500)])
    assert j == {("6111", "SALES", "D"): 58500, ("2191", "", "C"): 58500}


# ---------- B. leave deductions and negative amounts ----------

def test_leave_deduction_reduces_expense_per_cost_centre():
    j = journal([pay("E001", "ADM", leave=(2000, 0, 0)), pay("E002", "SALES", base=45000, leave=(0, 750, 0))])
    assert j == {("6111", "ADM", "D"): 30000, ("6111", "ADM", "C"): 2000, ("6111", "SALES", "D"): 45000,
                 ("6111", "SALES", "C"): 750, ("2191", "", "C"): 72250}


def test_each_line_says_what_it_is_made_of(tmp_path):
    # a credit to salary expense is leave deducted, not an error: its description says so
    lines = [pay("E001", "ADM", leave=(2000, 500, 0), ins=ins(ee_labor=600, er_labor=2100, er_pension=1800), tax=300),
             pay("E002", "ADM", base=45000, earnings={"BONUS": 5000})]
    items = {(j.account, j.cost_centre, "D" if j.debit else "C"): j.items for j in build_journal(lines, CONFIG, None)}
    assert items[("6111", "ADM", "D")] == ("本薪", "獎金")
    assert items[("6111", "ADM", "C")] == ("事假扣款", "病假扣款（半薪）")
    assert items[("6118", "ADM", "D")] == ("勞保（雇主）",) and items[("6119", "ADM", "D")] == ("勞退（雇主）",)
    assert items[("2191", "", "C")] == ("實發薪資",) and items[("2283", "", "C")] == ("勞保自付額",)
    path, _ = write_gl(tmp_path, "2026-11", build_journal(lines, CONFIG, None), CONFIG, "試算")
    rows = list(csv.reader(path.read_text(encoding="utf-8-sig").splitlines()))
    credit_6111 = [r for r in rows if r[2:3] == ["6111"] and r[6]]
    assert credit_6111 == [["2026-11-30", "DEMO001-2026-11", "6111", "薪資支出", "ADM", "", "2500",
                            "2026-11 薪資：事假扣款、病假扣款（半薪）"]]


def test_negative_earning_flips_to_credit():
    j = journal([pay("E001", "ADM", prior=-1000)])
    assert j == {("6111", "ADM", "D"): 30000, ("6111", "ADM", "C"): 1000, ("2191", "", "C"): 29000}


def test_negative_deduction_flips_to_debit():
    j = journal([pay("E001", "ADM", ins=ins(ee_labor=600), prior_ins=-300)])
    assert j == {("6111", "ADM", "D"): 30000, ("2283", "", "C"): 600, ("2283", "", "D"): 300,
                 ("2191", "", "C"): 29700}


# ---------- C. net pay and receivable ----------

def test_negative_net_pay_goes_to_receivable():
    j = journal([pay("E001", "ADM", base=3000, prior=-4000, ins=ins(ee_labor=60, ee_employment=6)),
                 pay("E002", "SALES", base=45000)])
    assert j == {("6111", "ADM", "D"): 3000, ("6111", "ADM", "C"): 4000, ("2283", "", "C"): 66,
                 ("1196", "", "D"): 1066, ("6111", "SALES", "D"): 45000, ("2191", "", "C"): 45000}


def test_offset_balance_credits_receivable():
    j = journal([pay("E001", "ADM", ins=ins(ee_labor=600, ee_employment=60, ee_health=450),
                     deductions={"OFFSET_BALANCE": 1066})])
    assert j == {("6111", "ADM", "D"): 30000, ("2283", "", "C"): 1110, ("1196", "", "C"): 1066,
                 ("2191", "", "C"): 27824}


def test_zero_net_pay_has_no_payable_line():
    j = journal([pay("E001", "ADM", base=1000, prior=-1000)])
    assert j == {("6111", "ADM", "D"): 1000, ("6111", "ADM", "C"): 1000}


# ---------- D. employer contributions ----------

def test_employer_prior_adjustment_per_item():
    j = journal([pay("E001", "ADM", ins=ins(er_labor=2100), er_prior=[("er_health", -140)])])
    assert j[("6118", "ADM", "D")] == 2100 and j[("6118", "ADM", "C")] == 140
    assert j[("2192", "", "C")] == 2100 and j[("2192", "", "D")] == 140


def test_employer_prior_pension_and_labor_do_not_net_off():
    j = journal([pay("E001", "ADM", er_prior=[("er_labor", 500), ("er_pension", -500)])])
    assert j == {("6111", "ADM", "D"): 30000, ("2191", "", "C"): 30000,
                 ("6118", "ADM", "D"): 500, ("2192", "", "C"): 500,
                 ("6119", "ADM", "C"): 500, ("2193", "", "D"): 500}


def test_employer_nhi_supplementary_split_with_remainder_to_largest():
    lines = [pay("E001", "ADM", salary_paid=45000, ins=ins(health_wage=30000)),
             pay("E002", "SALES", base=45000, salary_paid=70000, ins=ins(health_wage=45000))]
    j = journal(lines, supp=844)
    assert (j[("6118", "ADM", "D")], j[("6118", "SALES", "D")], j[("2192", "", "C")]) == (317, 527, 844)


def test_employer_nhi_supplementary_only_positive_differences():
    assert allocate(D(300), {"ADM": D(15000), "SALES": D(-800)}) == {"ADM": D(300)}
    # tie: the smaller code absorbs the rounding difference (151 + 151 = 302 → ADM 150)
    assert allocate(D(301), {"ADM": D(1), "OPS": D(1)}) == {"ADM": D(150), "OPS": D(151)}
    assert allocate(D(0), {"ADM": D(1)}) == {}


# ---------- E. stops, files ----------

def gl_config(change):
    c = copy.deepcopy(CONFIG)
    change(c["gl"])
    return c


@pytest.mark.parametrize("change, message", [
    (lambda g: g["items"].pop("BONUS"), "BONUS"),
    (lambda g: g["employer"].pop("er_arrears"), "er_arrears"),
    (lambda g: g["net_pay"].pop("receivable"), "receivable"),
    (lambda g: g["items"].update(BASE="9999"), "9999"),
    (lambda g: g.update(columns=["date", "salary"]), "salary"),
    (lambda g: g.update(default_cost_centre="XYZ"), "XYZ"),
])
def test_config_errors(change, message):
    with pytest.raises(PayrollDataError, match=message):
        validate_gl_config(gl_config(change))


def test_disabled_item_needs_no_mapping():
    c = copy.deepcopy(CONFIG)
    c["pay_items"].append({"code": "SHIFT_PAY", "name_zh": "輪班津貼", "name_en": "Shift Pay",
                           "type": "earning", "enabled": False})
    validate_gl_config(c)  # SHIFT_PAY has no gl.items row


def test_unknown_cost_centre_stops():
    with pytest.raises(PayrollDataError, match="A10O"):
        journal([pay("E001", "A10O")])


def test_inconsistent_net_pay_stops():
    with pytest.raises(PayrollDataError, match="唔等於實發"):
        journal([pay("E001", "ADM", ins=ins(ee_labor=1110), net=28000)])


def test_file_columns_label_and_no_personal_data(tmp_path):
    lines = [pay("E001", "ADM", ins=ins(ee_labor=600)), pay("E002", "SALES", base=45000, tax=500)]
    path, total = write_gl(tmp_path, "2026-11", build_journal(lines, CONFIG, None), CONFIG, "試算")
    text = path.read_text(encoding="utf-8-sig")
    rows = list(csv.reader(text.splitlines()))
    assert rows[0] == ["GL 分錄 2026-11（試算）"] and rows[-1] == ["（試算）"]
    assert rows[1] == ["日期 Date", "分錄號 Journal ID", "科目代碼 Account", "科目名稱 Account Name",
                       "成本中心 Cost Centre", "借方 Debit", "貸方 Credit", "摘要 Description"]
    assert rows[2][:2] == ["2026-11-30", "DEMO001-2026-11"] and rows[2][-1] == "2026-11 薪資：本薪"
    assert rows[-2][0] == "合計 Total" and rows[-2][5] == rows[-2][6] == str(total) == "75000"
    for secret in ("E001", "E002", "員工", "999-0001"):
        assert secret not in text


def test_custom_columns(tmp_path):
    cfg = gl_config(lambda g: g.update(columns=["account", "cost_centre", "debit", "credit"]))
    path, _ = write_gl(tmp_path, "2026-11", build_journal([pay("E001", "ADM")], cfg, None), cfg, "入帳")
    rows = list(csv.reader(path.read_text(encoding="utf-8-sig").splitlines()))
    assert rows[1] == ["科目代碼 Account", "成本中心 Cost Centre", "借方 Debit", "貸方 Credit"]
    assert rows[2:4] == [["6111", "ADM", "30000", ""], ["2191", "", "", "30000"]]


def test_no_gl_section_no_file_and_old_file_removed(tmp_path):
    write_gl(tmp_path, "2026-11", build_journal([pay("E001", "ADM")], CONFIG, None), CONFIG, "試算")
    assert write_gl(tmp_path, "2026-11", None, CONFIG, "試算") is None
    assert not (tmp_path / "gl_journal_2026-11.csv").exists()


# ---------- the real payroll run ----------

def test_payroll_run_journal_balances_and_matches_register(tmp_path, capsys):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("snapshots", "__pycache__"))
    out = tmp_path / "out"
    main(["--period", "2026-12", "--config", str(REAL_CONFIG_COPY), "--data-dir", str(data),
          "--output-dir", str(out), "--close"])
    assert "GL 分錄" in capsys.readouterr().out
    rows = list(csv.reader((out / "gl_journal_2026-12.csv").read_text(encoding="utf-8-sig").splitlines()))
    body = rows[2:-2]
    debit = sum(D(r[5] or 0) for r in body)
    credit = sum(D(r[6] or 0) for r in body)
    assert debit == credit == D(rows[-2][5])
    assert rows[0] == ["GL 分錄 2026-12（入帳）"]
    with open(out / "payroll_register_2026-12.csv", encoding="utf-8-sig", newline="") as f:
        reg = [r for r in csv.DictReader(f) if r["員工編號 Employee ID"] != "合計 Total"]
    positive = sum(D(r["實發金額 Net Pay"]) for r in reg if D(r["實發金額 Net Pay"]) > 0)
    payable = sum(D(r[6]) for r in body if r[2] == "2191")
    assert payable == positive
    cc = {r[4] for r in body if r[2] == "6111"}
    assert cc == {"ADM", "SALES", "OPS"}
    employer = sum(D(r["雇主負擔合計 ER Total"]) for r in reg)
    expense = sum(D(r[5] or 0) - D(r[6] or 0) for r in body if r[2] in ("6118", "6119"))
    assert expense == employer  # no employer 二代健保 in this month


def test_payroll_run_with_bonus_splits_employer_nhi_and_stops_before_reports(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("snapshots", "__pycache__"))
    (data / "payments_2026-12.csv").write_text("employee_id,pay_item,amount,note\nE002,BONUS,600000,年終\n",
                                                encoding="utf-8")
    out = tmp_path / "out"
    main(["--period", "2026-12", "--config", str(REAL_CONFIG_COPY), "--data-dir", str(data), "--output-dir", str(out)])
    rows = list(csv.reader((out / "gl_journal_2026-12.csv").read_text(encoding="utf-8-sig").splitlines()))[2:-2]
    supp = [r for r in rows if r[2] == "6118" and r[4] == "SALES"]
    assert supp  # E002 is in SALES, the only cost centre whose salary total exceeds its insured amounts
    with open(out / "nhi_supplementary_2026-12.csv", encoding="utf-8-sig") as f:
        assert f.read()
    # a GL error stops the run before the register is written
    shutil.rmtree(out)
    cfg_dir = tmp_path / "cfg"
    shutil.copytree(REAL_CONFIG_COPY.parent, cfg_dir)
    c = json.loads((cfg_dir / REAL_CONFIG_COPY.name).read_text(encoding="utf-8"))
    c["gl"]["cost_centres"] = ["ADM", "SALES"]  # OPS employees now stop the GL
    (cfg_dir / REAL_CONFIG_COPY.name).write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(PayrollDataError, match="OPS"):
        main(["--period", "2026-12", "--config", str(cfg_dir / REAL_CONFIG_COPY.name), "--data-dir", str(data),
              "--output-dir", str(out)])
    assert not (out / "payroll_register_2026-12.csv").exists()
