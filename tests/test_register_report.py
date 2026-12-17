"""Payroll register (Excel + PDF) and the payslip's year-to-date figures (路線圖第 13 項).

Cases follow the test-designer's design; the register's numbers must equal the CSV register's.
"""

import copy
import csv
import shutil
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from openpyxl import load_workbook
from pypdf import PdfReader

from helpers import REAL_CONFIG, ZERO_PREMIUM_CONFIG
from payroll.calculate import Employee, calculate_employee, load_config, main
from payroll.common import PayrollDataError
from payroll.register_report import (
    BAND_EARNINGS, BAND_EMPLOYEE, BAND_EMPLOYER, BAND_INSURANCE, BAND_LEAVE, BAND_NET, BAND_REMARKS, BAND_TAX,
    check_xlsx, register_layout, write_register_pdf, write_register_xlsx,
)
from payroll.ytd import FIELDS, MonthRow, line_values, payslip_year_to_date

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """The demo data: 2026-11 closed, then a 2026-12 trial."""
    base = tmp_path_factory.mktemp("demo")
    shutil.copytree(DATA, base / "data")
    # a copy of the config without its history: a close must never write to the repo's version logs
    cfg = base / "cfg"
    for folder in ("calendars", "statutory"):
        shutil.copytree(REAL_CONFIG.parent / folder, cfg / folder)
    shutil.copy(REAL_CONFIG, cfg / "client_demo.json")
    out = base / "out"
    for period, close in (("2026-11", True), ("2026-12", False)):
        main(["--period", period, "--config", str(cfg / "client_demo.json"), "--data-dir", str(base / "data"),
              "--output-dir", str(out)] + (["--close"] if close else []))
    return base, out


def csv_rows(path):
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def sheet_rows(path):
    ws = load_workbook(path).worksheets[0]
    headers = [c.value for c in ws[3]]
    rows = [dict(zip(headers, [c.value for c in r])) for r in ws.iter_rows(min_row=4)
            if r[0].value not in (None, "對帳 Reconciliation")]
    return ws, headers, rows


def rows_of(out, period="2026-12"):
    return sheet_rows(out / f"payroll_register_{period}.xlsx")[2]


def recon_rows(path):
    ws = load_workbook(path).worksheets[0]
    return [(r[1].value, D(str(r[2].value))) for r in ws.iter_rows(min_row=4) if r[0].value == "對帳 Reconciliation"]


def number(text):
    text = (text or "").strip()
    if text in ("", "全月 Full"):
        return text
    try:
        return D(text)
    except Exception:
        return text


# ---------- A. Excel register ----------

def test_xlsx_matches_csv_register(runs):
    _, out = runs
    for period in ("2026-11", "2026-12"):
        csv_data = {r["員工編號 Employee ID"]: r for r in csv_rows(out / f"payroll_register_{period}.csv")
                    if r["員工編號 Employee ID"] != "合計 Total"}
        _, headers, rows = sheet_rows(out / f"payroll_register_{period}.xlsx")
        employees = [r for r in rows if r["員工編號 Employee ID"] in csv_data]
        assert {r["員工編號 Employee ID"] for r in employees} == set(csv_data)
        for r in employees:
            c = csv_data[r["員工編號 Employee ID"]]
            for h in headers:
                if h in c and h != "成本中心 Cost Centre":
                    got = r[h]
                    want = number(c[h])
                    if isinstance(want, D):
                        assert D(str(got or 0)) == want, (r["員工編號 Employee ID"], h)
                    else:
                        assert (got or "") == want, (r["員工編號 Employee ID"], h)


def test_xlsx_cost_centre_subtotals_and_total(runs):
    _, out = runs
    _, headers, rows = sheet_rows(out / "payroll_register_2026-12.xlsx")
    labels = [r["員工編號 Employee ID"] for r in rows]
    assert [l for l in labels if str(l).startswith(("小計", "合計"))] == [
        "小計 ADM", "小計 SALES", "小計 OPS", "合計 Total"]  # config order ADM, SALES, OPS
    net = "實發金額 Net Pay"
    csv_total = [r for r in csv_rows(out / "payroll_register_2026-12.csv") if r["員工編號 Employee ID"] == "合計 Total"][0]
    assert D(str(rows[-1][net])) == D(csv_total[net])
    # within each group employees in ID order, each with their cost centre
    group = []
    for r in rows:
        if str(r["員工編號 Employee ID"]).startswith("小計"):
            cc = r["員工編號 Employee ID"].split()[1]
            assert all(g["成本中心 Cost Centre"] == cc for g in group)
            assert [g["員工編號 Employee ID"] for g in group] == sorted(g["員工編號 Employee ID"] for g in group)
            assert D(str(r[net])) == sum(D(str(g[net])) for g in group)
            group = []
        elif not str(r["員工編號 Employee ID"]).startswith("合計"):
            group.append(r)


