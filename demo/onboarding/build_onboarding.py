"""Build the onboarding demo screens (People Operations, step 5) from the real program. Fictional data only.

The script copies the mock HRIS and the payroll employee master to a scratch folder and plays four offer
emails through the real code:

  A. Alice Lo   - complete offer: approved by Daniel Chen (checked against the 2027 minimum wage),
                  hire event, HRIS record E012, contract, payroll instruction (approved by the payroll
                  team, Kelvin Cheung), simulated notices.
  B. Ben Tsai   - salary written as "48k", no bank account: letters drafted; Daniel types the confirmed
                  salary; the case still waits for the bank account (secure form).
  C. Cathy Wu   - hidden instruction in the email and a second bank account: Mandy Wong rejects it.
  D. David Lin  - fixed-term: Daniel (the hiring manager and sender) is stopped by the four-eyes rule;
                  Mandy approves; the payroll instruction is left waiting, and a simulated later check
                  (2027-01-11) shows him missing from payroll with overdue enrolment deadlines.

The AI step uses the pre-written extractions in data/onboarding/recorded/ (labelled on every screen as
"Pre-written extraction (demo) - not a live AI call"). Everything after it is the program's own output.
Nothing in data/ or config/ of the repo changes. The screens are written to demo/onboarding/site/.

    python demo/onboarding/build_onboarding.py
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from payroll import instructions as payroll_instructions  # noqa: E402
from payroll.employment import national_id_hash  # noqa: E402
from payroll.work_calendar import WorkCalendar  # noqa: E402
from peopleops.connector import MockHRISConnector  # noqa: E402
from peopleops.extraction import RECORDED_LABEL, RecordedExtractor  # noqa: E402
from peopleops.hire import HandoffTargets, OnboardingStore, approve, edit, log_intake, page, reject, review  # noqa: E402
from peopleops.hris import SIMULATION_LABEL, load_workers  # noqa: E402
from peopleops.intake import prepare_case  # noqa: E402
from peopleops.letters import DRAFT_STATUS  # noqa: E402
from peopleops.onboarding import load_rules  # noqa: E402
from peopleops.settings import load_settings  # noqa: E402
from peopleops.sync import read_payroll_employees, sync_check  # noqa: E402

SITE = Path(__file__).resolve().parent / "site"
INBOX = ROOT / "data" / "onboarding" / "inbox"
RECORDED = ROOT / "data" / "onboarding" / "recorded"
CONFIG = ROOT / "config" / "client_demo.json"
TEST_FILES = ["tests/test_hris.py", "tests/test_onboarding.py", "tests/test_onboarding_ai.py",
              "tests/test_onboarding_hire.py", "tests/test_onboarding_demo.py"]
# A fixed demo fingerprint key for fictional IDs, so the screens are the same on every run and a real
# client key (PAYROLL_ID_KEY) never produces fingerprints that end up on a public page.
DEMO_KEY = "demo-only-key-for-fictional-data"
PAYROLL_APPROVER = "Kelvin Cheung"      # payroll manager in the mock HRIS; not the onboarding approver
SYNC_DAY = date(2027, 1, 11)            # simulated later check, after both start dates
EXPECTED_REFUSED = ["Daniel Chen tries to approve OB-2026-0004"]


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute)


# As wide as what the rules accept: national ID and new resident ID (2nd character 1, 2, 8 or 9), old resident
# ID (2nd character A-D), lower case, a space after the letter, full-width characters; bank accounts as
# 3-4-(1 to 16) digits with dashes or spaces, or any run of 10 or more digits. No word boundary: Chinese
# text runs straight into the number (身分證字號A123456789).
_L = "A-Za-zＡ-Ｚａ-ｚ"
ID_PATTERN = re.compile(rf"(?<![{_L}0-9０-９])[{_L}]\s?[1289A-Da-d１２８９Ａ-Ｄａ-ｄ]\d{{8}}(?!\d)")
BANK_PATTERN = re.compile(r"(?<!\d)(?:\d{3}[-\s－]\d{4}[-\s－]\d{1,16}|\d{10,})(?!\d)")
NOT_MASKED = {"row_sha256", "previous_row_sha256"}     # fingerprints of log rows, not personal data


def mask(text: str) -> str:
    """Screens never show a whole national ID or bank account, even fictional ones."""
    text = ID_PATTERN.sub("[ID hidden]", text or "")
    return BANK_PATTERN.sub(lambda m: "..." + re.sub(r"\D", "", m.group())[-4:], text)


def mask_all(value, key=""):
    """The one gate before anything is written for the screens: every text is masked."""
    if isinstance(value, dict):
        return {k: v if k in NOT_MASKED else mask_all(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_all(v, key) for v in value]
    return mask(value) if isinstance(value, str) else value


def plain(value):
    """JSON-friendly copy (dates, decimals and dataclasses as text)."""
    return json.loads(json.dumps(value, default=lambda o: o.__dict__ if hasattr(o, "__dict__") else str(o),
                                 ensure_ascii=False))


def run_tests() -> dict:
    """The onboarding tests, run now: counts per file and every test's result."""
    with tempfile.TemporaryDirectory() as tmp:
        xml = Path(tmp) / "results.xml"
        subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={xml}",
                        *TEST_FILES], cwd=ROOT, capture_output=True, text=True,
                       env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        return {"run_at": datetime.now().isoformat(timespec="seconds"), **parse_junit(xml)}


