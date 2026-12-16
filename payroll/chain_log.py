"""Append-only CSV logs whose rows are chained by SHA-256 (版本紀錄、email 存檔、指令紀錄 share this).

Each row carries the SHA-256 of the row before it (previous_row_sha256) and its own (row_sha256),
so a row that is changed, removed or put in another order shows when the log is read.
Limit: with no outside anchor, removing the last rows of the file cannot be told apart from never
having written them; each user of this module adds its own checks (version folders, archived files).
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

from payroll.common import PayrollDataError

CHAIN_FIELDS = ["previous_row_sha256", "row_sha256"]


def row_hash(row: dict, fields: list[str]) -> str:
    values = [row.get(f, "") for f in fields if f != "row_sha256"]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).hexdigest()


def read_chain(path: Path, fields: list[str]) -> list[dict]:
    """Rows of the log (none if the file does not exist); stops on anything changed outside the program."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != fields:
                raise PayrollDataError(f"{path} 欄位唔啱（紀錄被改過？），請檢查")
            rows = list(reader)
    except UnicodeDecodeError:
        raise PayrollDataError(f"{path} 唔係 UTF-8（可能用 Excel 另存過），紀錄唔可以改，請用返原本嘅檔")
    previous = ""
    for i, row in enumerate(rows, start=2):
        if row["previous_row_sha256"] != previous or row["row_sha256"] != row_hash(row, fields):
            raise PayrollDataError(f"{path} 第 {i} 行對唔上（紀錄被改過或者刪過），請檢查")
        previous = row["row_sha256"]
    return rows


def append_chain(path: Path, fields: list[str], rows: list[dict], row: dict) -> dict:
    """Append one row after `rows` (as read_chain returned them); returns the row written."""
    path = Path(path)
    row = {f: str(row.get(f, "")) for f in fields}
    row["previous_row_sha256"] = rows[-1]["row_sha256"] if rows else ""
    row["row_sha256"] = row_hash(row, fields)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if new:
            writer.writeheader()
        writer.writerow(row)
    rows.append(row)
    return row
