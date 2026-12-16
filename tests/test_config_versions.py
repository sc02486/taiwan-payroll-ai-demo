"""設定管理：版本、生效月份、審批（四眼原則）、修改紀錄（防篡改）。"""

import csv
import json
import shutil
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from payroll import config_versions as cv
from payroll.calculate import main as payroll_main
from payroll.common import PayrollDataError

ROOT = Path(__file__).resolve().parent.parent
PL = "事假扣款 Personal Leave Deduction"
D = Decimal


def at(day, hour=10):
    return datetime(2026, 12, day, hour, tzinfo=cv.TAIPEI)


class Env:
    """A copy of config/ and data/ in a temporary folder, with versioning started."""

    def __init__(self, tmp_path, init=True):
        self.root = tmp_path
        self.config_dir = tmp_path / "config"
        shutil.copytree(ROOT / "config", self.config_dir, ignore=shutil.ignore_patterns(cv.HISTORY_DIR))
        self.data = tmp_path / "data"
        shutil.copytree(ROOT / "data", self.data, ignore=shutil.ignore_patterns("snapshots", "__pycache__"))
        self.config = self.config_dir / "client_demo.json"
        self.out = tmp_path / "out"
        if init:
            cv.init(self.config, "Claude", "用戶", now=at(1))

    def set(self, path, value):
        """Change one setting in the working copy; path like 'leave.personal_leave.deduction_ratio'."""
        data = json.loads(self.config.read_text(encoding="utf-8"))
        node = data
        *parents, last = path.split(".")
        for key in parents:
            node = node[key]
        node[last] = value
        self.config.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def calendar(self, year=2026):
        return self.config_dir / "calendars" / f"client_demo_{year}.csv"

    def add_holiday(self, row, year=2026):
        with open(self.calendar(year), "a", encoding="utf-8") as f:
            f.write(row + "\n")

    def propose(self, effective="", by="Claude", scope="client", now=None, **kw):
        kw.setdefault("source", "客戶")
        kw.setdefault("reason", "客戶 email 要求")
        return cv.propose(self.config, scope, by, effective=effective, data_dir=self.data, output_dir=self.out,
                          now=now or at(10), **kw)

    def approve(self, by="用戶", scope="client", now=None):
        return cv.approve(self.config, scope, by, data_dir=self.data, now=now or at(10, 11))

    def change(self, ratio, effective="", now=None, approve_at=None):
        self.set("leave.personal_leave.deduction_ratio", ratio)
        self.propose(effective, now=now)
        return self.approve(now=approve_at)

    def run(self, period, close=False):
        payroll_main(["--period", period, "--config", str(self.config), "--data-dir", str(self.data),
                      "--output-dir", str(self.out)] + (["--close"] if close else []))
        with open(self.out / f"payroll_register_{period}.csv", encoding="utf-8-sig", newline="") as f:
            return {r["員工編號 Employee ID"]: r for r in csv.DictReader(f)}

    def close_november(self):
        self.run("2026-11", close=True)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ---------- A. which version a pay month uses ----------

def test_no_version_history_uses_working_files(tmp_path, capsys):
    e = Env(tmp_path, init=False)
    assert e.run("2026-12")["E002"][PL] == "1500"
    assert "未啟用設定版本管理" in capsys.readouterr().out


def test_init_makes_v1_from_beginning_for_both_scopes(env):
    for scope in cv.scopes_for(env.config):
        versions = cv.versions_of(scope)
        assert list(versions) == ["v0001"]
        assert versions["v0001"].effective is None and versions["v0001"].status == "approved"
    with pytest.raises(PayrollDataError, match="已經啟用"):
        cv.init(env.config, "Claude", "用戶")


def test_init_needs_a_different_approver(tmp_path):
    e = Env(tmp_path, init=False)
    with pytest.raises(PayrollDataError, match="四眼原則"):
        cv.init(e.config, "Claude", "Claude")


def test_same_month_latest_approved_wins(env, capsys):
    env.close_november()
    env.change("0.5", now=at(10), approve_at=at(10, 12))
    env.change("0.75", now=at(11), approve_at=at(11, 12))
    assert env.run("2026-12")["E002"][PL] == "1125"  # 45000 / 30 × 1 × 0.75
    assert "client_demo v3，statutory v1" in capsys.readouterr().out


