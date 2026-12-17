"""People Operations step 1: simulated HRIS, connector and sync check (cases designed by test-designer)."""

import csv
import hashlib
import shutil
from datetime import date, datetime
from pathlib import Path

import pytest

from payroll.common import PayrollDataError
from peopleops.connector import AUDIT_FIELDS, MockHRISConnector
from dataclasses import replace
from decimal import Decimal

from peopleops.hris import FIELDS, SIMULATION_LABEL, load_workers as _load, manager_warnings, read_rows
from peopleops.settings import load_settings
from peopleops.sync import read_payroll_employees, sync_check as _sync

ROOT = Path(__file__).resolve().parents[1]
WORKERS = ROOT / "data" / "hris" / "workers.csv"
PAYROLL = ROOT / "data" / "employees.csv"
NOW = datetime(2026, 12, 16, 10, 0)
TODAY = date(2026, 12, 16)
SETTINGS = replace(load_settings(), approvers=("Mary Lee", "Daniel Chen"))


def load_workers(path):
    return _load(path, SETTINGS)


def sync_check(workers, payroll_rows, _default="ADM", as_of=TODAY, changes=None):
    return _sync(workers, payroll_rows, SETTINGS, as_of, changes)


def rows():
    return [dict(r) for r in read_rows(WORKERS)]


def write(path, data):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(data)
    return path


def new_row(wid, entity="HK01", **kw):
    cur = {"TW01": "TWD", "HK01": "HKD", "SG01": "SGD"}[entity]
    pg = {"TW01": "TW-MONTHLY", "HK01": "HK-MONTHLY", "SG01": "SG-MONTHLY"}[entity]
    r = {f: "" for f in FIELDS}
    r.update(worker_id=wid, legal_name=f"Test {wid}", preferred_name=f"Test {wid}", work_email=f"{wid.lower()}@demo-group.example",
             legal_entity=entity, country=entity[:2], location="X", department="Operations", cost_centre="OPS",
             job_title="Officer", manager_id="", hire_date="2026-01-05", employment_type="Regular", time_type="Full-time",
             fte="1", pay_group=pg, currency=cur, monthly_base_salary="30000", bank_account=f"999-{wid}",
             national_id_hash=hashlib.sha256(wid.encode()).hexdigest())
    r.update(kw)
    return r


def problems_of(tmp_path, data):
    with pytest.raises(PayrollDataError) as e:
        load_workers(write(tmp_path / "w.csv", data))
    return str(e.value)


def change(data, wid, **kw):
    next(r for r in data if r["worker_id"] == wid).update(kw)
    return data


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def connector(tmp_path):
    p = tmp_path / "hris" / "workers.csv"
    p.parent.mkdir()
    shutil.copy(WORKERS, p)
    return MockHRISConnector(p, settings=SETTINGS)


def payroll():
    return read_payroll_employees(PAYROLL)


# ---- A. shipped data ----

def test_shipped_hris_loads_40_workers():
    ws = load_workers(WORKERS)
    assert len(ws) == 40
    assert sum(w.legal_entity == "TW01" for w in ws) == 11
    tw = {w.worker_id for w in ws if w.legal_entity == "TW01"}
    assert tw == {r["employee_id"] for r in payroll()} == {f"E{i:03d}" for i in range(1, 12)}
    assert MockHRISConnector(WORKERS, settings=SETTINGS).label == SIMULATION_LABEL == "SIMULATION - not a real Workday or SAP connection"


def test_shipped_sync_clean():
    r = sync_check(load_workers(WORKERS), payroll(), "ADM")
    assert r.differences == [] and r.in_hris_not_payroll == [] and r.in_payroll_not_hris == []
    assert r.out_of_scope == {"HK01": 15, "SG01": 14} and sum(r.out_of_scope.values()) == 29
    assert r.clean and r.label == SIMULATION_LABEL


def test_sync_does_not_modify_files(tmp_path):
    c = connector(tmp_path)
    data = change(rows(), "E003", monthly_base_salary="88001")
    write(c.path, data)
    before = (sha(PAYROLL), sha(c.path), c.audit.path.exists())
    r = sync_check(c.workers(), payroll(), "ADM")
    assert len(r.differences) == 1
    assert (sha(PAYROLL), sha(c.path), c.audit.path.exists()) == before


# ---- B. status ----

def worker(wid):
    return next(w for w in load_workers(WORKERS) if w.worker_id == wid)


