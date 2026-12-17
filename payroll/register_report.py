"""Payroll register for the client: Excel (.xlsx) and landscape A4 PDF, beside the CSV register.

Same numbers as the CSV register (the same register_columns), laid out in bands, left to right:
員工資料, 收入, 請假, 勞健保, 稅, 其他扣款, 合計, 雇主負擔, 備註. Rows are grouped by cost centre (in the
client's gl.cost_centres order, employees by ID), each with a sub-total, then a grand total.
Below the total: the company-level employer 二代健保 premium shared by cost centre (as in GL), and the
bank reconciliation (transferred / negative net carried as an outstanding balance / not transferred and why),
so the register agrees with GL and the bank file. The account shows its last 4 digits only.
A second sheet 「應稅／免稅」 shows each employee's taxable and tax-free pay, leave, and how they come to
the pay for withholding; it is checked row by row when read back.
Totals are values computed here in Python, not Excel formulas (CLAUDE.md: Python computes every amount).
The xlsx is read back after writing; if a sub-total or total does not add up it stops and leaves no file.
A trial run is titled 「試算 DRAFT」.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from xml.sax.saxutils import escape
from decimal import Decimal
from pathlib import Path
from typing import Callable

from payroll import theme
from payroll.common import PayrollDataError

ZERO = Decimal(0)
INJECTION_START = ("=", "+", "-", "@")

BAND_EMPLOYEE = "員工資料 Employee"
BAND_EARNINGS = "收入 Earnings"
BAND_LEAVE = "請假 Leave"
BAND_INSURANCE = "勞健保 Insurance"
BAND_TAX = "稅／二代健保 Tax & NHI Supplementary"
BAND_OTHER = "其他扣款 Other Deductions"
BAND_NET = "實發 Net"
BAND_EMPLOYER = "雇主負擔 Employer"
BAND_REMARKS = "備註 Remarks"

BAND_COLOURS = {band: theme.BAND for band in (  # header fill per band: one quiet tint, net pay in seal red
    BAND_EMPLOYEE, BAND_EARNINGS, BAND_LEAVE, BAND_INSURANCE, BAND_TAX, BAND_OTHER, BAND_EMPLOYER, BAND_REMARKS)}
BAND_COLOURS[BAND_NET] = theme.ACCENT
DARK_BANDS = {BAND_NET}  # white text on these
ACCOUNT_HEADER = "帳號末 4 位 Account (last 4)"
NOT_PAID_HEADER = "未轉帳原因 Not Transferred"
NEGATIVE_REASON = "實發負數，轉待扣餘額 Negative: carried as outstanding balance"
NOT_SUMMED = {"月薪 Monthly Salary"}  # a contract figure, not pay: a total would mislead
ALL_CENTRES = "全部 All"


@dataclass(frozen=True)
class RegisterExtras:
    """Company-level figures shown below the total, so the register agrees with GL and the bank file."""
    employer_supplementary: Decimal = ZERO
    supplementary_by_centre: dict = field(default_factory=dict)
    not_paid: dict = field(default_factory=dict)  # employee id -> reason a positive net is not transferred
    bank_totals: dict | None = None  # bank file format -> control total; None = the client has no bank file


@dataclass(frozen=True)
class Column:
    band: str
    header: str
    value: Callable
    summed: bool
    kind: str  # money / days / text


def _kind(header: str, summed: bool, sample_numeric: bool = True) -> str:
    if "日數" in header or "時數" in header or "Days" in header or "Hours" in header:
        return "days"
    return "money" if summed else "text"


def register_layout(config: dict) -> list[Column]:
    """The CSV register's columns, put into bands (earnings in the client's pay item order)."""
    from payroll.calculate import register_columns
    from payroll.payments import payment_items
    cols = register_columns(config)
    by_header = {h: (v, s) for h, v, s in cols}
    headers = [h for h, _, _ in cols]
    names = {i["code"]: f"{i['name_zh']} {i['name_en']}" for i in config["pay_items"]}
    tax_headers = [names[config["withholding"]["tax_item"]], names[config["nhi_supplementary"]["pay_item"]]]
    other = [names[i["code"]] for i in payment_items(config) if i["type"] == "deduction"]
    start = headers.index("本薪 Base Salary")
    gross = headers.index("應發合計 Gross Pay")
    earnings = ["本薪 Base Salary"] + [h for h in headers[start + 1:gross] if h not in (
        "勞保投保薪資 Labor Insured Salary", "職災投保薪資 Occupational Insured Salary", "勞退月提繳工資 Pension Wage",
        "保險計費日數 Insured Days", "健保投保金額 Health Insured Amount", "健保眷屬人數 NHI Dependants")]
    # allowances, meal and overtime first, then bonus / back pay / adjustments; each in the client's
    # pay item order; overtime hours right after the (taxable) overtime item
    regular = ("allowance", "tax_free_split", "overtime")
    order = [f"{i['name_zh']} {i['name_en']}" for i in config["pay_items"] if i.get("input") in regular] + [
        f"{i['name_zh']} {i['name_en']}" for i in config["pay_items"] if i.get("input") not in regular]
    middle = [h for h in earnings[1:] if h in order]
    middle.sort(key=order.index)
    for h in [h for h in earnings[1:] if h not in order]:  # overtime hours
        ot = (config.get("tax_free") or {}).get("overtime", {}).get("item")
        anchor = names.get(ot)
        middle.insert(middle.index(anchor) + 1 if anchor in middle else len(middle), h)
    earnings = ["本薪 Base Salary"] + middle
    sick_ytd = headers.index("病假年度累計日數 Sick Leave Days This Leave Year")
    leave = headers[gross + 1:sick_ytd + 1]
    total_deductions = headers.index("扣項合計 Total Deductions")
    insurance = ["勞保投保薪資 Labor Insured Salary", "健保投保金額 Health Insured Amount", "勞退月提繳工資 Pension Wage",
                 "保險計費日數 Insured Days"] + [h for h in headers[sick_ytd + 1:total_deductions]
                                              if h not in tax_headers and h not in other]
    employer = [h for h in headers if h.startswith("雇主") or h.startswith("積欠工資")]
    plan = [
        (BAND_EMPLOYEE, ["員工編號 Employee ID", "姓名 Name", "成本中心 Cost Centre", "到職日 Hire Date",
                         "離職日 Termination Date", "計薪天數 Paid Days", "月薪 Monthly Salary"]),
        (BAND_EARNINGS, earnings + ["應發合計 Gross Pay"]),
        (BAND_LEAVE, leave),
        (BAND_INSURANCE, insurance),
        (BAND_TAX, tax_headers),
        (BAND_OTHER, other),
        (BAND_NET, ["扣項合計 Total Deductions", "實發金額 Net Pay", ACCOUNT_HEADER, NOT_PAID_HEADER]),
        (BAND_EMPLOYER, employer),
        (BAND_REMARKS, ["備註 Remarks"]),
    ]
    result = []
    for band, hs in plan:
        for h in hs:
            if h == "成本中心 Cost Centre":
                result.append(Column(band, h, lambda ln, c=config: cost_centre(ln, c), False, "text"))
                continue
            if h == ACCOUNT_HEADER:
                result.append(Column(band, h, lambda ln: account_tail(ln.employee.bank_account), False, "text"))
                continue
            if h == NOT_PAID_HEADER:  # filled from the bank file (extras)
                result.append(Column(band, h, lambda ln: "", False, "text"))
                continue
            value, summed = by_header[h]
            # 月薪 and insured wages are shown but not totalled
            summed = summed and h not in NOT_SUMMED
            result.append(Column(band, h, value, summed, _kind(h, summed)))
    shown = {c.header for c in result}
    missing = [h for h in headers if h not in shown and h not in ("計薪月份 Pay Period", "銀行帳號末 4 位 Bank Account (last 4)",
                                                                   "職災投保薪資 Occupational Insured Salary",
                                                                   "健保眷屬人數 NHI Dependants")]
    if missing:  # every money column of the CSV must be in the client register
        raise PayrollDataError(f"薪資清冊 Excel 版漏咗欄位：{'、'.join(missing)}")
    return result


def cost_centre(ln, config: dict) -> str:
    """As in GL (gl.cost_centre_of); a client without GL settings: one group."""
    if "gl" not in config:
        return ALL_CENTRES
    from payroll.gl import cost_centre_of
    return cost_centre_of(ln.employee, config)


def account_tail(account: str) -> str:
    """Last 4 digits only (the full number is in the bank file alone)."""
    digits = "".join(ch for ch in (account or "") if ch.isdigit())
    return f"…{digits[-4:]}" if digits else ""


def not_paid_reason(ln, extras) -> str:
    if ln.net_pay < 0:
        return NEGATIVE_REASON
    return (extras.not_paid.get(ln.employee.employee_id, "") if extras else "")


def _number(value):
    """Decimal / int for a numeric cell; text unchanged; blank for ''."""
    if isinstance(value, (Decimal, int)) and not isinstance(value, bool):
        return value
    return value


@dataclass
class Row:
    kind: str  # employee / subtotal / total
    label: str
    values: list


def build_rows(lines, config: dict, layout: list[Column], extras: RegisterExtras | None = None) -> list[Row]:
    order = {c: i for i, c in enumerate((config.get("gl") or {}).get("cost_centres") or [])}
    reason_at = next(i for i, c in enumerate(layout) if c.header == NOT_PAID_HEADER)
    groups: dict[str, list] = {}
    for ln in lines:
        groups.setdefault(cost_centre(ln, config), []).append(ln)
    rows: list[Row] = []

    def totals(group, label_cols):
        values = []
        for col in layout:
            values.append(sum((col.value(ln) for ln in group), ZERO) if col.summed else "")
        values[0], values[1] = label_cols
        return values

    for cc in sorted(groups, key=lambda c: (order.get(c, len(order)), c)):
        group = sorted(groups[cc], key=lambda ln: ln.employee.employee_id)
        for ln in group:
            values = [_number(col.value(ln)) for col in layout]
            values[reason_at] = not_paid_reason(ln, extras)
            rows.append(Row("employee", ln.employee.employee_id, values))
        rows.append(Row("subtotal", cc, totals(group, (f"小計 {cc}", f"{len(group)} 人"))))
    rows.append(Row("total", "", totals(list(lines), ("合計 Total", f"{len(lines)} 人"))))
    return rows


def reconciliation_lines(lines, extras: RegisterExtras | None) -> list[tuple[str, Decimal]]:
    """Below the total: (label, amount). Bank: transferred + negative + not transferred = 實發合計.
    Employer 二代健保: company level, by cost centre, = GL."""
    net = sum((ln.net_pay for ln in lines), ZERO)
    negative = sum((ln.net_pay for ln in lines if ln.net_pay < 0), ZERO)
    not_paid = sum((ln.net_pay for ln in lines if ln.net_pay > 0 and extras
                    and ln.employee.employee_id in extras.not_paid), ZERO)
    transfer_label = ("銀行轉帳合計 Bank Transfer Total" if extras is None or extras.bank_totals is not None
                      else "無轉帳檔（客戶未設定轉帳）應付實發 Net Pay Payable (no bank file)")
    out = [("實發合計 Net Pay Total", net),
           (transfer_label, net - negative - not_paid),
           ("實發負數（轉待扣餘額，不轉帳）Negative Net (outstanding balance)", negative),
           ("未入轉帳檔（原因見每行）Not in the Bank File", not_paid)]
    if extras and extras.employer_supplementary:
        out.append(("雇主二代健保補充保費（公司層級，不分攤至個人）Employer NHI Supplementary Premium (company level)",
                    extras.employer_supplementary))
        for cc, amount in sorted(extras.supplementary_by_centre.items()):
            out.append((f"　其中成本中心 {cc} Of which cost centre {cc}", amount))
    return out


def check_reconciliation(recon: list[tuple[str, Decimal]], extras: RegisterExtras | None) -> list[str]:
    problems = []
    net, bank, negative, not_paid = (a for _, a in recon[:4])
    if bank + negative + not_paid != net:
        problems.append("銀行轉帳 + 負數 + 未入轉帳檔 ≠ 實發合計")
    # against the bank file itself: each format's control total (a format may leave people out, who are
    # then shown as not transferred only when no format takes them)
    if extras and extras.bank_totals:
        if not any(total == bank for total in extras.bank_totals.values()):
            problems.append(f"銀行轉帳合計 {bank} 同轉帳檔控制總額（"
                            + "、".join(f"{f} {t}" for f, t in sorted(extras.bank_totals.items())) + "）唔一樣")
    if extras and extras.employer_supplementary and sum(extras.supplementary_by_centre.values(), ZERO) \
            != extras.employer_supplementary:
        problems.append("雇主二代健保補充保費分攤加總唔等於公司合計")
    return problems


TAX_SPLIT_HEADERS = ["員工編號 Employee ID", "姓名 Name", "應稅項目（已扣請假）Taxable Items after Leave",
                     "免稅 Tax-free Pay", "請假扣款 Leave Deductions", "應發合計 Gross Pay",
                     "勞退自提（扣稅用）Voluntary Pension", "負數項目／追回（不減本月扣繳）Negative Items not Withheld",
                     "負數經常性所得當 0 Negative Monthly Pay Treated as 0", "扣繳所得 Pay for Withholding"]


def tax_split_rows(lines, config: dict) -> tuple[list[str], list[list]]:
    """Per employee: taxable items (after leave) + tax-free + leave = gross; taxable − voluntary pension
    − negative items that do not lower this month's withholding (recoveries, negative bonuses or leave
    corrections: 用戶決定) = pay for withholding."""
    from payroll.classification import withholding_category
    from payroll.gl import item_amounts
    rows = []
    for ln in sorted(lines, key=lambda x: x.employee.employee_id):
        earnings, _ = item_amounts(ln, config)
        leave = ln.personal_leave_deduction + ln.sick_half_pay_deduction + ln.sick_unpaid_deduction
        recovered: dict = {}  # wages recovered for an earlier month: never in this month's withholding
        for code, amount, _month in ln.recoveries:
            recovered[code] = recovered.get(code, ZERO) + amount
        taxable = free = negative = ZERO
        for code, amount in earnings.items():
            category = withholding_category(config, code)
            if category == "NOT_TAXABLE":
                free += amount
                continue
            taxable += amount
            rest = amount - recovered.get(code, ZERO)
            negative += recovered.get(code, ZERO)
            if category == "NON_MONTHLY" and rest < 0:  # a negative one-off does not lower the bonus tax
                negative += rest
        pension = ln.insurance.ee_pension + sum((a.difference for a in ln.premium_adjustments
                                                 if a.item == "ee_pension"), ZERO)
        withheld = ln.withholding.monthly_pay + ln.withholding.non_monthly_pay
        # monthly pay for tax below 0 (e.g. a day's pay less the same day's leave and pension) is taxed as 0
        floor = withheld - (taxable - leave - pension - negative)
        if floor < 0 or (floor and ln.withholding.monthly_pay != 0):
            raise PayrollDataError(f"員工 {ln.employee.employee_id}：應稅／免稅表對唔上扣繳所得 {withheld}，冇出清冊")
        rows.append([ln.employee.employee_id, ln.employee.name, taxable - leave, free, leave, ln.gross_pay,
                     pension, negative, floor, withheld])
    total = ["合計 Total", f"{len(rows)} 人"] + [sum((r[i] for r in rows), ZERO)
                                               for i in range(2, len(TAX_SPLIT_HEADERS))]
    return list(TAX_SPLIT_HEADERS), rows + [total]


def check_tax_split(rows: list[list]) -> list[str]:
    problems = []
    for r in rows[:-1]:
        taxable, free, leave, gross, pension, negative, floor, withheld = (Decimal(str(v or 0)) for v in r[2:10])
        if taxable + free + leave != gross:
            problems.append(f"{r[0]} 應稅 + 免稅 + 請假 ≠ 應發")
        if floor < 0 or taxable - pension - negative + floor != withheld:
            problems.append(f"{r[0]} 應稅 − 自提 − 負數項目 + 當 0 部分 ≠ 扣繳所得")
    total = rows[-1]
    for i in range(2, 10):
        if sum(Decimal(str(r[i] or 0)) for r in rows[:-1]) != Decimal(str(total[i] or 0)):
            problems.append(f"應稅／免稅合計 {TAX_SPLIT_HEADERS[i]}")
    return problems


def title_text(config: dict, period: str, draft: bool, paid_on) -> str:
    return (f"{config['client_name']} 薪資清冊 Payroll Register {period}"
            + (" 試算 DRAFT" if draft else "") + (f"　發薪日 Pay Date {paid_on}" if paid_on else ""))


def _safe_text(cell, value: str) -> None:
    """Text that Excel would read as a formula is kept as text (公式注入)."""
    cell.value = value
    if value.startswith(INJECTION_START):
        cell.data_type = "s"
        cell.quotePrefix = True


# ---------- Excel ----------

def write_register_xlsx(lines, path, config: dict, period: str, draft: bool, paid_on=None,
                        extras: RegisterExtras | None = None) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    layout = register_layout(config)
    rows = build_rows(lines, config, layout, extras)
    recon = reconciliation_lines(lines, extras)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "薪資清冊 Register"
    thin = Side(style="thin", color=theme.LINE)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    ws.cell(1, 1, title_text(config, period, draft, paid_on)).font = Font(bold=True, size=14,
                                                                         color=theme.ACCENT if draft else theme.INK)
    # band row
    col = 1
    for band in dict.fromkeys(c.band for c in layout):
        width = sum(1 for c in layout if c.band == band)
        cell = ws.cell(2, col, band)
        dark = band in DARK_BANDS
        for k in range(col, col + width):
            ws.cell(2, k).fill = PatternFill("solid", fgColor=BAND_COLOURS[band])
            ws.cell(2, k).border = border
        cell.font = Font(bold=True, color="FFFFFF" if dark else theme.INK)
        cell.alignment = Alignment(horizontal="center")
        if width > 1:
            ws.merge_cells(start_row=2, start_column=col, end_row=2, end_column=col + width - 1)
        col += width
    for j, c in enumerate(layout, start=1):
        cell = ws.cell(3, j, c.header)
        cell.font = Font(bold=True, size=9)
        cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        cell.fill = PatternFill("solid", fgColor=theme.PAPER)
        cell.border = border
        ws.column_dimensions[get_column_letter(j)].width = 28 if c.header.startswith("備註") else (
            16 if c.kind == "text" else 12)
    ws.row_dimensions[3].height = 48
    r = 4
    for row in rows:
        for j, (c, v) in enumerate(zip(layout, row.values), start=1):
            cell = ws.cell(r, j)
            if isinstance(v, str):
                _safe_text(cell, v)
            else:
                cell.value = v
                cell.number_format = "#,##0.0" if c.kind == "days" else "#,##0"
            cell.border = border
            if row.kind != "employee":
                cell.font = Font(bold=True)
                cell.fill = PatternFill("solid", fgColor=theme.TOTAL if row.kind == "total" else theme.SUBTOTAL)
        r += 1
    r += 1  # a blank row, then the reconciliation (label in column B, amount in column C)
    for label, amount in recon:
        ws.cell(r, 1, "對帳 Reconciliation").font = Font(bold=True, size=9)
        _safe_text(ws.cell(r, 2), label)
        cell = ws.cell(r, 3, amount)
        cell.number_format = "#,##0"
        cell.font = Font(bold=True)
        r += 1
    ws.freeze_panes = "C4"

    ws2 = wb.create_sheet("應稅／免稅 Tax Split")
    headers, split = tax_split_rows(lines, config)
    ws2.cell(1, 1, title_text(config, period, draft, paid_on)).font = Font(bold=True, size=12)
    for j, h in enumerate(headers, start=1):
        cell = ws2.cell(2, j, h)
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor=theme.PAPER)
        cell.alignment = Alignment(wrap_text=True)
        ws2.column_dimensions[get_column_letter(j)].width = 18
    for i, row in enumerate(split, start=3):
        for j, v in enumerate(row, start=1):
            cell = ws2.cell(i, j)
            if isinstance(v, str):
                _safe_text(cell, v)
            else:
                cell.value = v
                cell.number_format = "#,##0"
            if i == len(split) + 2:
                cell.font = Font(bold=True)
    ws2.freeze_panes = "C3"

    tmp = path.with_name(".tmp_" + path.name)
    try:
        wb.save(tmp)
        check_xlsx(tmp, lines, layout, extras)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def check_xlsx(path, lines, layout: list[Column], extras: RegisterExtras | None = None) -> None:
    """Read the file back: every sub-total and the total must add up, and each row's
    gross − deductions = net; the total net must equal the register's; the reconciliation must add up
    (bank + negative + not transferred = net; employer 二代健保 by centre = company); every row of the
    「應稅／免稅」 sheet must add up."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True)
    ws = wb.worksheets[0]
    data, recon = [], []
    for row in ws.iter_rows(min_row=4, values_only=True):
        if row[0] == "對帳 Reconciliation":
            recon.append((row[1], Decimal(str(row[2] or 0))))
        elif any(v not in (None, "") for v in row):
            data.append(row)
    idx = {c.header: i for i, c in enumerate(layout)}
    summed = [i for i, c in enumerate(layout) if c.summed]
    problems = []
    group: list = []
    subtotals: list = []
    for row in data:
        label = str(row[0] or "")
        if label.startswith("小計"):
            for i in summed:
                if sum(Decimal(str(r[i] or 0)) for r in group) != Decimal(str(row[i] or 0)):
                    problems.append(f"{label} {layout[i].header}")
            subtotals.append(row)
            group = []
        elif label.startswith("合計"):
            for i in summed:
                if sum(Decimal(str(r[i] or 0)) for r in subtotals) != Decimal(str(row[i] or 0)):
                    problems.append(f"合計 {layout[i].header}")
            if Decimal(str(row[idx["實發金額 Net Pay"]])) != sum((ln.net_pay for ln in lines), ZERO):
                problems.append("合計實發唔等於薪資清冊")
        else:
            group.append(row)
            g, d, n = (Decimal(str(row[idx[h]] or 0)) for h in
                       ("應發合計 Gross Pay", "扣項合計 Total Deductions", "實發金額 Net Pay"))
            if g - d != n:
                problems.append(f"{label} 應發 − 扣項 ≠ 實發")
    expected = reconciliation_lines(lines, extras)
    if [(str(a), b) for a, b in recon] != [(a, b) for a, b in expected]:
        problems.append("對帳行同計算唔一樣")
    problems += check_reconciliation(recon or expected, extras)
    split = [list(r) for r in wb.worksheets[1].iter_rows(min_row=3, values_only=True)]
    problems += check_tax_split(split)
    if problems:
        raise PayrollDataError("薪資清冊 Excel 讀返出嚟對唔上：" + "、".join(problems))


