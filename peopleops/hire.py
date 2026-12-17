"""Onboarding step 4: one-page approval, then the hire event and everything that follows from it.

Owners:
- Human: looks at one page and approves (optionally after editing values or clearing a human-review
  issue with a written reason) or rejects. Only a listed approver; never an AI.
- Rules (code): re-check everything after edits, number the worker, fill the contract template,
  write the HRIS, hand the hire to payroll, write the task notices.
- AI: nothing in this step.

After approval ONE hire event is recorded; the HRIS record, the payroll "new hire" instruction, the
contract and the notices are all made from that event, so every system uses the same data. Each step
checks whether it was already done, so running the handoff again finishes what is missing and never
makes anything twice.

Payroll: the approval here does not write payroll files. It records a pending "new hire" instruction
in the payroll instruction log; the payroll team approves it in the existing payroll process
(python -m payroll.instructions approve), which keeps payroll's own checks and its four-eyes rule.

Notices are SIMULATED: written to a file, never sent.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from payroll.chain_log import append_chain, read_chain
from payroll.common import PayrollDataError
from peopleops.connector import AuditLog, MockHRISConnector, check_human
from peopleops.contracts import render_contract
from peopleops.hris import SIMULATION_LABEL
from peopleops.intake import Case
from peopleops.onboarding import (FIELDS, HUMAN_REVIEW, NEEDS_INFO, READY, WARNING, CheckResult, Issue,
                                  OnboardingRules, check_offer, choose_template, statutory_deadlines)
from peopleops.settings import Settings

NOTICE_LABEL = "SIMULATED - not sent"
DECISION_FIELDS = ["case_ref", "at", "action", "by", "reason", "data", "previous_row_sha256", "row_sha256"]
EVENT_FIELDS = ["event_id", "case_ref", "at", "worker_id", "data", "previous_row_sha256", "row_sha256"]
NOTICE_FIELDS = ["event_id", "at", "to", "subject", "body", "due", "status", "previous_row_sha256", "row_sha256"]
APPROVE, REJECT, EDIT = "approve", "reject", "edit"


# ---------- where step 4 keeps its records ----------

class OnboardingStore:
    """Files of the onboarding module: decisions, hire events, notices, contracts and the case audit log
    (all append-only and SHA-256 chained, except the contract drafts)."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.audit = AuditLog(self.folder / "audit_log.csv")
        self.decisions_path = self.folder / "decisions.csv"
        self.events_path = self.folder / "hire_events.csv"
        self.notices_path = self.folder / "notices.csv"
        self.contracts = self.folder / "contracts"

    @contextmanager
    def locked(self):
        """One decision or hand-off at a time (two approvals together could both pass the checks)."""
        self.folder.mkdir(parents=True, exist_ok=True)
        lock = self.folder / ".lock"
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise PayrollDataError(f"Another onboarding decision is running ({lock}); try again")
        os.close(fd)
        try:
            yield
        finally:
            lock.unlink(missing_ok=True)

    def decisions(self, case_ref: str | None = None) -> list[dict]:
        rows = read_chain(self.decisions_path, DECISION_FIELDS)
        return [r for r in rows if case_ref is None or r["case_ref"] == case_ref]

    def final_decision(self, case_ref: str) -> dict | None:
        return next((r for r in self.decisions(case_ref) if r["action"] in (APPROVE, REJECT)), None)

    def edits(self, case_ref: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for r in self.decisions(case_ref):
            if r["action"] == EDIT:
                out.update(json.loads(r["data"])["edits"])
        return out

    def events(self) -> list[dict]:
        return read_chain(self.events_path, EVENT_FIELDS)

    def event_for(self, case_ref: str) -> dict | None:
        return next((e for e in self.events() if e["case_ref"] == case_ref), None)

    def notices(self, event_id: str | None = None) -> list[dict]:
        rows = read_chain(self.notices_path, NOTICE_FIELDS)
        return [r for r in rows if event_id is None or r["event_id"] == event_id]


@dataclass
class HandoffTargets:
    """The systems a hire is handed to (a copy of the demo data in the demo and tests)."""
    hris: MockHRISConnector
    payroll_data_dir: Path
    payroll_config: Path


@dataclass
class Review:
    """What the approval page shows: the re-checked result and what still stops approval."""
    result: CheckResult
    blockers: list[str]
    warnings: list[Issue]
    cleared: dict[str, str]
    template: str
    edits: dict[str, str] = field(default_factory=dict)

    @property
    def approvable(self) -> bool:
        return not self.blockers


# ---------- the approval page ----------

def apply_edits(extraction: dict | None, edits: dict[str, str], by: str) -> dict:
    """The extraction with the approver's typed values in place of the AI's (marked edited_by)."""
    out = json.loads(json.dumps(extraction or {"fields": {}, "notes": ""}))
    out.setdefault("fields", {})
    for name, value in (edits or {}).items():
        if name not in FIELDS:
            raise PayrollDataError(f"unknown field {name}")
        out["fields"][name] = {"candidates": [{"value": str(value).strip(), "quote": "", "edited_by": by}]}
    return out


def review(case: Case, *, rules: OnboardingRules, check_kwargs: dict, edits: dict[str, str] | None = None,
           cleared: dict[str, str] | None = None, edited_by: str = "") -> Review:
    """Check the case again (with any edits) and list what still stops approval. Nothing is written."""
    edits = dict(edits or {})
    cleared = {k: (v or "").strip() for k, v in (cleared or {}).items()}
    never = set((rules.handoff or {}).get("never_clear", []))
    blockers: list[str] = []
    if case.extraction is None:
        result = case.result
    else:
        extraction = apply_edits(case.extraction, edits, edited_by or "approver") if edits else case.extraction
        result = check_offer(case.email_text, extraction, rules=rules, **check_kwargs)
    for i in result.issues:
        label = f"{i.code}" + (f" ({i.field})" if i.field else "")
        if i.severity == NEEDS_INFO:
            blockers.append(f"{label}: missing or unclear information; edit the value or ask for it")
        elif i.severity == HUMAN_REVIEW:
            if i.code in never:
                blockers.append(f"{label}: cannot be cleared on this page")
            elif not cleared.get(i.code):
                blockers.append(f"{label}: needs a person's decision; clear it with a written reason")
    for code in cleared:
        if code in never:
            blockers.append(f"{code}: cannot be cleared on this page")
        elif not cleared[code]:
            blockers.append(f"{code}: a reason is required to clear it")
    template = result.template
    if not blockers and not template:
        template = choose_template(result.values, rules)
        if not template:
            blockers.append("NO_TEMPLATE: no approved contract template fits this offer")
    warnings = [i for i in result.issues if i.severity == WARNING]
    return Review(result, blockers, warnings, cleared, template, edits)


def page(case: Case, rv: Review, rules: OnboardingRules) -> dict:
    """Everything on the one approval page, with who supplied each value (AI, rules or human)."""
    fields_in = (case.extraction or {}).get("fields", {}) if case.extraction else {}
    rows = []
    for name in FIELDS:
        item = fields_in.get(name) or {}
        cands = item.get("candidates", [item] if item else [])
        if name in rv.edits:
            rows.append({"field": name, "value": rv.edits[name], "quote": "", "owner": "human (edited)"})
        elif name == "national_id" and cands:
            # never shown in full: only that it was given (the system keeps a fingerprint, not the ID)
            rows.append({"field": name, "value": "provided (masked)", "quote": "", "owner": "AI (copied), rules (checked)"})
        elif cands:
            for c in cands:
                rows.append({"field": name, "value": c.get("value", ""), "quote": c.get("quote", ""),
                             "owner": "AI (copied), rules (checked)"})
        else:
            rows.append({"field": name, "value": "", "quote": "", "owner": "-"})
    hire = rv.result.values.get("hire_date")
    return {"case_ref": case.case_ref, "status": rv.result.status, "approvable": rv.approvable,
            "cleared": rv.cleared, "warnings": [i.code for i in rv.warnings],
            "fields": rows, "issues": [i.__dict__ for i in rv.result.issues], "blockers": rv.blockers,
            "deadlines": [d.__dict__ for d in (statutory_deadlines(hire, rules) if hire else [])],
            "template": rv.template, "letters": [l.__dict__ for l in case.letters]}


# ---------- decisions ----------

def _record(store: OnboardingStore, case_ref: str, action: str, by: str, reason: str, data: dict,
            now: datetime | None) -> None:
    rows = store.decisions()
    append_chain(store.decisions_path, DECISION_FIELDS, rows, {
        "case_ref": case_ref, "at": (now or datetime.now()).isoformat(timespec="seconds"), "action": action,
        "by": by, "reason": reason, "data": json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)})


