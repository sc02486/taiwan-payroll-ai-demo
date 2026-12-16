"""Bank transfer files (銀行轉帳檔) for net pay.

Made with every payroll run (trial and close) and given to the client with the reports; the
client uploads them to its own bank (we never hold client money). Two formats, chosen in the
client config `bank_file.formats`:
  - txt: the bank's fixed-width text file; records, fields, widths, padding, encoding and
    line ending all come from the client config (`bank_file.txt`);
  - iso20022: ISO 20022 pain.001.001.09 customer credit transfer (XML, UTF-8).

Employees with net pay 0 or below, a bank account not in the form
`bank(3 digits)-branch(4 digits)-account(1-16 digits)`, or (TXT only) a name the TXT encoding
cannot hold are left out and listed in the summary for manual handling. The transfer date is
the pay date (withholding.pay_date, the same date the withholding uses).
"""

from __future__ import annotations

import codecs
import csv
import hashlib
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from payroll.common import PayrollDataError

FORMATS = ("txt", "iso20022")
ACCOUNT_RE = re.compile(r"^([0-9]{3})-([0-9]{4})-([0-9]{1,16})$")  # ASCII digits only
TAX_ID_RE = re.compile(r"^[0-9]{8}$")
LINE_ENDINGS = {"CRLF": "\r\n", "LF": "\n"}
DATE_FORMATS = ("yyyymmdd", "roc_yyymmdd")
RECORDS = ("header", "detail", "trailer")
RECORD_SOURCES = {
    "header": {"company_tax_id", "company_name", "company_bank", "company_branch", "company_account", "pay_date",
               "count", "total"},
    "trailer": {"company_tax_id", "company_name", "company_bank", "company_branch", "company_account", "pay_date",
                "count", "total"},
}
RECORD_SOURCES["detail"] = RECORD_SOURCES["header"] | {"bank", "branch", "account", "name", "amount", "employee_id"}
PAIN_NS = "urn:iso:std:iso:20022:tech:xsd:pain.001.001.09"

REASON_NOT_POSITIVE_ZERO = "實發 0"
REASON_NEGATIVE = "實發負數（已計入待扣餘額）"
REASON_ACCOUNT = "帳號格式錯誤，未入檔，要人手處理"
REASON_SAME_AS_PAYER = "收款帳號同公司付款帳號一樣，未入檔，要人手處理"
REASON_ENCODING = "名字有 {encoding} 編碼唔到嘅字，未入 TXT 檔，要人手處理"


def parse_account(text: str | None) -> tuple[str, str, str] | None:
    match = ACCOUNT_RE.match((text or "").strip())
    return match.groups() if match else None


# ---------- config ----------

def validate_bank_config(config: dict) -> None:
    """Check the client's bank file settings (no `bank_file` section: no bank file)."""
    b = config.get("bank_file")
    if b is None:
        return
    formats = b.get("formats")
    if not formats or not isinstance(formats, list) or set(formats) - set(FORMATS):
        raise PayrollDataError(f"bank_file.formats 要揀 {'、'.join(FORMATS)} 其中一個或以上（目前為 {formats!r}）")
    company = b.get("company") or {}
    if not str(company.get("name", "")).strip():
        raise PayrollDataError("bank_file.company.name（付款公司名）未填")
    if not TAX_ID_RE.match(str(company.get("tax_id", ""))):
        raise PayrollDataError(f"bank_file.company.tax_id（統一編號）要係 8 位數字（目前為 {company.get('tax_id')!r}）")
    if parse_account(company.get("account")) is None:
        raise PayrollDataError(f"bank_file.company.account（付款帳號）格式錯誤 {company.get('account')!r}"
                               "（應為 銀行代碼3位-分行代碼4位-帳號1至16位）")
    if "txt" in formats:
        t = b.get("txt") or {}
        _validate_txt(t)
        texts = [("company.name", company["name"])] + [
            (f"txt.{record} 欄位 {f.get('name')}", str(f["value"])) for record in RECORDS for f in t[record] if "value" in f]
        for where, text in texts:
            try:
                text.encode(t["encoding"])
            except UnicodeEncodeError:
                raise PayrollDataError(f"bank_file.{where}「{text}」有 {t['encoding']} 編碼唔到嘅字，請改用銀行接受嘅寫法")