def test_status_prehire_day_before_hire():
    assert worker("E010").status(date(2026, 12, 15)) == "Pre-hire"


def test_status_active_on_hire_date():
    assert worker("E010").status(date(2026, 12, 16)) == "Active"


def test_status_active_on_termination_date():
    assert worker("E011").status(date(2026, 12, 15)) == "Active"


def test_status_terminated_day_after(tmp_path):
    assert worker("E011").status(date(2026, 12, 16)) == "Terminated"
    data = rows() + [new_row("H090", termination_date="2026-12-31")]
    w = next(x for x in load_workers(write(tmp_path / "w.csv", data)) if x.worker_id == "H090")
    assert w.status(date(2026, 12, 31)) == "Active"
    assert w.status(date(2027, 1, 1)) == "Terminated"


def test_one_day_employment(tmp_path):
    data = rows() + [new_row("H091", hire_date="2027-02-28", termination_date="2027-02-28")]
    w = next(x for x in load_workers(write(tmp_path / "w.csv", data)) if x.worker_id == "H091")
    assert [w.status(date(2027, 2, d)) for d in (27, 28)] + [w.status(date(2027, 3, 1))] == ["Pre-hire", "Active", "Terminated"]


# ---- C. load validation ----

def test_termination_before_hire_rejected(tmp_path):
    msg = problems_of(tmp_path, rows() + [new_row("S090", "SG01", hire_date="2026-03-01", termination_date="2026-02-28")])
    assert "S090: termination_date 2026-02-28 is before hire_date 2026-03-01" in msg


def test_currency_must_match_entity(tmp_path):
    data = change(change(change(rows(), "E001", currency="HKD"), "HK002", currency="TWD"), "SG002", currency="sgd")
    msg = problems_of(tmp_path, data)
    assert "E001: currency HKD does not match TW01 (TWD)" in msg
    assert "HK002: currency TWD does not match HK01 (HKD)" in msg
    assert "SG002: currency sgd does not match SG01 (SGD)" in msg  # codes are case-sensitive


def test_fte_rules(tmp_path):
    data = rows() + [new_row("H101"), new_row("H102", time_type="Part-time", fte="0.5"), new_row("H103", fte="0"),
                     new_row("H104", fte="-0.5"), new_row("H105", fte="1.01"), new_row("H106", fte="0.8")]
    msg = problems_of(tmp_path, data)
    assert "H101" not in msg and "H102" not in msg
    for wid in ("H103", "H104", "H105"):
        assert f"{wid}: fte must be more than 0 and at most 1" in msg
    assert "H106: a Full-time worker has fte 1" in msg
    assert msg.count("\n  ") == 4


def test_salary_rules(tmp_path):
    data = rows() + [new_row("H111", monthly_base_salary="0"), new_row("H112", monthly_base_salary="-100"),
                     new_row("H113", monthly_base_salary="52000.5"), new_row("H114", monthly_base_salary="52000"),
                     new_row("H115", monthly_base_salary="52000.00")]
    msg = problems_of(tmp_path, data)
    assert all(f"{w}: monthly_base_salary must be a positive whole number" in msg for w in ("H111", "H112", "H113"))
    assert "H114" not in msg and "H115" not in msg and msg.count("\n  ") == 3


def test_manager_rules(tmp_path):
    data = rows() + [new_row("WA", manager_id="WA"), new_row("WB", manager_id="WC"), new_row("WC", manager_id="WB"),
                     new_row("WD", manager_id="WE"), new_row("WE", manager_id="WF"), new_row("WF", manager_id="WD"),
                     new_row("WG", manager_id="X999"), new_row("WH", manager_id="HK001")]
    msg = problems_of(tmp_path, data)
    assert "WA: manager_id is the worker themselves" in msg
    assert "WG: manager_id X999 is not a worker" in msg
    assert "reporting loop: WB -> WC" in msg and "reporting loop: WD -> WE -> WF" in msg
    assert "WH" not in msg and msg.count("reporting loop") == 2


def test_work_email_duplicate_case_and_spaces(tmp_path):
    data = rows() + [new_row("H121", work_email="Amy.Chen@example.com", personal_email="same@example.com"),
                     new_row("H122", work_email=" amy.chen@EXAMPLE.com ", personal_email="same@example.com")]
    msg = problems_of(tmp_path, data)
    assert "H122: work_email amy.chen@EXAMPLE.com is already used by H121" in msg
    # changed after review: one personal email on two workers is likely one person twice
    assert "H122: personal_email same@example.com is already used by H121" in msg
    assert msg.count("\n  ") == 2