def _person(by: str, reason: str, settings: Settings, store: OnboardingStore, case_ref: str, action: str,
            now: datetime | None) -> tuple[str, str]:
    try:
        approver = check_human(by, settings.approvers)
        if not (reason or "").strip():
            raise PayrollDataError("A reason is required for every decision")
    except PayrollDataError as e:
        store.audit.add(f"{action}_refused", " ".join((by or "").split()) or "(blank)", "rules", case_ref,
                        "not allowed", str(e), now)
        raise
    return approver, reason.strip()


def _not_own_hire(approver: str, values: dict, workers: list) -> None:
    """The hiring manager does not approve their own new hire (four-eyes)."""
    mid = values.get("manager_id")
    manager = next((w for w in workers if w.worker_id == mid), None) if mid else None
    if manager and approver.casefold() in {(manager.legal_name or "").casefold(), (manager.preferred_name or "").casefold()}:
        raise PayrollDataError(f"{approver} is the hiring manager of this case; another approver must decide")


def _open(store: OnboardingStore, case_ref: str) -> None:
    done = store.final_decision(case_ref)
    if done:
        raise PayrollDataError(f"Case {case_ref} was already decided ({done['action']} by {done['by']} at {done['at']})")


def edit(case: Case, store: OnboardingStore, *, by: str, reason: str, edits: dict[str, str], settings: Settings,
         rules: OnboardingRules, check_kwargs: dict, now: datetime | None = None) -> Review:
    """Save the approver's corrected values (logged) and show the case checked again."""
    with store.locked():
        return _edit(case, store, by=by, reason=reason, edits=edits, settings=settings, rules=rules,
                     check_kwargs=check_kwargs, now=now)


