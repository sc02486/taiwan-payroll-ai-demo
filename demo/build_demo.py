"""Build the data of the LinkedIn demo (v2) from the real program (全部假資料).

Every amount on the page, the PDF and the video comes from here. The script copies the demo data to a
scratch folder and plays a month of payroll outsourcing:

  1. November 2026 is closed (with fixed allowances).
  2. The payroll team keys this month's allowance table and overtime sheet (人手輸入).
  3. Email 1 from the client: the AI lists the instructions, the program checks each one; the ones it
     accepts are approved by a person, the others are stopped with the reason (unknown person, overtime
     sent by email, leave type the system does not pay, a closed month corrected through 前期調整).
  4. Trial run v1.
  5. Email 2 (a late change): checked, approved, trial run v2; the page shows what changed v1 -> v2.
  6. Close (入帳) v3: register (Excel + PDF), payslips with year to date, bank file, GL, versions.

The AI reading step uses demo/sample_extraction*.json, written in advance for this demo (the page says
so); everything after it is the program's own output. Nothing in data/ or config/ of the repo changes.

    python demo/build_demo.py
"""
from __future__ import annotations

import csv
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from openpyxl import load_workbook  # noqa: E402

from payroll import instructions as ins  # noqa: E402
from payroll.calculate import load_config, main as payroll_main  # noqa: E402
from payroll.work_calendar import WorkCalendar  # noqa: E402

DEMO = ROOT / "demo"
# English for the GL descriptions that are not pay items (employer premiums, net pay); see payroll/gl.py
GL_LABELS_EN = {"勞保（雇主）": "Labour insurance (employer)", "就保（雇主）": "Employment insurance (employer)",
                "職災保險（雇主）": "Occupational accident insurance (employer)",
                "工資墊償基金（雇主）": "Wage arrears fund (employer)", "健保（雇主）": "Health insurance (employer)",
                "勞退（雇主）": "Labour pension (employer)",
                "二代健保補充保費（雇主）": "NHI supplementary premium (employer)",
                "實發薪資": "Net pay", "員工欠款（實發負數）": "Owed by employee (negative net pay)"}
SITE = DEMO / "site"
SHOTS = DEMO / "shots"
EMPTY = {k: None for k in ins.INSTRUCTION_SCHEMA["properties"]["instructions"]["items"]["required"]}
EMAILS = [
    ("sample_email.txt", "sample_extraction.json", datetime(2026, 12, 18, 9, 30), "12 月薪資指令"),
    ("sample_email_2.txt", "sample_extraction_2.json", datetime(2026, 12, 22, 16, 10), "補充：12 月薪資"),
]
ALLOWANCES = [  # the client's fixed allowances, keyed by the payroll team (data/allowances.csv)
    ("E001", "DUTY_ALLOW", 5000), ("E003", "DUTY_ALLOW", 8000), ("E006", "DUTY_ALLOW", 10000),
    ("E002", "TRANSPORT_ALLOW", 2000), ("E005", "TRANSPORT_ALLOW", 1500), ("E008", "TRANSPORT_ALLOW", 1500),
] + [(f"E{n:03d}", "MEAL", 3000) for n in range(1, 12)]


def rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, header: list[str], body: list[list]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(body)


def working_days(calendar: WorkCalendar, first: date, last: date) -> list[date]:
    out, d = [], first
    while d <= last:
        if calendar.non_working_reason(d) is None:
            out.append(d)
        d += timedelta(days=1)
    return out


def days_off(calendar: WorkCalendar, first: date, last: date) -> list[date]:
    out, d = [], first
    while d <= last:
        if calendar.non_working_reason(d) is not None and calendar.holiday_name(d) is None and d.weekday() == 5:
            out.append(d)  # Saturdays (休息日), not national holidays
        d += timedelta(days=1)
    return out


def overtime_rows(calendar: WorkCalendar) -> list[list]:
    """E007 works 4 hours on 12 working days (48 h: over the 46-hour monthly limit, so 2 hours are taxed and
    the register flags it); E005 a few evenings; E008 one Saturday."""
    days = working_days(calendar, date(2026, 12, 1), date(2026, 12, 23))
    body = [["E007", d.isoformat(), "weekday", "4", "年結"] for d in days[:12]]
    body += [["E005", d.isoformat(), "weekday", h, "盤點"] for d, h in zip(days[8:11], ("2", "3", "2.5"))]
    body += [["E008", days_off(calendar, date(2026, 12, 1), date(2026, 12, 20))[0].isoformat(), "rest_day", "6",
              "週六出貨"]]
    return body