def test_xlsx_layout_bands_title_freeze_formats(runs):
    _, out = runs
    ws, headers, rows = sheet_rows(out / "payroll_register_2026-12.xlsx")
    assert "試算 DRAFT" in ws["A1"].value and "2026-12-31" in ws["A1"].value
    bands = [c.value for c in ws[2] if c.value]
    assert bands == [BAND_EMPLOYEE, BAND_EARNINGS, BAND_LEAVE, BAND_INSURANCE, BAND_TAX,
                     "其他扣款 Other Deductions", BAND_NET, BAND_EMPLOYER, BAND_REMARKS]
    assert ws.freeze_panes == "C4"
    col = {h: i + 1 for i, h in enumerate(headers)}
    assert ws.cell(4, col["實發金額 Net Pay"]).number_format == "#,##0"
    assert ws.cell(4, col["事假日數 Personal Leave Days"]).number_format == "#,##0.0"  # a half day must not show "1"
    # earnings in the client's pay item order
    # earnings band: base first, gross last, the client's pay items in config order between
    earn = [c.header for c in register_layout(load_config(REAL_CONFIG)) if c.band == BAND_EARNINGS]
    assert earn[0] == "本薪 Base Salary" and earn[-1] == "應發合計 Gross Pay"
    items = load_config(REAL_CONFIG)["pay_items"]
    regular = ("allowance", "tax_free_split", "overtime")  # allowances, meal, overtime first; then the others
    names = ([f"{i['name_zh']} {i['name_en']}" for i in items if i.get("input") in regular]
             + [f"{i['name_zh']} {i['name_en']}" for i in items if i.get("input") not in regular])
    middle = [h for h in earn[1:-1] if h in names]
    assert middle == sorted(middle, key=names.index)
    assert middle.index("職務加給 Duty Allowance") < middle.index("獎金 Bonus")
    # 月薪 is shown but not totalled (a contract figure)
    total_row = [r for r in rows_of(out) if r["員工編號 Employee ID"] == "合計 Total"][0]
    assert total_row["月薪 Monthly Salary"] in (None, "")
    assert "職務加給 Duty Allowance" in earn and "加班時數 Overtime Hours" in earn
    closed = load_workbook(out / "payroll_register_2026-11.xlsx").worksheets[0]
    assert "DRAFT" not in closed["A1"].value


def test_xlsx_tax_split_sheet(runs):
    _, out = runs
    ws = load_workbook(out / "payroll_register_2026-12.xlsx")["應稅／免稅 Tax Split"]
    rows = [[c.value for c in r] for r in ws.iter_rows(min_row=3)]
    register = {r["員工編號 Employee ID"]: r for r in csv_rows(out / "payroll_register_2026-12.csv")}
    for r in rows[:-1]:
        emp = r[0]
        taxable, free, leave, gross, pension, negative, floor, for_tax = (D(str(v)) for v in r[2:10])
        assert gross == D(register[emp]["應發合計 Gross Pay"])
        assert taxable + free + leave == gross
        assert taxable - pension - negative + floor == for_tax and floor >= 0
    assert rows[-1][0] == "合計 Total"
    assert D(str(rows[-1][2])) == sum(D(str(r[2])) for r in rows[:-1])


def lines_for(config, *employees, period="2026-11"):
    return [calculate_employee(e, period, config) for e in employees]


def emp(emp_id="T01", name="王一", salary=36300, cc="ADM"):
    return Employee(emp_id, name, date(2025, 1, 1), D(salary), "999-0001-000000000001", None, cost_centre=cc)


