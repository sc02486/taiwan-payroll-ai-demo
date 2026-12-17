"""Onboarding step 4: one-page approval, hire event, HRIS write, payroll hand-off, simulated notices.
Cases AP-01..AP-30 were designed by test-designer before the code (adjusted where the Recommended
decisions in docs/decisions.md §18 answer its open questions). Everything runs on a copy of the demo data."""

import copy
import csv
import hashlib
import json
import shutil
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from payroll.common import PayrollDataError
from payroll.instructions import read_instruction_log
from payroll.work_calendar import WorkCalendar
from peopleops.connector import MockHRISConnector
from peopleops.extraction import RecordedExtractor
from peopleops.hire import (NOTICE_LABEL, HandoffTargets, OnboardingStore, approve, edit, handoff, log_intake, page,
                            reject, review)
from peopleops.intake import prepare_case
from peopleops.onboarding import HUMAN_REVIEW, NEEDS_INFO, load_rules, statutory_deadlines
from peopleops.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = load_settings()
REAL_RULES = load_rules(SETTINGS)
RULES = replace(REAL_RULES, minimum_wage={**REAL_RULES.minimum_wage, 2027: Decimal("29500"), 2028: Decimal("29500")})
NO_2027 = replace(REAL_RULES, minimum_wage={y: v for y, v in REAL_RULES.minimum_wage.items() if y < 2027})
CALENDAR = WorkCalendar(json.loads((ROOT / "config" / "client_demo.json").read_text(encoding="utf-8")), ROOT / "config")
ALICE_RAW = (ROOT / "data" / "onboarding" / "inbox" / "offer_alice_lo.eml").read_bytes()
ALICE_OUT = RecordedExtractor(ROOT / "data" / "onboarding" / "recorded").extract("offer_alice_lo.eml", ALICE_RAW)
NOW = datetime(2026, 12, 16, 10, 0)
DANIEL, MANDY = "Daniel Chen", "Mandy Wong"


def id_hash(n):
    return hashlib.sha256(("test-key:" + n).encode()).hexdigest()


@pytest.fixture
def env(tmp_path):
    (tmp_path / "hris").mkdir()
    shutil.copy(ROOT / "data" / "hris" / "workers.csv", tmp_path / "hris" / "workers.csv")
    (tmp_path / "payroll").mkdir()
    shutil.copy(ROOT / "data" / "employees.csv", tmp_path / "payroll" / "employees.csv")
    hris = MockHRISConnector(tmp_path / "hris" / "workers.csv", settings=SETTINGS)
    targets = HandoffTargets(hris, tmp_path / "payroll", ROOT / "config" / "client_demo.json")
    store = OnboardingStore(tmp_path / "onboarding")
    return {"tmp": tmp_path, "hris": hris, "targets": targets, "store": store}


def kwargs(env, rules=RULES, **over):
    k = dict(settings=SETTINGS, workers=env["hris"].workers(), as_of=date(2026, 12, 16), closed_months=[],
             calendar=CALENDAR, id_hash=id_hash)
    k.update(over)
    return k


def make_case(env, extraction=ALICE_OUT, rules=RULES, raw=ALICE_RAW, ref="OB-2026-0001", **over):
    k = kwargs(env, rules, **over)
    return prepare_case(raw, "offer.eml", lambda text: copy.deepcopy(extraction), ref, rules=rules, **k), k


def with_field(name, value, quote=None, extraction=ALICE_OUT):
    out = copy.deepcopy(extraction)
    out["fields"][name] = {"value": value, "quote": quote if quote is not None else value} if value else {"candidates": []}
    return out


def do_approve(env, case, k, rules=RULES, by=DANIEL, **kw):
    return approve(case, env["store"], env["targets"], by=by, reason=kw.pop("reason", "Offer verified"),
                   settings=SETTINGS, rules=rules, check_kwargs=k, now=NOW, **kw)


def counts(env):
    rows = list(csv.DictReader(open(env["tmp"] / "hris" / "workers.csv", encoding="utf-8")))
    store = env["store"]
    return {"hris": len(rows), "events": len(store.events()), "notices": len(store.notices()),
            "contracts": len(list(store.contracts.glob("*.txt"))) if store.contracts.exists() else 0,
            "payroll": len(read_instruction_log(env["tmp"] / "payroll"))}


NOTHING = {"hris": 40, "events": 0, "notices": 0, "contracts": 0, "payroll": 0}


def everything_text(env):
    parts = []
    for p in env["tmp"].rglob("*"):
        if p.is_file():
            parts.append(p.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts)


# ---------- A. one page ----------

