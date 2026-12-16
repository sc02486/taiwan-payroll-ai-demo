"""銀行轉帳檔：定長 TXT（設定檔定格式）同 ISO 20022 pain.001.001.09 XML。"""

import copy
import csv
import hashlib
import json
import shutil
import xml.etree.ElementTree as ET
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import REAL_CONFIG_COPY
from payroll.bank_file import (PAIN_NS, fit_field, make_bank_files, parse_account, validate_bank_config)
from payroll.calculate import load_config, main
from payroll.common import PayrollDataError
from payroll.withholding import pay_date

ROOT = Path(__file__).resolve().parent.parent
D = Decimal
NOW = datetime(2026, 12, 11, 15, 0, 0).astimezone()
DEC31 = date(2026, 12, 31)
NS = {"p": PAIN_NS}


def X(name, width, source=None, value=None):
    return {"name": name, "type": "X", "width": width, **({"source": source} if source else {"value": value})}


def N(name, width, source=None, value=None):
    return {"name": name, "type": "N", "width": width, **({"source": source} if source else {"value": value})}


LT = {
    "encoding": "big5", "line_ending": "CRLF", "date_format": "yyyymmdd",
    "header": [X("t", 1, value="1"), N("tax", 8, "company_tax_id"), X("acct", 23, "company_account"),
               N("date", 8, "pay_date")],
    "detail": [X("t", 1, value="2"), N("bank", 3, "bank"), N("branch", 4, "branch"), N("account", 16, "account"),
               X("name", 10, "name"), N("amount", 10, "amount")],
    "trailer": [X("t", 1, value="3"), N("count", 6, "count"), N("total", 12, "total")],
}


def config(**txt):
    c = {"client_id": "DEMO001", "bank_file": {
        "formats": ["txt", "iso20022"],
        "company": {"name": "示範客戶股份有限公司", "tax_id": "12345678", "account": "999-0001-000000000001"},
        "txt": {**copy.deepcopy(LT), **txt}}}
    validate_bank_config(c)
    return c


def line(emp_id, net, account="999-0001-000000000000001", name="陳志明"):
    return SimpleNamespace(employee=SimpleNamespace(employee_id=emp_id, name=name, bank_account=account), net_pay=D(net))


def make(tmp_path, lines, cfg=None, previous=None, run_type="試算", now=NOW, paid=DEC31):
    return make_bank_files(tmp_path, "2026-12", lines, cfg or config(), paid, previous or {}, run_type, now)


def txt_lines(tmp_path):
    return (tmp_path / "bank_2026-12.txt").read_bytes().split(b"\r\n")[:-1]


def xml_root(tmp_path):
    return ET.parse(tmp_path / "bank_2026-12.xml").getroot()


# ---------- A. fixed-width fields ----------

def test_numeric_field_right_aligned_zero_padded(tmp_path):
    make(tmp_path, [line("E001", 1234, "999-0001-123")])
    detail = txt_lines(tmp_path)[1]
    assert detail[1:4] == b"999" and detail[4:8] == b"0001"
    assert detail[8:24] == b"0000000000000123"
    assert detail[-10:] == b"0000001234"


def test_text_field_left_aligned_space_padded():
    assert fit_field("Amy", "X", 10, "big5", "x") == b"Amy       "


def test_chinese_counts_two_bytes_in_big5(tmp_path):
    assert fit_field("陳志明", "X", 10, "big5", "x") == "陳志明".encode("big5") + b"    "
    make(tmp_path, [line("E001", 1)])
    assert len(txt_lines(tmp_path)[1]) == 44


@pytest.mark.parametrize("value, width, expected", [
    ("陳志明", 5, "陳志".encode("big5") + b" "),
    ("陳志明", 6, "陳志明".encode("big5")),
    ("Amy陳", 4, b"Amy "),
])
def test_truncation_never_splits_a_character(value, width, expected):
    assert fit_field(value, "X", width, "big5", "x") == expected


def test_numeric_overflow_stops(tmp_path):
    cfg = config()
    cfg["bank_file"]["txt"]["detail"][-1]["width"] = 5
    with pytest.raises(PayrollDataError, match="明細 E001 欄位 amount：123456 有 6 位，超過欄位闊度 5"):
        make(tmp_path, [line("E001", 123456)], cfg)


def test_crlf_and_line_count(tmp_path):
    make(tmp_path, [line("A", 1), line("B", 2), line("C", 3)])
    data = (tmp_path / "bank_2026-12.txt").read_bytes()
    assert data.count(b"\r\n") == 5 and data.count(b"\n") == 5


def test_record_length_pads_every_record(tmp_path):
    make(tmp_path, [line("A", 1)], config(record_length=80))
    assert [len(r) for r in txt_lines(tmp_path)] == [80, 80, 80]


