"""Sync check: does the Taiwan payroll employee master agree with the HRIS (the system of record)?

Only TW01 workers are compared; HK01 and SG01 are counted as out of scope. Field by field: name,
hire date, termination date, monthly salary, bank account, cost centre (payroll's blank cost centre
is the client's default, gl.default_cost_centre). The check only reports; it changes nothing.
"""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from payroll.common import PayrollDataError
from peopleops.hris import SIMULATION_LABEL, Worker
from peopleops.settings import Settings



@dataclass
class Difference:
    worker_id: str
    field: str
    hris: str
    payroll: str


@dataclass
class SyncResult:
    label: str = SIMULATION_LABEL
    differences: list[Difference] = field(default_factory=list)
    in_hris_not_payroll: list[str] = field(default_factory=list)
    in_payroll_not_hris: list[str] = field(default_factory=list)
    out_of_scope: dict[str, int] = field(default_factory=dict)
    as_of: date | None = None

    @property
    def clean(self) -> bool:
        return not (self.differences or self.in_hris_not_payroll or self.in_payroll_not_hris)


def _money(text: str, where: str) -> Decimal:
    """Plain numbers only (52000 or 52000.00); anything else is a format problem, not a difference."""
    try:
        if "," in text:
            raise InvalidOperation
        return Decimal(text.strip())
    except InvalidOperation:
        raise PayrollDataError(f"{where}: not a plain number: {text!r}")


def _same_date(a: str, b: str) -> bool:
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b:
        return a == b
    try:
        return date.fromisoformat(a) == date.fromisoformat(b)
    except ValueError:
        return a == b


def read_payroll_employees(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [{k: (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]


def payroll_salary(row: dict, changes: list, as_of: date, where: str) -> Decimal:
    """The payroll salary in force on as_of: the master's salary is the one before the first change
    (data/salary_changes.csv, as the payroll reads it)."""
    salary = _money(row.get("monthly_salary", ""), where)
    for effective, amount in sorted(changes or []):
        if effective <= as_of:
            salary = Decimal(amount)
    return salary


def sync_check(workers: list[Worker], payroll_rows: list[dict], settings: Settings, as_of: date,
               salary_changes: dict | None = None) -> SyncResult:
    """salary_changes: employee id -> [(effective date, salary)] (payroll.employment.load_salary_changes)."""
    entity = settings.payroll_entity
    default_cost_centre = settings.default_cost_centre
    salary_changes = salary_changes or {}
    result = SyncResult(as_of=as_of)
    result.out_of_scope = dict(sorted(Counter(w.legal_entity for w in workers if w.legal_entity != entity).items()))
    tw = {w.worker_id: w for w in workers if w.legal_entity == entity}
    other = {w.worker_id: w.legal_entity for w in workers if w.legal_entity != entity}
    ids = Counter(r.get("employee_id", "") for r in payroll_rows)
    twice = sorted(k for k, n in ids.items() if n > 1)
    if twice:
        raise PayrollDataError(f"payroll employee master lists {', '.join(twice)} more than once")
    payroll = {r["employee_id"]: r for r in payroll_rows}
    result.in_hris_not_payroll = sorted(set(tw) - set(payroll))
    result.in_payroll_not_hris = [wid + (f" (HRIS entity {other[wid]})" if wid in other else "")
                                  for wid in sorted(set(payroll) - set(tw))]
    for wid in sorted(set(tw) & set(payroll)):
        h, p = tw[wid].as_row(), payroll[wid]
        cc = p.get("cost_centre", "")
        pairs = [
            ("name", h["legal_name"], p.get("name", ""), h["legal_name"].strip() == p.get("name", "").strip()),
            ("hire_date", h["hire_date"], p.get("hire_date", ""), _same_date(h["hire_date"], p.get("hire_date", ""))),
            ("termination_date", h["termination_date"], p.get("termination_date", ""),
             _same_date(h["termination_date"], p.get("termination_date", ""))),
            ("monthly_salary", h["monthly_base_salary"],
             str(payroll_salary(p, salary_changes.get(wid), as_of, f"payroll {wid} monthly_salary")),
             _money(h["monthly_base_salary"], f"HRIS {wid}")
             == payroll_salary(p, salary_changes.get(wid), as_of, f"payroll {wid} monthly_salary")),
            ("bank_account", h["bank_account"], p.get("bank_account", ""),
             h["bank_account"].strip() == p.get("bank_account", "").strip()),
            ("cost_centre", h["cost_centre"], cc or f"(blank = default {default_cost_centre})",
             h["cost_centre"].strip() == (cc or default_cost_centre).strip()),
        ]
        for name, hv, pv, same in pairs:
            if not same:
                result.differences.append(Difference(wid, name, hv, pv))
    return result


def report(result: SyncResult) -> str:
    lines = [result.label, f"HRIS vs Taiwan payroll employee master, as of {result.as_of}"]
    lines.append(f"Differences: {len(result.differences)}")
    lines += [f"  {d.worker_id} {d.field}: HRIS {d.hris!r} / payroll {d.payroll!r}" for d in result.differences]
    lines.append(f"In HRIS, not in payroll: {', '.join(result.in_hris_not_payroll) or 'none'}")
    lines.append(f"In payroll, not in HRIS: {', '.join(result.in_payroll_not_hris) or 'none'}")
    lines.append("Out of scope (not Taiwan payroll): " + ", ".join(f"{k} {v}" for k, v in result.out_of_scope.items()))
    return "\n".join(lines)


def main() -> None:
    from payroll.employment import load_salary_changes
    from peopleops.connector import MockHRISConnector
    from peopleops.settings import ROOT, load_settings
    settings = load_settings()
    hris = MockHRISConnector(ROOT / "data" / "hris" / "workers.csv", settings=settings)
    rows = read_payroll_employees(ROOT / "data" / "employees.csv")
    changes = load_salary_changes(ROOT / "data" / "salary_changes.csv", {r["employee_id"] for r in rows})
    print(report(sync_check(hris.workers(), rows, settings, date.today(), changes)))


if __name__ == "__main__":  # python -m peopleops.sync
    main()