def test_ap01_page_shows_values_quotes_owners_deadlines_template(env):
    case, k = make_case(env)
    rv = review(case, rules=RULES, check_kwargs=k)
    p = page(case, rv, RULES)
    assert p["status"] == "ready" and p["approvable"] and p["template"] == "TW-REGULAR-FT" and p["issues"] == []
    by_field = {r["field"]: r for r in p["fields"]}
    assert by_field["monthly_base_salary"]["quote"] == "Salary: NT$52,000 per month"
    assert by_field["monthly_base_salary"]["owner"] == "AI (copied), rules (checked)"
    assert by_field["national_id"]["value"] == "provided (masked)" and "A123456789" not in json.dumps(p, default=str)
    assert by_field["end_date"]["value"] == "" and by_field["fixed_term_reason"]["value"] == ""
    assert [d["due"] for d in p["deadlines"]] == [date(2027, 1, 11), date(2027, 1, 11), date(2027, 1, 13),
                                                  date(2027, 1, 17)]
    assert all(d["source"].startswith("https://law.moj.gov.tw/") for d in p["deadlines"])
    assert counts(env) == NOTHING


@pytest.mark.parametrize("hire,due", [(date(2026, 12, 30), [date(2026, 12, 30), date(2026, 12, 30), date(2027, 1, 1),
                                                           date(2027, 1, 5)]),
                                      (date(2028, 2, 27), [date(2028, 2, 27), date(2028, 2, 27), date(2028, 2, 29),
                                                           date(2028, 3, 4)])])
def test_ap02_deadlines_cross_year_and_leap_day(hire, due):
    assert [d.due for d in statutory_deadlines(hire, RULES)] == due


# ---------- B. approver and reason ----------

@pytest.mark.parametrize("name", ["", "   ", "Claude", "AI assistant", "ChatGPT", "John Smith"])
def test_ap03_only_listed_people_approve(env, name):
    case, k = make_case(env)
    with pytest.raises(PayrollDataError):
        do_approve(env, case, k, by=name)
    assert counts(env) == NOTHING and env["store"].final_decision(case.case_ref) is None
    assert env["store"].audit.rows()[-1]["action"] == "approve_refused"


def test_ap03b_ai_names_never_approve_even_if_listed(env):
    s = replace(SETTINGS, approvers=SETTINGS.approvers + ("Claude",))
    case, k = make_case(env)
    with pytest.raises(PayrollDataError, match="AI"):
        approve(case, env["store"], env["targets"], by="Claude", reason="x", settings=s, rules=RULES, check_kwargs=k)


@pytest.mark.parametrize("reason", ["", "  "])
def test_ap04_reason_required(env, reason):
    case, k = make_case(env)
    with pytest.raises(PayrollDataError, match="reason"):
        do_approve(env, case, k, reason=reason)
    with pytest.raises(PayrollDataError, match="reason"):
        edit(case, env["store"], by=DANIEL, reason=reason, edits={"job_title": "X"}, settings=SETTINGS, rules=RULES,
             check_kwargs=k)
    with pytest.raises(PayrollDataError, match="reason"):
        reject(case, env["store"], by=DANIEL, reason=reason, settings=SETTINGS)
    assert counts(env) == NOTHING and env["store"].decisions() == []
    do_approve(env, case, k, by=MANDY)
    assert counts(env)["hris"] == 41


# ---------- C. approve and what follows ----------

def test_ap05_approve_ready_case_creates_everything_once(env):
    case, k = make_case(env)
    event = do_approve(env, case, k)
    d = event["data"]
    assert d["worker_id"] == "E012" and d["work_email"] == "alice.lo@demo-group.example"
    assert (d["legal_entity"], d["cost_centre"], d["monthly_base_salary"], d["hire_date"], d["bank_account"]) == \
        ("TW01", "SALES", "52000", "2027-01-11", "012-3456-789012")
    assert len(d["national_id_hash"]) == 64 and d["national_id_hash"] == id_hash("A123456789")
    assert counts(env) == {"hris": 41, "events": 1, "notices": 3, "contracts": 1, "payroll": 1}
    w = env["hris"].worker("E012")
    assert w.status(date(2026, 12, 16)) == "Pre-hire" and w.monthly_base_salary == Decimal("52000")
    assert w.manager_id == "E003" and w.legal_name == "Alice Lo Mei-Ling"
    contract = (env["store"].contracts / "OB-2026-0001.txt").read_text(encoding="utf-8")
    assert "Alice Lo Mei-Ling" in contract and "NT$52,000" in contract and "2027-01-11" in contract
    assert "SIMULATION" in contract and "probation" not in contract.lower()
    [instr] = read_instruction_log(env["tmp"] / "payroll")
    data = json.loads(instr["data"])
    assert data["change"] == "new_hire" and data["employee_id"] == "E012" and instr["action"] == "提取"
    pending = (env["tmp"] / "payroll" / "instructions" / "pending.csv").read_text(encoding="utf-8-sig")
    assert "E012" in pending
    employees = (env["tmp"] / "payroll" / "employees.csv").read_text(encoding="utf-8")
    assert "E012" not in employees and len(employees.strip().splitlines()) == 12
    notices = env["store"].notices()
    assert [n["to"] for n in notices] == ["IT Service Desk", "黃建宏 (E003)", "Payroll team"]
    assert all(n["status"] == NOTICE_LABEL == "SIMULATED - not sent" for n in notices)
    assert notices[0]["due"] == "2027-01-11" and "laptop" in notices[0]["body"].lower()
    assert f"#{instr['id']}" in notices[2]["body"]
    for due in ("2027-01-11", "2027-01-13", "2027-01-17"):
        assert due in notices[2]["body"]
    assert "A123456789" not in everything_text(env)


