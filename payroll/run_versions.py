"""Versions of the files given to the client (用戶決定: every run is kept as v1, v2, v3 …).

Every payroll run (trial or close) copies the payslips, the bank files and the GL journal it made
into output/versions_YYYY-MM/vNNNN_試算 (or _入帳). An older version is never changed or removed.
output/payslips_YYYY-MM, bank_YYYY-MM.* and gl_journal_YYYY-MM.csv stay as the latest run's copy.
Uploading a bank file is the client's job; we record which version was given to the client
(`python -m payroll.run_versions sent ...`).

A version is prepared in a hidden folder first (prepare_version) and only becomes vNNNN when the run
has finished (commit_version), so a run that stops leaves no half version.

Each version folder has manifest.csv (file, bytes, SHA-256). output/versions_YYYY-MM/log.csv has one
row per event (計薪 = a run, 已交客戶 = given to the client, 入帳未完成 = a close whose files could not
be finished); each row carries its own SHA-256 and the one of the row before it. At the start of a run
the log, the version numbers, the folders and every file's SHA-256 are checked: anything changed,
removed or added outside the program stops the run.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from payroll.chain_log import append_chain, read_chain
from payroll.common import PayrollDataError, parse_period

LOG_FIELDS = ["version", "recorded_at", "action", "run_type", "employees", "net_total", "config_versions",
              "manifest_sha256", "by", "note", "previous_row_sha256", "row_sha256"]
ACTION_RUN, ACTION_SENT, ACTION_INCOMPLETE = "計薪", "已交客戶", "入帳未完成"
FOLDER = re.compile(r"^v(\d{4})_(試算|入帳)$")


def versions_dir(out_dir, period: str) -> Path:
    return Path(out_dir) / f"versions_{period}"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_manifest(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def read_log(out_dir, period: str) -> list[dict]:
    """The version log, checked against the version folders. Stops on anything changed outside the program."""
    root = versions_dir(out_dir, period)
    path = root / "log.csv"
    folders = {int(m.group(1)): p for p in (root.iterdir() if root.exists() else [])
               if p.is_dir() and (m := FOLDER.match(p.name))}
    if not path.exists():
        if folders:
            raise PayrollDataError(f"{root} 有版本資料夾但冇 log.csv（版本紀錄被刪？），請檢查")
        return []
    rows = read_chain(path, LOG_FIELDS)
    runs = []
    for row in rows:
        if row["action"] == ACTION_RUN:
            runs.append(row)
    for n, row in enumerate(runs, start=1):
        if row["version"] != str(n):
            raise PayrollDataError(f"{path} 版本號唔連續（第 {n} 版搵唔到），紀錄被刪過？")
        folder = folders.get(n)
        if folder is None or folder.name != f"v{n:04d}_{row['run_type']}":
            raise PayrollDataError(f"第 {n} 版資料夾 v{n:04d}_{row['run_type']} 唔見咗，請檢查")
        manifest = folder / "manifest.csv"
        if not manifest.exists() or _sha256(manifest) != row["manifest_sha256"]:
            raise PayrollDataError(f"第 {n} 版 manifest.csv 唔見咗或者被改過，請檢查")
        listed = set()
        for entry in _read_manifest(manifest):
            f = folder / entry["file"]
            listed.add(entry["file"])
            if not f.exists() or _sha256(f) != entry["sha256"]:
                raise PayrollDataError(f"第 {n} 版檔案 {entry['file']} 唔見咗或者被改過，請檢查")
        added = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")
                       if p.is_file() and p.name != "manifest.csv" and p.relative_to(folder).as_posix() not in listed)
        if added:
            raise PayrollDataError(f"第 {n} 版多咗冇紀錄嘅檔案 {', '.join(added)}，請檢查")
    extra = sorted(set(folders) - set(range(1, len(runs) + 1)))
    if extra:
        raise PayrollDataError(f"{root} 有冇紀錄嘅版本資料夾 {', '.join(folders[n].name for n in extra)}，請檢查")
    known = {r["version"] for r in runs}
    for row in rows:
        if row["action"] == ACTION_SENT and row["version"] not in known:
            raise PayrollDataError(f"{path}：已交客戶嘅第 {row['version']} 版唔存在")
    return rows


def _append(out_dir, period: str, rows: list[dict], row: dict) -> None:
    append_chain(versions_dir(out_dir, period) / "log.csv", LOG_FIELDS, rows, row)


@dataclass
class StagedVersion:
    out_dir: Path
    period: str
    run_type: str
    folder: Path  # hidden folder, renamed to vNNNN_<run_type> by commit_version
    manifest_sha256: str
    bytes: int


def staging_dir(out_dir, period: str) -> Path:
    return versions_dir(out_dir, period) / ".staging"


def prepare_version(out_dir, period: str, run_type: str, files: list[tuple[Path | None, str]]) -> StagedVersion:
    """Copy this run's files (src, name in the version; a folder is copied whole) into a hidden folder."""
    staging = staging_dir(out_dir, period)
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        copied = []
        for src, name in files:
            if src is None or not Path(src).exists():
                continue
            src, dest = Path(src), staging / name
            if src.is_dir():
                shutil.copytree(src, dest)
                copied += sorted(p for p in dest.rglob("*") if p.is_file())
            else:
                shutil.copy2(src, dest)
                copied.append(dest)
        manifest = staging / "manifest.csv"
        with open(manifest, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["file", "bytes", "sha256"])
            for p in copied:
                writer.writerow([p.relative_to(staging).as_posix(), p.stat().st_size, _sha256(p)])
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    size = sum(p.stat().st_size for p in staging.rglob("*") if p.is_file())
    return StagedVersion(Path(out_dir), period, run_type, staging, _sha256(manifest), size)