def _edit(case, store, *, by, reason, edits, settings, rules, check_kwargs, now) -> Review:
    approver, reason = _person(by, reason, settings, store, case.case_ref, "edit", now)
    _open(store, case.case_ref)
    if not edits:
        raise PayrollDataError("Nothing to edit")
    if "national_id" in edits:   # the ID itself is never kept, not even in the decision log
        raise PayrollDataError("The national ID is not typed here: ask the new hire to send it through the secure form")
    apply_edits(case.extraction, edits, approver)          # unknown fields stop here
    before = {}
    for name in edits:
        item = ((case.extraction or {}).get("fields") or {}).get(name) or {}
        before[name] = " / ".join(c.get("value", "") for c in item.get("candidates", [item] if item else [])) or "(blank)"
    before.update({k: f"{v} (earlier edit)" for k, v in store.edits(case.case_ref).items() if k in edits})
    _record(store, case.case_ref, EDIT, approver, reason, {"edits": edits}, now)
    def shown(name, text):       # bank accounts appear in the log only as their last 4 digits
        return f"...{str(text)[-4:]}" if name == "bank_account" and text != "(blank)" else text
    store.audit.add("values_edited", approver, "human", case.case_ref, reason,
                    "; ".join(f"{k}: {shown(k, before[k])} -> {shown(k, v)}" for k, v in sorted(edits.items())), now)
    rv = review(case, rules=rules, check_kwargs=check_kwargs, edits=store.edits(case.case_ref), edited_by=approver)
    store.audit.add("rules_rechecked", "system", "rules", case.case_ref, "after the approver's edit",
                    f"status {rv.result.status}; " + (", ".join(sorted({i.code for i in rv.result.issues})) or "no issues"),
                    now)
    return rv


def reject(case: Case, store: OnboardingStore, *, by: str, reason: str, settings: Settings,
           now: datetime | None = None) -> None:
    with store.locked():
        _reject(case, store, by=by, reason=reason, settings=settings, now=now)


