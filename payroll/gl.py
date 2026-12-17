"""GL journal (GL 入帳報表): one journal entry per payroll run, by account and cost centre.

Everything client-specific is in the client config `gl`: the accounts (with whether an account
is split by cost centre), which account each pay item and employer cost goes to, the default
cost centre, and the columns of the file. No personal data goes into the file: lines are summed
by account, cost centre and side.

Accrual basis (用戶揀): employer costs (premiums, pension, employer 二代健保) are booked in the pay
month as expense and payable. The employer 二代健保 premium is worked out for the whole company,
so it is split over cost centres in proportion to each cost centre's positive
「薪資總額 − 投保金額總額」; rounding to whole dollars, the remainder goes to the largest share.

Sides: earnings debit their account; deductions credit theirs (leave deductions credit the salary
expense, which lowers it); a negative amount books on the other side. Net pay: positive credits
net pay payable, negative (the company paid ahead) debits the employee receivable.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
import decimal
from decimal import Decimal
from pathlib import Path

from payroll.common import PayrollDataError, parse_period

ZERO = Decimal(0)
# employer premium items (the names PremiumAdjustment.item uses) and the employer 二代健保
EMPLOYER_ITEMS = ["er_labor", "er_employment", "er_occupational", "er_arrears", "er_pension", "er_health",
                  "er_nhi_supplementary"]
COLUMNS = {
    "date": "日期 Date", "journal_id": "分錄號 Journal ID", "account": "科目代碼 Account",
    "account_name": "科目名稱 Account Name", "cost_centre": "成本中心 Cost Centre",
    "debit": "借方 Debit", "credit": "貸方 Credit", "description": "摘要 Description",
}
STANDARD_COLUMNS = list(COLUMNS)


# ---------- config ----------

def validate_gl_config(config: dict) -> None:
    """Check the client's GL settings (no `gl` section: no GL journal)."""
    g = config.get("gl")
    if g is None:
        return
    accounts = g.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        raise PayrollDataError("gl.accounts（會計科目）未填")
    for code, a in accounts.items():
        if not isinstance(a, dict) or not str(a.get("name", "")).strip():
            raise PayrollDataError(f"gl.accounts {code} 要有 name（科目名稱）")

    def known(code, where):
        if code not in accounts:
            raise PayrollDataError(f"{where} 對照嘅科目 {code!r} 唔喺 gl.accounts 入面")

    if not str(g.get("default_cost_centre", "")).strip():
        raise PayrollDataError("gl.default_cost_centre（預設成本中心）未填")
    allowed = g.get("cost_centres")
    if allowed is not None and g["default_cost_centre"] not in allowed:
        raise PayrollDataError(f"gl.default_cost_centre {g['default_cost_centre']} 唔喺 gl.cost_centres 入面")
    items = g.get("items") or {}
    for item in config["pay_items"]:
        if item.get("enabled"):
            if item["code"] not in items:
                raise PayrollDataError(f"薪資項目 {item['code']}（{item.get('name_zh', '')}）冇 GL 對照科目（gl.items）")
            known(items[item["code"]], f"gl.items {item['code']}")
    employer = g.get("employer") or {}
    for key in EMPLOYER_ITEMS:
        m = employer.get(key)
        if not isinstance(m, dict) or "expense" not in m or "payable" not in m:
            raise PayrollDataError(f"gl.employer.{key} 要有 expense（費用科目）同 payable（應付科目）")
        known(m["expense"], f"gl.employer.{key}.expense")
        known(m["payable"], f"gl.employer.{key}.payable")
    net = g.get("net_pay") or {}
    for key in ("payable", "receivable"):
        if key not in net:
            raise PayrollDataError(f"gl.net_pay.{key} 未填（實發正數入應付薪資、負數入應收員工款）")
        known(net[key], f"gl.net_pay.{key}")
    columns = g.get("columns", STANDARD_COLUMNS)
    unknown = [c for c in columns if c not in COLUMNS]
    if unknown or not columns:
        raise PayrollDataError(f"gl.columns 有唔識嘅欄位 {unknown}，可以用：{'、'.join(COLUMNS)}")


# ---------- the journal ----------

@dataclass(frozen=True)
class JournalLine:
    account: str
    cost_centre: str  # "" when the account is not split by cost centre
    debit: Decimal
    credit: Decimal
    items: tuple[str, ...] = ()  # what the line is made of (for its description), in booking order


# what an employer premium or net pay line is made of, for the description column
EMPLOYER_LABELS = {"er_labor": "勞保（雇主）", "er_employment": "就保（雇主）", "er_occupational": "職災保險（雇主）",
                   "er_arrears": "工資墊償基金（雇主）", "er_health": "健保（雇主）", "er_pension": "勞退（雇主）",
                   "er_nhi_supplementary": "二代健保補充保費（雇主）"}