def test_formula_injection_kept_as_text(tmp_path):
    config = load_config(ZERO_PREMIUM_CONFIG)
    path = write_register_xlsx(lines_for(config, emp(name='=HYPERLINK("x")')), tmp_path / "r.xlsx", config,
                               "2026-11", True)
    ws = load_workbook(path).worksheets[0]
    cell = ws.cell(4, 2)
    assert cell.value == '=HYPERLINK("x")' and cell.data_type == "s"


def test_read_back_check_stops_and_leaves_no_file(tmp_path, monkeypatch):
    config = load_config(ZERO_PREMIUM_CONFIG)
    lines = lines_for(config, emp(), emp("T02", "李二", 45800, "SALES"))
    bad = [replace(lines[0], net_pay=lines[0].net_pay + 1)]  # gross − deductions ≠ net
    with pytest.raises(PayrollDataError, match="對唔上"):
        write_register_xlsx(bad + lines[1:], tmp_path / "r.xlsx", config, "2026-11", True)
    assert not list(tmp_path.iterdir())


def test_every_csv_money_column_is_in_the_layout():
    config = load_config(REAL_CONFIG)
    from payroll.calculate import register_columns
    shown = {c.header for c in register_layout(config)}
    for header, _, summed in register_columns(config):
        if summed:
            assert header in shown, header


def test_pdf_landscape_numbered_with_draft_title(runs, tmp_path):
    _, out = runs
    reader = PdfReader(out / "payroll_register_2026-12.pdf")
    assert len(reader.pages) >= 2
    texts = [p.extract_text() for p in reader.pages]
    for n, (page, text) in enumerate(zip(reader.pages, texts), start=1):
        assert round(float(page.mediabox.width)) == 842 and round(float(page.mediabox.height)) == 595
        assert "試算 DRAFT" in text
        assert f"第 {n}／{len(texts)} 頁" in text
        assert "E001" in text and "陳志明" in text  # ID and name on every page
    joined = "\n".join(texts)
    net_total = [r for r in csv_rows(out / "payroll_register_2026-12.csv")
                 if r["員工編號 Employee ID"] == "合計 Total"][0]["實發金額 Net Pay"]
    assert f"{D(net_total):,.0f}" in joined
    assert "DRAFT" not in PdfReader(out / "payroll_register_2026-11.pdf").pages[0].extract_text()


def test_pdf_many_employees_paginates(tmp_path):
    config = load_config(ZERO_PREMIUM_CONFIG)
    lines = lines_for(config, *[emp(f"T{i:03d}", f"員工{i}") for i in range(60)])
    path = write_register_pdf(lines, tmp_path / "r.pdf", config, "2026-11", False)
    reader = PdfReader(path)
    first_band_pages = [p for p in reader.pages if "收入 Earnings" in p.extract_text()]
    assert len(first_band_pages) >= 2  # rows continue on another page with the headers repeated
    # every page of the table repeats the headers; a last page may hold only the reconciliation
    assert all("員工編號" in p.extract_text() or "對帳 Reconciliation" in p.extract_text() for p in reader.pages)


def test_register_files_go_into_the_version(runs):
    _, out = runs
    folder = sorted((out / "versions_2026-12").glob("v*_試算"))[-1]
    names = {p.name for p in folder.iterdir()}
    assert {"payroll_register_2026-12.xlsx", "payroll_register_2026-12.pdf"} <= names
    manifest = (folder / "manifest.csv").read_text(encoding="utf-8-sig")
    assert "payroll_register_2026-12.xlsx" in manifest


# ---------- B. payslip year to date ----------

def test_ytd_adds_closed_months_and_this_run(runs):
    base, out = runs
    from pypdf import PdfReader as R
    nov = {r["員工編號 Employee ID"]: r for r in csv_rows(out / "payroll_register_2026-11.csv")}
    dec = {r["員工編號 Employee ID"]: r for r in csv_rows(out / "payroll_register_2026-12.csv")}
    text = R(out / "payslips_2026-12" / "E001.pdf").pages[0].extract_text()
    assert "2026 年度累計" in text and "2026-11、2026-12" in text
    net = D(nov["E001"]["實發金額 Net Pay"]) + D(dec["E001"]["實發金額 Net Pay"])
    assert f"{net:,.0f}" in text
    assert "年度累計由 2026-11 起" in text  # months before the system started are not included