def _validate_txt(t: dict) -> None:
    try:
        codecs.lookup(str(t.get("encoding", "")))
    except LookupError:
        raise PayrollDataError(f"bank_file.txt.encoding 唔識 {t.get('encoding')!r}（例如 big5、utf-8）")
    if t.get("line_ending") not in LINE_ENDINGS:
        raise PayrollDataError(f"bank_file.txt.line_ending 要係 {' 或 '.join(LINE_ENDINGS)}")
    if t.get("date_format") not in DATE_FORMATS:
        raise PayrollDataError(f"bank_file.txt.date_format 要係 {' 或 '.join(DATE_FORMATS)}")
    length = t.get("record_length")
    if length is not None and not (isinstance(length, int) and length > 0):
        raise PayrollDataError("bank_file.txt.record_length 要係正整數（唔填 = 唔補到同一長度）")
    for record in RECORDS:
        fields = t.get(record)
        if not isinstance(fields, list) or not fields:
            raise PayrollDataError(f"bank_file.txt.{record} 要列出欄位")
        for f in fields:
            where = f"bank_file.txt.{record} 欄位 {f.get('name', '?')}"
            if f.get("type") not in ("N", "X"):
                raise PayrollDataError(f"{where}：type 要係 N（數字）或 X（文字）")
            if not (isinstance(f.get("width"), int) and f["width"] > 0):
                raise PayrollDataError(f"{where}：width 要係正整數")
            if ("value" in f) == ("source" in f):
                raise PayrollDataError(f"{where}：value（固定值）同 source（資料來源）要填其中一個")
            if "source" in f and f["source"] not in RECORD_SOURCES[record]:
                raise PayrollDataError(f"{where}：source {f['source']!r} 唔支援，可以用 "
                                       + "、".join(sorted(RECORD_SOURCES[record])))
        if length is not None and sum(f["width"] for f in fields) > length:
            raise PayrollDataError(f"bank_file.txt.{record} 欄位闊度合計超過 record_length {length}")


# ---------- fixed-width fields ----------

def fit_field(value: str, ftype: str, width: int, encoding: str, label: str) -> bytes:
    """N: right-aligned, zero-padded, never cut. X: left-aligned, space-padded, cut by bytes
    without splitting a character. Raises UnicodeEncodeError if X text cannot be encoded."""
    if ftype == "N":
        if not re.fullmatch(r"[0-9]+", value):
            raise PayrollDataError(f"{label}：數字欄只可以有 0-9（目前為 {value!r}）")
        if len(value) > width:
            raise PayrollDataError(f"{label}：{value} 有 {len(value)} 位，超過欄位闊度 {width}，唔可以截短")
        return value.rjust(width, "0").encode("ascii")
    out = b""
    for ch in value:
        b = ch.encode(encoding)
        if len(out) + len(b) > width:
            break
        out += b
    return out + b" " * (width - len(out))


def _date_text(day: date, fmt: str, sep: bool = False) -> str:
    if fmt == "roc_yyymmdd":
        return f"{day.year - 1911:03d}{day.month:02d}{day.day:02d}"
    return day.strftime("%Y-%m-%d" if sep else "%Y%m%d")


# ---------- entries ----------

@dataclass
class Entry:
    employee_id: str
    name: str
    account_text: str
    amount: Decimal
    account: tuple[str, str, str] | None
    reasons: dict  # format -> reason it is left out of that file ("" = filed)

    def filed(self, fmt: str) -> bool:
        return not self.reasons.get(fmt)


@dataclass
class BankResult:
    entries: list
    files: dict  # format -> Path
    controls: dict  # format -> (count, total, sha256)
    account_changes: list  # (employee_id, name, old, new)
    summary: Path | None