def test_duplicate_worker_id_and_bad_hash_format(tmp_path):
    data = rows() + [new_row("H050"), new_row("H050", work_email="h050b@demo-group.example", national_id_hash="c" * 64),
                     new_row("H131", national_id_hash="a" * 63), new_row("H132", national_id_hash="A" * 64),
                     new_row("H133", national_id_hash="g" * 64), new_row("H134", national_id_hash="")]
    msg = problems_of(tmp_path, data)
    assert "H050: worker_id appears twice" in msg
    assert all(f"{w}: national_id_hash must be 64 lowercase hex" in msg for w in ("H131", "H132", "H133"))
    assert "H134" not in msg and msg.count("\n  ") == 4


@pytest.mark.parametrize("a,b", [
    (dict(entity="TW01", hire_date="2020-01-01"), dict(entity="HK01", hire_date="2024-01-01")),
    (dict(entity="HK01", hire_date="2020-01-01", termination_date="2021-12-31"), dict(entity="HK01", hire_date="2023-01-01")),
    (dict(entity="TW01", hire_date="2020-01-01", termination_date="2026-06-30"), dict(entity="SG01", hire_date="2026-06-30")),
])
def test_national_id_duplicate_same_person_overlap(tmp_path, a, b):
    ea, eb = a.pop("entity"), b.pop("entity")
    data = rows() + [new_row("P1", ea, national_id_hash="a" * 64, **a), new_row("P2", eb, national_id_hash="a" * 64, **b)]
    assert "P1 and P2 are the same person" in problems_of(tmp_path, data)


def test_national_id_transfer_allowed(tmp_path):
    data = rows() + [new_row("P3", "TW01", national_id_hash="b" * 64, hire_date="2020-01-01", termination_date="2026-06-30"),
                     new_row("P4", "HK01", national_id_hash="b" * 64, hire_date="2026-07-01")]
    assert len(load_workers(write(tmp_path / "w.csv", data))) == 42


def test_all_problems_reported_together(tmp_path):
    data = change(rows(), "E001", currency="HKD")
    data += [new_row("S090", "SG01", hire_date="2026-03-01", termination_date="2026-02-28"), new_row("H103", fte="0"),
             new_row("WA", manager_id="WA"), new_row("H121", work_email="Amy@example.com"),
             new_row("H122", work_email="amy@EXAMPLE.com")]
    msg = problems_of(tmp_path, data)
    assert msg.count("\n  ") >= 5 and SIMULATION_LABEL in msg


def test_required_cost_centre_and_missing_file(tmp_path):
    assert "H141: cost_centre is required" in problems_of(tmp_path, rows() + [new_row("H141", cost_centre="")])
    with pytest.raises(PayrollDataError, match="not found"):
        load_workers(tmp_path / "missing.csv")


# ---- D. writes and audit log ----

@pytest.mark.parametrize("who", ["Claude", " claude ", "CLAUDE", "", "   ", "AI", "Claude Code"])
def test_write_requires_human_approver(tmp_path, who):
    c = connector(tmp_path)
    with pytest.raises(PayrollDataError, match="approve|approver"):
        c.create_worker(new_row("H099"), who, "New hire per offer", NOW)
    assert len(c.workers()) == 40
    (row,) = c.audit.rows()  # the refusal itself is logged; nothing is written to the HRIS
    assert (row["action"], row["actor_type"], row["subject"]) == ("create_worker_refused", "rules", "H099")


def test_write_by_person_is_logged(tmp_path):
    c = connector(tmp_path)
    c.create_worker(new_row("H099"), "Mary Lee", "New hire per offer", NOW)
    assert len(c.workers()) == 41
    (row,) = c.audit.rows()
    assert row["environment"] == SIMULATION_LABEL
    assert (row["action"], row["subject"], row["actor"], row["actor_type"], row["reason"], row["at"]) == (
        "create_worker", "H099", "Mary Lee", "human", "New hire per offer", "2026-12-16T10:00:00")


