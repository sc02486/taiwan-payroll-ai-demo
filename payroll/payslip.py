"""Payslips (工資明細): one PDF per employee per run, Chinese and English side by side.

勞動基準法施行細則第 14-1 條 (https://law.moj.gov.tw/LawClass/LawSingle.aspx?pcode=N0030002&flno=14-1):
an employer gives each worker the agreed wage (勞雇議定工資總額), each pay item paid, each item
deducted under law or agreement, and the amount actually paid; it may be given electronically.

User decisions: one PDF per employee, both languages on the same page (labels are the client's
pay item names `name_zh name_en`); not encrypted (the client sends the files through its own
secure channel); employer costs listed with a note that they are not deducted from net pay; made
on every run, a trial run carries a 「試算 DRAFT」 watermark; dates as 2026-12-31; an outstanding
balance (待扣餘額) shows when there is one. The bank account shows only its last 4 digits.

Every payslip is built and checked (earnings − deductions = net pay, and each total equals the
register's) before any file is written. Files are written to a temporary folder and moved into
output/payslips_YYYY-MM only when all of them are done, so a run that stops leaves no payslips
of an earlier run behind (the old folder is removed at the start of the run).
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from payroll.common import PayrollDataError, parse_period
from payroll.employment import period_for, periods_in_month

ZERO = Decimal(0)
WATERMARK = "試算 DRAFT"
NEGATIVE_NET_NOTE = "實發金額為負數：公司先墊，計入待扣餘額 Negative net pay: advanced by the company and added to your outstanding balance"
EMPLOYER_NOTE = "以下由公司負擔，不自實發金額扣除 Paid by the employer, not deducted from net pay"

EMPLOYER_LINES = [
    ("er_labor", "勞保（雇主負擔）ER Labor Insurance"),
    ("er_employment", "就保（雇主負擔）ER Employment Insurance"),
    ("er_occupational", "職災保險 ER Occupational Accident Insurance"),
    ("er_arrears", "積欠工資墊償基金 ER Wage Arrears Fund"),
    ("er_pension", "勞退雇主提繳 ER Pension"),
    ("er_health", "健保（雇主負擔）ER Health Insurance"),
]


def amount_text(value: Decimal) -> str:
    """30000 -> 30,000; -1000 -> -1,000; keeps decimals if any (12.5 -> 12.5)."""
    return f"{value:,}"


def days_text(value: Decimal) -> str:
    return str(value.quantize(Decimal(1)) if value == value.to_integral_value() else value.normalize())


def mask_account(account: str) -> str:
    """Only the last 4 digits show; other digits become *, dashes stay (999-0001-0000000002 -> ***-****-******0002)."""
    digits = sum(c.isdigit() for c in account)
    shown, out = 0, []
    for c in reversed(account):
        if c.isdigit():
            out.append(c if shown < 4 else "*")
            shown += 1
        else:
            out.append(c)
    return "".join(reversed(out)) if digits else ""


@dataclass
class Payslip:
    employee_id: str
    title: str
    header: list[tuple[str, str]]
    sections: list[tuple[str, list[tuple[str, str]], str]] = field(default_factory=list)  # (title, rows, note)


NO_TRANSFER = "本月不轉帳 No transfer this month"


def _account_text(ln, not_paid_reason: str) -> str:
    """Masked account; no transfer when net pay is 0 or less, or the bank file left the employee out."""
    if ln.net_pay <= 0:
        return NO_TRANSFER
    if not_paid_reason:  # the reason is for the client (bank summary); the employee sees the next step
        return f"{NO_TRANSFER}（公司另行安排付款 To be paid separately by the company）"
    return mask_account(ln.employee.bank_account) or "—"


def _labels(config: dict) -> dict[str, str]:
    return {i["code"]: f"{i['name_zh']} {i['name_en']}" for i in config["pay_items"]}


def build_payslip(ln, config: dict, paid_on: date, balance_after: Decimal = ZERO, not_paid_reason: str = "",
                  ytd=None) -> Payslip:
    """The content of one employee's payslip. Stops if the amounts do not add up."""
    from payroll.adjustments import leave_item_codes
    from payroll.gl import item_amounts
    emp = ln.employee
    earnings, deductions = item_amounts(ln, config)
    earn_total = sum(earnings.values(), ZERO)
    ded_total = sum(deductions.values(), ZERO)
    problems = []
    if earn_total != ln.gross_pay:
        problems.append(f"收入項目合計 {earn_total} ≠ 應發合計 {ln.gross_pay}")
    if ded_total != ln.total_deductions:
        problems.append(f"扣除項目合計 {ded_total} ≠ 扣項合計 {ln.total_deductions}")
    if ln.gross_pay - ln.total_deductions != ln.net_pay:
        diff = ln.gross_pay - ln.total_deductions - ln.net_pay
        problems.append(f"應發 {ln.gross_pay} − 扣項 {ln.total_deductions} ≠ 實發 {ln.net_pay}（差 {diff}）")
    if problems:
        raise PayrollDataError(f"員工 {emp.employee_id} 工資明細數唔對：{'；'.join(problems)}，冇出任何工資明細")

    labels = _labels(config)
    order = [i["code"] for i in config["pay_items"]]
    leave_days = dict(zip(leave_item_codes(config),
                          (ln.personal_leave_days, ln.sick_half_pay_days, ln.sick_unpaid_days)))

    def rows(amounts: dict) -> list[tuple[str, str]]:
        out = []
        for code in sorted(amounts, key=lambda c: order.index(c) if c in order else len(order)):
            if amounts[code] == 0:
                continue
            label = labels.get(code, code)
            if code in leave_days:
                label += f"（{days_text(leave_days[code])} 日 days）"
            out.append((label, amount_text(amounts[code])))
        return out

    _, end = parse_period(ln.period)
    shown = periods_in_month(emp, ln.period) or [p for p in [period_for(emp, end)] if p]
    hires = "、".join(p.hire_date.isoformat() for p in shown) or emp.hire_date.isoformat()
    leaves = "、".join(p.termination_date.isoformat() for p in shown if p.termination_date)
    header = [
        ("計薪月份 Pay Period", ln.period),
        ("出糧日 Pay Date", paid_on.isoformat()),
        ("員工編號 Employee ID", emp.employee_id),
        ("姓名 Name", emp.name),
        ("到職日 Hire Date", hires),
        ("離職日 Termination Date", leaves or "—"),
        ("入帳銀行帳號 Bank Account", _account_text(ln, not_paid_reason)),
    ]
    slip = Payslip(emp.employee_id, f"{config['client_name']}　工資明細 Payslip　{ln.period}", header)

    paid_days = ("全月 Full month" if ln.paid_days is None else f"{ln.paid_days} 日 days")
    if ln.post_termination:
        paid_days = "0 日 days（離職後付款 Paid after leaving）"
    slip.sections.append(("議定工資 Agreed Wage", [
        ("月薪 Monthly Salary", amount_text(emp.monthly_salary)),
        ("計薪天數 Paid Days", paid_days)], ""))
    slip.sections.append(("收入項目 Earnings", rows(earnings) + [("應發合計 Gross Pay", amount_text(ln.gross_pay))], ""))
    slip.sections.append(("扣除項目 Deductions",
                          rows(deductions) + [("扣項合計 Total Deductions", amount_text(ln.total_deductions))], ""))
    slip.sections.append(("實發金額 Net Pay", [("實發金額 Net Pay", amount_text(ln.net_pay))],
                          NEGATIVE_NET_NOTE if ln.net_pay < 0 else ""))
    if balance_after:
        slip.sections.append(("待扣餘額 Outstanding Balance", [
            ("本月後尚欠公司 Owed to the company after this pay", amount_text(balance_after))],
            "會喺之後嘅薪資扣回 To be recovered from later pay"))

    ins = ln.insurance
    if ins.days:
        info = [
            ("勞保投保薪資 Labor Insured Salary", amount_text(ins.labor_wage)),
            ("勞退月提繳工資 Pension Wage", amount_text(ins.pension_wage)),
            ("勞退自提率 Voluntary Pension Rate", f"{(emp.pension_voluntary_rate * 100).normalize():f}%"),
            ("保險計費日數 Insured Days", f"{ins.days} 日 days"),
            ("健保投保金額 Health Insured Amount", amount_text(ins.health_wage) if ins.health_wage else "本月不計 None this month"),
        ]
        if ins.health_wage:
            info.append(("健保眷屬人數 NHI Dependants", str(ins.nhi_dependants)))
    else:
        info = [("本月未投保 Not insured this month", "—")]
    slip.sections.append(("投保資料 Insurance", info, ""))

    slip.sections.append(("請假 Leave", [
        ("事假日數 Personal Leave Days", days_text(ln.personal_leave_days)),
        ("病假日數（半薪）Sick Leave Days (Half Pay)", days_text(ln.sick_half_pay_days)),
        ("病假日數（無薪）Sick Leave Days (Unpaid)", days_text(ln.sick_unpaid_days)),
        ("病假年度累計日數（含本月）Sick Leave Days This Leave Year (incl. this month)",
         days_text(ln.sick_year_to_date_days)),
    ], ""))

    if ytd is not None:
        from payroll.ytd import FIELDS, LABELS
        lines = [(LABELS[k], amount_text(ytd.totals[k])) for k in FIELDS
                 if ytd.totals[k] or k in ("gross", "taxable", "net")]
        lines.insert(0, ("計入月份 Months counted", "、".join(ytd.months)))
        slip.sections.append((f"{ytd.year} 年度累計 Year to Date（按出糧日 by pay date，至 {ytd.pay_date}）",
                              lines, "；".join(ytd.notes)))

    employer = [(label, amount_text(getattr(ins, key))) for key, label in EMPLOYER_LINES if getattr(ins, key)]
    if ln.premium_employer_adjustment:
        employer.append(("前期保費調整（雇主）ER Prior Insurance Adjustment", amount_text(ln.premium_employer_adjustment)))
    employer.append(("雇主負擔合計 Employer Total", amount_text(ins.employer_total + ln.premium_employer_adjustment)))
    slip.sections.append(("雇主負擔 Employer Contributions", employer, EMPLOYER_NOTE))
    if ln.remarks:
        slip.sections.append(("備註 Remarks", [("；".join(ln.remarks), "")], ""))
    return slip