def test_in_force_tie_break_is_approval_order_not_version_number():
    v2 = cv.Version("v0002", "2026-12", "v0001", "客戶", "", "r", "Claude", "", {}, "approved", seq=3)
    v3 = cv.Version("v0003", "2026-12", "v0001", "客戶", "", "r", "Claude", "", {}, "approved", seq=2)
    v1 = cv.Version("v0001", None, None, "用戶", "", "r", "Claude", "", {}, "approved", seq=1)
    versions = {"v0001": v1, "v0002": v2, "v0003": v3}
    assert cv.in_force(versions, "2026-12").version == "v0002"
    assert cv.in_force(versions, "2026-11").version == "v0001"


def test_future_effective_version_waits_for_its_month(env, capsys):
    env.close_november()
    env.change("0.75")                       # v2 from 2026-12
    env.change("0.5", effective="2027-02")   # v3 from 2027-02
    assert env.run("2026-12")["E002"][PL] == "1125"
    assert "client_demo v2" in capsys.readouterr().out
    for period, version in (("2027-01", "v2"), ("2027-02", "v3")):  # (no 2027 health table yet: resolve only)
        assert cv.resolve_for_run(env.config, period, env.out).versions["client_demo"] == version


def test_from_beginning_version_covers_early_months(env):
    assert cv.resolve_for_run(env.config, "2020-01", env.out).versions == {"client_demo": "v1", "statutory": "v1"}


def test_closed_month_snapshot_keeps_its_config_and_versions(env):
    env.close_november()
    env.change("0.5")
    snap = json.loads((env.data / "snapshots" / "config_2026-11.json").read_text(encoding="utf-8"))
    assert snap["_versions"] == {"client_demo": "v1", "statutory": "v1"}
    assert snap["leave"]["personal_leave"]["deduction_ratio"] == "1"
    env.run("2026-12", close=True)
    snap = json.loads((env.data / "snapshots" / "config_2026-12.json").read_text(encoding="utf-8"))
    assert snap["_versions"] == {"client_demo": "v2", "statutory": "v1"}


def test_statutory_scope_has_its_own_versions(env, capsys):
    path = env.config_dir / "statutory" / "tw_labor_insurance.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["note"] = data["note"] + "（更新註解）"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    assert env.propose(scope="statutory", source="用戶") == "v0002"
    out = capsys.readouterr().out
    assert "statutory/tw_labor_insurance.json：note：" in out
    assert "冇金額改變" in out
    env.approve(scope="statutory")
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    assert env.propose() == "v0002"  # the client scope numbers on its own


# ---------- B. propose ----------

@pytest.mark.parametrize("effective", ["2026-11", "2026-10"])
def test_retroactive_effective_month_stops(env, effective):
    env.close_november()
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    with pytest.raises(PayrollDataError, match="2026-11 已入帳，不可追溯"):
        env.propose(effective)


def test_default_effective_month(env):
    assert cv.default_effective(env.data) is None  # nothing closed: from the beginning
    env.close_november()
    assert cv.default_effective(env.data) == "2026-12"
    env.run("2026-12", close=True)
    assert cv.default_effective(env.data) == "2027-01"


def test_from_beginning_proposal_allowed_when_nothing_closed(env):
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.propose()
    assert cv.pending(cv.versions_of(cv.scopes_for(env.config)[0])).effective is None


def test_propose_without_changes_stops(env):
    with pytest.raises(PayrollDataError, match="冇改動"):
        env.propose()


def test_propose_fails_config_check(env):
    env.set("rounding.method", "ROUND_NOWHERE")
    with pytest.raises(PayrollDataError, match="唔通過檢查"):
        env.propose()
    assert len(cv.read_log(cv.scopes_for(env.config)[0])) == 2  # nothing written


def test_propose_fails_when_new_calendar_puts_leave_on_holiday(env):
    env.close_november()
    env.add_holiday("2026-12-10,holiday,公司假期")  # E002 has personal leave on 12-10
    with pytest.raises(PayrollDataError, match="新設定試算 2026-12 出錯"):
        env.propose()


