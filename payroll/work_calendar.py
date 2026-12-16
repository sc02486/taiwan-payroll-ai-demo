"""Company work calendar: which days are working days, so leave is only taken on them.

Each client has one CSV file per calendar year (named by config
calendar.file_pattern, relative to the config file's folder). The file lists
only exceptions:
  holiday  - a day off (national holiday, 補假, or a company holiday)
  workday  - a weekly day off that is worked (補班 / 補行上班)
Days not listed follow calendar.weekly_days_off (for example Sat and Sun).
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from payroll.common import PayrollDataError
from payroll.leave import LEAVE_TYPE_LABELS

WEEKDAY_CODES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
WEEKDAY_LABELS = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]
DAY_TYPES = {"holiday", "workday"}
CALENDAR_FIELDS = ["date", "type", "name"]


@dataclass(frozen=True)
class CalendarDay:
    day_type: str  # "holiday" or "workday"
    name: str


def validate_calendar_config(config: dict) -> None:
    cal = config.get("calendar")
    if not isinstance(cal, dict):
        raise PayrollDataError("設定檔缺少 calendar（公司行事曆）設定")
    pattern = cal.get("file_pattern")
    if not isinstance(pattern, str) or "{year}" not in pattern:
        raise PayrollDataError("calendar.file_pattern 必須是檔名，並包含 {year}")
    try:
        pattern.format(year=2000)
    except (KeyError, IndexError, ValueError):
        raise PayrollDataError("calendar.file_pattern 只可以用 {year}，唔可以有其他大括號")
    days_off = cal.get("weekly_days_off")
    if not isinstance(days_off, list) or not days_off:
        raise PayrollDataError("calendar.weekly_days_off 必須列出每週休息日，例如 [\"Sat\", \"Sun\"]")
    bad = [d for d in days_off if d not in WEEKDAY_CODES]
    if bad:
        raise PayrollDataError(
            f"calendar.weekly_days_off 有未知的星期 {bad}（只可以用 {', '.join(WEEKDAY_CODES)}）"
        )
    if len(set(days_off)) != len(days_off):
        raise PayrollDataError("calendar.weekly_days_off 有重複的星期")
    if len(days_off) == 7:
        raise PayrollDataError("calendar.weekly_days_off 不可以每日都係休息日")


class WorkCalendar:
    """Reads a year's file the first time a date in that year is asked about."""

    def __init__(self, config: dict, config_dir: str | Path):
        validate_calendar_config(config)
        cal = config["calendar"]
        self.pattern = cal["file_pattern"]
        self.config_dir = Path(config_dir)
        self.days_off = {WEEKDAY_CODES.index(d) for d in cal["weekly_days_off"]}
        self._years: dict[int, dict[date, CalendarDay]] = {}

    def path_for(self, year: int) -> Path:
        return self.config_dir / self.pattern.format(year=year)

    def year(self, year: int) -> dict[date, CalendarDay]:
        if year not in self._years:
            self._years[year] = self._load(year)
        return self._years[year]

    def _load(self, year: int) -> dict[date, CalendarDay]:
        path = self.path_for(year)
        if not path.exists():
            raise PayrollDataError(f"缺少 {year} 年公司行事曆 {path}，請先加入該年行事曆")
        label = f"{year} 年公司行事曆 {path}"
        result: dict[date, CalendarDay] = {}
        seen: dict[date, int] = {}
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            missing = [c for c in CALENDAR_FIELDS if c not in (reader.fieldnames or [])]
            if missing:
                raise PayrollDataError(f"{label} 缺少欄位: {', '.join(missing)}")
            for line_no, row in enumerate(reader, start=2):
                where = f"{label} 第 {line_no} 行"
                raw = (row.get("date") or "").strip()
                try:
                    day = date.fromisoformat(raw)
                except ValueError:
                    raise PayrollDataError(f"{where}：日期格式錯誤 '{raw}'（應為 YYYY-MM-DD）")
                if day.year != year:
                    raise PayrollDataError(f"{where}：{day} 唔係 {year} 年")
                day_type = (row.get("type") or "").strip()
                if day_type not in DAY_TYPES:
                    raise PayrollDataError(f"{where}：type '{day_type}' 不明（只可以係 holiday 或 workday）")
                if day in seen:
                    raise PayrollDataError(f"{where}：{day} 同第 {seen[day]} 行重複")
                if day_type == "workday" and day.weekday() not in self.days_off:
                    raise PayrollDataError(
                        f"{where}：{day}（{WEEKDAY_LABELS[day.weekday()]}）本身係工作日，唔可以列做補班日 workday"
                    )
                seen[day] = line_no
                result[day] = CalendarDay(day_type, (row.get("name") or "").strip())
        return result

    def holiday_name(self, day: date) -> str | None:
        """The name of a listed holiday (national holiday, 補假 or company holiday); None otherwise."""
        entry = self.year(day.year).get(day)
        return (entry.name or "假期") if entry and entry.day_type == "holiday" else None

    def non_working_reason(self, day: date) -> str | None:
        """None for a working day; otherwise why it is a day off."""
        entry = self.year(day.year).get(day)
        weekly_off = day.weekday() in self.days_off
        if entry and entry.day_type == "workday":
            return None
        reasons = []
        if weekly_off:
            reasons.append(f"{WEEKDAY_LABELS[day.weekday()]}休息日")
        if entry and entry.day_type == "holiday":
            reasons.append(entry.name or "假期")
        return "、".join(reasons) or None


def _employed_on(employee, day: date) -> bool:
    from payroll.employment import employed_on
    return employed_on(employee, day)


def check_leave_dates(calendar: WorkCalendar, attendance: dict, adjustments: list, employees: dict) -> None:
    """Stop the run if any leave falls on a non-working day, listing every problem at once.

    attendance: employee_id -> leave records of this month.
    adjustments: prior-period corrections; rows with new_days = 0 only cancel
    leave and are not checked, so a wrong entry on a holiday can still be removed.
    """
    problems: list[str] = []
    for emp_id in sorted(attendance):
        for rec in sorted(attendance[emp_id], key=lambda r: (r.leave_date, r.leave_type)):
            if not _employed_on(employees[emp_id], rec.leave_date):
                continue
            reason = calendar.non_working_reason(rec.leave_date)
            if reason:
                problems.append(
                    f"出勤表：員工 {emp_id} {rec.leave_date} {LEAVE_TYPE_LABELS[rec.leave_type]} "
                    f"{rec.days} 日，呢日係{reason}，唔係工作日"
                )
    for adj in sorted(adjustments, key=lambda a: (a.employee_id, a.leave_date, a.leave_type)):
        if adj.new_days == 0:
            continue
        reason = calendar.non_working_reason(adj.leave_date)
        if reason:
            hint = ""
            if 0 < adj.old_days:
                hint = "；如要取消呢日嘅請假請將 new_days 改為 0，真正請假嗰日另加一行"
            problems.append(
                f"前期調整輸入表：員工 {adj.employee_id} {adj.leave_date} {LEAVE_TYPE_LABELS[adj.leave_type]} "
                f"改為 {adj.new_days} 日，呢日係{reason}，唔係工作日{hint}"
            )
    if problems:
        raise PayrollDataError(
            f"有 {len(problems)} 項請假日期唔係工作日，請客戶更正後再計：\n"
            + "\n".join(f"  {i}. {p}" for i, p in enumerate(problems, start=1))
        )