def _reject(case, store, *, by, reason, settings, now) -> None:
    approver, reason = _person(by, reason, settings, store, case.case_ref, "reject", now)
    _open(store, case.case_ref)
    _record(store, case.case_ref, REJECT, approver, reason, {}, now)
    store.audit.add("case_rejected", approver, "human", case.case_ref, reason, "nothing written", now)


def approve(case: Case, store: OnboardingStore, targets: HandoffTargets, *, by: str, reason: str,
            settings: Settings, rules: OnboardingRules, check_kwargs: dict, cleared: dict[str, str] | None = None,
            acknowledged: tuple[str, ...] | list[str] = (), now: datetime | None = None) -> dict:
    """A person approves the case as shown; then the handoff runs. Returns the hire event.
    cleared: human-review issue code -> the approver's reason; acknowledged: every warning code read."""
    with store.locked():
        _approve(case, store, targets, by=by, reason=reason, settings=settings, rules=rules,
                 check_kwargs=check_kwargs, cleared=cleared, acknowledged=acknowledged, now=now)
        return handoff(case.case_ref, store, targets, settings=settings, rules=rules, now=now, _lock=False)


def _current_kwargs(check_kwargs: dict, targets: HandoffTargets, now: datetime | None) -> dict:
    """At approval the case is checked against today's HRIS, today's date and payroll's closed months."""
    from payroll.adjustments import closed_periods
    return {**check_kwargs, "workers": targets.hris.workers(), "as_of": (now or datetime.now()).date(),
            "closed_months": closed_periods(Path(targets.payroll_data_dir) / "snapshots")}


def _four_eyes(approver: str, case: Case, rv: "Review", store: OnboardingStore, workers: list,
               rules: OnboardingRules) -> None:
    """The approver is not the hiring manager (as the email says or as edited), not the person who
    sent the offer, and not the person who typed a sensitive value (salary, bank account, name ...)."""
    _not_own_hire(approver, rv.result.values, workers)
    manager_ids = {rv.result.values.get("manager_id")} | set(_email_manager_ids(case, workers))
    for mid in manager_ids - {None, ""}:
        _not_own_hire(approver, {"manager_id": mid}, workers)
    sender = next((w for w in workers if w.work_email.lower() == (case.sender or "").lower()), None)
    if sender and approver.casefold() in {sender.legal_name.casefold(), (sender.preferred_name or "").casefold()}:
        raise PayrollDataError(f"{approver} sent this offer; another approver must decide")
    sensitive = set((rules.handoff or {}).get("sensitive_edits", []))
    for r in store.decisions(case.case_ref):
        if r["action"] == EDIT and r["by"] == approver and sensitive & set(json.loads(r["data"])["edits"]):
            raise PayrollDataError(f"{approver} edited {', '.join(sorted(sensitive & set(json.loads(r['data'])['edits'])))}"
                                   "; another approver must approve")


def _email_manager_ids(case: Case, workers: list) -> list[str]:
    """The manager the email itself names (whatever was edited later)."""
    item = ((case.extraction or {}).get("fields") or {}).get("manager") or {}
    values = [str(c.get("value", "")).strip().lower() for c in item.get("candidates", [item] if item else [])]
    return [w.worker_id for w in workers for v in values if v and v in {w.work_email.lower(), w.worker_id.lower(),
                                                                       w.legal_name.lower(),
                                                                       (w.preferred_name or "").lower()}]