@pytest.mark.parametrize("effective", ["2026-13", "2026/12", "12-2026", "2026-1"])
def test_bad_effective_month_format(env, effective):
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    with pytest.raises(PayrollDataError, match="YYYY-MM"):
        env.propose(effective)


@pytest.mark.parametrize("kw, message", [({"source": "供應商"}, "指示來源"), ({"reason": " "}, "原因")])
def test_propose_needs_source_and_reason(env, kw, message):
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    with pytest.raises(PayrollDataError, match=message):
        env.propose(**kw)


def test_only_one_pending_proposal(env):
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.propose()
    env.set("leave.personal_leave.deduction_ratio", "0.75")
    with pytest.raises(PayrollDataError, match="等緊審批"):
        env.propose()


def test_diff_lists_cells_and_calendar_rows(env):
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.add_holiday("2026-12-24,holiday,公司假期")
    text = env.calendar().read_text(encoding="utf-8").replace("2026-12-25,holiday,行憲紀念日\n", "")
    env.calendar().write_text(text, encoding="utf-8")
    scope = cv.scopes_for(env.config)[0]
    changes = [c.text() for c in cv.diff(cv.files_of(scope, "v0001"), scope.working_files())]
    assert changes == [
        "calendars/client_demo_2026.csv：刪 2026-12-25,holiday,行憲紀念日",
        "calendars/client_demo_2026.csv：加 2026-12-24,holiday,公司假期",
        'client_demo.json：leave.personal_leave.deduction_ratio："1" → "0.5"',
    ]


def test_new_calendar_file_is_part_of_the_version(env):
    env.calendar(2028).write_text("date,type,name\n2028-01-01,holiday,開國紀念日\n", encoding="utf-8")
    scope = cv.scopes_for(env.config)[0]
    changes = [c.text() for c in cv.diff(cv.files_of(scope, "v0001"), scope.working_files())]
    assert changes == ["calendars/client_demo_2028.csv：加 2028-01-01,holiday,開國紀念日",
                       "calendars/client_demo_2028.csv：加 date,type,name"]
    version = env.propose()
    assert "calendars/client_demo_2028.csv" in cv.files_of(scope, version)


def preview_rows(env, version="v2"):
    with open(env.out / f"config_preview_client_demo_{version}.csv", encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.DictReader(f)]


def test_impact_preview_personal_leave_ratio(env):
    env.close_november()
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.propose()
    rows = preview_rows(env)
    leave = {r["員工編號 Employee ID"]: (r["舊 Old"], r["新 New"], r["差額 Difference"])
             for r in rows if r["欄位 Column"] == PL and r["員工編號 Employee ID"] != "合計 Total"}
    assert leave == {"E002": ("1500", "750", "-750"), "E008": ("556", "278", "-278"),
                     "E010": ("1400", "700", "-700")}
    changed = {r["員工編號 Employee ID"] for r in rows}
    assert changed == {"E002", "E008", "E010", "合計 Total"}
    assert not [r for r in rows if "保" in r["欄位 Column"]]  # insurance unchanged


def test_impact_preview_without_amount_changes(env, capsys):
    env.close_november()
    env.add_holiday("2026-12-24,holiday,公司假期")
    env.propose()
    assert preview_rows(env) == []
    assert "冇金額改變" in capsys.readouterr().out


# ---------- C. approve and reject ----------

def test_proposer_cannot_approve(env):
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.propose()
    with pytest.raises(PayrollDataError, match="四眼原則"):
        env.approve(by="Claude")


def test_approve_rechecks_retroactive(env):
    env.close_november()
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.propose()  # 2026-12
    env.data.joinpath("attendance_2026-12.csv").unlink()
    # close December with the approved v1 (the pending proposal must be withdrawn first)
    scope = cv.scopes_for(env.config)[0]
    scope.write_working(cv.files_of(scope, "v0001"))
    env.run("2026-12", close=True)
    with pytest.raises(PayrollDataError, match="2026-12 已入帳"):
        env.approve()


def test_later_version_with_its_own_value_keeps_it(env, capsys):
    env.close_november()
    env.change("0.5", effective="2027-02")           # v2: February 0.5
    cv.checkout(env.config, "client", "2027-01")     # working copy = v1
    env.set("leave.personal_leave.deduction_ratio", "0.75")
    env.propose("2027-01")                           # v3: January 0.75
    assert env.approve() == "v0003"
    versions = cv.versions_of(cv.scopes_for(env.config)[0])
    assert cv.in_force(versions, "2027-01").version == "v0003"
    assert cv.in_force(versions, "2027-02").version == "v0002"