def test_roc_date_format(tmp_path):
    make(tmp_path, [line("A", 1)], config(date_format="roc_yyymmdd"))
    assert txt_lines(tmp_path)[0].endswith(b"1151231")


# ---------- B. header and trailer ----------

def test_header_and_trailer(tmp_path):
    make(tmp_path, [line("A", 30000), line("B", 25000), line("C", 1)])
    records = txt_lines(tmp_path)
    assert records[0] == b"1" + b"12345678" + b"000000000001" + b" " * 11 + b"20261231"
    assert records[-1] == b"3" + b"000003" + b"000000055001"
    assert sum(int(r[-10:]) for r in records[1:-1]) == 55001


# ---------- C. exclusions and D. reconciliation ----------

@pytest.mark.parametrize("account", ["000-TEST-0000001", "99-0001-1", "999-001-1", "999-0001-",
                                     "999-0001-12345678901234567", "", "9990001123", "９９９-0001-1"])
def test_bad_account_formats(account):
    assert parse_account(account) is None


@pytest.mark.parametrize("account, parsed", [
    ("999-0001-1", ("999", "0001", "1")),
    ("999-0001-1234567890123456", ("999", "0001", "1234567890123456")),
    (" 999-0001-000000000001 ", ("999", "0001", "000000000001")),
])
def test_valid_accounts(account, parsed):
    assert parse_account(account) == parsed


def test_mixed_run_exclusions_and_totals(tmp_path):
    lines = [line("A", 30000), line("B", 0), line("C", -500), line("D", 12000, "000-TEST-1"),
             line("E", 8000, name="王𠀋")]
    r = make(tmp_path, lines)
    reasons = {e.employee_id: e.reasons for e in r.entries}
    assert reasons["B"]["txt"] == reasons["B"]["iso20022"] == "實發 0"
    assert reasons["C"]["txt"].startswith("實發負數")
    assert reasons["D"]["txt"] == "帳號格式錯誤，未入檔，要人手處理"
    assert "big5 編碼唔到" in reasons["E"]["txt"] and reasons["E"]["iso20022"] == ""
    assert r.controls["txt"][:2] == (1, D(30000))
    assert r.controls["iso20022"][:2] == (2, D(38000))
    root = xml_root(tmp_path)
    names = [n.text for n in root.findall(".//p:Cdtr/p:Nm", NS)]
    assert names == ["陳志明", "王𠀋"]
    assert len(txt_lines(tmp_path)) == 3


def test_nobody_filed_writes_no_file_and_removes_an_old_one(tmp_path):
    make(tmp_path, [line("A", 100)])
    make(tmp_path, [line("A", 0)])
    assert not (tmp_path / "bank_2026-12.txt").exists() and not (tmp_path / "bank_2026-12.xml").exists()
    rows = list(csv.reader(open(tmp_path / "bank_summary_2026-12.csv", encoding="utf-8-sig")))
    assert ["TXT", "0", "0", "", "（冇人入檔，冇出檔）"] in rows


def test_decimal_net_pay_stops(tmp_path):
    with pytest.raises(PayrollDataError, match="唔係整數"):
        make(tmp_path, [line("A", "100.50")])


# ---------- E. XML ----------

def test_xml_fields(tmp_path):
    make(tmp_path, [line("E001", 30000)])
    root = xml_root(tmp_path)
    get = lambda path: root.find(path, NS).text  # noqa: E731
    assert get(".//p:GrpHdr/p:NbOfTxs") == "1" and get(".//p:GrpHdr/p:CtrlSum") == "30000"
    assert get(".//p:InitgPty/p:Nm") == "示範客戶股份有限公司"
    assert get(".//p:InitgPty/p:Id/p:OrgId/p:Othr/p:Id") == "12345678"
    assert get(".//p:PmtMtd") == "TRF" and get(".//p:ReqdExctnDt/p:Dt") == "2026-12-31"
    assert get(".//p:DbtrAcct/p:Id/p:Othr/p:Id") == "000000000001"
    assert get(".//p:DbtrAgt/p:FinInstnId/p:ClrSysMmbId/p:MmbId") == "9990001"
    assert get(".//p:EndToEndId") == "2026-12-E001"
    amount = root.find(".//p:InstdAmt", NS)
    assert (amount.text, amount.get("Ccy")) == ("30000", "TWD")
    assert get(".//p:CdtrAgt/p:FinInstnId/p:ClrSysMmbId/p:MmbId") == "9990001"
    assert get(".//p:CdtrAcct/p:Id/p:Othr/p:Id") == "000000000000001"
    assert get(".//p:CdtTrfTxInf/p:Purp/p:Cd") == "SALA"
    assert get(".//p:GrpHdr/p:MsgId") == "DEMO001-20261211150000000000"