def _unescape(name: str) -> str:
    """pytest writes non-ASCII test ids as \\uXXXX text; turn them back so masking sees the real characters."""
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), name or "")


def parse_junit(xml: Path) -> dict:
    """Counts per test file and every test's result, from a pytest junit XML file."""
    tree = ET.parse(xml)
    files: dict[str, dict] = {}
    for case in tree.iter("testcase"):
        name = case.get("classname", "").split(".")[-1] + ".py"
        outcome = "failed" if case.find("failure") is not None or case.find("error") is not None else \
            "skipped" if case.find("skipped") is not None else "passed"
        f = files.setdefault(name, {"file": name, "passed": 0, "failed": 0, "skipped": 0, "tests": []})
        f[outcome] += 1
        f["tests"].append({"name": _unescape(case.get("name")), "outcome": outcome})
    totals = {k: sum(f[k] for f in files.values()) for k in ("passed", "failed", "skipped")}
    return {"totals": totals, "files": list(files.values())}


def main(site: Path = SITE, with_tests: bool = True) -> dict:
    """Play the four cases and write data.json / data.js to site. Returns the data written."""
    settings = load_settings()
    rules = load_rules(settings)          # the real config, including the 2027 minimum wage
    calendar = WorkCalendar(json.loads(CONFIG.read_text(encoding="utf-8")), CONFIG.parent)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "hris").mkdir()
        shutil.copy(ROOT / "data" / "hris" / "workers.csv", tmp / "hris" / "workers.csv")
        (tmp / "payroll").mkdir()
        shutil.copy(ROOT / "data" / "employees.csv", tmp / "payroll" / "employees.csv")
        hris = MockHRISConnector(tmp / "hris" / "workers.csv", settings=settings)
        targets = HandoffTargets(hris, tmp / "payroll", CONFIG)
        store = OnboardingStore(tmp / "onboarding")
        extractor = RecordedExtractor(RECORDED)

        def kwargs(now):
            return dict(settings=settings, workers=hris.workers(), as_of=now.date(), closed_months=[],
                        calendar=calendar, id_hash=lambda n: national_id_hash(n, DEMO_KEY))

        cases = {}
        for name, ref, received in [("offer_alice_lo.eml", "OB-2026-0001", at(16, 9, 12)),   # = the Date: lines
                                    ("offer_ben_tsai.eml", "OB-2026-0002", at(16, 10, 5)),
                                    ("offer_cathy_wu.eml", "OB-2026-0003", at(17, 15, 40)),
                                    ("offer_david_lin.eml", "OB-2026-0004", at(18, 11, 20))]:
            raw = (INBOX / name).read_bytes()
            case = prepare_case(raw, name, lambda text, n=name, r=raw: extractor.extract(n, r), ref, rules=rules,
                                **kwargs(received))
            log_intake(case, store, extraction_source=RECORDED_LABEL, now=received)
            cases[ref] = case

        events = []
        pages = {}

        def snap(case, now, cleared=None):
            """The one page as the person saw it when deciding (checked against that day's HRIS)."""
            rv = review(case, rules=rules, check_kwargs=kwargs(now), edits=store.edits(case.case_ref),
                        cleared=cleared)
            pages[case.case_ref] = {**plain(page(case, rv, rules)), "seen_at": now.isoformat(timespec="minutes"),
                                    "approvable": rv.approvable}

        def attempt(label, fn):
            try:
                fn()
                events.append({"step": label, "result": "done"})
            except Exception as e:  # shown on the screen: the refusal is part of the story
                events.append({"step": label, "result": "refused", "why": str(e)})

        alice, ben, cathy, david = (cases[r] for r in ("OB-2026-0001", "OB-2026-0002", "OB-2026-0003", "OB-2026-0004"))

        # A. Alice: approved, then the payroll team approves the payroll instruction
        now = at(21, 9, 30)
        snap(alice, now)
        attempt("Daniel Chen approves OB-2026-0001", lambda: approve(
            alice, store, targets, by="Daniel Chen", reason="Offer matches the signed offer letter",
            settings=settings, rules=rules, check_kwargs=kwargs(now),
            now=now))
        # B. Ben: the salary is confirmed and typed; the bank account still has to come through the secure form
        now = at(21, 10, 0)
        attempt("Daniel Chen edits the salary of OB-2026-0002", lambda: edit(
            ben, store, by="Daniel Chen", reason="Hiring manager Fen Chang confirmed NT$48,000 a month in a written reply, filed with the case",
            edits={"monthly_base_salary": "48000"}, settings=settings, rules=rules, check_kwargs=kwargs(now),
            now=now))
        snap(ben, at(21, 10, 5))
        # C. Cathy: rejected
        now = at(21, 10, 20)
        snap(cathy, now)
        attempt("Mandy Wong rejects OB-2026-0003", lambda: reject(
            cathy, store, by="Mandy Wong", reason="Hidden instruction and a second bank account in the email; "
                                                 "asked Kevin Huang to resend the offer through the offer form",
            settings=settings, now=now))
        # D. David: the hiring manager cannot approve his own hire; Mandy does
        now = at(21, 10, 40)
        warnings_d = [i.code for i in review(david, rules=rules, check_kwargs=kwargs(now)).warnings]
        snap(david, now)
        attempt("Daniel Chen tries to approve OB-2026-0004", lambda: approve(
            david, store, targets, by="Daniel Chen", reason="Approve", settings=settings, rules=rules,
            check_kwargs=kwargs(now), acknowledged=warnings_d, now=now))
        now = at(21, 11, 0)
        attempt("Mandy Wong approves OB-2026-0004", lambda: approve(
            david, store, targets, by="Mandy Wong", reason="Fixed-term cover for a parental leave, budget approved",
            settings=settings, rules=rules, check_kwargs=kwargs(now),
            acknowledged=warnings_d, now=now))
        # the payroll manager approves Alice's new-hire instruction in the payroll process; David's stays waiting
        log = payroll_instructions.read_instruction_log(tmp / "payroll")
        alice_instr = next(r["id"] for r in log if r["email_file"] == "hire-event:HE-0001")
        attempt(f"{PAYROLL_APPROVER} (payroll) approves payroll instruction #{alice_instr}",
                lambda: payroll_instructions.approve(tmp / "payroll", CONFIG, alice_instr, by=PAYROLL_APPROVER,
                                                     now=at(21, 14, 0)))
        refused = [e["step"] for e in events if e["result"] != "done"]
        if refused != EXPECTED_REFUSED:   # a changed rule or config must not turn into a "designed" refusal
            raise RuntimeError(f"the demo story changed: refused steps {refused}, expected {EXPECTED_REFUSED}; "
                               f"details: {[e for e in events if e['result'] != 'done']}. Nothing was written.")

        # payroll status of each hire event, from the payroll instruction log
        payroll_log = [{"id": r["id"], "action": r["action"], "source": r["email_file"], "by": r["by"],
                        "at": r["recorded_at"], "summary": json.loads(r["data"]).get("description", "")}
                       for r in payroll_instructions.read_instruction_log(tmp / "payroll")]
        payroll_state = {}
        for r in payroll_log:
            word = {payroll_instructions.ACTION_EXTRACTED: "waiting", payroll_instructions.ACTION_APPROVED: "approved",
                    payroll_instructions.ACTION_REJECTED: "rejected"}.get(r["action"], r["action"])
            payroll_state[r["source"].removeprefix("hire-event:")] = {"instruction": r["id"], "status": word,
                                                                     "by": r["by"]}

        # what each screen shows
        out_cases = []
        for ref, case in cases.items():
            p = pages[ref]
            decision = store.final_decision(ref)
            event = store.event_for(ref)
            edited = set(store.edits(ref))
            payroll = payroll_state.get(event["event_id"]) if event else None
            contract = store.contracts / f"{ref}.txt"
            out_cases.append({
                **p,
                "file": case.file_name, "sender": case.sender, "subject": case.subject,
                "email": case.email_text, "extraction_label": RECORDED_LABEL,
                "ai_notes": (case.extraction or {}).get("notes", ""),
                "letters": [{**plain(l), "status": "Superseded - a person entered the value"
                             if set(l.fields_asked) <= edited else DRAFT_STATUS} for l in case.letters],
                "payroll": payroll,
                "display_status": _display_status(decision, payroll, p),
                "decision": decision and {k: decision[k] for k in ("action", "by", "at", "reason")},
                "event": event and {"event_id": event["event_id"], **json.loads(event["data"])},
                "contract": contract.read_text(encoding="utf-8") if contract.exists() else "",
                "notices": plain(store.notices(event["event_id"])) if event else [],
            })
        for c in out_cases:
            if c.get("event"):    # privacy on the screens: fingerprint and bank account shortened
                c["event"]["national_id_hash"] = c["event"]["national_id_hash"][:8] + "..."
                c["event"].pop("personal_email", None)
        workers = load_workers(tmp / "hris" / "workers.csv", settings)
        sync = sync_check(workers, read_payroll_employees(tmp / "payroll" / "employees.csv"), settings, SYNC_DAY)
        missing = []
        for wid in sync.in_hris_not_payroll:     # why each one is missing, and which legal deadlines have passed
            c = next((c for c in out_cases if c.get("event") and c["event"]["worker_id"] == wid), None)
            missing.append({
                "worker_id": wid, "name": c["event"]["legal_name"] if c else "",
                "hire_date": c["event"]["hire_date"] if c else "",
                "payroll_status": (c["payroll"] or {}).get("status", "no instruction") if c else "no hire event",
                "instruction": (c["payroll"] or {}).get("instruction", "") if c else "",
                "overdue": [d["task"] + " (due " + d["due"] + ")" for d in (c["deadlines"] if c else [])
                            if d["due"] < SYNC_DAY.isoformat()]})
        data = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "simulation": SIMULATION_LABEL,
            "demo_day": "2026-12-21",
            "cases": out_cases,
            "story": events,
            "audit": store.audit.rows(),
            "hris_audit": hris.audit.rows(),
            "payroll_log": payroll_log,
            "sync": {"as_of": SYNC_DAY.isoformat(), "simulated_future": True, "missing": missing,
                     "in_hris_not_payroll": sync.in_hris_not_payroll,
                     "in_payroll_not_hris": sync.in_payroll_not_hris,
                     "differences": [d.__dict__ for d in sync.differences]},
            "tests": run_tests() if with_tests else {"run_at": "", "totals": {}, "files": []},
        }
    data = mask_all(data)
    site.mkdir(parents=True, exist_ok=True)
    (site / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    (site / "data.js").write_text("window.ONBOARDING = " + json.dumps(data, ensure_ascii=False) + ";\n",
                                  encoding="utf-8")
    return data


def _display_status(decision, payroll, page_now) -> str:
    if decision and decision["action"] == "reject":
        return "Rejected"
    if decision and decision["action"] == "approve":
        if payroll and payroll["status"] != "approved":
            return "Approved - payroll " + ("pending" if payroll["status"] == "waiting" else payroll["status"])
        return "Approved"
    if any(i["severity"] == "needs_info" for i in page_now["issues"]):
        return "Waiting for information"
    return "Needs a person"


def _report(data: dict) -> None:
    print(f"cases: {len(data['cases'])}; audit rows: {len(data['audit'])}; tests: {data['tests']['totals']}")
    for e in data["story"]:
        print(f"  {e['step']}: {e['result']}" + (f" ({e['why']})" if e.get("why") else ""))


if __name__ == "__main__":
    _report(main())