def test_approve_allowed_when_later_version_has_same_value(env):
    env.close_november()
    env.change("0.5", effective="2027-02")           # v2 from 2027-02
    cv.checkout(env.config, "client", "2027-01")
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.propose("2027-01", carry_later=True)         # the client wants February's change from January
    assert env.approve() == "v0003"
    assert cv.in_force(cv.versions_of(cv.scopes_for(env.config)[0]), "2027-02").version == "v0002"


def test_approve_blocked_by_later_version_without_the_change(env):
    env.close_november()
    env.change("0.5", effective="2027-02")           # v2 from 2027-02
    cv.checkout(env.config, "client", "2026-12")     # v1
    env.add_holiday("2026-12-24,holiday,公司假期")
    env.propose("2026-12")                           # v3
    with pytest.raises(PayrollDataError, match="2027-02 起生效嘅 v2 冇包括今次改動"):
        env.approve()


def test_later_version_fixed_first_then_earlier_month_approved(env, capsys):
    env.close_november()
    env.change("0.5", effective="2027-02")           # v2
    env.add_holiday("2026-12-24,holiday,公司假期")    # working copy = v2 + holiday
    env.propose("2027-02")                           # v3 = v2 + holiday
    env.approve()
    cv.checkout(env.config, "client", "2026-12")     # v1
    env.add_holiday("2026-12-24,holiday,公司假期")
    env.propose("2026-12")                           # v4 = v1 + holiday
    assert env.approve() == "v0004"
    env.run("2026-12")
    assert "client_demo v4" in capsys.readouterr().out
    assert cv.resolve_for_run(env.config, "2027-02", env.out).versions["client_demo"] == "v3"


def test_propose_from_latest_working_copy_for_earlier_month_stops(env):
    env.close_november()
    env.change("0.5", effective="2027-02")           # working copy now = v2 (ratio 0.5)
    env.add_holiday("2026-12-24,holiday,公司假期")
    with pytest.raises(PayrollDataError, match="較遲生效版本"):
        env.propose("2026-12")                       # would carry 0.5 back to December
    env.propose("2026-12", carry_later=True)         # unless that is what the client wants


def test_reject_needs_reason_restores_working_copy_and_cannot_be_approved(env):
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.propose()
    with pytest.raises(PayrollDataError, match="拒絕要寫原因"):
        cv.reject(env.config, "client", "用戶", " ")
    cv.reject(env.config, "client", "用戶", "客戶撤回")
    assert json.loads(env.config.read_text(encoding="utf-8"))["leave"]["personal_leave"]["deduction_ratio"] == "1"
    with pytest.raises(PayrollDataError, match="冇等緊審批"):
        env.approve()


def test_approve_twice_stops(env):
    env.change("0.5")
    with pytest.raises(PayrollDataError, match="冇等緊審批"):
        env.approve()
    assert len(cv.read_log(cv.scopes_for(env.config)[0])) == 4


# ---------- D. unapproved changes and tampering ----------

def test_payroll_stops_on_unproposed_working_copy(env, capsys):
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    with pytest.raises(PayrollDataError, match="未提交嘅改動"):
        env.run("2026-12")
    env.propose()  # a pending proposal does not stop payroll, and is not used
    assert env.run("2026-12")["E002"][PL] == "1500"
    assert "v2（生效 由最初）等緊審批，今次計薪唔會用" in capsys.readouterr().out


def test_payroll_runs_after_checkout_of_an_older_version(env):
    env.change("0.5", effective="2027-02")
    cv.checkout(env.config, "client", "2026-12")
    assert env.run("2026-12")["E002"][PL] == "1500"


