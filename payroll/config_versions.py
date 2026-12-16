"""Config management (設定管理): versions, effective month, approval and an audit log.

Two scopes, each with its own line of versions:
  - the client scope (named after the client config file, e.g. client_demo): the client
    config and the client's calendar files;
  - the statutory scope: config/statutory/*.json, shared by all clients.

Every change becomes a new version holding a full copy of the scope's files; an approved
version is never changed. Files live in config/history/<scope>/vNNNN/ and every action
(propose, approve, reject) adds one line to config/history/<scope>/log.jsonl. Each line
carries the fingerprint (SHA-256) of the line before it and of every file of the version,
so a changed log line or version file stops the program.

The files in config/ are the working copy, where changes are made. Payroll never reads the
working copy directly: for pay month P it uses, per scope, the approved version with the
latest effective month on or before P (same effective month: the latest approved). Months
already closed use the config saved in their snapshot.

Commands (python -m payroll.config_versions ...):
  init      start versioning: the working copy becomes v1, effective from the beginning
  propose   propose the working copy as a new version (diff and impact preview printed)
  approve   approve the pending proposal (the approver must not be the proposer)
  reject    reject the pending proposal (the working copy goes back to its base version)
  checkout  put the version in force for a month into the working copy (to change that month)
  history   list every action
  diff      differences between two versions
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from payroll.common import PayrollDataError, parse_period

STATUTORY = "statutory"
HISTORY_DIR = "history"
FROM_BEGINNING = None  # effective month of a version that applies to every month
FROM_BEGINNING_TEXT = "由最初"
SOURCES = ("客戶", "用戶")
GENESIS = "0" * 64  # "previous fingerprint" of the first log line
TAIPEI = ZoneInfo("Asia/Taipei")
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
ACTION_TEXT = {"propose": "提交", "approve": "批", "reject": "拒絕", "close": "入帳"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now(now: datetime | None) -> str:
    return (now or datetime.now(TAIPEI)).isoformat(timespec="seconds")


def effective_text(effective: str | None) -> str:
    return FROM_BEGINNING_TEXT if effective is None else effective


def check_effective(text: str | None) -> str | None:
    if text in (None, "", FROM_BEGINNING_TEXT):
        return FROM_BEGINNING if text == FROM_BEGINNING_TEXT else text or None
    if not PERIOD_RE.match(text):
        raise PayrollDataError(f"生效月份格式錯誤 '{text}'（應為 YYYY-MM，例如 2026-12）")
    return text


def _eff_key(effective: str | None) -> str:
    return "" if effective is None else effective


# ---------- scopes and their files ----------

@dataclass(frozen=True)
class Scope:
    name: str
    config_dir: Path  # the config/ folder (working copy)

    @property
    def history(self) -> Path:
        return self.config_dir / HISTORY_DIR / self.name

    @property
    def log_path(self) -> Path:
        return self.history / "log.jsonl"

    def version_dir(self, version: str) -> Path:
        return self.history / version

    def working_files(self) -> dict[str, bytes]:
        """relative path -> content of the working copy files of this scope."""
        base = self.config_dir
        if self.name == STATUTORY:
            paths = sorted((base / STATUTORY).glob("*.json"))
        else:
            client = base / f"{self.name}.json"
            if not client.exists():
                raise PayrollDataError(f"搵唔到客戶設定檔 {client}")
            paths = [client]
            pattern = json.loads(client.read_text(encoding="utf-8")).get("calendar", {}).get("file_pattern")
            if pattern:
                paths += sorted(base.glob(pattern.replace("{year}", "*")))
        return {p.relative_to(base).as_posix(): p.read_bytes() for p in paths}

    def write_working(self, files: dict[str, bytes]) -> None:
        """Replace the scope's working copy files with `files`."""
        for rel in self.working_files():
            if rel not in files:
                (self.config_dir / rel).unlink()
        for rel, content in files.items():
            path = self.config_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)


def scopes_for(config_path: str | Path) -> tuple[Scope, Scope]:
    path = Path(config_path)
    return Scope(path.stem, path.parent), Scope(STATUTORY, path.parent)


def is_enabled(config_path: str | Path) -> bool:
    return (Path(config_path).parent / HISTORY_DIR).exists()


# ---------- the log ----------