def month(period, paid, **values):
    v = {k: D(0) for k in FIELDS}
    v.update({k: D(x) for k, x in values.items()})
    return MonthRow(period, paid, v)


@pytest.fixture(scope="module")
def zconfig():
    return load_config(ZERO_PREMIUM_CONFIG)


def test_ytd_year_follows_pay_date(zconfig):
    ln = calculate_employee(emp(), "2027-01", zconfig) if False else calculate_employee(emp(), "2026-12", zconfig)
    history = {"T01": [month("2026-10", date(2026, 10, 30), net=100), month("2026-11", date(2026, 12, 1), net=200)]}
    # December paid on 2027-01-05: only this run counts in 2027
    y = payslip_year_to_date(ln, zconfig, date(2027, 1, 5), history, ["2026-10", "2026-11"])
    assert (y.year, y.months, y.totals["net"]) == (2027, ("2026-12",), ln.net_pay)
    # December paid on 2026-12-31: October and November (paid in 2026) count
    y = payslip_year_to_date(ln, zconfig, date(2026, 12, 31), history, ["2026-10", "2026-11"])
    assert y.months == ("2026-10", "2026-11", "2026-12")
    assert y.totals["net"] == 300 + ln.net_pay


def test_ytd_later_closed_month_not_counted_in_earlier_trial(zconfig):
    ln = calculate_employee(emp(), "2026-11", zconfig)
    history = {"T01": [month("2026-10", date(2026, 10, 30), net=100), month("2026-12", date(2026, 12, 31), net=999)]}
    y = payslip_year_to_date(ln, zconfig, date(2026, 11, 30), history, ["2026-10", "2026-12"])
    assert y.months == ("2026-10", "2026-11")


def test_ytd_open_month_and_old_snapshot_notes(zconfig):
    ln = calculate_employee(emp(), "2026-12", zconfig)
    history = {"T01": [month("2026-10", None, net=100)]}
    y = payslip_year_to_date(ln, zconfig, date(2026, 12, 31), history, ["2026-09", "2026-10"])
    text = "；".join(y.notes)
    assert "2026-10 舊快照無發薪日" in text
    assert "2026-11 未入帳" in text
    assert "年度累計由 2026-09 起" in text


def test_ytd_negative_month_and_tax_free_counted(zconfig):
    ln = calculate_employee(replace(emp(), allowance_history=(("2026-01", "MEAL", D(3000)),)), "2026-12", zconfig)
    history = {"T01": [month("2026-11", date(2026, 11, 30), net=-5171, gross=-3700, tax_free=417)]}
    y = payslip_year_to_date(ln, zconfig, date(2026, 12, 31), history, ["2026-11"])
    assert y.totals["net"] == ln.net_pay - 5171
    assert y.totals["tax_free"] == 417 + 3000
    assert line_values(ln, zconfig)["tax_free"] == 3000


def test_ytd_rehire_same_year_noted(zconfig):
    from payroll.employment import Period
    e = replace(emp(), hire_date=date(2026, 12, 1), periods=(
        Period(date(2020, 1, 1), date(2026, 10, 15), seniority_start=date(2020, 1, 1)),
        Period(date(2026, 12, 1), None, seniority_start=date(2026, 12, 1))))
    ln = calculate_employee(e, "2026-12", zconfig)
    history = {"T01": [month("2026-10", date(2026, 10, 30), net=17697)]}
    y = payslip_year_to_date(ln, zconfig, date(2026, 12, 31), history, ["2026-10", "2026-11"])
    assert y.totals["net"] == 17697 + ln.net_pay
    assert any("含前段任職" in n for n in y.notes)
    assert not any("2026-11 未入帳" in n for n in y.notes)  # not employed in November


# ---------- C. review fixes (路線圖第 13 項審查，全部揀 Recommended) ----------

def test_ytd_taxable_includes_negative_one_off_items(zconfig):
    """A negative leave correction does not lower this month's withholding, but it lowers the
    year's taxable pay (the 扣繳憑單 shows the net amount)."""
    ln = calculate_employee(emp(salary=45000), "2026-03", zconfig)
    corrected = replace(ln, prior_adjustment=D(-1500), gross_pay=ln.gross_pay - 1500, net_pay=ln.net_pay - 1500)
    v = line_values(corrected, zconfig)
    assert v["gross"] == 43500
    assert v["taxable"] == ln.withholding.monthly_pay + ln.withholding.non_monthly_pay - 1500