def test_ap05b_payroll_team_approves_the_instruction_in_the_payroll_process(env):
    from payroll.instructions import approve as payroll_approve
    case, k = make_case(env)
    do_approve(env, case, k)
    [instr] = read_instruction_log(env["tmp"] / "payroll")
    done = payroll_approve(env["tmp"] / "payroll", ROOT / "config" / "client_demo.json", instr["id"], by=MANDY)
    assert "employees.csv" in done
    row = [r for r in csv.DictReader(open(env["tmp"] / "payroll" / "employees.csv", encoding="utf-8-sig"))
           if r["employee_id"] == "E012"]
    assert row and row[0]["monthly_salary"] == "52000" and row[0]["bank_account"] == "012-3456-789012"
    assert row[0]["hire_date"] == "2027-01-11" and row[0]["cost_centre"] == "SALES"


def test_ap06_ap07_needs_info_cannot_be_approved_or_cleared(env):
    case, k = make_case(env, with_field("bank_account", ""))
    assert case.result.status == NEEDS_INFO
    with pytest.raises(PayrollDataError, match="MISSING"):
        do_approve(env, case, k)
    with pytest.raises(PayrollDataError, match="MISSING"):
        do_approve(env, case, k, cleared={"MISSING": "will collect later"})
    assert counts(env) == NOTHING


def test_ap08_existing_person_cannot_be_cleared(env):
    e011 = env["hris"].worker("E011").national_id_hash
    case, k = make_case(env, id_hash=lambda n: e011)
    assert ("EXISTING_PERSON", "national_id") in case.result.codes()
    with pytest.raises(PayrollDataError, match="EXISTING_PERSON"):
        do_approve(env, case, k, id_hash=None) if False else do_approve(env, case, k,
                                                                         cleared={"EXISTING_PERSON": "same person, ok"})
    assert counts(env) == NOTHING


def test_ap09_no_template_and_ai_failure_cannot_be_cleared(env):
    case, k = make_case(env, with_field("time_type", "Part-time", "Time: Part-time"),
                        raw=ALICE_RAW.replace(b"Time: Full-time", b"Time: Part-time"))
    assert case.result.status == HUMAN_REVIEW
    with pytest.raises(PayrollDataError, match="NO_TEMPLATE"):
        do_approve(env, case, k, cleared={"PART_TIME": "agreed with HR"})

    def broken(text):
        raise PayrollDataError("AI stopped: max_tokens")
    case2 = prepare_case(ALICE_RAW, "offer.eml", broken, "OB-2026-0002", rules=RULES, **k)
    with pytest.raises(PayrollDataError, match="AI_EXTRACTION_FAILED"):
        do_approve(env, case2, k, cleared={"AI_EXTRACTION_FAILED": "I read it myself"})
    assert counts(env) == NOTHING


def test_ap10_clearable_issue_with_a_reason_then_approve(env):
    case, k = make_case(env, rules=NO_2027)
    assert ("MINIMUM_WAGE_UNKNOWN", "monthly_base_salary") in case.result.codes()
    with pytest.raises(PayrollDataError, match="MINIMUM_WAGE_UNKNOWN"):
        do_approve(env, case, k, rules=NO_2027)
    with pytest.raises(PayrollDataError, match="reason"):
        do_approve(env, case, k, rules=NO_2027, cleared={"MINIMUM_WAGE_UNKNOWN": " "})
    with pytest.raises(PayrollDataError, match="AI"):
        do_approve(env, case, k, rules=NO_2027, by="Claude", cleared={"MINIMUM_WAGE_UNKNOWN": "x"})
    event = do_approve(env, case, k, rules=NO_2027,
                       cleared={"MINIMUM_WAGE_UNKNOWN": "2027 rate not yet announced; 52000 clearly above 29500"})
    assert event["data"]["worker_id"] == "E012"
    approved = [r for r in env["store"].audit.rows() if r["action"] == "case_approved"][0]
    assert approved["actor_type"] == "human" and "2027 rate not yet announced" in approved["details"]