@dataclass
class Version:
    version: str
    effective: str | None
    base: str | None
    source: str
    reference: str
    reason: str
    proposed_by: str
    proposed_at: str
    files: dict  # relative path -> fingerprint
    status: str = "pending"  # pending / approved / rejected
    decided_by: str = ""
    decided_at: str = ""
    decision_note: str = ""
    seq: int = 0  # order of approval (latest approved wins within an effective month)


def _entry_hash(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return _sha(json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def read_log(scope: Scope) -> list[dict]:
    if not scope.log_path.exists():
        return []
    entries, prev = [], GENESIS
    for n, line in enumerate(scope.log_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            raise PayrollDataError(f"修改紀錄 {scope.log_path} 第 {n} 行損壞，可能被人改過")
        if entry.get("prev") != prev or entry.get("hash") != _entry_hash(entry):
            raise PayrollDataError(f"修改紀錄 {scope.log_path} 第 {n} 行同前後對唔上（指紋唔符），可能被人改過；"
                                   "請由備份或者 git 紀錄還原")
        prev = entry["hash"]
        entries.append(entry)
    return entries


def _append(scope: Scope, entry: dict) -> None:
    entries = read_log(scope)
    entry["seq"] = len(entries) + 1
    entry["prev"] = entries[-1]["hash"] if entries else GENESIS
    entry["hash"] = _entry_hash(entry)
    scope.history.mkdir(parents=True, exist_ok=True)
    with open(scope.log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


def versions_of(scope: Scope) -> dict[str, Version]:
    """Every version of the scope, checked against the log and the stored files."""
    result: dict[str, Version] = {}
    approvals = 0
    for e in read_log(scope):
        v = e["version"]
        if e["action"] == "propose":
            result[v] = Version(v, e["effective"], e["base"], e["source"], e.get("reference", ""), e["reason"],
                                e["by"], e["time"], e["files"])
        elif e["action"] in ("approve", "reject"):
            if v not in result or result[v].status != "pending":
                raise PayrollDataError(f"修改紀錄 {scope.log_path} 第 {e['seq']} 行：{v} 唔係等緊審批，紀錄唔一致")
            r = result[v]
            r.status = "approved" if e["action"] == "approve" else "rejected"
            r.decided_by, r.decided_at, r.decision_note = e["by"], e["time"], e.get("reason", "")
            if e["action"] == "approve":
                approvals += 1
                r.seq = approvals
    # stored files must match the fingerprints in the log, and no version may exist without a log line
    if scope.history.exists():
        for d in sorted(p for p in scope.history.iterdir() if p.is_dir()):
            if d.name not in result:
                raise PayrollDataError(f"版本 {scope.name} {d.name} 冇修改紀錄，可能有人刪咗紀錄或者自己加咗檔案")
    for v in result.values():
        stored = _stored_files(scope, v.version)
        if {k: _sha(c) for k, c in stored.items()} != v.files:
            raise PayrollDataError(f"版本 {scope.name} {v.version} 嘅檔案同修改紀錄嘅指紋唔符，可能被人改過")
    return result


def _stored_files(scope: Scope, version: str) -> dict[str, bytes]:
    d = scope.version_dir(version)
    if not d.exists():
        return {}
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file()}


def files_of(scope: Scope, version: str) -> dict[str, bytes]:
    return _stored_files(scope, version)


def approved(versions: dict[str, Version]) -> list[Version]:
    return [v for v in versions.values() if v.status == "approved"]


def in_force(versions: dict[str, Version], period: str | None) -> Version | None:
    """The approved version used for pay month `period` (None: from the beginning only)."""
    candidates = [v for v in approved(versions)
                  if v.effective is None or (period is not None and v.effective <= period)]
    if not candidates:
        return None
    return max(candidates, key=lambda v: (_eff_key(v.effective), v.seq))


def pending(versions: dict[str, Version]) -> Version | None:
    return next((v for v in versions.values() if v.status == "pending"), None)


def _next_version(versions: dict[str, Version]) -> str:
    return f"v{len(versions) + 1:04d}"


def short(version: str) -> str:
    return f"v{int(version[1:])}"


# ---------- differences ----------

def _flatten(value, prefix: str = "") -> dict[str, str]:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
        return out or {prefix: "{}"}
    if isinstance(value, list):
        if value and all(isinstance(i, dict) and "code" in i for i in value):
            keys = [str(i["code"]) for i in value]
        else:
            keys = [str(n) for n in range(len(value))]
        out = {}
        for k, v in zip(keys, value):
            out.update(_flatten(v, f"{prefix}[{k}]"))
        return out or {prefix: "[]"}
    return {prefix: json.dumps(value, ensure_ascii=False)}


def _cells(rel: str, content: bytes | None) -> dict[str, str] | set[str]:
    """JSON: path -> value; CSV: the set of data rows."""
    if content is None:
        return {} if rel.endswith(".json") else set()
    text = content.decode("utf-8-sig")
    if rel.endswith(".json"):
        return _flatten(json.loads(text))
    return {line for line in text.splitlines() if line.strip()}


def content_key(files: dict[str, bytes]) -> dict[str, str]:
    """What the files mean, ignoring layout: JSON spacing, line endings, row order, repeated rows."""
    result = {}
    for rel, content in files.items():
        cells = _cells(rel, content)
        result[rel] = json.dumps(sorted(cells.items()) if isinstance(cells, dict) else sorted(cells),
                                 ensure_ascii=False)
    return result


@dataclass(frozen=True)
class Change:
    file: str
    key: str  # JSON path, or the CSV row
    old: str | None  # None: not there
    new: str | None

    def text(self) -> str:
        if self.file.endswith(".json"):
            return f"{self.file}：{self.key}：{self.old if self.old is not None else '（冇）'} → " \
                   f"{self.new if self.new is not None else '（刪除）'}"
        return f"{self.file}：{'加' if self.new is not None else '刪'} {self.key}"


def diff(old: dict[str, bytes], new: dict[str, bytes]) -> list[Change]:
    changes = []
    for rel in sorted(set(old) | set(new)):
        a, b = _cells(rel, old.get(rel)), _cells(rel, new.get(rel))
        if rel.endswith(".json"):
            for key in sorted(set(a) | set(b)):
                if a.get(key) != b.get(key):
                    changes.append(Change(rel, key, a.get(key), b.get(key)))
        else:
            changes += [Change(rel, row, row, None) for row in sorted(a - b)]
            changes += [Change(rel, row, None, row) for row in sorted(b - a)]
    return changes


def missing_in(files: dict[str, bytes], changes: list[Change]) -> list[Change]:
    """The changes a version's files don't contain although that version still has the old value
    (a version that set its own, different value on purpose keeps it)."""
    result = []
    for c in changes:
        cells = _cells(c.file, files.get(c.file))
        if c.file.endswith(".json"):
            if cells.get(c.key) == c.old:
                result.append(c)
        elif (c.new is not None) != (c.key in cells):
            result.append(c)
    return result


# ---------- checks shared by propose and approve ----------

def _closed(data_dir: str | Path) -> list[str]:
    from payroll.adjustments import closed_periods
    return closed_periods(Path(data_dir) / "snapshots")


def default_effective(data_dir: str | Path, scope: Scope | None = None) -> str | None:
    closed = sorted(set(_closed(data_dir)) | set(closed_in_log(scope) if scope else []))
    if not closed:
        return FROM_BEGINNING
    year, month = (int(p) for p in closed[-1].split("-"))
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{year:04d}-{month:02d}"


def check_not_retroactive(effective: str | None, data_dir: str | Path, scope: Scope | None = None) -> None:
    closed = sorted(set(_closed(data_dir)) | set(closed_in_log(scope) if scope else []))
    hit = [p for p in closed if effective is None or p >= effective]
    if hit:
        raise PayrollDataError(
            f"生效月份 {effective_text(effective)} 唔得：{'、'.join(hit)} 已入帳，不可追溯更改設定"
            "（已入帳月份照用入帳時嘅設定；要補發或扣回請用付款指令）")


def _later_versions(versions: dict[str, Version], effective: str | None) -> list[Version]:
    """Per later effective month, the version that would be used."""
    by_month: dict[str, Version] = {}
    for v in approved(versions):
        if _eff_key(v.effective) > _eff_key(effective):
            k = _eff_key(v.effective)
            if k not in by_month or v.seq > by_month[k].seq:
                by_month[k] = v
    return [by_month[k] for k in sorted(by_month)]


# ---------- running payroll with a version ----------

def materialize(config_path: str | Path, period: str, target: str | Path) -> dict[str, str]:
    """Write the versions in force for `period` into `target` (same layout as config/).
    Returns scope -> version used. Stops on tampering or unapproved working copy changes."""
    target = Path(target)
    if target.exists():
        shutil.rmtree(target)
    used = {}
    for scope in scopes_for(config_path):
        versions = versions_of(scope)
        if not versions:
            raise PayrollDataError(f"設定版本管理已啟用，但 {scope.name} 冇任何版本；請先 init")
        check_working_copy(scope, versions)
        v = in_force(versions, period)
        if v is None:
            raise PayrollDataError(f"{scope.name} 冇 {period} 適用嘅已批版本（最早嘅版本都係之後先生效）")
        for rel, content in files_of(scope, v.version).items():
            path = target / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        used[scope.name] = short(v.version)
    return used


def check_working_copy(scope: Scope, versions: dict[str, Version]) -> None:
    """The working copy must mean the same as an approved version or the pending proposal
    (a pending proposal is not used: payroll uses approved versions only)."""
    working = content_key(scope.working_files())
    p = pending(versions)
    if p is not None and working == content_key(files_of(scope, p.version)):
        print(f"注意：{scope.name} {short(p.version)}（生效 {effective_text(p.effective)}）等緊審批，今次計薪唔會用")
        return
    if not any(working == content_key(files_of(scope, v.version)) for v in approved(versions)):
        raise PayrollDataError(f"{scope.name} 嘅設定檔有未提交嘅改動，請先提交同審批，先可以計薪"
                               "（唔要嘅改動可以用 checkout 還原）")


_PREVIEW = False  # set while the impact preview runs payroll on temporary config copies


@dataclass
class RunConfig:
    path: Path
    versions: dict  # scope -> version used ({} when versioning is off)
    log_tips: dict  # scope -> fingerprint of the last log line when the run started


def resolve_for_run(config_path: str | Path, period: str, output_dir: str | Path,
                    snapshot_configs: dict[str, dict] | None = None) -> RunConfig:
    """The config file to use for a payroll run of `period`, and the versions used.

    snapshot_configs: period -> config saved when that month was closed. A closed month is
    only recalculated or closed again with the versions it was closed with; months closed
    with versioning stop a run without it, and their log fingerprints must still be in the log."""
    snapshot_configs = snapshot_configs or {}
    if not is_enabled(config_path):
        versioned = sorted(p for p, c in snapshot_configs.items() if c.get("_versions"))
        if versioned and not _PREVIEW:
            raise PayrollDataError(f"搵唔到設定版本紀錄（config/{HISTORY_DIR}），但 {'、'.join(versioned)} "
                                   "入帳時用緊版本管理：唔可以冇審批就計薪，請由 git 紀錄還原")
        if not _PREVIEW:
            print("注意：未啟用設定版本管理，直接用設定檔")
        return RunConfig(Path(config_path), {}, {})
    scopes = scopes_for(config_path)
    tips = {}
    for scope in scopes:
        hashes = {e["hash"] for e in read_log(scope)}
        for p, c in sorted(snapshot_configs.items()):
            tip = (c.get("_log_tips") or {}).get(scope.name)
            if tip and tip not in hashes:
                raise PayrollDataError(f"{scope.name} 修改紀錄少咗 {p} 入帳時已有嘅紀錄（尾段被刪？），請由 git 紀錄還原")
        log = read_log(scope)
        tips[scope.name] = log[-1]["hash"] if log else GENESIS
    target = Path(output_dir) / f"config_used_{period}"
    used = materialize(config_path, period, target)
    closed = snapshot_configs.get(period, {}).get("_versions")
    if closed and closed != used:
        raise PayrollDataError(
            f"{period} 已入帳，入帳時用 {_versions_text(closed)}，而家會用 {_versions_text(used)}："
            "已入帳月份唔可以用新設定重計或者重新入帳")
    print("設定版本：" + _versions_text(used) + f"（檔案副本：{target}）")
    return RunConfig(target / Path(config_path).name, used, tips)


def _versions_text(versions: dict) -> str:
    return "，".join(f"{k} {v}" for k, v in versions.items())


def record_close(config_path: str | Path, period: str, versions: dict, client: str,
                 now: datetime | None = None) -> None:
    """Note a closed month in each scope's log, so the retroactive check knows it whatever
    data folder is given (the statutory log collects the closes of every client)."""
    for scope in scopes_for(config_path):
        _append(scope, {"action": "close", "period": period, "client": client, "versions": versions,
                        "version": versions.get(scope.name, ""), "by": "payroll", "time": _now(now)})


def closed_in_log(scope: Scope) -> list[str]:
    return sorted({e["period"] for e in read_log(scope) if e["action"] == "close"})


# ---------- impact preview ----------

def _run_register(config_file: Path, period: str, data_dir: Path, out: Path) -> list[dict]:
    from payroll.calculate import main as payroll_main
    with contextlib.redirect_stdout(io.StringIO()):
        payroll_main(["--period", period, "--config", str(config_file), "--data-dir", str(data_dir),
                      "--output-dir", str(out)])
    with open(out / f"payroll_register_{period}.csv", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _number(text: str) -> Decimal | None:
    try:
        return Decimal(text)
    except (InvalidOperation, TypeError):
        return None


def preview(config_path: Path, scope: Scope, old: dict[str, bytes], new: dict[str, bytes], period: str,
            data_dir: Path, effective: str | None):
    """Payroll of `period` with the old and the new files of `scope` (the other scope as in force).
    Returns (changes, note, month used): changes are (employee, name, column, old, new); note says why the
    preview used another month or none. Stops when only the new files fail."""
    global _PREVIEW
    other_files = _other_files(config_path, scope, effective)

    def run(files, month, tmp, label):
        cfg = tmp / label / "config"
        for rel, content in {**other_files, **files}.items():
            (cfg / rel).parent.mkdir(parents=True, exist_ok=True)
            (cfg / rel).write_bytes(content)
        try:
            return _run_register(cfg / Path(config_path).name, month, data_dir, tmp / label / "out"), None
        except PayrollDataError as error:
            return None, str(error)

    _PREVIEW = True
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            old_reg, old_err = run(old, period, tmp, "old")
            new_reg, new_err = run(new, period, tmp, "new")
            note, month = None, period
            if new_err and not old_err:
                raise PayrollDataError(f"新設定試算 {period} 出錯，唔可以提交：{new_err}")
            if old_err and not new_err:
                # the new files fix what stopped the month (e.g. a new statutory table): show the new amounts
                old_reg = []
                note = f"{period} 用舊設定計唔到（{old_err}），新設定計到：列出新設定嘅金額"
            elif old_err:
                # the month cannot be calculated with either (e.g. a statutory table not out yet):
                # preview the latest closed month instead
                fallback = max(_closed(data_dir), default=None)
                if fallback is None:
                    return [], f"{period} 新舊設定都計唔到（{old_err}），冇預覽", period
                old_reg, old_err2 = run(old, fallback, tmp, "old2")
                new_reg, new_err2 = run(new, fallback, tmp, "new2")
                if new_err2 and not old_err2:
                    raise PayrollDataError(f"新設定試算 {fallback} 出錯，唔可以提交：{new_err2}")
                if old_err2 or new_err2:
                    return [], f"{period} 同 {fallback} 新舊設定都計唔到（{old_err}），冇預覽", period
                month = fallback
                note = f"{period} 新舊設定都計唔到（新：{new_err}），改用最後入帳月份 {fallback} 試算"
    finally:
        _PREVIEW = False
    old_rows = {r["員工編號 Employee ID"]: r for r in old_reg}
    new_rows = {r["員工編號 Employee ID"]: r for r in new_reg}
    changes = []
    for emp in list(new_rows) + [e for e in old_rows if e not in new_rows]:
        before, after = old_rows.get(emp, {}), new_rows.get(emp, {})
        name = (after or before).get("姓名 Name", "")
        for col in after or before:
            a, b = _number(before.get(col)), _number(after.get(col))
            if a != b and (a is not None or b is not None):
                changes.append((emp, name, col, a, b))
    return changes, note, month


def _write_preview(path: Path, changes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["員工編號 Employee ID", "姓名 Name", "欄位 Column", "舊 Old", "新 New", "差額 Difference"])
        for emp, name, col, a, b in changes:
            w.writerow([emp, name, col, "" if a is None else a, "" if b is None else b, (b or 0) - (a or 0)])


# ---------- commands ----------

def init(config_path: str | Path, by: str, approved_by: str, now: datetime | None = None) -> None:
    for scope in scopes_for(config_path):
        if read_log(scope):
            raise PayrollDataError(f"{scope.name} 已經啟用咗版本管理")
    for scope in scopes_for(config_path):
        files = scope.working_files()
        _store(scope, "v0001", files)
        _check_four_eyes(by, approved_by)
        _append(scope, {"action": "propose", "version": "v0001", "effective": FROM_BEGINNING, "base": None,
                        "source": "用戶", "reference": "", "reason": "啟用設定版本管理：現有設定做初始版本",
                        "by": by, "time": _now(now), "files": {k: _sha(c) for k, c in files.items()}})
        _append(scope, {"action": "approve", "version": "v0001", "by": approved_by, "time": _now(now)})


def _store(scope: Scope, version: str, files: dict[str, bytes]) -> None:
    d = scope.version_dir(version)
    if d.exists():
        shutil.rmtree(d)
    for rel, content in files.items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(content)


def _check_four_eyes(proposer: str, approver: str) -> None:
    if not approver.strip():
        raise PayrollDataError("要寫審批人")
    if approver.strip() == proposer.strip():
        raise PayrollDataError(f"審批人唔可以係修改人（{approver}）：四眼原則，要另一個人批")


def _scope(config_path, name: str) -> Scope:
    client, statutory = scopes_for(config_path)
    if name in ("client", client.name):
        return client
    if name == STATUTORY:
        return statutory
    raise PayrollDataError(f"未知範圍 {name}（client 或 statutory）")


def propose(config_path: str | Path, scope_name: str, by: str, source: str, reason: str,
            reference: str = "", effective: str | None = "", data_dir: str | Path = "data",
            output_dir: str | Path = "output", preview_period: str | None = None,
            now: datetime | None = None, carry_later: bool = False) -> str:
    """Propose the scope's working copy as a new version. Returns the new version."""
    config_path = Path(config_path)
    scope = _scope(config_path, scope_name)
    if source not in SOURCES:
        raise PayrollDataError(f"指示來源要係 {' 或 '.join(SOURCES)}（目前：{source!r}）")
    if not reason.strip():
        raise PayrollDataError("要寫改動原因")
    if not by.strip():
        raise PayrollDataError("要寫修改人")
    eff = check_effective(effective) if effective != "" else default_effective(data_dir, scope)
    versions = versions_of(scope)
    if not versions:
        raise PayrollDataError(f"{scope.name} 未啟用版本管理，請先 init")
    waiting = pending(versions)
    if waiting:
        raise PayrollDataError(f"{scope.name} 已經有 {short(waiting.version)} 等緊審批，一次只可以有一個提交")
    check_not_retroactive(eff, data_dir, scope)
    base = in_force(versions, eff)
    if base is None:
        raise PayrollDataError(f"{scope.name} 冇 {effective_text(eff)} 適用嘅已批版本做基礎")
    old, new = files_of(scope, base.version), scope.working_files()
    changes = diff(old, new)
    if not changes:
        raise PayrollDataError(f"{scope.name} 同 {effective_text(eff)} 適用嘅版本 {short(base.version)} 比較冇改動，唔使提交")
    _check_config(config_path, scope, new, eff)
    # rows of a later version the working copy carries back (checkout the month first)
    # a working copy built from a later version would carry all of that version's changes back
    later_only = [] if carry_later else next(
        (later for v in _later_versions(versions, eff)
         if (later := diff(old, files_of(scope, v.version))) and set(later) <= set(changes)), [])
    if later_only:
        raise PayrollDataError(
            "工作檔包括咗較遲生效版本嘅內容，會帶返去 " + effective_text(eff) + "：" +
            "；".join(c.text() for c in later_only[:5]) + "。請先 checkout 該月份嘅版本再改；如果真係要提早用嗰啲改動，提交時加 --carry-later")
    period = preview_period or eff or datetime.now(TAIPEI).strftime("%Y-%m")
    impact, note, period = preview(config_path, scope, old, new, period, Path(data_dir), eff)
    version = _next_version(versions)
    _store(scope, version, new)
    _append(scope, {"action": "propose", "version": version, "effective": eff, "base": base.version,
                    "source": source, "reference": reference, "reason": reason, "by": by, "time": _now(now),
                    "files": {k: _sha(c) for k, c in new.items()}})
    print(f"已提交 {scope.name} {short(version)}（生效：{effective_text(eff)}，基於 {short(base.version)}），等審批")
    print("改動對比：")
    for c in changes:
        print("  " + c.text())
    report = Path(output_dir) / f"config_preview_{scope.name}_{short(version)}.csv"
    _write_preview(report, impact)
    if note:
        print(f"注意：{note}")
    if impact:
        people = sorted({c[0] for c in impact} - {"合計 Total"})
        print(f"影響預覽（{period}）：{len(people)} 位員工有金額改變，明細 {report}")
        for emp, name, col, a, b in impact:
            print(f"  {emp} {name} {col}：{a if a is not None else '（冇）'} → {b if b is not None else '（冇）'}"
                  f"（{(b or 0) - (a or 0):+}）")
    elif not note or "冇預覽" not in note:
        print(f"影響預覽（{period}）：冇金額改變")
    return version


def _other_files(config_path: Path, scope: Scope, effective: str | None) -> dict[str, bytes]:
    """The other scope's files in force for the effective month."""
    other = [s for s in scopes_for(config_path) if s.name != scope.name][0]
    v = in_force(versions_of(other), effective)
    return files_of(other, v.version) if v else other.working_files()


def _check_config(config_path: Path, scope: Scope, files: dict[str, bytes], effective: str | None) -> None:
    """The new files must pass every config check payroll makes."""
    from payroll.calculate import load_config
    other_files = _other_files(config_path, scope, effective)
    with tempfile.TemporaryDirectory() as tmp:
        for rel, content in {**other_files, **files}.items():
            (Path(tmp) / rel).parent.mkdir(parents=True, exist_ok=True)
            (Path(tmp) / rel).write_bytes(content)
        try:
            load_config(Path(tmp) / config_path.name)
        except (PayrollDataError, KeyError, ValueError, TypeError) as error:
            raise PayrollDataError(f"新設定唔通過檢查，唔可以提交：{error}")


def approve(config_path: str | Path, scope_name: str, by: str, data_dir: str | Path = "data",
            now: datetime | None = None) -> str:
    scope = _scope(config_path, scope_name)
    versions = versions_of(scope)
    p = pending(versions)
    if p is None:
        raise PayrollDataError(f"{scope.name} 冇等緊審批嘅提交（已批或者已拒絕嘅唔可以再批）")
    _check_four_eyes(p.proposed_by, by)
    check_not_retroactive(p.effective, data_dir, scope)
    _check_config(Path(config_path), scope, files_of(scope, p.version), p.effective)
    base_now = in_force(versions, p.effective)
    if base_now is None or base_now.version != p.base:
        raise PayrollDataError(
            f"{short(p.version)} 提交之後，{effective_text(p.effective)} 適用嘅版本已經變咗"
            f"（{short(base_now.version) if base_now else '冇'}），請拒絕再重新提交")
    changes = diff(files_of(scope, p.base), files_of(scope, p.version))
    for later in _later_versions(versions, p.effective):
        missing = missing_in(files_of(scope, later.version), changes)
        if missing:
            raise PayrollDataError(
                f"{effective_text(later.effective)} 起生效嘅 {short(later.version)} 冇包括今次改動（"
                + "；".join(c.text() for c in missing[:5])
                + f"）。批咗之後 {effective_text(later.effective)} 起會變返舊設定。請先拒絕 {short(p.version)}，"
                f"為 {effective_text(later.effective)} 提交一個包括今次改動嘅版本並批咗，再重新提交 {effective_text(p.effective)} 嘅改動")
    _append(scope, {"action": "approve", "version": p.version, "by": by, "time": _now(now)})
    print(f"已批 {scope.name} {short(p.version)}（生效：{effective_text(p.effective)}）")
    return p.version


def reject(config_path: str | Path, scope_name: str, by: str, reason: str, now: datetime | None = None) -> str:
    scope = _scope(config_path, scope_name)
    versions = versions_of(scope)
    p = pending(versions)
    if p is None:
        raise PayrollDataError(f"{scope.name} 冇等緊審批嘅提交")
    if not reason.strip():
        raise PayrollDataError("拒絕要寫原因")
    _check_four_eyes(p.proposed_by, by)
    _append(scope, {"action": "reject", "version": p.version, "by": by, "time": _now(now), "reason": reason})
    scope.write_working(files_of(scope, latest_approved(versions).version))
    print(f"已拒絕 {scope.name} {short(p.version)}；工作檔已還原")
    return p.version


def latest_approved(versions: dict[str, Version]) -> Version:
    """The version with the latest effective month (the working copy normally equals it)."""
    return max(approved(versions), key=lambda v: (_eff_key(v.effective), v.seq))


def checkout(config_path: str | Path, scope_name: str, period: str | None) -> str:
    scope = _scope(config_path, scope_name)
    versions = versions_of(scope)
    if pending(versions):
        raise PayrollDataError(f"{scope.name} 有提交等緊審批，請先處理")
    v = latest_approved(versions) if period is None else in_force(versions, check_effective(period))
    if v is None:
        raise PayrollDataError(f"{scope.name} 冇 {period} 適用嘅版本")
    scope.write_working(files_of(scope, v.version))
    print(f"工作檔已換成 {scope.name} {short(v.version)}（生效：{effective_text(v.effective)}）")
    return v.version


def history_lines(config_path: str | Path, scope_name: str) -> list[str]:
    scope = _scope(config_path, scope_name)
    versions_of(scope)  # checks the log and files
    lines = []
    for e in read_log(scope):
        text = f"{e['time']} {ACTION_TEXT[e['action']]} {short(e['version'])} {e['by']}"
        if e["action"] == "propose":
            text += (f"（生效 {effective_text(e['effective'])}；來源 {e['source']}"
                     + (f"；參考 {e['reference']}" if e.get("reference") else "") + f"；原因 {e['reason']}）")
        elif e["action"] == "close":
            text = f"{e['time']} 入帳 {e['period']}（{e['client']}：{_versions_text(e['versions'])}）"
        elif e.get("reason"):
            text += f"（原因 {e['reason']}）"
        lines.append(text)
    return lines


def _version_id(text: str) -> str:
    return f"v{int(text.lstrip('vV')):04d}"


def diff_versions(config_path: str | Path, scope_name: str, a: str, b: str) -> list[Change]:
    scope = _scope(config_path, scope_name)
    versions = versions_of(scope)
    for v in (a, b):
        if _version_id(v) not in versions:
            raise PayrollDataError(f"{scope.name} 冇版本 {v}")
    return diff(files_of(scope, _version_id(a)), files_of(scope, _version_id(b)))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="設定管理：版本、生效月份、審批、修改紀錄")
    parser.add_argument("command", choices=["init", "propose", "approve", "reject", "checkout", "history", "diff"])
    parser.add_argument("--config", default="config/client_demo.json")
    parser.add_argument("--scope", default="client", help="client（客戶設定＋行事曆）或 statutory（法定費率表）")
    parser.add_argument("--by", default="", help="做呢個動作嘅人")
    parser.add_argument("--approved-by", default="", help="init 用：初始版本嘅審批人")
    parser.add_argument("--source", default="", help="指示來源：客戶 或 用戶")
    parser.add_argument("--reference", default="", help="指示參考，例如 email 日期同主旨")
    parser.add_argument("--reason", default="")
    parser.add_argument("--effective", default="", help="由邊個計薪月份起用（YYYY-MM；唔填 = 下一個未入帳月份）")
    parser.add_argument("--month", help="checkout 用：換成呢個計薪月份適用嘅版本（唔填 = 最遲生效嗰個）")
    parser.add_argument("--preview-period", help="影響預覽用邊個月份試算（預設生效月份）")
    parser.add_argument("--carry-later", action="store_true",
                        help="propose 用：明知工作檔包括較遲生效版本嘅改動，都要提早用")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--output-dir", default="output")
    parser.add_argument("versions", nargs="*", help="diff 用：兩個版本，例如 v1 v3")
    args = parser.parse_args(argv)
    if args.command == "init":
        init(args.config, args.by, args.approved_by)
        print("已啟用設定版本管理（v1，由最初生效）")
    elif args.command == "propose":
        propose(args.config, args.scope, args.by, args.source, args.reason, args.reference, args.effective,
                args.data_dir, args.output_dir, args.preview_period, carry_later=args.carry_later)
    elif args.command == "approve":
        approve(args.config, args.scope, args.by, args.data_dir)
    elif args.command == "reject":
        reject(args.config, args.scope, args.by, args.reason)
    elif args.command == "checkout":
        checkout(args.config, args.scope, args.month)
    elif args.command == "history":
        print("\n".join(history_lines(args.config, args.scope)))
    elif args.command == "diff":
        if len(args.versions) != 2:
            raise PayrollDataError("diff 要兩個版本，例如 v1 v3")
        for c in diff_versions(args.config, args.scope, *args.versions):
            print(c.text())


if __name__ == "__main__":
    import sys
    try:
        main()
    except PayrollDataError as error:
        print(f"錯誤：{error}", file=sys.stderr)
        sys.exit(1)
