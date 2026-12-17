"""Simulated enterprise HRIS: the system of record for people data (People Operations, step 1).

SIMULATION: a CSV file stands in for an HRIS such as Workday or SAP SuccessFactors. Nothing here
talks to a real HRIS; every result says so (SIMULATION_LABEL). Other modules only reach it through
peopleops.connector, so a real connector could take its place later.

Rules (docs/decisions.md section 15):
- three legal entities: TW01 (Taiwan payroll, the same 11 people as data/employees.csv), HK01 and
  SG01 (outside the Taiwan payroll);
- every rule on a worker is checked when the file is loaded, and loading stops with all problems;
- status comes from the dates: before hire = Pre-hire; from hire to the termination date (the last
  working day) = Active; after it = Terminated.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, fields
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from payroll.common import PayrollDataError
from peopleops.settings import Settings, load_settings

SIMULATION_LABEL = "SIMULATION - not a real Workday or SAP connection"

EMPLOYMENT_TYPES = ("Regular", "Fixed-term", "Intern")
TIME_TYPES = ("Full-time", "Part-time")
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
WHOLE = re.compile(r"^\d+(\.0+)?$")

FIELDS = ["worker_id", "legal_name", "preferred_name", "work_email", "personal_email", "national_id_hash",
          "legal_entity", "country", "location", "department", "cost_centre", "job_title", "manager_id",
          "hire_date", "termination_date", "employment_type", "time_type", "fte", "pay_group", "currency",
          "monthly_base_salary", "bank_account"]
REQUIRED = ["worker_id", "legal_name", "work_email", "legal_entity", "country", "department", "cost_centre",
            "job_title", "hire_date", "employment_type", "time_type", "fte", "pay_group", "currency",
            "monthly_base_salary", "bank_account"]


@dataclass(frozen=True)
class Worker:
    worker_id: str
    legal_name: str
    preferred_name: str
    work_email: str
    personal_email: str
    national_id_hash: str
    legal_entity: str
    country: str
    location: str
    department: str
    cost_centre: str
    job_title: str
    manager_id: str
    hire_date: date
    termination_date: date | None
    employment_type: str
    time_type: str
    fte: Decimal
    pay_group: str
    currency: str
    monthly_base_salary: Decimal
    bank_account: str

    def status(self, as_of: date) -> str:
        if as_of < self.hire_date:
            return "Pre-hire"
        if self.termination_date is not None and as_of > self.termination_date:
            return "Terminated"
        return "Active"

    def as_row(self) -> dict:
        row = {}
        for f in fields(self):
            v = getattr(self, f.name)
            row[f.name] = "" if v is None else v.isoformat() if isinstance(v, date) else str(v)
        return row


def normal_email(text: str) -> str:
    """Emails are compared without case and surrounding spaces."""
    return (text or "").strip().lower()


def _date(text: str, label: str, problems: list) -> date | None:
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        problems.append(f"{label}: not a date (YYYY-MM-DD): {text!r}")
        return None


def parse_worker(row: dict, problems: list, settings: Settings) -> Worker | None:
    """One worker from a CSV row (strings); adds a line to problems for each rule it breaks."""
    row = {k: (row.get(k) or "").strip() for k in FIELDS}
    wid = row["worker_id"] or "(no worker_id)"
    start = len(problems)
    for f in REQUIRED:
        if not row[f]:
            problems.append(f"{wid}: {f} is required")
    hire = _date(row["hire_date"], f"{wid} hire_date", problems) if row["hire_date"] else None
    term = _date(row["termination_date"], f"{wid} termination_date", problems) if row["termination_date"] else None
    if hire and term and term < hire:
        problems.append(f"{wid}: termination_date {term} is before hire_date {hire}")
    if row["employment_type"] == "Fixed-term" and not term:
        problems.append(f"{wid}: a Fixed-term contract needs its end date (termination_date)")
    entity = row["legal_entity"]
    ent = settings.entities.get(entity)
    if entity and ent is None:
        problems.append(f"{wid}: unknown legal_entity {entity}")
    elif ent is not None:
        for f, want in (("country", ent.country), ("currency", ent.currency), ("pay_group", ent.pay_group)):
            if row[f] and row[f] != want:
                problems.append(f"{wid}: {f} {row[f]} does not match {entity} ({want})")
        if ent.national_id_required and not row["national_id_hash"]:
            problems.append(f"{wid}: national_id_hash is required in {entity} (insurance and withholding need the ID)")
        if (entity == settings.payroll_entity and settings.payroll_cost_centres is not None and row["cost_centre"]
                and row["cost_centre"] not in settings.payroll_cost_centres):
            problems.append(f"{wid}: cost_centre {row['cost_centre']} is not a payroll cost centre "
                            f"({', '.join(settings.payroll_cost_centres)})")
    if row["employment_type"] and row["employment_type"] not in EMPLOYMENT_TYPES:
        problems.append(f"{wid}: employment_type must be one of {', '.join(EMPLOYMENT_TYPES)}")
    if row["time_type"] and row["time_type"] not in TIME_TYPES:
        problems.append(f"{wid}: time_type must be one of {', '.join(TIME_TYPES)}")
    fte = None
    if row["fte"]:
        try:
            fte = Decimal(row["fte"])
        except InvalidOperation:
            problems.append(f"{wid}: fte is not a number: {row['fte']!r}")
        else:
            if not (Decimal(0) < fte <= Decimal(1)):
                problems.append(f"{wid}: fte must be more than 0 and at most 1")
            elif row["time_type"] == "Full-time" and fte != Decimal(1):
                problems.append(f"{wid}: a Full-time worker has fte 1")
            elif row["time_type"] == "Part-time" and fte == Decimal(1):
                problems.append(f"{wid}: a Part-time worker has fte below 1")
    salary = None
    if row["monthly_base_salary"]:
        text = row["monthly_base_salary"]
        if not WHOLE.match(text) or Decimal(text) <= 0:
            problems.append(f"{wid}: monthly_base_salary must be a positive whole number: {text!r}")
        else:
            salary = Decimal(text).quantize(Decimal(1))
    for f in ("work_email", "personal_email"):
        if row[f] and not EMAIL_PATTERN.match(row[f]):
            problems.append(f"{wid}: {f} is not an email address: {row[f]!r}")
    if row["national_id_hash"] and not HASH_PATTERN.match(row["national_id_hash"]):
        problems.append(f"{wid}: national_id_hash must be 64 lowercase hex characters (HMAC-SHA256)")
    if row["manager_id"] and row["manager_id"] == row["worker_id"]:
        problems.append(f"{wid}: manager_id is the worker themselves")
    if len(problems) > start:
        return None
    return Worker(**{**row, "hire_date": hire, "termination_date": term, "fte": fte, "monthly_base_salary": salary})


def _overlap(a: Worker, b: Worker) -> bool:
    far = date.max
    return a.hire_date <= (b.termination_date or far) and b.hire_date <= (a.termination_date or far)


def check_workers(workers: list[Worker], problems: list) -> None:
    """Rules across workers: unique ids and emails, managers, one person once (except a transfer)."""
    by_id: dict[str, Worker] = {}
    for w in workers:
        if w.worker_id in by_id:
            problems.append(f"{w.worker_id}: worker_id appears twice")
        by_id.setdefault(w.worker_id, w)
    emails: dict[str, str] = {}  # every work or personal email belongs to one worker only
    for w in workers:
        for kind in ("work_email", "personal_email"):
            e = normal_email(getattr(w, kind))
            if not e:
                continue
            if e in emails and emails[e] != w.worker_id:
                problems.append(f"{w.worker_id}: {kind} {getattr(w, kind).strip()} is already used by {emails[e]}")
            emails.setdefault(e, w.worker_id)
    for w in workers:
        if w.manager_id and w.manager_id not in by_id:
            problems.append(f"{w.worker_id}: manager_id {w.manager_id} is not a worker")
    loops: set[frozenset] = set()  # reporting loops: each one reported once, with its members
    for w in workers:
        path, m = [w.worker_id], w.manager_id
        while m and m in by_id:
            if m in path:
                loops.add(frozenset(path[path.index(m):]))
                break
            path.append(m)
            m = by_id[m].manager_id
    for loop in sorted(loops, key=sorted):
        if len(loop) > 1:  # a worker who is their own manager is reported above
            problems.append(f"reporting loop: {' -> '.join(sorted(loop))}")
    hashed = [w for w in workers if w.national_id_hash]
    for i, a in enumerate(hashed):
        for b in hashed[i + 1:]:
            if a.national_id_hash != b.national_id_hash:
                continue
            if a.legal_entity != b.legal_entity and not _overlap(a, b):
                continue  # a transfer between entities: the same person, one record per entity
            problems.append(f"{a.worker_id} and {b.worker_id} are the same person (same national ID fingerprint)")


def read_rows(path: Path) -> list[dict]:
    path = Path(path)
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != FIELDS:
                raise PayrollDataError(f"{path}: columns are not the HRIS columns")
            return list(reader)
    except FileNotFoundError:
        raise PayrollDataError(f"{path} not found")


def load_workers(path: Path, settings: Settings | None = None) -> list[Worker]:
    """All workers, or stop with every problem found."""
    settings = settings or load_settings()
    problems: list[str] = []
    workers = [w for w in (parse_worker(r, problems, settings) for r in read_rows(path)) if w is not None]
    check_workers(workers, problems)
    if problems:
        raise PayrollDataError(f"HRIS data has problems ({SIMULATION_LABEL}):\n" + "\n".join(f"  {p}" for p in problems))
    return workers


def manager_warnings(workers: list[Worker], as_of: date) -> list[str]:
    """Active workers whose manager is not Active on that day (notices would go to the wrong person)."""
    by_id = {w.worker_id: w for w in workers}
    out = []
    for w in workers:
        m = by_id.get(w.manager_id)
        if m is not None and w.status(as_of) == "Active" and m.status(as_of) != "Active":
            out.append(f"{w.worker_id}: manager {m.worker_id} is {m.status(as_of)} on {as_of}")
    return out