def test_ap11_every_warning_must_be_acknowledged(env):
    out = dict(copy.deepcopy(ALICE_OUT), notes="Prefers to be called Ally")
    case, k = make_case(env, out)
    assert case.result.status == "ready" and ("AI_NOTES", "") in case.result.codes()
    with pytest.raises(PayrollDataError, match="AI_NOTES"):
        do_approve(env, case, k)
    with pytest.raises(PayrollDataError, match="AI_NOTES"):
        do_approve(env, case, k, acknowledged=["OTHER_DATE_MENTIONED"])
    raw2 = ALICE_RAW.replace(b"Thanks,", b"Orientation lunch: 2027-01-12.\n\nThanks,")
    case2, k2 = make_case(env, out, raw=raw2, ref="OB-2026-0002")
    with pytest.raises(PayrollDataError, match="OTHER_DATE_MENTIONED"):
        do_approve(env, case2, k2, acknowledged=["AI_NOTES"])
    assert counts(env) == NOTHING
    do_approve(env, case, k, acknowledged=["AI_NOTES"])
    approved = [r for r in env["store"].audit.rows() if r["action"] == "case_approved"][0]
    assert "AI_NOTES" in approved["details"]


# ---------- D. edits ----------

def _edit(env, case, k, edits, rules=RULES, by=DANIEL, reason="Confirmed by hiring manager"):
    return edit(case, env["store"], by=by, reason=reason, edits=edits, settings=SETTINGS, rules=rules, check_kwargs=k,
                now=NOW)


def test_ap12_edit_fixes_missing_salary_then_approve(env):
    case, k = make_case(env, with_field("monthly_base_salary", ""))
    assert ("MISSING", "monthly_base_salary") in case.result.codes()
    rv = _edit(env, case, k, {"monthly_base_salary": "52000"})
    assert rv.result.status == "ready" and rv.approvable
    row = [r for r in page(case, rv, RULES)["fields"] if r["field"] == "monthly_base_salary"][0]
    assert row["owner"] == "human (edited)"
    edited = [r for r in env["store"].audit.rows() if r["action"] == "values_edited"][0]
    assert edited["actor"] == DANIEL and "(blank) -> 52000" in edited["details"]
    # review fix: whoever typed a sensitive value (salary) does not approve it too
    with pytest.raises(PayrollDataError, match="another approver"):
        do_approve(env, case, k)
    assert do_approve(env, case, k, by=MANDY)["data"]["monthly_base_salary"] == "52000"


@pytest.mark.parametrize("salary,status", [("29499", HUMAN_REVIEW), ("29500", "ready"), ("300001", HUMAN_REVIEW),
                                           ("300000", "ready")])
def test_ap13_ap14_edited_salary_is_checked_again(env, salary, status):
    case, k = make_case(env)
    rv = _edit(env, case, k, {"monthly_base_salary": salary})
    assert rv.result.status == status


def test_ap13b_below_minimum_wage_can_never_be_cleared(env):
    case, k = make_case(env)
    _edit(env, case, k, {"monthly_base_salary": "29499"})
    with pytest.raises(PayrollDataError, match="BELOW_MINIMUM_WAGE"):
        do_approve(env, case, k, by=MANDY, cleared={"BELOW_MINIMUM_WAGE": "agreed"})
    assert counts(env) == NOTHING


@pytest.mark.parametrize("edits,code", [({"monthly_base_salary": "52k"}, "SALARY_UNCLEAR"),
                                        ({"hire_date": "2027-02-30"}, "DATE_UNCLEAR"),
                                        ({"bank_account": "0123456789012"}, "BANK_ACCOUNT_FORMAT"),
                                        ({"job_title": "Account Executive\nExtra clause"}, "TEXT_FORMAT")])
def test_ap15_bad_edited_values_are_caught(env, edits, code):
    case, k = make_case(env)
    rv = _edit(env, case, k, edits)
    assert code in {i.code for i in rv.result.issues} and not rv.approvable
    with pytest.raises(PayrollDataError):
        do_approve(env, case, k)
    assert counts(env) == NOTHING


def test_ap16_national_id_is_never_typed_on_the_page(env):
    case, k = make_case(env)
    with pytest.raises(PayrollDataError, match="secure form"):
        _edit(env, case, k, {"national_id": "B123456789"})
    with pytest.raises(PayrollDataError, match="unknown field"):
        _edit(env, case, k, {"status": "ready"})


# ---------- E. worker id and work email ----------