def test_refused_duplicate_write_leaves_log_unchanged(tmp_path):
    c = connector(tmp_path)
    c.create_worker(new_row("H099"), "Mary Lee", "first", NOW)
    before = (sha(c.path), sha(c.audit.path))
    with pytest.raises(PayrollDataError, match="E001: worker_id already exists"):
        c.create_worker(new_row("E001", work_email="x1@demo-group.example"), "Mary Lee", "dup", NOW)
    with pytest.raises(PayrollDataError, match="already used by"):
        c.create_worker(new_row("H098", work_email="GRACE.wang@demo-group.example "), "Mary Lee", "dup", NOW)
    with pytest.raises(PayrollDataError, match="currency"):  # any broken rule refuses the write the same way
        c.create_worker(new_row("H097", currency="TWD"), "Mary Lee", "bad", NOW)
    assert sha(c.path) == before[0]
    assert [r["action"] for r in c.audit.rows()] == ["create_worker"] + ["create_worker_refused"] * 3


def test_audit_log_tamper_detected(tmp_path):
    c = connector(tmp_path)
    c.create_worker(new_row("H099"), "Mary Lee", "one", NOW)
    c.create_worker(new_row("H098"), "Mary Lee", "two", NOW)
    good = c.audit.path.read_text(encoding="utf-8-sig")
    assert len(c.audit.rows()) == 2
    c.audit.path.write_text(good.replace("Mary Lee", "Someone", 1), encoding="utf-8")
    with pytest.raises(PayrollDataError, match="第 2 行"):
        c.audit.rows()
    lines = good.splitlines(keepends=True)
    c.audit.path.write_text(lines[0] + lines[2], encoding="utf-8")
    with pytest.raises(PayrollDataError, match="第 2 行"):
        c.audit.rows()


def test_written_tw_worker_shows_missing_from_payroll(tmp_path):
    c = connector(tmp_path)
    w = c.create_worker(new_row("E012", "TW01", hire_date="2027-01-04", cost_centre="OPS"), "Mary Lee", "offer", NOW)
    assert w.status(date(2026, 12, 16)) == "Pre-hire"
    r = sync_check(c.workers(), payroll(), "ADM")
    assert r.in_hris_not_payroll == ["E012"] and r.differences == [] and sum(r.out_of_scope.values()) == 29


# ---- E. sync differences ----

def test_sync_difference_each_field(tmp_path):
    data = rows()
    for wid, kw in [("E001", dict(legal_name="陳志民")), ("E002", dict(hire_date="2020-07-16")),
                    ("E011", dict(termination_date="2026-12-14")), ("E003", dict(monthly_base_salary="88001")),
                    ("E004", dict(bank_account="999-0001-000000000099")), ("E005", dict(cost_centre="SALES")),
                    ("E006", dict(termination_date="2026-12-31"))]:
        change(data, wid, **kw)
    r = sync_check(load_workers(write(tmp_path / "w.csv", data)), payroll(), "ADM")
    got = {(d.worker_id, d.field, d.hris, d.payroll) for d in r.differences}
    assert got == {("E001", "name", "陳志民", "陳志明"), ("E002", "hire_date", "2020-07-16", "2020-07-15"),
                   ("E011", "termination_date", "2026-12-14", "2026-12-15"), ("E003", "monthly_salary", "88001", "88000"),
                   ("E004", "bank_account", "999-0001-000000000099", "999-0001-000000000004"),
                   ("E005", "cost_centre", "SALES", "OPS"), ("E006", "termination_date", "2026-12-31", "")}
    assert not r.in_hris_not_payroll and not r.in_payroll_not_hris and sum(r.out_of_scope.values()) == 29


def test_sync_blank_cost_centre_default(tmp_path):
    assert sync_check(load_workers(WORKERS), payroll(), "ADM").differences == []
    data = change(rows(), "E009", cost_centre="OPS")
    (d,) = sync_check(load_workers(write(tmp_path / "w.csv", data)), payroll(), "ADM").differences
    assert (d.worker_id, d.field, d.hris, d.payroll) == ("E009", "cost_centre", "OPS", "(blank = default ADM)")


def test_sync_number_and_date_normalisation():
    ws, base = load_workers(WORKERS), payroll()
    p = [dict(r) for r in base]
    p[0]["monthly_salary"] = "52000.00"
    assert sync_check(ws, p, "ADM").differences == []
    p[0]["monthly_salary"] = "52,000"
    with pytest.raises(PayrollDataError, match="E001 monthly_salary"):
        sync_check(ws, p, "ADM")