def send(inbox: Path, text: str, when: datetime, subject: str) -> None:
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "hr@demo-client.test", "payroll@outsourcer.test", subject
    m["Date"] = when.strftime("%a, %d %b %Y %H:%M:%S +0800")
    m.set_content(text)
    (inbox / f"mail_{when:%m%d%H%M}.eml").write_bytes(bytes(m))


def read_register(path: Path) -> dict:
    """The register as the client sees it in Excel: bands, headers, rows, reconciliation."""
    ws = load_workbook(path).worksheets[0]
    bands, current = [], None
    headers = [c.value for c in ws[3]]
    for c in ws[2][:len(headers)]:
        current = c.value or current
        bands.append(current)
    body, recon = [], []
    for r in ws.iter_rows(min_row=4, values_only=True):
        if r[0] == "對帳 Reconciliation":
            recon.append([r[1], int(r[2])])
        elif any(v not in (None, "") for v in r):
            body.append([int(v) if isinstance(v, (int, float)) and float(v).is_integer() else
                         (float(v) if isinstance(v, float) else v) for v in r[:len(headers)]])
    split = [list(r) for r in load_workbook(path).worksheets[1].iter_rows(min_row=2, values_only=True)]
    return {"title": ws["A1"].value, "bands": bands, "headers": headers, "rows": body, "recon": recon,
            "tax_split": [[int(v) if isinstance(v, (int, float)) else v for v in r] for r in split]}