def _entries(lines, config: dict) -> list[Entry]:
    b = config["bank_file"]
    encoding = (b.get("txt") or {}).get("encoding", "utf-8")
    result = []
    for ln in lines:
        e = ln.employee
        amount = ln.net_pay
        if amount != amount.to_integral_value():
            raise PayrollDataError(f"{e.employee_id} 實發 {amount} 唔係整數，唔可以出轉帳檔")
        account = parse_account(e.bank_account)
        reason = ""
        if amount == 0:
            reason = REASON_NOT_POSITIVE_ZERO
        elif amount < 0:
            reason = REASON_NEGATIVE
        elif account is None:
            reason = REASON_ACCOUNT
        elif account == parse_account(b["company"]["account"]):
            reason = REASON_SAME_AS_PAYER
        reasons = {fmt: reason for fmt in b["formats"]}
        if not reason and "txt" in reasons:
            try:
                e.name.encode(encoding)
            except UnicodeEncodeError:
                reasons["txt"] = REASON_ENCODING.format(encoding=encoding)
        result.append(Entry(e.employee_id, e.name, e.bank_account, amount, account, reasons))
    return result


# ---------- writers ----------

def _context(config: dict, paid: date) -> dict:
    company = config["bank_file"]["company"]
    bank, branch, account = parse_account(company["account"])
    return {"company_tax_id": str(company["tax_id"]), "company_name": company["name"], "company_bank": bank,
            "company_branch": branch, "company_account": account, "pay_date": paid}


def _record(fields: list, values: dict, t: dict, label: str) -> bytes:
    out = b""
    for f in fields:
        if "value" in f:
            value = str(f["value"])
        else:
            value = values[f["source"]]
            if isinstance(value, date):
                value = _date_text(value, t["date_format"])
            value = str(value)
        out += fit_field(value, f["type"], f["width"], t["encoding"], f"{label} 欄位 {f.get('name', f.get('source'))}")
    if t.get("record_length"):
        out += b" " * (t["record_length"] - len(out))
    return out + LINE_ENDINGS[t["line_ending"]].encode("ascii")


def write_txt(path: Path, entries: list[Entry], config: dict, paid: date) -> bytes:
    t = config["bank_file"]["txt"]
    filed = [e for e in entries if e.filed("txt")]
    base = _context(config, paid) | {"count": len(filed), "total": sum((e.amount for e in filed), Decimal(0))}
    base["total"] = str(int(base["total"]))
    data = _record(t["header"], base, t, "首錄")
    for e in filed:
        bank, branch, account = e.account
        values = base | {"bank": bank, "branch": branch, "account": account, "name": e.name,
                         "amount": str(int(e.amount)), "employee_id": e.employee_id}
        data += _record(t["detail"], values, t, f"明細 {e.employee_id}")
    data += _record(t["trailer"], base, t, "尾錄")
    path.write_bytes(data)
    return data


def _sub(parent, tag, text=None, **attrs):
    el = ET.SubElement(parent, f"{{{PAIN_NS}}}{tag}", attrs)
    if text is not None:
        el.text = str(text)
    return el


def _agent(parent, tag, bank, branch):
    _sub(_sub(_sub(_sub(parent, tag), "FinInstnId"), "ClrSysMmbId"), "MmbId", bank + branch)


def _account(parent, tag, account):
    _sub(_sub(_sub(_sub(parent, tag), "Id"), "Othr"), "Id", account)


def message_id(config: dict, now: datetime) -> str:
    """Unique per run (time to the microsecond); the client id is cut, never the time (max 35)."""
    stamp = now.strftime("%Y%m%d%H%M%S%f")
    return f"{str(config.get('client_id', 'CLIENT'))[:35 - len(stamp) - 1]}-{stamp}"