def test_audit_log_lines_and_hash_chain(env):
    env.change("0.5")
    env.set("leave.personal_leave.deduction_ratio", "0.75")
    env.propose()
    cv.reject(env.config, "client", "用戶", "客戶撤回", now=at(12))
    log = cv.read_log(cv.scopes_for(env.config)[0])
    assert [(e["action"], e["version"]) for e in log] == [
        ("propose", "v0001"), ("approve", "v0001"), ("propose", "v0002"), ("approve", "v0002"),
        ("propose", "v0003"), ("reject", "v0003")]
    assert log[0]["prev"] == cv.GENESIS
    assert all(log[n]["prev"] == log[n - 1]["hash"] for n in range(1, len(log)))
    assert log[2]["source"] == "客戶" and log[2]["by"] == "Claude" and log[2]["files"]
    assert log[3]["by"] == "用戶" and log[3]["time"] == "2026-12-10T11:00:00+08:00"


def test_tampered_log_line_stops(env):
    env.change("0.5")
    scope = cv.scopes_for(env.config)[0]
    lines = scope.log_path.read_text(encoding="utf-8").splitlines()
    lines[2] = lines[2].replace("客戶 email 要求", "用戶口頭要求")
    scope.log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(PayrollDataError, match="第 3 行"):
        env.run("2026-12")
    env.set("leave.personal_leave.deduction_ratio", "0.75")
    with pytest.raises(PayrollDataError, match="第 3 行"):
        env.propose()


def test_tampered_version_file_stops(env):
    env.change("0.5")
    scope = cv.scopes_for(env.config)[0]
    stored = scope.version_dir("v0002") / "client_demo.json"
    stored.write_text(stored.read_text(encoding="utf-8").replace('"0.5"', '"0.25"'), encoding="utf-8")
    with pytest.raises(PayrollDataError, match="v0002 嘅檔案同修改紀錄嘅指紋唔符"):
        env.run("2026-12")


def test_deleted_log_lines_leave_orphan_version_and_stop(env):
    env.change("0.5")
    scope = cv.scopes_for(env.config)[0]
    lines = scope.log_path.read_text(encoding="utf-8").splitlines()
    scope.log_path.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")
    with pytest.raises(PayrollDataError, match="冇修改紀錄"):
        env.run("2026-12")


def test_history_and_diff_between_versions(env):
    env.change("0.5")
    env.change("0.75")
    history = cv.history_lines(env.config, "client")
    assert len(history) == 6
    assert history[2].startswith("2026-12-10T10:00:00+08:00 提交 v2 Claude（生效 由最初；來源 客戶；原因 客戶 email 要求）")
    assert history[3] == "2026-12-10T11:00:00+08:00 批 v2 用戶"
    assert [c.text() for c in cv.diff_versions(env.config, "client", "v1", "v3")] == [
        'client_demo.json：leave.personal_leave.deduction_ratio："1" → "0.75"']


def test_repo_config_is_versioned_and_matches_working_copy():
    """The demo config in the repository is under version management and has no unapproved change."""
    for scope in cv.scopes_for(ROOT / "config" / "client_demo.json"):
        versions = cv.versions_of(scope)
        assert versions
        cv.check_working_copy(scope, versions)


# ---------- review fixes ----------

def test_closes_are_logged_so_a_wrong_data_folder_cannot_skip_the_retro_check(env, tmp_path):
    env.close_november()
    assert cv.closed_in_log(cv.scopes_for(env.config)[0]) == ["2026-11"]
    assert cv.closed_in_log(cv.scopes_for(env.config)[1]) == ["2026-11"]
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(PayrollDataError, match="2026-11 已入帳"):
        cv.propose(env.config, "client", "Claude", "客戶", "r", effective="2026-11", data_dir=empty,
                   output_dir=env.out)
    assert cv.default_effective(empty, cv.scopes_for(env.config)[0]) == "2026-12"


def test_closed_month_cannot_be_recalculated_with_other_versions(env):
    env.run("2026-12", close=True)                  # closed with v1
    # a version that would cover December gets in only by bypassing the checks: simulate with a
    # from-the-beginning version proposed against a data folder that hides the close
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    scope = cv.scopes_for(env.config)[0]
    log = scope.log_path.read_text(encoding="utf-8")
    shutil.move(str(env.data / "snapshots"), str(env.root / "hidden"))
    scope.log_path.write_text("".join(line + "\n" for line in log.splitlines()[:2]), encoding="utf-8")
    env.propose(effective="2026-12")
    env.approve()
    shutil.move(str(env.root / "hidden"), str(env.data / "snapshots"))
    with pytest.raises(PayrollDataError, match="2026-12 已入帳，入帳時用 client_demo v1"):
        env.run("2026-12", close=True)