# ---------- PDF ----------

FONT_DIR = Path(__file__).resolve().parent.parent / "fonts"
FONTS = {"PayslipRegular": "NotoSansTC-Regular.ttf", "PayslipBold": "NotoSansTC-Bold.ttf"}


def _fonts() -> tuple[str, str]:
    """Noto Sans TC (SIL Open Font License), embedded in each PDF (only the characters used), so
    every PDF reader shows the Chinese text; a non-embedded font shows blank in readers without
    Chinese fonts."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for name, file in FONTS.items():
        if name not in pdfmetrics.getRegisteredFontNames():
            path = FONT_DIR / file
            if not path.exists():
                raise PayrollDataError(f"搵唔到工資明細字型 {path}")
            pdfmetrics.registerFont(TTFont(name, str(path)))
    return "PayslipRegular", "PayslipBold"


def render_pdf(slip: Payslip, path: Path, draft: bool) -> None:
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font, bold = _fonts()
    from payroll import theme

    def c(code):
        return colors.HexColor(theme.hx(code))
    ink, accent, line = c(theme.INK), c(theme.ACCENT), c(theme.LINE)
    title = ParagraphStyle("t", fontName=bold, fontSize=13, leading=17, textColor=colors.white)
    head = ParagraphStyle("h", fontName=bold, fontSize=9, leading=11, textColor=ink)
    cell = ParagraphStyle("c", fontName=font, fontSize=7.6, leading=9.2)
    strong = ParagraphStyle("s", fontName=bold, fontSize=7.6, leading=9.2)
    note = ParagraphStyle("n", fontName=font, fontSize=7.2, leading=9, textColor=c(theme.MUTED))
    kpi_label = ParagraphStyle("kl", fontName=font, fontSize=7.5, leading=9, textColor=c(theme.MUTED))
    kpi_value = ParagraphStyle("kv", fontName=bold, fontSize=14, leading=16, textColor=ink)
    kpi_net = ParagraphStyle("kn", parent=kpi_value, textColor=accent)
    width = A4[0] - 30 * mm

    def table(rows, widths):
        totals = []

        def para(text, r, col):
            total = len(r) == 2 and ("合計" in r[0] or "實發金額" in r[0])
            base = strong if total else cell
            if len(r) == 2 and col == 1:
                base = ParagraphStyle(base.name + "r", parent=base, alignment=TA_RIGHT)
            return Paragraph(escape(str(text)), base)
        data = [[para(c, r, i) for i, c in enumerate(r)] for r in rows]
        totals = [i for i, r in enumerate(rows) if len(r) == 2 and ("合計" in r[0] or "實發金額" in r[0])]
        t = Table(data, colWidths=widths)
        style = [("LINEBELOW", (0, 0), (-1, -1), 0.3, line),
                 ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                 ("TOPPADDING", (0, 0), (-1, -1), 0.9), ("BOTTOMPADDING", (0, 0), (-1, -1), 0.9)]
        for i in totals:
            style.append(("BACKGROUND", (0, i), (-1, i), c(theme.SUBTOTAL)))
            style.append(("LINEABOVE", (0, i), (-1, i), 0.8, ink))
        t.setStyle(TableStyle(style))
        return t

    def bar(text, style, height_pad=1.4, fill=None):
        t = Table([[Paragraph(escape(text), style)]], colWidths=[width])
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), fill or c(theme.BAND)),
                               ("LEFTPADDING", (0, 0), (-1, -1), 6),
                               ("TOPPADDING", (0, 0), (-1, -1), height_pad),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), height_pad)]))
        return t

    def find(label):
        for _, rows, _ in slip.sections:
            for r in rows:
                if len(r) == 2 and r[0].startswith(label):
                    return r[1]
        return ""

    story = [bar(slip.title, title, 5, accent), Spacer(1, 2.5 * mm)]
    kpis = [("應發合計 Gross Pay", find("應發合計")), ("扣項合計 Total Deductions", find("扣項合計")),
            ("實發金額 Net Pay", find("實發金額"))]
    strip = Table([[[Paragraph(escape(k), kpi_label), Paragraph(escape(v), kpi_net if k.startswith("實發") else kpi_value)]
                    for k, v in kpis]],
                  colWidths=[width / 3] * 3)
    strip.setStyle(TableStyle([("BOX", (0, 0), (1, 0), 0.6, line), ("LINEAFTER", (0, 0), (0, 0), 0.6, line),
                               ("BACKGROUND", (2, 0), (2, 0), c(theme.ACCENT_TINT)), ("BOX", (2, 0), (2, 0), 0.6, accent),
                               ("LEFTPADDING", (0, 0), (-1, -1), 6), ("TOPPADDING", (0, 0), (-1, -1), 4),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story += [strip, Spacer(1, 2.5 * mm)]
    pairs = [slip.header[i:i + 2] for i in range(0, len(slip.header), 2)]
    grid = [[a for kv in p for a in kv] + [""] * (4 - 2 * len(p)) for p in pairs]
    story.append(table(grid, [width * 0.22, width * 0.28, width * 0.22, width * 0.28]))
    for name, rows, remark in slip.sections:
        story += [Spacer(1, 1.3 * mm), bar(name, head)]
        if remark:
            story.append(Paragraph(escape(remark), note))
        story.append(table(rows, [width * 0.72, width * 0.28]))

    def watermark(canvas, doc):
        if not draft:
            return
        canvas.saveState()
        canvas.setFont(bold, 60)
        canvas.setFillColor(colors.Color(0.8, 0.1, 0.1, alpha=0.18))
        canvas.translate(A4[0] / 2, A4[1] / 2)
        canvas.rotate(35)
        canvas.drawCentredString(0, 0, WATERMARK)
        canvas.restoreState()

    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=10 * mm, bottomMargin=8 * mm, title=slip.title,
                            author="", creator="", producer="", subject="")
    doc.build(story, onFirstPage=watermark, onLaterPages=watermark)


# ---------- files ----------

def payslip_dir(out_dir, period: str) -> Path:
    return Path(out_dir) / f"payslips_{period}"


def remove_old_payslips(out_dir, period: str) -> None:
    for folder in (payslip_dir(out_dir, period), Path(out_dir) / f".payslips_{period}.tmp"):
        if folder.exists():
            shutil.rmtree(folder)


def build_payslips(lines, config: dict, paid_on: date, balances_after: dict | None = None,
                   not_paid: dict | None = None, ytd: dict | None = None) -> list[Payslip]:
    """All payslips of a run; stops (nothing written) if any employee's amounts do not add up.
    not_paid: employee id -> why the bank file left a positive net pay out (shown instead of the account)."""
    balances_after, not_paid = balances_after or {}, not_paid or {}
    return [build_payslip(ln, config, paid_on, balances_after.get(ln.employee.employee_id, ZERO),
                          not_paid.get(ln.employee.employee_id, ""),
                          (ytd or {}).get(ln.employee.employee_id)) for ln in lines]


def stage_payslips(out_dir, period: str, slips: list[Payslip], draft: bool) -> Path:
    """Write one PDF per employee into a hidden folder (publish_payslips moves it into place)."""
    tmp = Path(out_dir) / f".payslips_{period}.tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        for slip in slips:
            render_pdf(slip, tmp / f"{slip.employee_id}.pdf", draft)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)  # never leave half the payslips (names, pay) behind
        raise
    return tmp


def publish_payslips(out_dir, period: str, staged: Path) -> Path:
    final = payslip_dir(out_dir, period)
    if final.exists():
        shutil.rmtree(final)
    staged.rename(final)
    return final


def write_payslips(out_dir, period: str, slips: list[Payslip], config: dict, draft: bool) -> Path:
    """Write one PDF per employee into output/payslips_YYYY-MM (replacing the folder)."""
    remove_old_payslips(out_dir, period)
    return publish_payslips(out_dir, period, stage_payslips(out_dir, period, slips, draft))