# ---------- PDF ----------

def _text(value, kind: str) -> str:
    if value == "" or value is None:
        return ""
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    if isinstance(value, Decimal):
        if kind == "days":
            return "" if value == 0 else f"{value:,.1f}"
        return f"{value:,.0f}"
    return str(value)


def band_pages(layout: list[Column], max_width: float, widths: list[float]) -> list[list[int]]:
    """Column index groups, one per page width: ID and name on every page, bands kept whole where they
    fit, unless 40% or more of the page would stay empty; a band split over pages is headed 「續」. Every column is on exactly one page
    and no page is wider than max_width, or it stops."""
    fixed = [0, 1]
    used = widths[0] + widths[1]
    pages, current, width = [], [], used
    for band in dict.fromkeys(c.band for c in layout):
        cols = [i for i, c in enumerate(layout) if c.band == band and i not in fixed]
        w = sum(widths[i] for i in cols)
        left = max_width - width
        if current and width + w > max_width and w <= max_width - used and left < 0.4 * (max_width - used):
            pages.append(fixed + current)  # the band fits whole on a new page (and little room is left here)
            current, width = [], used
        for i in cols:  # column by column, so a band too wide for one page goes on to the next
            if current and width + widths[i] > max_width:
                pages.append(fixed + current)
                current, width = [], used
            current.append(i)
            width += widths[i]
    if current:
        pages.append(fixed + current)
    placed = [i for page in pages for i in page if i not in fixed]
    too_wide = [n for n, page in enumerate(pages, 1) if sum(widths[i] for i in page) > max_width + 1e-6]
    if sorted(placed) != [i for i in range(len(layout)) if i not in fixed] or too_wide:
        raise PayrollDataError("薪資清冊 PDF 排版有欄位放唔落（欄太闊），冇出 PDF")
    return pages