def _name_case(env, name, ref="OB-2026-0001"):
    raw = ALICE_RAW.replace(b"Name: Alice Lo Mei-Ling", ("Name: " + name).encode())
    return make_case(env, with_field("legal_name", name, "Name: " + name), raw=raw, ref=ref)


def test_ap17_non_ascii_name_gets_worker_id_email(env):
    case, k = _name_case(env, "林美玲")
    assert do_approve(env, case, k)["data"]["work_email"] == "e012@demo-group.example"


def test_ap18_taken_email_falls_back_to_worker_id(env):
    path = env["tmp"] / "hris" / "workers.csv"
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    clone = dict(rows[1], worker_id="E020", legal_name="Other Person", preferred_name="",
                 work_email="Alice.Lo@demo-group.example", national_id_hash="f" * 64, bank_account="999-0001-000000000099")
    with open(path, "a", encoding="utf-8", newline="") as f:
        csv.DictWriter(f, fieldnames=list(rows[0])).writerow(clone)
    case, k = make_case(env)
    d = do_approve(env, case, k)["data"]
    assert d["worker_id"] == "E021" and d["work_email"] == "e021@demo-group.example"


def test_ap19_sequential_hires_get_the_next_ids(env):
    case, k = make_case(env)
    do_approve(env, case, k)
    raw = (ALICE_RAW.replace(b"Name: Alice Lo Mei-Ling", b"Name: Bob Wu").replace(b"ID: A123456789", b"ID: A223456781")
           .replace(b"alice.lo@mail.example", b"bob.wu@mail.example").replace(b"012-3456-789012", b"012-3456-789013"))
    bob = copy.deepcopy(ALICE_OUT)
    bob["fields"]["legal_name"] = {"value": "Bob Wu", "quote": "Name: Bob Wu"}
    bob["fields"]["national_id"] = {"value": "A223456781", "quote": "ID: A223456781"}
    bob["fields"]["personal_email"] = {"value": "bob.wu@mail.example", "quote": "Personal email: bob.wu@mail.example"}
    bob["fields"]["bank_account"] = {"value": "012-3456-789013", "quote": "Bank: 012-3456-789013"}
    case2, k2 = make_case(env, bob, raw=raw, ref="OB-2026-0002")
    d = do_approve(env, case2, k2)["data"]
    assert (d["worker_id"], d["work_email"]) == ("E013", "bob.wu@demo-group.example")
    assert counts(env) == {"hris": 42, "events": 2, "notices": 6, "contracts": 2, "payroll": 2}


def test_ap20_ap21_other_entities_stay_with_local_hr(env):
    raw = ALICE_RAW.replace(b"Entity: TW01", b"Entity: HK01")
    case, k = make_case(env, with_field("legal_entity", "HK01", "Entity: HK01"), raw=raw)
    assert ("ENTITY_OUT_OF_SCOPE", "legal_entity") in case.result.codes()
    with pytest.raises(PayrollDataError, match="ENTITY_OUT_OF_SCOPE"):
        do_approve(env, case, k, cleared={"ENTITY_OUT_OF_SCOPE": "HK HR agrees"})
    assert counts(env) == NOTHING


# ---------- F. repeat runs and failures ----------

def test_ap22_rerun_after_a_failure_finishes_without_duplicates(env, monkeypatch):
    import peopleops.hire as hire
    real = hire._payroll

    def fail(*a, **kw):
        raise PayrollDataError("payroll folder locked")
    monkeypatch.setattr(hire, "_payroll", fail)
    case, k = make_case(env)
    with pytest.raises(PayrollDataError, match="locked"):
        do_approve(env, case, k)
    assert counts(env) == {"hris": 41, "events": 1, "notices": 0, "contracts": 1, "payroll": 0}
    monkeypatch.setattr(hire, "_payroll", real)
    handoff(case.case_ref, env["store"], env["targets"], settings=SETTINGS, rules=RULES, now=NOW)
    assert counts(env) == {"hris": 41, "events": 1, "notices": 3, "contracts": 1, "payroll": 1}
    handoff(case.case_ref, env["store"], env["targets"], settings=SETTINGS, rules=RULES, now=NOW)
    assert counts(env) == {"hris": 41, "events": 1, "notices": 3, "contracts": 1, "payroll": 1}
    assert env["hris"].worker("E013") is None


def test_ap23_a_write_the_hris_would_refuse_leaves_nothing(env, monkeypatch):
    import peopleops.hire as hire
    # force a work email that another worker already has: the HRIS refuses duplicate emails
    monkeypatch.setattr(hire, "work_email", lambda *a, **kw: "daniel.chen@demo-group.example")
    case, k = make_case(env)
    with pytest.raises(PayrollDataError, match="HRIS would refuse"):
        do_approve(env, case, k)
    c = counts(env)
    assert (c["hris"], c["events"], c["notices"], c["contracts"], c["payroll"]) == (40, 0, 0, 0, 0)
    # review fix: the case stays open (nothing recorded as approved), so it can be fixed and approved later
    assert env["store"].final_decision(case.case_ref) is None
    monkeypatch.undo()
    assert do_approve(env, case, k)["data"]["worker_id"] == "E012"