def pdf_png(pdf: Path, target: Path, page: int = 1, dpi: int = 110) -> str:
    subprocess.run(["pdftoppm", "-png", "-r", str(dpi), "-f", str(page), "-l", str(page), "-singlefile",
                    str(pdf), str(target)], check=True)
    return target.with_suffix(".png").name


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix="payroll-demo-"))
    cfg_dir = work / "config"
    shutil.copytree(ROOT / "config", cfg_dir, ignore=shutil.ignore_patterns("history"))
    cfg = cfg_dir / "client_demo.json"
    config = load_config(cfg)
    calendar = WorkCalendar(config, cfg_dir)
    data = work / "data"
    shutil.copytree(ROOT / "data", data, ignore=shutil.ignore_patterns("snapshots", "__pycache__"))
    write_csv(data / "allowances.csv", ["employee_id", "pay_item", "amount", "effective_from", "note"],
              [[e, item, a, "2026-11", "客戶固定津貼"] for e, item, a in ALLOWANCES])
    ot = overtime_rows(calendar)
    write_csv(data / "overtime_2026-12.csv", ["employee_id", "date", "type", "hours", "note"], ot)
    quiet = ["--config", str(cfg), "--data-dir", str(data)]
    out = work / "out"
    payroll_main(["--period", "2026-11", *quiet, "--output-dir", str(out), "--close"])

    inbox = work / "inbox"
    inbox.mkdir()
    rounds, registers = [], []
    for n, (mail, extraction, when, subject) in enumerate(EMAILS, start=1):
        text = (DEMO / mail).read_text(encoding="utf-8")
        send(inbox, text, when, subject)
        recorded = json.loads((DEMO / extraction).read_text(encoding="utf-8"))
        extracted = [{**EMPTY, "description": "", "confidence": "high", **i} for i in recorded]
        result = ins.ingest(inbox, data, cfg, extractor=lambda t, c, x=extracted: x, now=when)
        checks = []
        for iid, instr, problems, warnings in result.extracted:
            if not problems:
                ins.approve(data, cfg, iid, by="示範審批人 Demo approver", confirm_duplicate=bool(warnings),
                            now=when + timedelta(minutes=20))
            checks.append({"description": instr["description"], "source": instr["source"], "type": instr["type"],
                           "ok": not problems, "problems": problems, "warnings": list(warnings),
                           "needs_human": instr.get("needs_human")})
        payroll_main(["--period", "2026-12", *quiet, "--output-dir", str(out)])
        registers.append({r["員工編號 Employee ID"]: r for r in rows(out / "payroll_register_2026-12.csv")})
        rounds.append({"subject": subject, "sent": when.isoformat(timespec="minutes"), "email": text,
                       "checks": checks})

    # what changed between trial v1 and v2 (both computed by the program; compared here cell by cell)
    v1, v2 = registers
    changes = []
    for emp_id, r2 in v2.items():
        r1 = v1.get(emp_id, {})
        for col, value in r2.items():
            if col in ("備註 Remarks",) or r1.get(col, "") == value:
                continue
            changes.append({"id": emp_id, "name": r2.get("姓名 Name", ""), "column": col,
                            "before": r1.get(col, ""), "after": value})

    payroll_main(["--period", "2026-12", *quiet, "--output-dir", str(out), "--close"])

    reg = read_register(out / "payroll_register_2026-12.xlsx")
    SITE.mkdir(parents=True, exist_ok=True)
    SHOTS.mkdir(parents=True, exist_ok=True)
    for old in SITE.glob("*.png"):
        old.unlink()
    images = {
        "register_pdf": pdf_png(out / "payroll_register_2026-12.pdf", SITE / "register-p1", 1, 120),
        "payslip_overtime": pdf_png(out / "payslips_2026-12" / "E007.pdf", SITE / "payslip-e007"),
        "payslip_bonus": pdf_png(out / "payslips_2026-12" / "E001.pdf", SITE / "payslip-e001"),
    }
    shutil.copy(out / "payroll_register_2026-12.xlsx", SHOTS / "payroll_register_2026-12.xlsx")
    shutil.copy(out / "payroll_register_2026-12.pdf", SHOTS / "payroll_register_2026-12.pdf")
    for emp_id in ("E001", "E007"):
        shutil.copy(out / "payslips_2026-12" / f"{emp_id}.pdf", SHOTS / f"payslip_{emp_id}.pdf")

    with open(out / "gl_journal_2026-12.csv", encoding="utf-8-sig", newline="") as f:
        f.readline()
        gl = list(csv.DictReader(f))
    # one row per account and side (an account with both, such as salary expense less leave deducted,
    # shows two rows), with what each row is made of from the GL description column
    english = {i["name_zh"]: i["name_en"] for i in config["pay_items"]} | GL_LABELS_EN
    accounts = {}
    for r in gl:
        if not (r.get("科目代碼 Account") or "").strip():
            continue  # the total line
        debit, credit = int(r["借方 Debit"] or 0), int(r["貸方 Credit"] or 0)
        key = (r["科目代碼 Account"], r["科目名稱 Account Name"], "D" if debit else "C")
        row = accounts.setdefault(key, {"amount": 0, "items": []})
        row["amount"] += debit or credit
        for item in r["摘要 Description"].partition("：")[2].split("、"):
            if item and item not in row["items"]:
                row["items"].append(item)
    gl_lines = [{"account": a, "name": n, "debit": v["amount"] if side == "D" else 0,
                 "credit": v["amount"] if side == "C" else 0, "items": v["items"],
                 "items_en": [english.get(i, i) for i in v["items"]]}
                for (a, n, side), v in accounts.items()]
    versions = rows(out / "versions_2026-12" / "log.csv")
    version_rows = [{"version": v["version"], "type": v["run_type"], "action": v["action"], "net": v["net_total"],
                     "at": v["recorded_at"]} for v in versions]
    overtime = [{"id": r[0], "date": r[1], "type": r[2], "hours": r[3]} for r in ot]
    tests = subprocess.run([sys.executable, "-m", "pytest", "-q", "--co"], cwd=ROOT, capture_output=True, text=True)
    count = next((l.split()[0] for l in tests.stdout.splitlines() if "collected" in l), "")

    payload = {
        "period": "2026-12", "rounds": rounds, "changes": changes, "register": reg, "images": images,
        "allowances": [{"id": e, "item": i, "amount": a} for e, i, a in ALLOWANCES], "overtime": overtime,
        "gl": gl_lines, "versions": version_rows, "tests": count,
        "files": sorted(p.name for p in out.iterdir() if p.is_file() and "2026-12" in p.name),
        "built": "由 demo/build_demo.py 用真程式計出（全部假資料）",
    }
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    (SITE / "data.json").write_text(text, encoding="utf-8")
    (SITE / "data.js").write_text("window.DEMO = " + text + ";\n", encoding="utf-8")
    summary = {"checks": [[c["ok"], c["description"], c["problems"]] for r in rounds for c in r["checks"]],
               "changes": changes, "recon": reg["recon"], "versions": version_rows, "tests": count}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    shutil.rmtree(work)


if __name__ == "__main__":
    main()