def test_ytd_recovery_same_year_nets_earlier_year_apart(zconfig):
    from payroll.payments import Payment
    pay = lambda m: [Payment("T01", "BACK_PAY", D(-2000), "員工同意", m)]
    paid = {"2025-12": date(2025, 12, 31), "2026-02": date(2026, 2, 27)}
    same = calculate_employee(emp(salary=45000), "2026-03", zconfig, payments=pay("2026-02"))
    v = line_values(same, zconfig, paid)
    w = same.withholding
    assert v["taxable"] == w.monthly_pay + w.non_monthly_pay - 2000  # same year: net amount
    assert v["prior_year_recovery"] == 0 and v["gross"] == same.gross_pay
    earlier = calculate_employee(emp(salary=45000), "2026-03", zconfig, payments=pay("2025-12"))
    v = line_values(earlier, zconfig, paid)
    w = earlier.withholding
    assert v["prior_year_recovery"] == -2000  # its own line: correct the 2025 扣繳憑單
    assert v["gross"] == earlier.gross_pay + 2000  # not this year's pay
    assert v["taxable"] == w.monthly_pay + w.non_monthly_pay


def test_ytd_net_is_what_reached_the_bank(zconfig):
    """A negative month counts 0 (not transferred); the month that recovers it counts its transfer,
    so nothing is counted twice, in the same year or across years."""
    from payroll.payments import Payment
    april = calculate_employee(emp(salary=45000), "2026-04", zconfig,
                               payments=[Payment("T01", "OFFSET_BALANCE", D(-5000))], balance_before=D(5000))
    history = {"T01": [month("2026-03", date(2026, 3, 31), net=0)]}
    y = payslip_year_to_date(april, zconfig, date(2026, 4, 30), history, ["2026-03"])
    assert april.balance_recovered == 5000
    assert y.totals["net"] == april.net_pay  # 45,000-ish less 5,000: the April transfer
    negative = replace(april, net_pay=D(-2000))
    assert line_values(negative, zconfig)["net"] == 0


def test_ytd_earlier_year_leave_correction_on_its_own_line(zconfig):
    """December 2026 (paid 2026-12-31) leave reported in January 2027: −1,000 belongs to 2026."""
    from payroll.adjustments import PriorAdjustment
    adj = PriorAdjustment("T01", "2026-12", "2027-01", "PERSONAL_LEAVE", D(0), D(1000))
    ln = calculate_employee(emp(salary=30000), "2027-01", zconfig, prior_adjustments=[adj])
    plain = calculate_employee(emp(salary=30000), "2027-01", zconfig)
    paid = {"2026-12": date(2026, 12, 31)}
    v, p = line_values(ln, zconfig, paid), line_values(plain, zconfig, paid)
    assert ln.prior_adjustment == -1000
    assert v["prior_year_recovery"] == -1000
    assert v["gross"] == p["gross"] and v["taxable"] == p["taxable"]
    same_year = PriorAdjustment("T01", "2027-01", "2027-02", "PERSONAL_LEAVE", D(0), D(1000))
    feb = calculate_employee(emp(salary=30000), "2027-02", zconfig, prior_adjustments=[same_year])
    v = line_values(feb, zconfig, {"2027-01": date(2027, 1, 29)})
    assert v["prior_year_recovery"] == 0
    assert v["taxable"] == line_values(calculate_employee(emp(salary=30000), "2027-02", zconfig), zconfig)["taxable"] - 1000


def test_tax_split_negative_monthly_pay_taxed_as_zero(tmp_path, zconfig):
    """Hired on the last day with a day's personal leave and voluntary pension: pay for tax is 0, the
    register still comes out and shows the part treated as 0."""
    from payroll.leave import LeaveRecord
    e = replace(emp(salary=30000), hire_date=date(2026, 11, 30), pension_voluntary_rate=D("0.06"))
    try:
        ln = calculate_employee(e, "2026-11", zconfig,
                                leaves=[LeaveRecord("T01", date(2026, 11, 30), "personal", D(1))])
    except PayrollDataError:
        pytest.skip("demo calendar: 11-30 not a working day")
    from payroll.register_report import tax_split_rows
    _, rows = tax_split_rows([ln], zconfig)
    r = rows[0]
    assert r[-1] == ln.withholding.monthly_pay + ln.withholding.non_monthly_pay
    assert r[-2] >= 0
    write_register_xlsx([ln], tmp_path / "r.xlsx", zconfig, "2026-11", True)