def _approve(case, store, targets, *, by, reason, settings, rules, check_kwargs, cleared, acknowledged, now) -> None:
    approver, reason = _person(by, reason, settings, store, case.case_ref, "approve", now)
    _open(store, case.case_ref)
    try:
        check_human(approver, targets.hris.settings.approvers)     # the HRIS must accept the same person
    except PayrollDataError as e:
        store.audit.add("approve_refused", approver, "rules", case.case_ref, "not an HRIS approver", str(e), now)
        raise
    kw = _current_kwargs(check_kwargs, targets, now)
    workers = kw["workers"]
    rv = review(case, rules=rules, check_kwargs=kw, edits=store.edits(case.case_ref), cleared=cleared,
                edited_by=approver)
    try:
        _four_eyes(approver, case, rv, store, workers, rules)
    except PayrollDataError as e:
        store.audit.add("approve_refused", approver, "rules", case.case_ref, "four-eyes", str(e), now)
        raise
    if rv.blockers:
        store.audit.add("approval_refused", approver, "rules", case.case_ref, "rules found open issues",
                        "; ".join(rv.blockers), now)
        raise PayrollDataError("Cannot approve:\n" + "\n".join(f"  {b}" for b in rv.blockers))
    unread = sorted({i.code for i in rv.warnings} - set(acknowledged or ()))
    if unread:
        raise PayrollDataError("Please confirm you have read the warnings: " + ", ".join(unread))
    values = {k: v for k, v in rv.result.values.items() if not k.startswith("_")}
    decision = {"values": values, "template": rv.template, "cleared": rv.cleared,
                "warnings": [i.code for i in rv.warnings], "edits": sorted(rv.edits)}
    # the HRIS rules run before anything is recorded, so a write it would refuse leaves the case open
    _event_values(case.case_ref, decision, approver, "", store, targets, settings, rules)
    _record(store, case.case_ref, APPROVE, approver, reason, decision, now)
    store.audit.add("case_approved", approver, "human", case.case_ref, reason,
                    "cleared: " + (", ".join(f"{k} ({v})" for k, v in rv.cleared.items()) or "none")
                    + "; warnings read: " + (", ".join(i.code for i in rv.warnings) or "none"), now)


# ---------- the hire event and what follows from it ----------

def next_worker_id(entity: str, workers: list, taken: set[str], rules: OnboardingRules) -> str:
    fmt = ((rules.handoff or {}).get("worker_id_format") or {}).get(entity)
    if not fmt:
        raise PayrollDataError(f"no worker id format for {entity} (config/peopleops.json onboarding.handoff)")
    prefix = fmt.split("{")[0]
    used = {w.worker_id for w in workers} | taken
    numbers = [int(i[len(prefix):]) for i in used if i.startswith(prefix) and i[len(prefix):].isdigit()]
    return fmt.format(max(numbers, default=0) + 1)


def work_email(legal_name: str, worker_id: str, workers: list, taken: set[str], rules: OnboardingRules) -> str:
    """first.last@domain from an ASCII name (hyphens dropped); else, or if taken, worker id@domain."""
    domain = (rules.handoff or {}).get("work_email_domain")
    if not domain:
        raise PayrollDataError("no work_email_domain (config/peopleops.json onboarding.handoff)")
    used = {(w.work_email or "").lower() for w in workers} | {(w.personal_email or "").lower() for w in workers} | taken
    words = legal_name.split()
    if words and all(re.fullmatch(r"[A-Za-z]+(-[A-Za-z]+)*", w) for w in words):
        local = ".".join(w.replace("-", "").lower() for w in words[:2])
        candidate = f"{local}@{domain}"
        if candidate not in used:
            return candidate
    candidate = f"{worker_id.lower()}@{domain}"
    if candidate in used:
        raise PayrollDataError(f"work email {candidate} is already used; IT has to choose one")
    return candidate


def _event_data(event: dict) -> dict:
    return json.loads(event["data"])


def handoff(case_ref: str, store: OnboardingStore, targets: HandoffTargets, *, settings: Settings,
            rules: OnboardingRules, now: datetime | None = None, _lock: bool = True) -> dict:
    """Make (or finish) everything that follows an approval. Safe to run again."""
    if _lock:
        with store.locked():
            return handoff(case_ref, store, targets, settings=settings, rules=rules, now=now, _lock=False)
    decision = store.final_decision(case_ref)
    if decision is None or decision["action"] != APPROVE:
        raise PayrollDataError(f"Case {case_ref} is not approved")
    event = store.event_for(case_ref) or _new_event(case_ref, decision, store, targets, settings, rules, now)
    data = _event_data(event)
    _hris(event, data, decision, store, targets, settings, now)
    _contract(event, data, store, targets, settings, rules, now)
    if data["legal_entity"] == settings.payroll_entity:
        data["payroll_instruction_id"] = _payroll(event, data, store, targets, now)
    _notices(event, data, store, targets, rules, now)
    return {**event, "data": data}