def write_xml(path: Path, entries: list[Entry], config: dict, period: str, paid: date, now: datetime) -> bytes:
    ET.register_namespace("", PAIN_NS)
    ctx = _context(config, paid)
    filed = [e for e in entries if e.filed("iso20022")]
    total = str(int(sum((e.amount for e in filed), Decimal(0))))
    doc = ET.Element(f"{{{PAIN_NS}}}Document")
    root = _sub(doc, "CstmrCdtTrfInitn")
    hdr = _sub(root, "GrpHdr")
    msg = message_id(config, now)
    _sub(hdr, "MsgId", msg)
    _sub(hdr, "CreDtTm", now.isoformat(timespec="seconds"))
    _sub(hdr, "NbOfTxs", len(filed))
    _sub(hdr, "CtrlSum", total)
    party = _sub(hdr, "InitgPty")
    _sub(party, "Nm", ctx["company_name"])
    _sub(_sub(_sub(_sub(party, "Id"), "OrgId"), "Othr"), "Id", ctx["company_tax_id"])
    pmt = _sub(root, "PmtInf")
    _sub(pmt, "PmtInfId", msg)
    _sub(pmt, "PmtMtd", "TRF")
    _sub(pmt, "NbOfTxs", len(filed))
    _sub(pmt, "CtrlSum", total)
    _sub(_sub(_sub(pmt, "PmtTpInf"), "CtgyPurp"), "Cd", "SALA")
    _sub(_sub(pmt, "ReqdExctnDt"), "Dt", paid.isoformat())
    _sub(_sub(pmt, "Dbtr"), "Nm", ctx["company_name"])
    _account(pmt, "DbtrAcct", ctx["company_account"])
    _agent(pmt, "DbtrAgt", ctx["company_bank"], ctx["company_branch"])
    for e in filed:
        bank, branch, account = e.account
        tx = _sub(pmt, "CdtTrfTxInf")
        _sub(_sub(tx, "PmtId"), "EndToEndId", f"{period}-{e.employee_id}")
        _sub(_sub(tx, "Amt"), "InstdAmt", str(int(e.amount)), Ccy="TWD")
        _agent(tx, "CdtrAgt", bank, branch)
        _sub(_sub(tx, "Cdtr"), "Nm", e.name)
        _account(tx, "CdtrAcct", account)
        _sub(_sub(tx, "Purp"), "Cd", "SALA")
    ET.indent(doc)
    data = ET.tostring(doc, encoding="utf-8", xml_declaration=True)
    path.write_bytes(data)
    return data


def _check_written(fmt: str, data: bytes, config: dict, count: int, total: Decimal) -> None:
    """Read the written file back: its details, its own totals and the payroll must agree."""
    if fmt == "iso20022":
        root = ET.fromstring(data)
        ns = {"p": PAIN_NS}
        amounts = [Decimal(a.text) for a in root.findall(".//p:CdtTrfTxInf/p:Amt/p:InstdAmt", ns)]
        stated = {Decimal(root.find(f".//p:{part}/p:CtrlSum", ns).text) for part in ("GrpHdr", "PmtInf")}
        counts = {int(root.find(f".//p:{part}/p:NbOfTxs", ns).text) for part in ("GrpHdr", "PmtInf")}
        ok = len(amounts) == count and sum(amounts) == total and stated == {total} and counts == {count}
    else:
        t = config["bank_file"]["txt"]
        ending = LINE_ENDINGS[t["line_ending"]].encode("ascii")
        records = data.split(ending)[:-1]
        detail_amounts = [Decimal(_field(r, t["detail"], "amount")) for r in records[1:-1]]
        ok = len(records) - 2 == count and sum(detail_amounts, Decimal(0)) == total
        for record, rec in (("header", records[0]), ("trailer", records[-1])):
            for source, expected in (("count", count), ("total", total)):
                value = _field(rec, t[record], source)
                if value is not None and Decimal(value) != expected:
                    ok = False
    if not ok:
        raise PayrollDataError(f"{fmt} 轉帳檔讀返出嚟嘅筆數或者總額同薪資表唔符（應為 {count} 筆、{total}），冇出檔")


def _field(record: bytes, fields: list, source: str) -> str | None:
    """The text of the first field with this source in a fixed-width record (None if absent)."""
    pos = 0
    for f in fields:
        if f.get("source") == source:
            return record[pos:pos + f["width"]].decode("ascii")
        pos += f["width"]
    return None


# ---------- account changes ----------

def last_closed_accounts(snapshot_dir: str | Path, period: str) -> dict[str, str]:
    """employee_id -> bank account in the latest month closed before `period`."""
    from payroll.adjustments import closed_periods, snapshot_path
    earlier = [p for p in closed_periods(snapshot_dir) if p < period]
    if not earlier:
        return {}
    with open(snapshot_path(snapshot_dir, earlier[-1]), encoding="utf-8-sig", newline="") as f:
        return {r["employee_id"]: r["bank_account"] for r in csv.DictReader(f) if r.get("bank_account")}