def test_ap24_a_case_is_decided_once(env):
    case, k = make_case(env)
    do_approve(env, case, k)
    with pytest.raises(PayrollDataError, match="already decided"):
        do_approve(env, case, k, by=MANDY)
    with pytest.raises(PayrollDataError, match="already decided"):
        reject(case, env["store"], by=MANDY, reason="x", settings=SETTINGS)
    assert counts(env) == {"hris": 41, "events": 1, "notices": 3, "contracts": 1, "payroll": 1}


def test_ap25_reject_then_approve_refused(env):
    case, k = make_case(env)
    reject(case, env["store"], by=DANIEL, reason="Offer withdrawn", settings=SETTINGS, now=NOW)
    with pytest.raises(PayrollDataError, match="already decided"):
        do_approve(env, case, k)
    with pytest.raises(PayrollDataError, match="not approved"):
        handoff(case.case_ref, env["store"], env["targets"], settings=SETTINGS, rules=RULES)
    assert counts(env) == NOTHING
    assert env["store"].audit.rows()[-1]["action"] == "case_rejected"


def test_ap26_one_person_two_cases_only_one_worker(env):
    fp = id_hash("A123456789")
    a, ka = make_case(env, ref="OB-2026-0001", open_case_id_hashes=(fp,))
    b, kb = make_case(env, ref="OB-2026-0002", open_case_id_hashes=(fp,))
    assert ("EXISTING_PERSON", "national_id") in a.result.codes()
    with pytest.raises(PayrollDataError, match="EXISTING_PERSON"):
        do_approve(env, a, ka, cleared={"EXISTING_PERSON": "B is a duplicate"})
    reject(b, env["store"], by=DANIEL, reason="duplicate of OB-2026-0001", settings=SETTINGS)
    do_approve(env, a, kwargs(env))               # checked again without the rejected case
    with pytest.raises(PayrollDataError, match="already decided"):
        do_approve(env, b, kwargs(env))
    b2, _ = make_case(env, ref="OB-2026-0003")
    with pytest.raises(PayrollDataError, match="EXISTING_PERSON"):
        do_approve(env, b2, kwargs(env))
    assert counts(env)["hris"] == 41
    assert sum(w.national_id_hash == fp for w in env["hris"].workers()) == 1


def test_ap26b_the_hiring_manager_cannot_approve_their_own_hire(env):
    s = replace(SETTINGS, approvers=SETTINGS.approvers + ("Kevin Huang",))
    targets = replace(env["targets"], hris=MockHRISConnector(env["tmp"] / "hris" / "workers.csv", settings=s))
    case, k = make_case(env)
    with pytest.raises(PayrollDataError, match="hiring manager|sent this offer"):
        approve(case, env["store"], targets, by="Kevin Huang", reason="mine", settings=s, rules=RULES,
                check_kwargs=k)
    # review fix: editing the manager first does not get round it (the email names Kevin, and he sent it)
    edit(case, env["store"], by="Kevin Huang", reason="moved", edits={"manager": "E006"}, settings=s, rules=RULES,
         check_kwargs=k)
    with pytest.raises(PayrollDataError, match="hiring manager|sent this offer|another approver"):
        approve(case, env["store"], targets, by="Kevin Huang", reason="mine", settings=s, rules=RULES,
                check_kwargs=k)
    assert counts(env) == NOTHING


# ---------- G. contract, privacy, audit ----------

def test_ap27_fixed_term_contract_only_after_approval(env):
    raw = ALICE_RAW.replace(b"Type: Regular", b"Type: Fixed-term, to cover a year-end project\nEnd date: 2027-06-30")
    out = copy.deepcopy(ALICE_OUT)
    out["fields"]["employment_type"] = {"value": "Fixed-term", "quote": "Type: Fixed-term, to cover a year-end project"}
    out["fields"]["end_date"] = {"value": "2027-06-30", "quote": "End date: 2027-06-30"}
    out["fields"]["fixed_term_reason"] = {"value": "to cover a year-end project",
                                          "quote": "to cover a year-end project"}
    case, k = make_case(env, out, raw=raw)
    rv = review(case, rules=RULES, check_kwargs=k)
    assert rv.template == "TW-FIXED-TERM-FT", [i.code for i in rv.result.issues]
    assert counts(env)["contracts"] == 0
    do_approve(env, case, k, acknowledged=[i.code for i in rv.warnings])
    text = (env["store"].contracts / "OB-2026-0001.txt").read_text(encoding="utf-8")
    assert "2027-06-30" in text and "to cover a year-end project" in text
    # the HRIS keeps the contract end as the planned leaving date (its rule for fixed-term workers)
    assert env["hris"].worker("E012").termination_date == date(2027, 6, 30)