NET_PAY_LABEL = {True: "員工欠款（實發負數）", False: "實發薪資"}


def cost_centre_of(employee, config: dict) -> str:
    g = config["gl"]
    cc = (getattr(employee, "cost_centre", "") or "").strip() or g["default_cost_centre"]
    allowed = g.get("cost_centres")
    if allowed is not None and cc not in allowed:
        raise PayrollDataError(f"員工 {employee.employee_id} 成本中心 {cc} 唔喺 gl.cost_centres 入面（打錯？）")
    return cc


def item_amounts(ln, config: dict) -> tuple[dict, dict]:
    """(earnings, deductions) of one pay line: pay item code -> amount (deductions as amounts deducted)."""
    from payroll.adjustments import leave_item_codes
    from payroll.insurance import employee_item_codes
    types = {i["code"]: i["type"] for i in config["pay_items"]}
    earnings = {"BASE": ln.base_salary, config["prior_adjustment"]["pay_item"]: ln.prior_adjustment}
    deductions = dict(zip(leave_item_codes(config),
                          (ln.personal_leave_deduction, ln.sick_half_pay_deduction, ln.sick_unpaid_deduction)))
    for code, amount in ln.payment_amounts.items():
        target = earnings if types[code] == "earning" else deductions
        target[code] = target.get(code, ZERO) + amount
    ins = ln.insurance
    codes = employee_item_codes(config)
    for key, amount in (("labor", ins.ee_labor), ("employment", ins.ee_employment),
                        ("pension_voluntary", ins.ee_pension), ("health", ins.ee_health)):
        deductions[codes[key]] = deductions.get(codes[key], ZERO) + amount
    for code, amount in ((config["social_insurance"]["prior_adjustment_item"], ln.premium_deduction),
                         (config["withholding"]["tax_item"], ln.withholding.total),
                         (config["nhi_supplementary"]["pay_item"], ln.supplementary.premium)):
        deductions[code] = deductions.get(code, ZERO) + amount
    return earnings, deductions


def allocate(total: Decimal, weights: dict[str, Decimal], rounding: dict | None = None) -> dict[str, Decimal]:
    """Split a total by positive weights, rounded as `rounding` (method, decimal_places; default
    half up to whole dollars); the rounding remainder goes to the largest share (ties: the smaller code)."""
    rounding = rounding or {"method": "ROUND_HALF_UP", "decimal_places": 0}
    unit = Decimal(1).scaleb(-int(rounding["decimal_places"]))
    positive = {k: w for k, w in weights.items() if w > 0}
    if total == 0 or not positive:
        return {}
    base = sum(positive.values())
    shares = {k: (total * w / base).quantize(unit, rounding=getattr(decimal, rounding["method"]))
              for k, w in positive.items()}
    largest = sorted(positive, key=lambda k: (-positive[k], k))[0]
    shares[largest] += total - sum(shares.values())
    return shares


def supplementary_allocation(lines, config: dict, employer_supplementary) -> dict[str, Decimal]:
    """The employer 二代健保 premium (company level) shared by cost centre, by each centre's salary
    above the health insured amount; GL and the payroll register both use this."""
    if employer_supplementary is None or not employer_supplementary.premium:
        return {}
    weights: dict[str, Decimal] = {}
    for ln in lines:
        cc = cost_centre_of(ln.employee, config)
        weights[cc] = weights.get(cc, ZERO) + ln.salary_paid - ln.insurance.health_wage
    return allocate(employer_supplementary.premium, weights, config["nhi_supplementary"]["rounding"])