def test_message_id_unique_per_run(tmp_path):
    make(tmp_path / "a", [line("A", 1)])
    make(tmp_path / "b", [line("A", 1)], now=NOW.replace(second=1))
    ids = {xml_root(tmp_path / x).find(".//p:MsgId", NS).text for x in "ab"}
    assert len(ids) == 2


# ---------- F. pay date ----------

@pytest.mark.parametrize("period, rule, expected", [
    ("2026-12", {"month": "same", "day": "last"}, date(2026, 12, 31)),
    ("2028-02", {"month": "same", "day": "last"}, date(2028, 2, 29)),
    ("2027-02", {"month": "same", "day": "last"}, date(2027, 2, 28)),
    ("2026-12", {"month": "next", "day": 5}, date(2027, 1, 5)),
])
def test_pay_date_in_both_files(tmp_path, period, rule, expected):
    paid = pay_date(period, {"withholding": {"pay_date": rule}})
    assert paid == expected
    make(tmp_path, [line("A", 1)], paid=paid)
    assert txt_lines(tmp_path)[0].endswith(expected.strftime("%Y%m%d").encode())
    assert xml_root(tmp_path).find(".//p:ReqdExctnDt/p:Dt", NS).text == expected.isoformat()


# ---------- G. account changes and H. summary ----------

def test_account_changes_listed_not_stopped(tmp_path):
    r = make(tmp_path, [line("E001", 100, "999-0003-333"), line("E002", 100, "999-0001-2"), line("E003", 100)],
             previous={"E001": "999-0001-111", "E002": "999-0001-2"})
    assert r.account_changes == [("E001", "陳志明", "999-0001-111", "999-0003-333")]
    assert r.entries[0].filed("txt")


def test_summary_controls_and_fingerprints(tmp_path):
    r = make(tmp_path, [line("A", 30000), line("D", 12000, "bad")], run_type="入帳")
    rows = list(csv.reader(open(r.summary, encoding="utf-8-sig")))
    txt_sha = hashlib.sha256((tmp_path / "bank_2026-12.txt").read_bytes()).hexdigest()
    assert ["TXT", "1", "30000", txt_sha, "bank_2026-12.txt"] in rows
    assert ["類別 Run", "入帳"] in rows and ["轉帳日 Pay Date", "2026-12-31"] in rows
    assert any(row[:1] == ["D"] and row[-1] == "帳號格式錯誤，未入檔，要人手處理" for row in rows)


@pytest.mark.parametrize("change, message", [
    (lambda b: b["company"].update(tax_id="1234567"), "統一編號"),
    (lambda b: b["company"].update(account="999-01-1"), "付款帳號"),
    (lambda b: b.update(formats=["pdf"]), "formats"),
    (lambda b: b["txt"].update(encoding="nope"), "encoding"),
    (lambda b: b["txt"]["detail"].append({"name": "x", "type": "N", "width": 3, "source": "salary"}), "source"),
    (lambda b: b["txt"].update(record_length=10), "record_length"),
])
def test_config_errors(change, message):
    c = config()
    change(c["bank_file"])
    with pytest.raises(PayrollDataError, match=message):
        validate_bank_config(c)


# ---------- integration with the payroll run ----------

def test_payroll_run_writes_bank_files_and_lists_account_change(tmp_path, capsys):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("snapshots", "__pycache__"))
    out = tmp_path / "out"
    args = ["--config", str(REAL_CONFIG_COPY), "--data-dir", str(data), "--output-dir", str(out)]
    main(["--period", "2026-11", "--close"] + args)
    emp = data / "employees.csv"
    emp.write_text(emp.read_text(encoding="utf-8").replace("999-0001-000000000002", "999-0002-000000000222"),
                   encoding="utf-8")
    main(["--period", "2026-12"] + args)
    printed = capsys.readouterr().out
    assert "帳號改動：E002 林雅婷 999-0001-000000000002 → 999-0002-000000000222" in printed
    with open(out / "payroll_register_2026-12.csv", encoding="utf-8-sig", newline="") as f:
        positive = sum(D(r["實發金額 Net Pay"]) for r in csv.DictReader(f)
                       if r["員工編號 Employee ID"] != "合計 Total" and D(r["實發金額 Net Pay"]) > 0)
    root = xml_root(out)
    assert D(root.find(".//p:GrpHdr/p:CtrlSum", NS).text) == positive
    trailer = (out / "bank_2026-12.txt").read_bytes().split(b"\r\n")[-2]
    assert int(trailer[7:21]) == positive


def test_demo_config_bank_section_is_valid():
    assert load_config(REAL_CONFIG_COPY)["bank_file"]["formats"] == ["txt", "iso20022"]


# ---------- review fixes ----------

def test_message_id_keeps_time_for_long_client_id(tmp_path):
    from payroll.bank_file import message_id
    cfg = {"client_id": "client_taipei_branch_01"}
    a, b = message_id(cfg, NOW), message_id(cfg, NOW.replace(microsecond=1))
    assert len(a) <= 35 and a != b and a.endswith("20261211150000000000")