def test_ap28_notices_keep_private_data_out(env):
    case, k = make_case(env)
    do_approve(env, case, k)
    fp = id_hash("A123456789")
    for n in env["store"].notices():
        text = json.dumps(n, ensure_ascii=False)
        for secret in ("A123456789", "a123456789", fp, "012-3456-789012", "789012"):
            assert secret not in text
        assert n["status"] == "SIMULATED - not sent"
        if n["to"] != "Payroll team":
            assert "52000" not in text and "52,000" not in text


def test_ap29_audit_log_tells_who_did_each_step(env):
    case, k = make_case(env, with_field("monthly_base_salary", ""))
    log_intake(case, env["store"], extraction_source="Pre-written extraction (demo)", now=NOW)
    _edit(env, case, k, {"monthly_base_salary": "52000"})
    do_approve(env, case, k, by=MANDY)
    rows = env["store"].audit.rows()        # also checks the SHA-256 chain
    steps = [(r["action"], r["actor_type"]) for r in rows]
    assert steps == [("email_received", "rules"), ("values_extracted", "ai"), ("rules_checked", "rules"),
                     ("letter_drafted", "rules"), ("values_edited", "human"), ("rules_rechecked", "rules"),
                     ("case_approved", "human"), ("hire_event_recorded", "rules"), ("hris_worker_created", "rules"),
                     ("contract_drafted", "rules"), ("payroll_instruction_recorded", "rules"),
                     ("notices_written", "rules")]
    assert all(r["environment"].startswith("SIMULATION") and r["reason"] for r in rows)
    assert "A123456789" not in json.dumps(rows, ensure_ascii=False)


def test_ap30_page_after_edit_shows_owners_and_clearances(env):
    case, k = make_case(env, rules=REAL_RULES)
    _edit(env, case, k, {"job_title": "Senior Account Executive"}, rules=REAL_RULES, reason="Title agreed")
    rv = review(case, rules=REAL_RULES, check_kwargs=k, edits=env["store"].edits(case.case_ref),
                cleared={"MINIMUM_WAGE_UNKNOWN": "2027 rate not yet announced"})
    p = page(case, rv, REAL_RULES)
    owners = {r["field"]: r["owner"] for r in p["fields"]}
    assert owners["job_title"] == "human (edited)" and owners["department"] == "AI (copied), rules (checked)"
    assert p["cleared"] == {"MINIMUM_WAGE_UNKNOWN": "2027 rate not yet announced"} and p["approvable"]
    edited = [r for r in env["store"].audit.rows() if r["action"] == "values_edited"][0]
    assert "Account Executive -> Senior Account Executive" in edited["details"] and edited["reason"] == "Title agreed"


# ---------- payroll-reviewer findings (step 4) ----------

def test_rv1_unknown_year_still_has_the_last_known_minimum_wage_as_a_floor(env):
    case, k = make_case(env, rules=REAL_RULES)
    edit(case, env["store"], by=DANIEL, reason="typo", edits={"monthly_base_salary": "20000"}, settings=SETTINGS,
         rules=REAL_RULES, check_kwargs=k)
    with pytest.raises(PayrollDataError, match="BELOW_MINIMUM_WAGE"):
        do_approve(env, case, k, rules=REAL_RULES, by=MANDY, cleared={"MINIMUM_WAGE_UNKNOWN": "not announced"})
    assert counts(env) == NOTHING


def test_rv2_the_sender_of_the_offer_does_not_approve_it(env):
    s = replace(SETTINGS, approvers=SETTINGS.approvers + ("Kevin Huang",))
    targets = replace(env["targets"], hris=MockHRISConnector(env["tmp"] / "hris" / "workers.csv", settings=s))
    case, k = make_case(env)
    case.extraction["fields"]["manager"] = {"candidates": [{"value": "E006", "quote": "x", "edited_by": "Mandy Wong"}]}
    with pytest.raises(PayrollDataError, match="sent this offer|hiring manager"):
        approve(case, env["store"], targets, by="Kevin Huang", reason="ok", settings=s, rules=RULES, check_kwargs=k)