def test_sync_out_of_scope_not_reported(tmp_path):
    data = rows() + [new_row("E040", "HK01"), new_row("E041", "SG01")]
    ws = load_workers(write(tmp_path / "w.csv", data))
    p = payroll() + [dict(employee_id="E041", name="x", hire_date="2026-01-05", termination_date="", monthly_salary="1",
                          bank_account="x", cost_centre="")]
    r = sync_check(ws, p, "ADM")
    assert "E040" not in r.in_hris_not_payroll and r.out_of_scope == {"HK01": 16, "SG01": 15}
    assert r.in_payroll_not_hris == ["E041 (HRIS entity SG01)"] and r.differences == []


# ---- review fixes ----

def test_broken_audit_log_stops_write_before_any_change(tmp_path):
    c = connector(tmp_path)
    c.create_worker(new_row("H099"), "Mary Lee", "one", NOW)
    c.create_worker(new_row("H098"), "Mary Lee", "two", NOW)
    c.audit.path.write_text(c.audit.path.read_text(encoding="utf-8-sig").replace("two", "TWO"), encoding="utf-8")
    before = (sha(c.path), sha(c.audit.path))
    with pytest.raises(PayrollDataError, match="第 3 行"):
        c.create_worker(new_row("H097"), "Mary Lee", "three", NOW)
    assert (sha(c.path), sha(c.audit.path)) == before


@pytest.mark.parametrize("who", ["AI Assistant", "ChatGPT", "Copilot", "System", "Someone Else"])
def test_only_listed_approvers(tmp_path, who):
    c = connector(tmp_path)
    with pytest.raises(PayrollDataError):
        c.create_worker(new_row("H099"), who, "offer", NOW)
    assert len(c.workers()) == 40
    assert c.create_worker(new_row("H099"), " daniel  chen ", "offer", NOW).worker_id == "H099"
    assert c.audit.rows()[-1]["actor"] == "Daniel Chen"


def test_tw_worker_needs_national_id_fingerprint(tmp_path):
    msg = problems_of(tmp_path, rows() + [new_row("E012", "TW01", national_id_hash="")])
    assert "E012: national_id_hash is required in TW01" in msg
    assert "H140" not in problems_of(tmp_path, rows() + [new_row("H140", national_id_hash=""), new_row("E012", "TW01", national_id_hash="")])


def test_personal_email_matching_another_work_email(tmp_path):
    msg = problems_of(tmp_path, rows() + [new_row("H142", personal_email="Grace.Wang@demo-group.example")])
    assert "H142: personal_email Grace.Wang@demo-group.example is already used by E006" in msg


def test_manager_not_active_warning(tmp_path):
    assert manager_warnings(load_workers(WORKERS), TODAY) == []
    data = change(rows(), "HK013", manager_id="HK012")
    ws = load_workers(write(tmp_path / "w.csv", data))
    assert manager_warnings(ws, TODAY) == ["HK013: manager HK012 is Terminated on 2026-12-16"]
    assert manager_warnings(ws, date(2026, 10, 31)) == []  # last working day: still Active


def test_sync_uses_payroll_salary_changes():
    ws = load_workers(WORKERS)
    changes = {"E003": [(date(2027, 1, 1), Decimal("92000"))]}
    assert sync_check(ws, payroll(), as_of=date(2026, 12, 31), changes=changes).differences == []
    (d,) = sync_check(ws, payroll(), as_of=date(2027, 1, 1), changes=changes).differences
    assert (d.worker_id, d.field, d.hris, d.payroll) == ("E003", "monthly_salary", "88000", "92000")


def test_fixed_term_needs_end_date(tmp_path):
    msg = problems_of(tmp_path, rows() + [new_row("H150", employment_type="Fixed-term")])
    assert "H150: a Fixed-term contract needs its end date" in msg
    assert len(load_workers(write(tmp_path / "ok.csv", rows() + [new_row("H151", employment_type="Fixed-term",
                                                                            termination_date="2027-06-30")]))) == 41


def test_country_and_payroll_cost_centre(tmp_path):
    msg = problems_of(tmp_path, rows() + [new_row("E012", "TW01", country="HK", cost_centre="HR")])
    assert "E012: country HK does not match TW01 (TW)" in msg
    assert "E012: cost_centre HR is not a payroll cost centre (ADM, SALES, OPS)" in msg


def test_sync_refuses_duplicate_payroll_ids():
    with pytest.raises(PayrollDataError, match="E001 more than once"):
        sync_check(load_workers(WORKERS), payroll() + [payroll()[0]])


def test_shipped_data_has_no_manager_or_id_gaps():
    ws = load_workers(WORKERS)
    assert all(w.national_id_hash for w in ws if w.legal_entity == "TW01")