def commit_version(staged: StagedVersion, employees: int, net_total, config_versions=None,
                   now: datetime | None = None) -> Path:
    """Make the prepared folder the next version and log it."""
    rows = read_log(staged.out_dir, staged.period)
    number = sum(1 for r in rows if r["action"] == ACTION_RUN) + 1
    folder = versions_dir(staged.out_dir, staged.period) / f"v{number:04d}_{staged.run_type}"
    staged.folder.rename(folder)
    _append(staged.out_dir, staged.period, rows, {
        "version": number, "recorded_at": (now or datetime.now()).isoformat(timespec="seconds"),
        "action": ACTION_RUN, "run_type": staged.run_type, "employees": employees, "net_total": net_total,
        "config_versions": json.dumps(config_versions or {}, ensure_ascii=False, sort_keys=True),
        "manifest_sha256": staged.manifest_sha256})
    return folder


def record_incomplete_close(out_dir, period: str, reason: str) -> bool:
    """A close whose records were saved but whose files could not be finished (用戶決定: record it)."""
    try:
        rows = read_log(out_dir, period)
    except PayrollDataError:
        rows = None
    if rows is None:
        return False  # the log itself is broken: the caller says it could not be recorded
    versions_dir(out_dir, period).mkdir(parents=True, exist_ok=True)
    _append(out_dir, period, rows, {"recorded_at": datetime.now().isoformat(timespec="seconds"),
                                    "action": ACTION_INCOMPLETE, "run_type": "入帳", "note": reason[:300]})
    return True


def record_sent(out_dir, period: str, version: int, by: str, note: str = "",
                now: datetime | None = None) -> None:
    """Record that a version was given to the client."""
    if not by.strip():
        raise PayrollDataError("要填 --by（邊個交俾客戶）")
    rows = read_log(out_dir, period)
    run = next((r for r in rows if r["action"] == ACTION_RUN and r["version"] == str(version)), None)
    if run is None:
        raise PayrollDataError(f"{period} 冇第 {version} 版")
    _append(out_dir, period, rows, {"version": version, "recorded_at": (now or datetime.now()).isoformat(timespec="seconds"),
                                    "action": ACTION_SENT, "run_type": run["run_type"], "by": by.strip(),
                                    "note": note.strip()})


def check_free_space(out_dir, needed_bytes: int) -> None:
    """Stop before a close locks anything if the disk may not hold what is still to be written."""
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(out_dir).free
    if free < needed_bytes:
        raise PayrollDataError(f"硬碟位唔夠（剩 {free // 1_000_000} MB，要 {needed_bytes // 1_000_000} MB），"
                               "未入帳，請清走啲檔再入帳")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="檔案版本紀錄")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("sent", help="記錄邊個版本交咗俾客戶")
    s.add_argument("--period", required=True)
    s.add_argument("--version", type=int, required=True)
    s.add_argument("--by", required=True)
    s.add_argument("--note", default="")
    s.add_argument("--output-dir", default="output")
    h = sub.add_parser("history", help="列出版本紀錄")
    h.add_argument("--period", required=True)
    h.add_argument("--output-dir", default="output")
    args = parser.parse_args(argv)
    parse_period(args.period)
    if args.command == "sent":
        record_sent(args.output_dir, args.period, args.version, args.by, args.note)
        print(f"已記錄：{args.period} 第 {args.version} 版交咗俾客戶（{args.by}）")
    else:
        for r in read_log(args.output_dir, args.period):
            print(f"v{r['version'] or '-'} {r['recorded_at']} {r['action']} {r['run_type']} "
                  f"{r['employees']} 人 實發 {r['net_total']} {r['by']} {r['note']}".rstrip())


if __name__ == "__main__":
    import sys
    try:
        main()
    except PayrollDataError as error:
        print(f"錯誤：{error}", file=sys.stderr)
        sys.exit(1)