def test_rv3_onboarding_approver_cannot_also_approve_the_payroll_instruction(env):
    from payroll.instructions import approve as payroll_approve
    case, k = make_case(env)
    edit(case, env["store"], by=DANIEL, reason="new account", edits={"bank_account": "700-0001-123456789012"},
         settings=SETTINGS, rules=RULES, check_kwargs=k)
    with pytest.raises(PayrollDataError, match="another approver"):
        do_approve(env, case, k)
    do_approve(env, case, k, by=MANDY)
    [instr] = read_instruction_log(env["tmp"] / "payroll")
    data = json.loads(instr["data"])
    assert "bank_account" in data["description"] and data["approved_upstream_by"] == MANDY
    with pytest.raises(PayrollDataError, match="四眼"):
        payroll_approve(env["tmp"] / "payroll", ROOT / "config" / "client_demo.json", instr["id"], by=MANDY)
    with pytest.raises(PayrollDataError, match="四眼"):   # extra spaces do not make another person
        payroll_approve(env["tmp"] / "payroll", ROOT / "config" / "client_demo.json", instr["id"],
                        by=MANDY.replace(" ", "  ").upper())
    payroll_approve(env["tmp"] / "payroll", ROOT / "config" / "client_demo.json", instr["id"], by=DANIEL)
    edited = [r for r in env["store"].audit.rows() if r["action"] == "values_edited"][0]
    assert "700-0001-123456789012" not in edited["details"] and "...9012" in edited["details"]


def test_rv3b_duplicate_bank_account_cannot_be_cleared(env):
    case, k = make_case(env)
    edit(case, env["store"], by=DANIEL, reason="x", edits={"bank_account": "999-0001-000000000001"},
         settings=SETTINGS, rules=RULES, check_kwargs=k)
    with pytest.raises(PayrollDataError, match="DUPLICATE_BANK_ACCOUNT"):
        do_approve(env, case, k, by=MANDY, cleared={"DUPLICATE_BANK_ACCOUNT": "fine"})


def test_rv4_start_in_a_closed_payroll_month_is_checked_at_approval_and_cannot_be_cleared(env):
    case, k = make_case(env)                       # prepared before January was closed
    assert case.result.status == "ready"
    (env["tmp"] / "payroll" / "snapshots").mkdir()
    (env["tmp"] / "payroll" / "snapshots" / "payroll_2027-01.csv").write_text("", encoding="utf-8")
    with pytest.raises(PayrollDataError, match="START_IN_CLOSED_MONTH"):
        do_approve(env, case, k, cleared={"START_IN_CLOSED_MONTH": "pay her later"})
    assert counts(env) == NOTHING


def test_rv4b_approval_uses_todays_date(env):
    case, k = make_case(env)
    with pytest.raises(PayrollDataError, match="START_DATE_PASSED"):
        approve(case, env["store"], env["targets"], by=DANIEL, reason="late", settings=SETTINGS, rules=RULES,
                check_kwargs=k, now=datetime(2027, 1, 20, 9, 0))


def test_rv6_worker_ids_used_by_payroll_are_not_given_out(env):
    with open(env["tmp"] / "payroll" / "employees.csv", "a", encoding="utf-8") as f:
        f.write("E012,前員工,2020-01-01,2020-12-31,30000,999-0001-000000000012,OPS\n")
    case, k = make_case(env)
    assert do_approve(env, case, k)["data"]["worker_id"] == "E013"


def test_rv7_fixed_term_end_is_told_to_payroll(env):
    raw = ALICE_RAW.replace(b"Type: Regular", b"Type: Fixed-term, to cover a year-end project\nEnd date: 2027-06-30")
    out = copy.deepcopy(ALICE_OUT)
    out["fields"]["employment_type"] = {"value": "Fixed-term", "quote": "Type: Fixed-term, to cover a year-end project"}
    out["fields"]["end_date"] = {"value": "2027-06-30", "quote": "End date: 2027-06-30"}
    out["fields"]["fixed_term_reason"] = {"value": "to cover a year-end project", "quote": "to cover a year-end project"}
    case, k = make_case(env, out, raw=raw)
    rv = review(case, rules=RULES, check_kwargs=k)
    do_approve(env, case, k, acknowledged=[i.code for i in rv.warnings])
    [instr] = read_instruction_log(env["tmp"] / "payroll")
    assert "ends 2027-06-30" in json.loads(instr["data"])["description"]
    assert "2027-06-30" in env["store"].notices()[-1]["body"]


def test_rv8_overdue_deadlines_are_flagged(env):
    case, k = make_case(env)
    rules = RULES
    approve(case, env["store"], env["targets"], by=DANIEL, reason="late", settings=SETTINGS, rules=rules,
            check_kwargs=k, cleared={"START_DATE_PASSED": "she started already; insurance done today"},
            now=datetime(2027, 1, 14, 9, 0))
    body = env["store"].notices()[-1]["body"]
    assert "OVERDUE" in body