def _payroll_ids(targets: HandoffTargets) -> set[str]:
    """Employee ids the payroll already uses (master and employment periods): never given out again."""
    from payroll.instructions import _csv_rows
    folder = Path(targets.payroll_data_dir)
    return {r.get("employee_id", "") for name in ("employees.csv", "employment_periods.csv")
            for r in _csv_rows(folder / name)} - {""}


def _new_event(case_ref, decision, store, targets, settings, rules, now) -> dict:
    data = _event_values(case_ref, json.loads(decision["data"]), decision["by"], decision["at"], store, targets,
                         settings, rules)
    events = store.events()
    event_id = f"HE-{len(events) + 1:04d}"
    event = append_chain(store.events_path, EVENT_FIELDS, events, {
        "event_id": event_id, "case_ref": case_ref, "at": (now or datetime.now()).isoformat(timespec="seconds"),
        "worker_id": data["worker_id"], "data": json.dumps(data, ensure_ascii=False, sort_keys=True)})
    store.audit.add("hire_event_recorded", "system", "rules", case_ref, f"approved by {decision['by']}",
                    f"{event_id} {data['worker_id']}", now)
    return event


def _event_values(case_ref, d, approved_by, approved_at, store, targets, settings, rules) -> dict:
    """The hire event's data, checked against the HRIS rules (raises if the HRIS would refuse it)."""
    v = d["values"]
    workers = targets.hris.workers()
    events = store.events()
    for e in events:          # one person cannot be hired twice through two cases
        if v.get("national_id_hash") and _event_data(e).get("national_id_hash") == v["national_id_hash"]:
            raise PayrollDataError(f"{case_ref}: the same person was already hired in case {e['case_ref']}")
    taken_ids = {e["worker_id"] for e in events} | _payroll_ids(targets)
    taken_mail = {_event_data(e)["work_email"] for e in events}
    entity = v["legal_entity"]
    worker_id = next_worker_id(entity, workers, taken_ids, rules)
    ent = settings.entities[entity]
    data = {
        "worker_id": worker_id, "legal_name": v["legal_name"], "work_email": work_email(v["legal_name"], worker_id,
                                                                                        workers, taken_mail, rules),
        "personal_email": v.get("personal_email", ""), "national_id_hash": v.get("national_id_hash", ""),
        "legal_entity": entity, "country": ent.country, "currency": ent.currency, "pay_group": ent.pay_group,
        "department": v["department"], "cost_centre": v["cost_centre"], "job_title": v["job_title"],
        "manager_id": v.get("manager_id", ""), "hire_date": str(v["hire_date"]),
        "contract_end_date": str(v.get("end_date") or ""), "employment_type": v["employment_type"],
        "time_type": v["time_type"], "fte": "1", "monthly_base_salary": str(v["monthly_base_salary"]),
        "bank_account": v["bank_account"], "fixed_term_reason": v.get("fixed_term_reason", ""),
        "template": d["template"], "approved_by": approved_by, "approved_at": approved_at,
        "edited_fields": d.get("edits", []),
    }
    _hris_precheck(data, workers, settings)
    return data


def _hris_row(data: dict) -> dict:
    row = {k: data.get(k, "") for k in ("worker_id", "legal_name", "work_email", "personal_email", "national_id_hash",
                                        "legal_entity", "country", "department", "cost_centre", "job_title",
                                        "manager_id", "hire_date", "employment_type", "time_type", "fte",
                                        "pay_group", "currency", "monthly_base_salary", "bank_account")}
    # the HRIS keeps a fixed-term contract's end as its planned leaving date (HRIS rule); payroll gets the
    # leaving date later through its own termination instruction (the sync check shows the difference)
    row["termination_date"] = data.get("contract_end_date", "") if data.get("employment_type") == "Fixed-term" else ""
    return row


