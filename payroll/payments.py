"""Payment instructions and outstanding balances.

Payment instructions (data/payments_YYYY-MM.csv): one-off amounts the client
asks to pay or recover this month, e.g. a bonus or back pay. Amounts may be
negative (a correction), but not zero. Which pay items can be used here, and
whether each is an earning or a deduction, comes from the client config
(pay items with "input": "payment_instruction").

Outstanding balances (data/outstanding_balances.csv): when net pay is
negative, the negative amount is recorded here when the period is closed.
It is not recovered automatically. The client decides when to recover it,
by adding a payment instruction with the offset pay item named in the
client config (outstanding_balance.offset_pay_item), as a negative amount.

A negative earning (recovering wages already paid, e.g. overpaid back pay or a bonus
clawed back) needs (用戶決定, final review):
  - the employee's consent written in the note (「員工同意」; 勞基法第 22 條: wages are
    paid in full, a deduction needs the law or the employee's agreement); and
  - for a taxable item, relates_to: the payroll month (YYYY-MM) the amount was first paid
    in, earlier than this month. The withholding report then says whether it is the same
    tax year (overpaid tax refunded or kept for that year) or an earlier year (that year's
    扣繳憑單 must be corrected); an 二代健保 bonus is taken off that month's bonus.
OFFSET_BALANCE is a deduction (recovering a negative net pay already owed), so neither applies.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from payroll.classification import is_taxable
from payroll.common import PayrollDataError, parse_period, round_amount

PAYMENT_FIELDS = ["employee_id", "pay_item", "amount"]
BALANCE_FIELDS = ["employee_id", "period", "amount", "note"]
PAYMENT_INPUT = "payment_instruction"

NOTE_NEGATIVE_NET = "負數實發"
NOTE_OFFSET = "扣回待扣餘額"

CONSENT = "員工同意"
CONSENT_WORDS = re.compile(r"(員工|员工)(本人)?(已經|已|有)?(書面)?同意")
# words that turn 「員工同意」 into "not agreed" or "not sure yet"
NO_CONSENT = re.compile(r"(未經|未有|沒有|冇|不是|不|未|無|唔|非|並非)\s*(員工|员工)?\s*同意"
                        r"|(員工|员工)(不|未|冇|唔|沒有|反對|拒絕)|同意書未簽|未簽|反對|拒絕|待確認|待定|[?？]")
MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def has_consent(note: str) -> bool:
    """The note (or the client's email) says the employee agreed (員工同意, 員工已同意, 員工本人同意),
    and nothing says otherwise. A manager's agreement (主管同意) is not the employee's."""
    return bool(CONSENT_WORDS.search(note or "")) and not NO_CONSENT.search(note or "")


def check_recovery(code: str, amount: Decimal, note: str, relates_to: str, item_type: str,
                   config: dict, period: str | None, where: str) -> None:
    """Rules for a negative earning (see the module docstring). Shared with the AI instructions."""
    if relates_to and not MONTH.match(relates_to):
        raise PayrollDataError(f"{where}：relates_to（原本發放月份）格式要係 YYYY-MM，例如 2026-03（目前為 '{relates_to}'）")
    if amount >= 0 or item_type != "earning":
        return
    if not has_consent(note):
        raise PayrollDataError(
            f"{where}：{code} {amount} 係扣回已發工資，note 要寫明「{CONSENT}」（例如「員工同意扣回 3 月多發」）："
            "勞基法第 22 條工資要全額直接給付，扣回要員工同意；未同意就唔好喺薪金扣，另外同員工追討")
    if is_taxable(config, code):
        if not relates_to:
            raise PayrollDataError(
                f"{where}：{code} {amount} 係追回應稅薪資，要填 relates_to（原本喺邊個計薪月份發，YYYY-MM），"
                "用嚟判斷同唔同年度（唔同年度要更正嗰年扣繳憑單）")
        if period and relates_to >= period:
            raise PayrollDataError(f"{where}：relates_to {relates_to} 要早過今個計薪月份 {period}"
                                   "（追回本月嘅數請直接改返本月付款指令）")


@dataclass(frozen=True)
class Payment:
    employee_id: str
    pay_item: str
    amount: Decimal  # as entered; negative allowed
    note: str = ""
    relates_to: str = ""  # a recovery: the payroll month the amount was first paid in (YYYY-MM)


@dataclass(frozen=True)
class BalanceEntry:
    employee_id: str
    period: str
    amount: Decimal  # + owed by the employee (negative net pay), - recovered
    note: str = ""


def payment_items(config: dict) -> list[dict]:
    """Pay items the client allows in payment instructions, in config order."""
    return [item for item in config["pay_items"] if item.get("input") == PAYMENT_INPUT]


def offset_pay_item(config: dict) -> str:
    return config["outstanding_balance"]["offset_pay_item"]


def validate_payment_config(config: dict) -> None:
    items = {item["code"]: item for item in payment_items(config)}
    for code, item in items.items():
        if item.get("type") not in ("earning", "deduction"):
            raise PayrollDataError(f"付款指令項目 {code} 的 type 必須是 earning 或 deduction")
    section = config.get("outstanding_balance")
    if not isinstance(section, dict) or "offset_pay_item" not in section:
        raise PayrollDataError("設定檔缺少 outstanding_balance.offset_pay_item（扣回待扣餘額的薪資項目）")
    code = section["offset_pay_item"]
    if code not in items:
        raise PayrollDataError(
            f"outstanding_balance.offset_pay_item {code} 必須是付款指令項目（input = {PAYMENT_INPUT}）"
        )
    if items[code]["type"] != "deduction":
        raise PayrollDataError(f"outstanding_balance.offset_pay_item {code} 的 type 必須是 deduction")


# ---------- payment instructions ----------

def load_payments(path: str | Path, employee_ids: set[str], config: dict,
                  period: str | None = None) -> dict[str, list[Payment]]:
    """period: this payroll month (a recovery's relates_to must be earlier)."""
    items = {item["code"]: item for item in payment_items(config)}
    offset_code = offset_pay_item(config)
    result: dict[str, list[Payment]] = {}
    seen: dict[tuple[str, str, Decimal], list[tuple[int, str]]] = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in PAYMENT_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"付款指令表缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            where = f"付款指令表第 {line_no} 行"
            emp_id = (row.get("employee_id") or "").strip()
            if not emp_id:
                raise PayrollDataError(f"{where}：員工編號空白")
            if emp_id not in employee_ids:
                raise PayrollDataError(f"{where}：員工編號 {emp_id} 不在員工主檔")
            code = (row.get("pay_item") or "").strip()
            if code not in items:
                raise PayrollDataError(
                    f"{where}：薪資項目 '{code}' 不可用於付款指令（可用：{', '.join(items)}）"
                )
            if not items[code].get("enabled"):
                raise PayrollDataError(f"{where}：薪資項目 {code} 在設定檔未啟用")
            text = (row.get("amount") or "").strip()
            try:
                amount = Decimal(text)
            except InvalidOperation:
                raise PayrollDataError(f"{where}：金額不是數字 '{text}'")
            if not amount.is_finite():
                raise PayrollDataError(f"{where}：金額不是數字 '{text}'")
            if amount == 0:
                raise PayrollDataError(f"{where}：金額不可以是 0")
            if round_amount(amount, config) != amount:
                raise PayrollDataError(f"{where}：金額 {amount} 的小數位多過設定檔捨入規則")
            if code == offset_code and amount > 0:
                raise PayrollDataError(f"{where}：{code}（扣回待扣餘額）金額必須是負數（目前為 {amount}）")
            note = (row.get("note") or "").strip()
            relates_to = (row.get("relates_to") or "").strip()
            check_recovery(code, amount, note, relates_to, items[code]["type"], config, period, where)
            result.setdefault(emp_id, []).append(Payment(emp_id, code, amount, note, relates_to))
            seen.setdefault((emp_id, code, amount), []).append((line_no, note))
    check_duplicates(seen)
    return result


REPEAT_OK = "非重複"
CHECKED_BY_HAND = "人手核對"


def _earning_recoveries(payments: dict[str, list[Payment]], config: dict):
    """(employee_id, row) for wages recovered: negative earnings with relates_to (not deductions)."""
    types = {i["code"]: i.get("type") for i in config["pay_items"]}
    return [(emp_id, pay) for emp_id, rows in payments.items() for pay in rows
            if pay.amount < 0 and pay.relates_to and types.get(pay.pay_item) == "earning"]


def check_recoveries_against_paid(payments: dict[str, list[Payment]], gross: dict, earlier, period: str,
                                  config: dict) -> None:
    """Wages recovered must not exceed what the relates_to month itself paid the employee (用戶決定):
    salary, bonus, back pay and all, after its leave deductions and later corrections of them, less what
    was already recovered from it, whatever the pay item (overpaid salary is taken back as negative back
    pay). gross: closed month -> {employee_id: wages} (adjustments.load_snapshot_wages). A closed month without this employee paid nothing:
    stop (用戶決定, even if checked by hand). A month not closed in this system (before going live)
    stops unless the note says 「人手核對」.
    earlier: recoveries of closed months (period, employee_id, pay item, relates_to, amount)."""
    taken = {}
    for p, emp_id, code, month, amount in earlier:
        if p < period:
            taken[(emp_id, month)] = taken.get((emp_id, month), Decimal(0)) - amount
    problems = []
    for emp_id, pay in _earning_recoveries(payments, config):
        key = (emp_id, pay.relates_to)
        month = gross.get(pay.relates_to)
        where = f"員工 {emp_id} {pay.pay_item} {pay.amount}"
        if month is None:
            if CHECKED_BY_HAND not in pay.note:
                problems.append(f"{where}：系統冇 {pay.relates_to} 嘅入帳紀錄，"
                                f"人手核對原本有發之後請喺 note 寫「{CHECKED_BY_HAND}」")
            continue
        if emp_id not in month:
            problems.append(f"{where}：{pay.relates_to} 已入帳但冇發過錢俾呢位員工，請核對原本發放月份")
            continue
        left = month[emp_id] - taken.get(key, Decimal(0))
        if -pay.amount > left:
            problems.append(f"{where}：{pay.relates_to} 實際發放工資 {month[emp_id]}（之前已扣回 "
                            f"{taken.get(key, Decimal(0))}），最多可以扣回 {max(left, Decimal(0))}，請核對原本發放月份")
            continue
        taken[key] = taken.get(key, Decimal(0)) - pay.amount  # two rows of this run share the amount
    if problems:
        raise PayrollDataError("扣回金額同原本發放月份對唔上：" + "；".join(problems))


def check_repeated_recoveries(payments: dict[str, list[Payment]], earlier, period: str, config: dict) -> None:
    """The same recovery (employee, pay item, relates_to, amount) already made in an earlier closed
    month looks like the same row entered again: it would take the money twice. It is accepted only
    when the note says 「非重複」 (e.g. two different overpayments of the same month).
    earlier: (period recovered in, employee_id, pay item, relates_to, amount) from closed months."""
    done = {}
    for p, emp_id, code, month, amount in earlier:
        if p < period:
            done.setdefault((emp_id, code, month, amount), []).append(p)
    problems = []
    for emp_id, pay in _earning_recoveries(payments, config):
        months = done.get((emp_id, pay.pay_item, pay.relates_to, pay.amount))
        if months and REPEAT_OK not in pay.note:
            problems.append(f"員工 {emp_id} {pay.pay_item} {pay.amount}（relates_to {pay.relates_to}）"
                            f"已經喺 {'、'.join(months)} 扣回過")
    if problems:
        raise PayrollDataError("付款指令表有可能重複扣回：" + "；".join(problems)
                               + f"。如果真係另一筆，請喺 note 寫「{REPEAT_OK}」同原因")


def check_duplicates(seen: dict[tuple[str, str, Decimal], list[tuple[int, str]]]) -> None:
    """Same employee, same pay item and same amount more than once looks like a
    row entered twice. It is accepted only when every such row has its own
    note saying why (e.g. "12 月補發" and "11 月補發")."""
    problems = []
    for (emp_id, code, amount), rows in seen.items():
        if len(rows) < 2:
            continue
        notes = [note for _, note in rows]
        if any(not note for note in notes) or len(set(notes)) < len(notes):
            line_nos = "、".join(str(n) for n, _ in rows)
            problems.append(f"員工 {emp_id} {code} {amount}（第 {line_nos} 行）")
    if problems:
        raise PayrollDataError(
            "付款指令表有重複：" + "；".join(problems)
            + "。如果唔係重複輸入，請喺每行 note 寫明唔同原因（例如「12 月補發」「11 月補發」）"
        )


# ---------- outstanding balances ----------

def load_balances(path: str | Path) -> list[BalanceEntry]:
    """Read the outstanding balance ledger. A missing file means no balances."""
    path = Path(path)
    if not path.exists():
        return []
    entries: list[BalanceEntry] = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in BALANCE_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise PayrollDataError(f"待扣餘額紀錄缺少欄位: {', '.join(missing)}")
        for line_no, row in enumerate(reader, start=2):
            where = f"待扣餘額紀錄第 {line_no} 行"
            period = (row.get("period") or "").strip()
            parse_period(period)
            try:
                amount = Decimal((row.get("amount") or "").strip())
            except InvalidOperation:
                raise PayrollDataError(f"{where}：金額不是數字 '{row.get('amount')}'")
            entries.append(BalanceEntry((row.get("employee_id") or "").strip(), period, amount,
                                        (row.get("note") or "").strip()))
    return entries


def balances_before(entries: list[BalanceEntry], period: str) -> dict[str, Decimal]:
    """Each employee's outstanding balance before this period (earlier periods only)."""
    result: dict[str, Decimal] = {}
    for e in entries:
        if e.period < period:
            result[e.employee_id] = result.get(e.employee_id, Decimal(0)) + e.amount
    return result


def period_balance_entries(lines, period: str) -> list[BalanceEntry]:
    """Ledger rows this period adds: negative net pay owed, and amounts recovered."""
    entries = []
    for ln in lines:
        emp_id = ln.employee.employee_id
        if ln.balance_recovered:
            entries.append(BalanceEntry(emp_id, period, -ln.balance_recovered, NOTE_OFFSET))
        if ln.net_pay < 0:
            entries.append(BalanceEntry(emp_id, period, -ln.net_pay, NOTE_NEGATIVE_NET))
    return entries


def save_balances(path: str | Path, entries: list[BalanceEntry], period: str, lines) -> list[BalanceEntry]:
    """Close a period: replace that period's ledger rows with what this period produced."""
    kept = [e for e in entries if e.period != period]
    new_entries = kept + period_balance_entries(lines, period)
    new_entries.sort(key=lambda e: (e.employee_id, e.period))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(BALANCE_FIELDS)
        for e in new_entries:
            writer.writerow([e.employee_id, e.period, e.amount, e.note])
    return new_entries


BALANCE_REPORT_HEADERS = [
    "員工編號 Employee ID",
    "姓名 Name",
    "期初待扣餘額 Opening Balance",
    "本月新增（負數實發）Added This Period",
    "本月扣回 Recovered This Period",
    "期末待扣餘額 Closing Balance",
    "來源月份 From Periods",
]


def write_balance_report(path: str | Path, entries: list[BalanceEntry], period: str, lines,
                         names: dict[str, str]) -> None:
    """Outstanding balances after this period (as if the period were closed)."""
    opening = balances_before(entries, period)
    added: dict[str, Decimal] = {}
    recovered: dict[str, Decimal] = {}
    for e in period_balance_entries(lines, period):
        target = added if e.amount > 0 else recovered
        target[e.employee_id] = target.get(e.employee_id, Decimal(0)) + abs(e.amount)
    sources: dict[str, list[str]] = {}
    for e in entries:
        if e.period < period and e.amount > 0:
            sources.setdefault(e.employee_id, []).append(e.period)
    for emp_id in added:
        sources.setdefault(emp_id, []).append(period)

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(BALANCE_REPORT_HEADERS)
        for emp_id in sorted(set(opening) | set(added) | set(recovered)):
            start = opening.get(emp_id, Decimal(0))
            plus = added.get(emp_id, Decimal(0))
            minus = recovered.get(emp_id, Decimal(0))
            end = start + plus - minus
            if start == 0 and plus == 0 and minus == 0:
                continue
            writer.writerow([emp_id, names.get(emp_id, ""), start, plus, minus, end,
                             " ".join(sorted(set(sources.get(emp_id, []))))])