def test_versioned_closes_stop_a_run_without_history(env):
    env.close_november()
    shutil.rmtree(env.config_dir / cv.HISTORY_DIR)
    with pytest.raises(PayrollDataError, match="搵唔到設定版本紀錄"):
        env.run("2026-12")


def test_truncated_log_after_a_close_stops(env):
    env.change("0.5", effective="2026-11")
    env.close_november()
    scope = cv.scopes_for(env.config)[0]
    lines = scope.log_path.read_text(encoding="utf-8").splitlines()
    scope.log_path.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")  # v2 and the close removed
    shutil.rmtree(scope.version_dir("v0002"))
    scope.write_working(cv.files_of(scope, "v0001"))
    with pytest.raises(PayrollDataError, match="修改紀錄少咗 2026-11"):
        env.run("2026-12")


def test_preview_falls_back_to_last_closed_month_when_month_cannot_be_calculated(env, capsys):
    env.close_november()
    env.run("2026-12", close=True)
    env.set("leave.personal_leave.deduction_ratio", "0.5")
    env.propose()                                   # 2027-01: no 2027 health table yet
    out = capsys.readouterr().out
    assert "改用最後入帳月份 2026-12 試算" in out
    leave = {r["員工編號 Employee ID"]: r["差額 Difference"] for r in preview_rows(env) if r["欄位 Column"] == PL}
    assert leave["E002"] == "-750"


def test_new_calendar_checked_on_fallback_month(env):
    env.close_november()
    env.run("2026-12", close=True)
    env.add_holiday("2026-12-10,holiday,公司假期")  # E002's personal leave day in December
    with pytest.raises(PayrollDataError, match="新設定試算 2026-12 出錯"):
        env.propose()


def test_layout_only_changes_are_not_changes(env):
    text = env.calendar().read_text(encoding="utf-8")
    env.calendar().write_bytes((text.replace("\n", "\r\n") + "2026-12-25,holiday,行憲紀念日\r\n").encode("utf-8"))
    env.config.write_text(json.dumps(json.loads(env.config.read_text(encoding="utf-8")), ensure_ascii=False,
                                     indent=4), encoding="utf-8")
    assert env.run("2026-12")["E002"][PL] == "1500"
    with pytest.raises(PayrollDataError, match="冇改動"):
        env.propose()


def statutory_edit(env, name, change):
    path = env.config_dir / "statutory" / name
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def add_2027_withholding(data):
    data["years"]["2027"] = json.loads(json.dumps(data["years"]["2026"]))


def add_2027_health(data):
    row = json.loads(json.dumps(data["health_insurance"][0]))
    row["effective_from"], row["rate"] = "2027-01-01", "0.0600"  # test figure only
    data["health_insurance"].append(row)


def test_fix_meeting_another_missing_table_still_previews_fallback(env, capsys):
    env.close_november()
    env.run("2026-12", close=True)
    statutory_edit(env, "tw_health_insurance.json", add_2027_health)  # 2027 withholding still missing
    env.propose(scope="statutory", source="用戶")
    assert "改用最後入帳月份 2026-12 試算" in capsys.readouterr().out


def test_preview_lists_new_amounts_when_only_new_files_calculate(env, capsys):
    env.close_november()
    env.run("2026-12", close=True)
    statutory_edit(env, "tw_withholding.json", add_2027_withholding)
    env.propose(scope="statutory", source="用戶")
    env.approve(scope="statutory")
    statutory_edit(env, "tw_health_insurance.json", add_2027_health)
    env.propose(scope="statutory", source="用戶")
    out = capsys.readouterr().out
    assert "2027-01 用舊設定計唔到" in out and "新設定計到" in out
    assert "影響預覽（2027-01）" in out
    with open(env.out / "config_preview_statutory_v3.csv", encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f) if r["員工編號 Employee ID"] == "E002"
                and r["欄位 Column"] == "健保自付額 Health Insurance (EE)"]
    assert rows and rows[0]["舊 Old"] == "" and D(rows[0]["新 New"]) > 0