def _hris_precheck(data: dict, workers: list, settings: Settings) -> None:
    from peopleops.hris import check_workers, parse_worker
    problems: list[str] = []
    new = parse_worker(_hris_row(data), problems, settings)
    if new is not None:
        check_workers(list(workers) + [new], problems)
    if problems:
        raise PayrollDataError("The HRIS would refuse this worker (nothing recorded):\n"
                               + "\n".join(f"  {p}" for p in problems))


def _hris(event, data, decision, store, targets, settings, now) -> None:
    existing = targets.hris.worker(data["worker_id"])
    if existing is not None:
        if existing.national_id_hash != data["national_id_hash"] or existing.legal_name != data["legal_name"]:
            raise PayrollDataError(f"HRIS already has a different {data['worker_id']}; a person must check")
        return
    targets.hris.create_worker(_hris_row(data), data["approved_by"], f"Onboarding case {event['case_ref']} approved "
                                                         f"({event['event_id']})", now)
    store.audit.add("hris_worker_created", "system", "rules", event["case_ref"],
                    f"from hire event {event['event_id']}", data["worker_id"] + " (" + SIMULATION_LABEL + ")", now)


def _contract(event, data, store, targets, settings, rules, now) -> None:
    path = store.contracts / f"{event['case_ref']}.txt"
    if path.exists() or not data.get("template"):
        return
    manager = targets.hris.worker(data["manager_id"]) if data.get("manager_id") else None
    values = {k: v for k, v in data.items() if k not in ("hire_date", "contract_end_date", "monthly_base_salary")}
    values["hire_date"] = date.fromisoformat(data["hire_date"])
    if data["contract_end_date"]:
        values["end_date"] = date.fromisoformat(data["contract_end_date"])
    values["monthly_base_salary"] = Decimal(data["monthly_base_salary"])
    text = render_contract(data["template"], values, settings=settings, rules=rules,
                           manager_name=(manager.preferred_name or manager.legal_name) if manager else "")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    store.audit.add("contract_drafted", "system", "rules", event["case_ref"],
                    f"template {data['template']} filled by code after approval", path.name, now)


def _payroll(event, data, store, targets, now) -> str:
    from payroll.instructions import (ACTION_EXTRACTED, LOG_FIELDS, _locked, load_context, log_path,
                                      read_instruction_log, write_pending)
    marker = f"hire-event:{event['event_id']}"
    with _locked(targets.payroll_data_dir):
        rows = read_instruction_log(targets.payroll_data_dir)
        done = next((r for r in rows if r["email_file"] == marker), None)
        if done:
            return done["id"]
        instr = {k: None for k in ("employee_id", "employee_name", "date", "leave_type", "days", "old_days",
                                   "new_days", "pay_item", "amount", "pay_month", "relates_to", "change",
                                   "hire_date", "termination_date", "monthly_salary", "bank_account",
                                   "cost_centre", "effective_month", "insured_wage", "termination_reason",
                                   "needs_human")}
        instr.update({
            "type": "employee_change", "change": "new_hire", "employee_id": data["worker_id"],
            "employee_name": data["legal_name"], "hire_date": data["hire_date"],
            "monthly_salary": data["monthly_base_salary"], "bank_account": data["bank_account"],
            "cost_centre": data["cost_centre"], "confidence": "high",
            "approved_upstream_by": data["approved_by"],
            "description": f"New hire from HRIS hire event {event['event_id']} (onboarding case {event['case_ref']})"
                           + (f"; typed on the approval page, not from the offer email: "
                              f"{', '.join(data['edited_fields'])}" if data.get("edited_fields") else "")
                           + (f"; fixed-term contract ends {data['contract_end_date']}: enter the termination "
                              f"in payroll" if data.get("contract_end_date") else ""),
            "source": (f"HRIS hire event {event['event_id']}: {data['worker_id']} {data['legal_name']}, hire "
                       f"{data['hire_date']}, monthly base salary {data['monthly_base_salary']}, bank "
                       f"{data['bank_account']}, cost centre {data['cost_centre']}")})
        iid = str(max((int(r["id"]) for r in rows), default=0) + 1)
        append_chain(log_path(targets.payroll_data_dir), LOG_FIELDS, rows, {
            "id": iid, "recorded_at": (now or datetime.now()).isoformat(timespec="seconds"),
            "action": ACTION_EXTRACTED, "email_file": marker, "type": "employee_change",
            "data": json.dumps(instr, ensure_ascii=False, sort_keys=True)})
        write_pending(targets.payroll_data_dir, load_context(targets.payroll_data_dir, targets.payroll_config))
    store.audit.add("payroll_instruction_recorded", "system", "rules", event["case_ref"],
                    "the payroll team approves it in the payroll process", f"instruction #{iid}", now)
    return iid