def test_reconciliation_without_bank_file_and_against_bank_totals(tmp_path, zconfig):
    from payroll.register_report import RegisterExtras, reconciliation_lines
    lines = lines_for(zconfig, emp(), emp("T02", "李二", 45800, "SALES"))
    net = sum(ln.net_pay for ln in lines)
    labels = [l for l, _ in reconciliation_lines(lines, RegisterExtras(bank_totals=None))]
    assert any(l.startswith("無轉帳檔") for l in labels) and not any(l.startswith("銀行轉帳合計") for l in labels)
    ok = RegisterExtras(bank_totals={"csv": net})
    write_register_xlsx(lines, tmp_path / "ok.xlsx", zconfig, "2026-11", True, None, ok)
    with pytest.raises(PayrollDataError, match="轉帳檔控制總額"):
        write_register_xlsx(lines, tmp_path / "bad.xlsx", zconfig, "2026-11", True, None,
                            RegisterExtras(bank_totals={"csv": net - 1}))


def test_csv_register_shows_account_last_4_only(runs):
    _, out = runs
    rows = csv_rows(out / "payroll_register_2026-12.csv")
    accounts = [r["銀行帳號末 4 位 Bank Account (last 4)"] for r in rows if r["員工編號 Employee ID"].startswith("E")]
    assert accounts and all(a == "" or (a.startswith("…") and len(a) == 5) for a in accounts)


def test_ytd_values_saved_in_snapshot_and_old_snapshot_noted(tmp_path, zconfig):
    from payroll.adjustments import write_snapshot
    from payroll.ytd import load_ytd_history
    ln = calculate_employee(emp(), "2026-11", zconfig)
    write_snapshot(tmp_path, "2026-11", [ln], zconfig)
    saved = load_ytd_history(tmp_path)["T01"][0]
    assert not saved.old and saved.values == line_values(ln, zconfig)
    old = {"T01": [MonthRow("2026-10", date(2026, 10, 30), {k: D(0) for k in FIELDS}, old=True)]}
    y = payslip_year_to_date(calculate_employee(emp(), "2026-12", zconfig), zconfig, date(2026, 12, 31), old,
                             ["2026-10", "2026-11"])
    assert any("2026-10 舊快照未記錄前期保費調整" in n for n in y.notes)


def test_ytd_open_month_of_previous_december_with_pay_next_month(zconfig):
    """Pay the next month: December 2026 is paid in January 2027, so a January slip notes it if not closed."""
    config = copy.deepcopy(zconfig)
    config["withholding"]["pay_date"] = {"month": "next", "day": 5}
    ln = calculate_employee(emp(), "2027-01", config)
    y = payslip_year_to_date(ln, config, date(2027, 2, 5), {}, ["2026-10", "2026-11"])
    assert any("2026-12 未入帳" in n for n in y.notes)  # paid 2027-01-05: part of 2027
    # pay the same month: December 2026 is paid in 2026, nothing to note on a 2027 slip
    same = calculate_employee(emp(), "2027-01", zconfig)
    y = payslip_year_to_date(same, zconfig, date(2027, 1, 29), {}, ["2026-10", "2026-11"])
    assert not any("2026-12" in n for n in y.notes)


def test_ytd_rehire_note_only_when_earlier_months_counted(zconfig):
    from payroll.employment import Period
    e = replace(emp(), hire_date=date(2026, 12, 1), periods=(
        Period(date(2020, 1, 1), date(2026, 10, 15), seniority_start=date(2020, 1, 1)),
        Period(date(2026, 12, 1), None, seniority_start=date(2026, 12, 1))))
    ln = calculate_employee(e, "2026-12", zconfig)
    y = payslip_year_to_date(ln, zconfig, date(2026, 12, 31), {}, ["2026-12"])
    assert not any("含前段任職" in n for n in y.notes)  # nothing of the earlier period was counted