# ---------- the whole step ----------

def remove_old_bank_files(out_dir: str | Path, period: str) -> None:
    """Remove this month's bank files of an earlier run, so a stale file is never sent by mistake
    (called before any report of the run is written)."""
    for name in (f"bank_{period}.txt", f"bank_{period}.xml", f"bank_summary_{period}.csv"):
        path = Path(out_dir) / name
        if path.exists():
            path.unlink()


def make_bank_files(out_dir: str | Path, period: str, lines, config: dict, paid: date,
                    previous_accounts: dict[str, str], run_type: str, now: datetime | None = None) -> BankResult | None:
    """Write the bank files and the summary. None when the client has no bank_file settings."""
    if "bank_file" not in config:
        return None
    now = now or datetime.now().astimezone()
    remove_old_bank_files(out_dir, period)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    entries = _entries(lines, config)
    files, controls = {}, {}
    positive = sum((e.amount for e in entries if e.amount > 0), Decimal(0))
    for fmt in config["bank_file"]["formats"]:
        filed = [e for e in entries if e.filed(fmt)]
        total = sum((e.amount for e in filed), Decimal(0))
        left = sum((e.amount for e in entries if not e.filed(fmt) and e.amount > 0), Decimal(0))
        if total + left != positive:  # control check: every positive net pay is filed or listed
            raise PayrollDataError(f"{fmt} 轉帳檔總額 {total} ＋ 未入檔 {left} ≠ 實發合計 {positive}")
        path = out / f"bank_{period}.{'txt' if fmt == 'txt' else 'xml'}"
        if not filed:
            controls[fmt] = (0, Decimal(0), "")
            continue
        data = (write_txt(path, entries, config, paid) if fmt == "txt"
                else write_xml(path, entries, config, period, paid, now))
        _check_written(fmt, data, config, len(filed), total)
        files[fmt] = path
        controls[fmt] = (len(filed), total, hashlib.sha256(data).hexdigest())
    changes = [(e.employee_id, e.name, previous_accounts[e.employee_id], e.account_text.strip())
               for e in entries
               if e.employee_id in previous_accounts
               and previous_accounts[e.employee_id].strip() != e.account_text.strip()]
    summary = out / f"bank_summary_{period}.csv"
    _write_summary(summary, entries, config, files, controls, changes, run_type, now, paid)
    return BankResult(entries, files, controls, changes, summary)


def _write_summary(path, entries, config, files, controls, changes, run_type, now, paid) -> None:
    formats = config["bank_file"]["formats"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["員工編號 Employee ID", "姓名 Name", "銀行 Bank", "分行 Branch", "帳號 Account", "金額 Amount"]
                   + [f"入檔 {fmt.upper()}" for fmt in formats] + ["未入檔原因 Reason Not Filed"])
        for e in entries:
            bank, branch, account = e.account or ("", "", e.account_text)
            reasons = sorted({r for r in e.reasons.values() if r})
            w.writerow([e.employee_id, e.name, bank, branch, account, e.amount]
                       + ["是" if e.filed(fmt) else "否" for fmt in formats] + ["；".join(reasons)])
        w.writerow([])
        w.writerow(["帳號改動（同最後入帳月份比較）Account Changes", "姓名 Name", "舊帳號 Old", "新帳號 New"])
        for row in changes:
            w.writerow(row)
        w.writerow([])
        w.writerow(["控制數 Control", "筆數 Count", "總額 Total", "SHA-256", "檔案 File"])
        for fmt in formats:
            count, total, sha = controls[fmt]
            w.writerow([fmt.upper(), count, total, sha, files[fmt].name if fmt in files else "（冇人入檔，冇出檔）"])
        w.writerow(["轉帳日 Pay Date", paid.isoformat()])
        w.writerow(["產生時間 Generated", now.isoformat(timespec="seconds")])
        w.writerow(["類別 Run", run_type])