def write_register_pdf(lines, path, config: dict, period: str, draft: bool, paid_on=None,
                       extras: RegisterExtras | None = None) -> Path:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from payroll.payslip import _fonts
    regular, bold = _fonts()
    layout = register_layout(config)
    rows = build_rows(lines, config, layout, extras)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    page_w, page_h = landscape(A4)
    margin = 10 * mm
    widths = [(70 if c.header.startswith("備註") else 30 if c.header == NOT_PAID_HEADER
               else 19 if c.kind == "text" else 15) * mm for c in layout]
    widths[0], widths[1] = 15 * mm, 15 * mm
    head = ParagraphStyle("h", fontName=bold, fontSize=6, leading=7.2)
    head_dark = ParagraphStyle("hd", parent=head, textColor=colors.white)
    cellst = ParagraphStyle("c", fontName=regular, fontSize=6, leading=7)
    title_st = ParagraphStyle("t", fontName=bold, fontSize=11, leading=14,
                              textColor=colors.HexColor(theme.hx(theme.ACCENT)) if draft else colors.HexColor(theme.hx(theme.INK)))
    story = []
    pages = band_pages(layout, page_w - 2 * margin, widths)
    for p, cols in enumerate(pages):
        bands_row, header_row = [], []
        spans = []
        prev, start = None, 0
        shown_before = {layout[j].band for pg in pages[:p] for j in pg[2:]}
        for k, i in enumerate(cols):
            band = layout[i].band
            label = band + ("（續）" if band in shown_before and k >= 2 else "")
            bands_row.append(label if band != prev else "")
            if band != prev and prev is not None:
                spans.append((start, k - 1, prev))
                start = k
            prev = band
            header_row.append(Paragraph(escape(layout[i].header), head))
        spans.append((start, len(cols) - 1, prev))
        data = [[Paragraph(escape(b), head_dark if b.split("（")[0] in DARK_BANDS else head) if b else ""
                 for b in bands_row], header_row]
        styles = [("FONT", (0, 0), (-1, -1), regular, 6), ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor(theme.hx(theme.LINE))),
                  ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
        for a, b, band in spans:
            if b > a:
                styles.append(("SPAN", (a, 0), (b, 0)))
            styles.append(("BACKGROUND", (a, 0), (b, 0), colors.HexColor("#" + BAND_COLOURS[band])))
        styles.append(("BACKGROUND", (0, 1), (-1, 1), colors.HexColor(theme.hx(theme.PAPER))))
        for r_i, row in enumerate(rows, start=2):
            line = []
            for i in cols:
                text = _text(row.values[i], layout[i].kind)
                wrap = layout[i].header.startswith("備註") or layout[i].header == NOT_PAID_HEADER
                line.append(Paragraph(escape(text), cellst) if wrap else text)
            data.append(line)
            if row.kind != "employee":
                styles.append(("BACKGROUND", (0, r_i), (-1, r_i),
                               colors.HexColor(theme.hx(theme.TOTAL if row.kind == "total" else theme.SUBTOTAL))))
                styles.append(("FONT", (0, r_i), (-1, r_i), bold, 6))
        for k, i in enumerate(cols):
            if layout[i].kind != "text":
                styles.append(("ALIGN", (k, 2), (k, -1), "RIGHT"))
        table = Table(data, colWidths=[widths[i] for i in cols], repeatRows=2)
        table.setStyle(TableStyle(styles))
        story += [Paragraph(escape(title_text(config, period, draft, paid_on)), title_st), Spacer(1, 2 * mm), table]
        if p < len(pages) - 1:
            story.append(PageBreak())
    recon = reconciliation_lines(lines, extras)
    problems = check_reconciliation(recon, extras)
    if problems:
        raise PayrollDataError("薪資清冊 PDF 對帳唔啱：" + "、".join(problems))
    recon_table = Table([[Paragraph(escape(label), cellst), _text(amount, "money")] for label, amount in recon],
                        colWidths=[120 * mm, 30 * mm])
    recon_table.setStyle(TableStyle([("FONT", (0, 0), (-1, -1), regular, 7), ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                                     ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor(theme.hx(theme.LINE))),
                                     ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(theme.hx(theme.PAPER)))]))
    story += [Spacer(1, 4 * mm), KeepTogether([Paragraph("對帳 Reconciliation", title_st), recon_table])]

    def numbered_canvas(*args, **kwargs):
        from reportlab.pdfgen.canvas import Canvas

        class _C(Canvas):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self._saved = []

            def showPage(self):
                self._saved.append(dict(self.__dict__))
                self._startPage()

            def save(self):
                total = len(self._saved)
                for n, state in enumerate(self._saved, start=1):
                    self.__dict__.update(state)
                    self.setFont(regular, 7)
                    self.drawRightString(page_w - margin, 6 * mm, f"第 {n}／{total} 頁 Page {n} of {total}")
                    super().showPage()
                super().save()
        return _C(*args, **kwargs)

    tmp = path.with_name(".tmp_" + path.name)
    try:
        doc = SimpleDocTemplate(str(tmp), pagesize=landscape(A4), leftMargin=margin, rightMargin=margin,
                                topMargin=margin, bottomMargin=12 * mm,
                                title=f"Payroll Register {period}", author=config["client_name"])
        doc.build(story, canvasmaker=numbered_canvas)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path
