"""The only way other modules reach the HRIS (People Operations).

HRISConnector is the contract; MockHRISConnector is the simulated HRIS (a CSV file). A connector to
a real HRIS (Workday, SAP SuccessFactors) would implement the same methods; none exists here, and
nothing in this project claims one.

Writes: only with a human approver (never Claude, never blank); a new worker is checked against
every HRIS rule together with the existing workers, written only if all pass, and logged in a
tamper-evident audit log (what, when, who, why).
"""

from __future__ import annotations

import csv
import io
import os
import tempfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Protocol

from payroll.chain_log import append_chain, read_chain
from payroll.common import PayrollDataError
from payroll.instructions import CLAUDE_NAMES
from peopleops.hris import (FIELDS, SIMULATION_LABEL, Worker, check_workers, load_workers, normal_email,
                            parse_worker, read_rows)
from peopleops.settings import Settings, load_settings

AUDIT_FIELDS = ["at", "environment", "action", "actor", "actor_type", "subject", "reason", "details",
                "previous_row_sha256", "row_sha256"]
ACTOR_TYPES = ("ai", "rules", "human")


class HRISConnector(Protocol):
    label: str

    def workers(self) -> list[Worker]: ...

    def worker(self, worker_id: str) -> Worker | None: ...

    def find_by_email(self, email: str) -> list[Worker]: ...

    def find_by_national_id_hash(self, value: str) -> list[Worker]: ...

    def create_worker(self, row: dict, approved_by: str, reason: str, now: datetime | None = None) -> Worker: ...


def check_human(name: str, approvers: tuple[str, ...]) -> str:
    """The approver must be one of the people listed in config/peopleops.json; an AI never approves."""
    clean = " ".join((name or "").split())
    if not clean:
        raise PayrollDataError("An approver name is required")
    if clean.casefold() in CLAUDE_NAMES or "claude" in clean.casefold():
        raise PayrollDataError("Claude (or any AI) may not approve: a person has to")
    if clean.casefold() not in {a.casefold() for a in approvers}:
        raise PayrollDataError(f"{clean} is not an approver (config/peopleops.json approvers)")
    return next(a for a in approvers if a.casefold() == clean.casefold())


class AuditLog:
    """Append-only, SHA-256 chained log of what happened, when, who or what did it, and why."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def rows(self) -> list[dict]:
        return read_chain(self.path, AUDIT_FIELDS)

    def add(self, action: str, actor: str, actor_type: str, subject: str, reason: str, details: str = "",
            now: datetime | None = None) -> dict:
        if actor_type not in ACTOR_TYPES:
            raise PayrollDataError(f"actor_type must be one of {', '.join(ACTOR_TYPES)}")
        at = (now or datetime.now()).isoformat(timespec="seconds")
        rows = self.rows()
        return append_chain(self.path, AUDIT_FIELDS, rows, dict(at=at, environment=SIMULATION_LABEL, action=action, actor=actor,
                                                                 actor_type=actor_type, subject=subject, reason=reason,
                                                                 details=details))


class MockHRISConnector:
    """Simulated HRIS kept in a CSV file. Every result carries SIMULATION_LABEL."""

    label = SIMULATION_LABEL

    def __init__(self, workers_path: Path, audit_path: Path | None = None, settings: Settings | None = None):
        self.path = Path(workers_path)
        self.audit = AuditLog(audit_path or self.path.with_name("audit_log.csv"))
        self.settings = settings or load_settings()

    def workers(self) -> list[Worker]:
        return load_workers(self.path, self.settings)

    def worker(self, worker_id: str) -> Worker | None:
        return next((w for w in self.workers() if w.worker_id == worker_id), None)

    def find_by_email(self, email: str) -> list[Worker]:
        e = normal_email(email)
        return [w for w in self.workers() if e and e in (normal_email(w.work_email), normal_email(w.personal_email))]

    def find_by_national_id_hash(self, value: str) -> list[Worker]:
        return [w for w in self.workers() if value and w.national_id_hash == value]

    @contextmanager
    def _locked(self):
        lock = self.path.with_name(".hris.lock")
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise PayrollDataError(f"The HRIS is being changed by someone else ({lock}); try again")
        os.close(fd)
        try:
            yield
        finally:
            lock.unlink(missing_ok=True)

    def create_worker(self, row: dict, approved_by: str, reason: str, now: datetime | None = None) -> Worker:
        """Add one worker. Refused (nothing written to the HRIS) if any rule fails; the refusal is logged."""
        with self._locked():
            self.audit.rows()  # a broken audit log stops everything before any change
            subject = (row.get("worker_id") or "").strip() or "(no worker_id)"
            try:
                approver = check_human(approved_by, self.settings.approvers)
                if not (reason or "").strip():
                    raise PayrollDataError("A reason is required for every HRIS change")
                existing_rows = read_rows(self.path)
                existing = self.workers()
                problems: list[str] = []
                new = parse_worker(row, problems, self.settings)
                if new is not None:
                    if any(w.worker_id == new.worker_id for w in existing):
                        problems.append(f"{new.worker_id}: worker_id already exists")
                    check_workers(existing + [new], problems)
                if problems:
                    raise PayrollDataError("Worker not created (nothing written):\n" + "\n".join(f"  {p}" for p in problems))
            except PayrollDataError as e:
                self.audit.add("create_worker_refused", " ".join((approved_by or "").split()) or "(blank)", "rules",
                               subject, "rules refused the change", str(e).replace("\n", " "), now)
                raise
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows([{k: r.get(k, "") for k in FIELDS} for r in existing_rows] + [new.as_row()])
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                    f.write(buf.getvalue())
                os.replace(tmp, self.path)
            finally:
                Path(tmp).unlink(missing_ok=True)
            self.audit.add("create_worker", approver, "human", new.worker_id, reason.strip(),
                           f"{new.legal_entity} {new.job_title}, hire {new.hire_date}", now)
            return new


def as_of_status(workers: list[Worker], as_of: date) -> dict[str, str]:
    return {w.worker_id: w.status(as_of) for w in workers}