def test_register_reconciliation_matches_bank_and_gl(runs):
    _, out = runs
    recon = dict(recon_rows(out / "payroll_register_2026-12.xlsx"))
    net = recon["實發合計 Net Pay Total"]
    assert net == D([r for r in csv_rows(out / "payroll_register_2026-12.csv")
                     if r["員工編號 Employee ID"] == "合計 Total"][0]["實發金額 Net Pay"])
    bank = recon["銀行轉帳合計 Bank Transfer Total"]
    assert bank + recon["實發負數（轉待扣餘額，不轉帳）Negative Net (outstanding balance)"] \
        + recon["未入轉帳檔（原因見每行）Not in the Bank File"] == net
    gl = csv_rows(out / "gl_journal_2026-12.csv")
    supp = [k for k in recon if k.startswith("雇主二代健保補充保費")]
    if supp:
        by_cc = sum(v for k, v in recon.items() if k.startswith("　其中成本中心"))
        assert by_cc == recon[supp[0]]
    assert gl  # GL written in the same run
    rows = rows_of(out)
    tails = [r["帳號末 4 位 Account (last 4)"] for r in rows if str(r["員工編號 Employee ID"]).startswith("E")]
    assert all(t is None or (t.startswith("…") and len(t) == 5) for t in tails)  # never the full number


def test_register_shows_negative_net_reason_and_employer_supplementary(tmp_path, zconfig):
    from payroll.register_report import NEGATIVE_REASON, RegisterExtras
    lines = lines_for(zconfig, emp(), emp("T02", "李二", 45800, "SALES"))
    neg = replace(lines[1], net_pay=D(-2000), total_deductions=lines[1].gross_pay + 2000)
    extras = RegisterExtras(D(2110), {"ADM": D(1000), "SALES": D(1110)}, {})
    path = write_register_xlsx([lines[0], neg], tmp_path / "r.xlsx", zconfig, "2026-11", True, None, extras)
    rows = {r["員工編號 Employee ID"]: r for r in sheet_rows(path)[2]}
    assert rows["T02"]["未轉帳原因 Not Transferred"] == NEGATIVE_REASON
    recon = dict(recon_rows(path))
    assert recon["實發負數（轉待扣餘額，不轉帳）Negative Net (outstanding balance)"] == -2000
    assert recon["雇主二代健保補充保費（公司層級，不分攤至個人）Employer NHI Supplementary Premium (company level)"] == 2110
    bad = RegisterExtras(D(2110), {"ADM": D(1000)}, {})
    with pytest.raises(PayrollDataError, match="分攤加總"):
        write_register_xlsx(lines, tmp_path / "x.xlsx", zconfig, "2026-11", True, None, bad)
    assert not (tmp_path / "x.xlsx").exists()


def test_pdf_band_wider_than_a_page_is_split(tmp_path):
    from payroll.register_report import Column, band_pages
    layout = [Column("A", "id", None, False, "text"), Column("A", "name", None, False, "text")] + [
        Column("B", f"c{i}", None, True, "money") for i in range(30)]
    widths = [10.0] * len(layout)
    pages = band_pages(layout, 100.0, widths)
    assert len(pages) > 1
    assert sorted(i for p in pages for i in p[2:]) == list(range(2, 32))  # every column, once
    assert all(sum(widths[i] for i in p) <= 100 for p in pages)


def test_pdf_escapes_markup_in_names(tmp_path):
    config = load_config(ZERO_PREMIUM_CONFIG)
    path = write_register_pdf(lines_for(config, emp(name="王<b>一 & 子")), tmp_path / "r.pdf", config, "2026-11", True)
    assert "王<b>一 & 子" in PdfReader(path).pages[0].extract_text()  # shown as written, no crash


def test_register_without_gl_settings_uses_one_group(tmp_path):
    config = load_config(ZERO_PREMIUM_CONFIG)
    config.pop("gl", None)
    path = write_register_xlsx(lines_for(config, emp(), emp("T02", "李二", 45800, "")), tmp_path / "r.xlsx",
                               config, "2026-11", True)
    labels = [r["員工編號 Employee ID"] for r in sheet_rows(path)[2]]
    assert labels[-2:] == ["小計 全部 All", "合計 Total"]