def test_company_name_or_fixed_value_not_encodable_stops():
    c = config()
    c["bank_file"]["company"]["name"] = "王𠀋股份有限公司"
    with pytest.raises(PayrollDataError, match="company.name.*編碼唔到"):
        validate_bank_config(c)


def test_cp950_holds_common_taiwan_characters(tmp_path):
    r = make(tmp_path, [line("A", 100, name="瓦歷斯‧諾幹"), line("B", 100, name="黃恒")], config(encoding="cp950"))
    assert all(e.filed("txt") for e in r.entries)
    r = make(tmp_path, [line("A", 100, name="黃恒")])  # standard big5 has no 恒
    assert not r.entries[0].filed("txt")


def test_payee_account_same_as_payer_left_out(tmp_path):
    r = make(tmp_path, [line("A", 100, "999-0001-000000000001")])
    assert r.entries[0].reasons["txt"] == "收款帳號同公司付款帳號一樣，未入檔，要人手處理"


def test_written_file_is_read_back_and_checked(tmp_path, monkeypatch):
    import payroll.bank_file as bf
    real = bf.write_txt

    def broken(path, entries, cfg, paid):
        data = real(path, entries, cfg, paid).replace(b"000000000100", b"000000000999", 1)
        path.write_bytes(data)
        return data
    monkeypatch.setattr(bf, "write_txt", broken)
    with pytest.raises(PayrollDataError, match="讀返出嚟嘅筆數或者總額同薪資表唔符"):
        make(tmp_path, [line("A", 100)])


def run_payroll(tmp_path, config_path):
    data = tmp_path / "data"
    if not data.exists():
        shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("snapshots", "__pycache__"))
    out = tmp_path / "out"
    main(["--period", "2026-12", "--config", str(config_path), "--data-dir", str(data), "--output-dir", str(out)])
    return out


def config_copy(tmp_path, change):
    folder = tmp_path / "cfg"
    shutil.copytree(REAL_CONFIG_COPY.parent, folder)
    path = folder / REAL_CONFIG_COPY.name
    c = json.loads(path.read_text(encoding="utf-8"))
    change(c)
    path.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    return path


def test_old_files_removed_when_format_dropped_or_bank_file_off(tmp_path):
    out = run_payroll(tmp_path, REAL_CONFIG_COPY)
    assert (out / "bank_2026-12.txt").exists() and (out / "bank_2026-12.xml").exists()
    run_payroll(tmp_path, config_copy(tmp_path / "a", lambda c: c["bank_file"].update(formats=["iso20022"])))
    assert not (out / "bank_2026-12.txt").exists() and (out / "bank_2026-12.xml").exists()
    run_payroll(tmp_path, config_copy(tmp_path / "b", lambda c: c.pop("bank_file")))
    assert not list(out.glob("bank_*"))


def test_old_files_removed_when_bank_step_fails(tmp_path):
    out = run_payroll(tmp_path, REAL_CONFIG_COPY)

    def narrow(c):
        for f in c["bank_file"]["txt"]["detail"]:
            if f.get("source") == "amount":
                f["width"] = 3
    with pytest.raises(PayrollDataError, match="超過欄位闊度 3"):
        run_payroll(tmp_path, config_copy(tmp_path / "a", narrow))
    assert (out / "payroll_register_2026-12.csv").exists() and not list(out.glob("bank_*"))


@pytest.mark.parametrize("period, rule, expected", [
    ("2027-01", {"month": "same", "day": "last"}, date(2027, 1, 29)),   # 01-31 Sunday → Friday
    ("2026-12", {"month": "same", "day": "last"}, date(2026, 12, 31)),  # Thursday: unchanged
    ("2026-12", {"month": "next", "day": 1}, date(2026, 12, 31)),       # 01-01 holiday → back into 2026
    ("2026-10", {"month": "same", "day": 10}, date(2026, 10, 8)),       # 10-10 national day (Sat), 10-09 holiday
])
def test_pay_day_off_moves_to_previous_working_day(tmp_path, period, rule, expected):
    path = config_copy(tmp_path, lambda c: c["withholding"]["pay_date"].update(rule))
    assert pay_date(period, load_config(path)) == expected


def test_pay_day_shift_can_be_off(tmp_path):
    path = config_copy(tmp_path, lambda c: c["withholding"]["pay_date"].update(non_working_day="none"))
    assert pay_date("2027-01", load_config(path)) == date(2027, 1, 31)


def test_pay_day_shift_rule_checked(tmp_path):
    path = config_copy(tmp_path, lambda c: c["withholding"]["pay_date"].update(non_working_day="next"))
    with pytest.raises(PayrollDataError, match="non_working_day"):
        load_config(path)