def _notices(event, data, store, targets, rules, now) -> None:
    if store.notices(event["event_id"]):
        return
    to = (rules.handoff or {}).get("notice_to") or {}
    manager = targets.hris.worker(data["manager_id"]) if data.get("manager_id") else None
    who = f"{data['legal_name']} ({data['worker_id']})"
    hire = date.fromisoformat(data["hire_date"])
    notices = [
        (to.get("it", "IT"), f"New starter {who} on {data['hire_date']}",
         f"Please create the accounts for {who}: work email {data['work_email']}, {data['job_title']}, "
         f"{data['department']}. Laptop and access ready on the first day.", hire),
        (f"{manager.legal_name} ({manager.worker_id})" if manager else "Hiring manager",
         f"{data['legal_name']} starts on {data['hire_date']}",
         f"{who} joins your team as {data['job_title']} on {data['hire_date']}. Please plan the first day.", hire),
    ]
    if data["legal_entity"] == targets.hris.settings.payroll_entity:
        today = (now or datetime.now()).date()
        deadlines = "; ".join(f"{d.task} by {d.due}" + (" (OVERDUE: do it today)" if d.due < today else "")
                              for d in statutory_deadlines(hire, rules))
        if data.get("contract_end_date"):
            deadlines += f". Fixed-term contract ends {data['contract_end_date']}: enter the termination in payroll"
        notices.append((to.get("payroll", "Payroll"), f"New hire {who}: payroll instruction #{data.get('payroll_instruction_id')}",
                        f"Please review and approve payroll instruction #{data.get('payroll_instruction_id')} "
                        f"(new hire {who}, from hire event {event['event_id']}). Statutory deadlines: {deadlines}.",
                        min([d.due for d in statutory_deadlines(hire, rules)] or [hire])))
    rows = store.notices()
    for recipient, subject, body, due in notices:
        append_chain(store.notices_path, NOTICE_FIELDS, rows, {
            "event_id": event["event_id"], "at": (now or datetime.now()).isoformat(timespec="seconds"),
            "to": recipient, "subject": subject, "body": body, "due": due.isoformat(), "status": NOTICE_LABEL})
    store.audit.add("notices_written", "system", "rules", event["case_ref"], NOTICE_LABEL,
                    ", ".join(n[0] for n in notices), now)


# ---------- intake audit ----------

def log_intake(case: Case, store: OnboardingStore, *, extraction_source: str, now: datetime | None = None) -> None:
    """The intake steps in the case audit log: who or what did each one."""
    if any(r["subject"] == case.case_ref and r["action"] == "email_received" for r in store.audit.rows()):
        return
    store.audit.add("email_received", "system", "rules", case.case_ref, "offer email read by code",
                    f"{case.file_name} from {case.sender}", now)
    if case.extraction is None:
        store.audit.add("ai_extraction_failed", "AI", "ai", case.case_ref, "sent to a person",
                        "; ".join(i.detail for i in case.result.issues), now)
    else:
        store.audit.add("values_extracted", extraction_source, "ai", case.case_ref,
                        "copied each value with its source quote", "", now)
        store.audit.add("rules_checked", "system", "rules", case.case_ref, f"status {case.result.status}",
                        ", ".join(sorted({i.code for i in case.result.issues})) or "no issues", now)
    for l in case.letters:
        store.audit.add("letter_drafted", "AI" if l.source == "ai" else "system", "ai" if l.source == "ai" else "rules",
                        case.case_ref, f"{l.status} to the {l.recipient}", ", ".join(l.fields_asked), now)