def build_journal(lines, config: dict, employer_supplementary) -> list[JournalLine]:
    g = config["gl"]
    accounts = g["accounts"]
    sums: dict[tuple[str, str, str], Decimal] = {}
    labels: dict[tuple[str, str, str], list[str]] = {}
    names = {i["code"]: i.get("name_zh") or i["code"] for i in config["pay_items"]}

    def book(account: str, cc: str, amount: Decimal, debit: bool, label: str) -> None:
        if amount == 0:
            return
        if amount < 0:
            amount, debit = -amount, not debit
        key = (account, cc if accounts[account].get("cost_centre") else "", "D" if debit else "C")
        sums[key] = sums.get(key, ZERO) + amount
        if label not in labels.setdefault(key, []):
            labels[key].append(label)

    for ln in lines:
        cc = cost_centre_of(ln.employee, config)
        earnings, deductions = item_amounts(ln, config)
        if sum(earnings.values(), ZERO) - sum(deductions.values(), ZERO) != ln.net_pay:
            raise PayrollDataError(f"員工 {ln.employee.employee_id}：GL 項目加減唔等於實發 {ln.net_pay}，冇出 GL")
        for code, amount in earnings.items():
            book(g["items"][code], cc, amount, True, names.get(code, code))
        for code, amount in deductions.items():
            book(g["items"][code], cc, amount, False, names.get(code, code))
        if ln.net_pay > 0:
            book(g["net_pay"]["payable"], cc, ln.net_pay, False, NET_PAY_LABEL[False])
        else:
            book(g["net_pay"]["receivable"], cc, -ln.net_pay, True, NET_PAY_LABEL[True])
        ins = ln.insurance
        for key, amount in (("er_labor", ins.er_labor), ("er_employment", ins.er_employment),
                            ("er_occupational", ins.er_occupational), ("er_arrears", ins.er_arrears),
                            ("er_pension", ins.er_pension), ("er_health", ins.er_health)):
            book(g["employer"][key]["expense"], cc, amount, True, EMPLOYER_LABELS[key])
            book(g["employer"][key]["payable"], cc, amount, False, EMPLOYER_LABELS[key])
        # employer premiums of closed months, each on its own item's accounts (勞退 apart from 勞保)
        prior_er = [a for a in ln.premium_adjustments if not a.employee_item]
        if sum((a.difference for a in prior_er), ZERO) != ln.premium_employer_adjustment:
            raise PayrollDataError(f"員工 {ln.employee.employee_id}：前期雇主保費明細加總唔等於合計，冇出 GL")
        for a in prior_er:
            label = "前期" + EMPLOYER_LABELS.get(a.item, a.item)
            book(g["employer"][a.item]["expense"], cc, a.difference, True, label)
            book(g["employer"][a.item]["payable"], cc, a.difference, False, label)
    if employer_supplementary is not None and employer_supplementary.premium:
        m = g["employer"]["er_nhi_supplementary"]
        for cc, amount in supplementary_allocation(lines, config, employer_supplementary).items():
            book(m["expense"], cc, amount, True, EMPLOYER_LABELS["er_nhi_supplementary"])
        book(m["payable"], "", employer_supplementary.premium, False, EMPLOYER_LABELS["er_nhi_supplementary"])
    result = [JournalLine(a, cc, amount if side == "D" else ZERO, amount if side == "C" else ZERO,
                          tuple(labels[(a, cc, side)]))
              for (a, cc, side), amount in sorted(sums.items(), key=lambda kv: (kv[0][2] != "D", kv[0][0], kv[0][1]))]
    debit = sum((j.debit for j in result), ZERO)
    credit = sum((j.credit for j in result), ZERO)
    if debit != credit:
        raise PayrollDataError(f"GL 借貸不平衡：借方 {debit}，貸方 {credit}，冇出 GL")
    return result


def gl_path(out_dir: str | Path, period: str) -> Path:
    return Path(out_dir) / f"gl_journal_{period}.csv"


def write_gl(out_dir: str | Path, period: str, journal: list[JournalLine] | None, config: dict,
             run_type: str) -> tuple[Path, Decimal] | None:
    """Write gl_journal_YYYY-MM.csv from a journal built by build_journal. None when the client has
    no gl settings (journal None); an older file of this month is removed either way."""
    path = gl_path(out_dir, period)
    if path.exists():
        path.unlink()
    if journal is None:
        return None
    g = config["gl"]
    _, end = parse_period(period)
    columns = g.get("columns", STANDARD_COLUMNS)
    common = {"date": end.isoformat(), "journal_id": f"{config.get('client_id', '')}-{period}",
              "description": f"{period} 薪資"}
    total = sum((j.debit for j in journal), ZERO)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding=g.get("encoding", "utf-8-sig"), newline="") as f:
        w = csv.writer(f)
        w.writerow([f"GL 分錄 {period}（{run_type}）"])
        w.writerow([COLUMNS[c] for c in columns])
        for j in journal:
            values = common | {"account": j.account, "account_name": g["accounts"][j.account]["name"],
                               "cost_centre": j.cost_centre, "debit": j.debit or "", "credit": j.credit or ""}
            if j.items:   # e.g. "2026-12 薪資：事假扣款、病假扣款（半薪）" on a credit to salary expense
                values["description"] = f"{common['description']}：{'、'.join(j.items)}"
            w.writerow([values[c] for c in columns])
        totals = {c: "" for c in columns} | {"debit": total, "credit": total}
        totals[columns[0]] = "合計 Total" if columns[0] not in ("debit", "credit") else totals[columns[0]]
        w.writerow([totals[c] for c in columns])
        w.writerow([f"（{run_type}）"])
    return path, total
