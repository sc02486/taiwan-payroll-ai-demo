"""Pay item classification: three settings per pay item (insured, withholding, nhi_employee_bonus)."""

import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payroll.calculate import Employee, PayrollDataError, calculate_employee, load_config
from payroll.payments import Payment

ROOT = Path(__file__).resolve().parent.parent
from helpers import REAL_CONFIG_COPY  # noqa: E402
CONFIG_PATH = REAL_CONFIG_COPY  # real config without version history: see tests/helpers.py
D = Decimal


def config_with(tmp_path, change):
    folder = tmp_path / "cfg"
    shutil.copytree(CONFIG_PATH.parent / "calendars", folder / "calendars")
    shutil.copytree(CONFIG_PATH.parent / "statutory", folder / "statutory")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    change(cfg["pay_item_classification"]["items"])
    path = folder / "client_demo.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return load_config(path)


def line(config, *payments):
    e = Employee("T", "測試", date(2020, 1, 1), D(52000), "x")
    return calculate_employee(e, "2026-12", config, payments=[Payment("T", c, D(a)) for c, a in payments],
                              bonus_year_to_date=D(200000))


def test_each_purpose_is_independent(tmp_path):
    # BACK_PAY made an 二代健保 bonus (with the client's written reason): only that purpose changes
    real = load_config(CONFIG_PATH)
    changed = config_with(tmp_path, lambda items: items["BACK_PAY"].update(
        nhi_employee_bonus=True, exception_reason="客戶確認：補發嘅係去年獎金"))
    before, after = line(real, ("BACK_PAY", 50000)), line(changed, ("BACK_PAY", 50000))
    assert (before.supplementary.premium, after.supplementary.premium) == (D(0), D(802))
    assert before.withholding == after.withholding
    assert before.insurable_pay == after.insurable_pay == 102000  # back pay still counted in the review
    assert before.salary_paid == after.salary_paid == 102000


def test_insured_setting_alone(tmp_path):
    changed = config_with(tmp_path, lambda items: items["BACK_PAY"].update(insured=False, exception_reason="測試"))
    real = load_config(CONFIG_PATH)
    before, after = line(real, ("BACK_PAY", 50000)), line(changed, ("BACK_PAY", 50000))
    assert (before.insurable_pay, after.insurable_pay) == (D(102000), D(52000))
    assert before.withholding == after.withholding
    assert before.supplementary == after.supplementary
    assert before.salary_paid == after.salary_paid


def test_monthly_or_non_monthly_both_count_for_employer(tmp_path):
    # BACK_PAY taxed as monthly pay instead of non-monthly: still taxable, so 二代健保 employer salary unchanged
    changed = config_with(tmp_path, lambda items: items["BACK_PAY"].update(withholding="MONTHLY"))
    real = load_config(CONFIG_PATH)
    before, after = line(real, ("BACK_PAY", 50000)), line(changed, ("BACK_PAY", 50000))
    assert (before.withholding.non_monthly_pay, after.withholding.non_monthly_pay) == (D(50000), D(0))
    assert after.withholding.monthly_pay == 102000
    assert before.salary_paid == after.salary_paid == 102000
    assert before.insurable_pay == after.insurable_pay


def test_employer_salary_is_every_taxable_item(tmp_path):
    # a taxable item not in the insured wage (e.g. commission) still counts for the employer premium
    changed = config_with(tmp_path, lambda items: items["BACK_PAY"].update(insured=False, withholding="MONTHLY"))
    after = line(changed, ("BACK_PAY", 10000))
    assert after.salary_paid == 62000
    assert after.insurable_pay == 52000


def test_not_taxable_item_not_in_employer_salary(tmp_path):
    # a non-taxable item (e.g. 差旅費實報實銷) is in no base
    changed = config_with(tmp_path, lambda items: items["BACK_PAY"].update(insured=False, withholding="NOT_TAXABLE"))
    after = line(changed, ("BACK_PAY", 5000))
    real = line(load_config(CONFIG_PATH))
    assert after.salary_paid == real.salary_paid == 52000
    assert after.withholding.total == real.withholding.total
    assert after.insurable_pay == 52000


def test_prior_adjustment_in_employer_salary(tmp_path):
    real = load_config(CONFIG_PATH)
    e = Employee("T", "測試", date(2020, 1, 1), D(52000), "x")

    class Adj:  # only what calculate_employee reads
        employee_id, adjustment, adjusted_period = "T", D(-1000), "2026-11"
    assert calculate_employee(e, "2026-12", real, prior_adjustments=[Adj()]).salary_paid == 51000
    off = config_with(tmp_path, lambda items: items["PRIOR_PERIOD_ADJ"].update(withholding="NOT_TAXABLE"))
    assert calculate_employee(e, "2026-12", off, prior_adjustments=[Adj()]).salary_paid == 52000


def test_disabled_items_need_no_classification(tmp_path):
    def change(cfg):
        # a disabled earning with no classification row
        cfg["pay_items"].append({"code": "SHIFT_PAY", "name_zh": "輪班津貼", "name_en": "Shift Pay",
                                 "type": "earning", "enabled": False})
    folder = tmp_path / "cfg"
    shutil.copytree(CONFIG_PATH.parent / "calendars", folder / "calendars")
    shutil.copytree(CONFIG_PATH.parent / "statutory", folder / "statutory")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    change(cfg)
    (folder / "client_demo.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    load_config(folder / "client_demo.json")  # no error


@pytest.mark.parametrize("change,message", [
    (lambda items: items.pop("BONUS"), "BONUS（未分類）"),
    (lambda items: items["BONUS"].pop("insured"), "BONUS（未填：勞健保級距）"),
    (lambda items: items["BONUS"].pop("withholding"), "BONUS（未填：扣繳"),
    (lambda items: items["BONUS"].pop("nhi_employee_bonus"), "BONUS（未填：二代健保僱員獎金）"),
    (lambda items: items["BONUS"].update(nhi_employee_bonus="yes"), "二代健保僱員獎金 要填 true 或 false"),
    (lambda items: items["BONUS"].update(insured=1), "勞健保級距 要填 true 或 false"),
    (lambda items: items["BONUS"].update(withholding="monthly"), "扣繳類別 monthly 不明"),
    (lambda items: items["BONUS"].update(withholding="TAXABLE"), "MONTHLY、NON_MONTHLY、NOT_TAXABLE"),
    (lambda items: items.update(BONSU=dict(items["BONUS"])), "唔存在嘅薪資項目：BONSU"),
    # the old four-column format is refused with a pointer to the new one
    (lambda items: items["BONUS"].update(insured_wage="YEAR_END_BONUS"), "舊分類格式：勞保投保薪資類別"),
    (lambda items: items["BONUS"].update(nhi_employer_salary=True), "舊分類格式：二代健保僱主薪資總額"),
    (lambda items: items["OFFSET_BALANCE"].update(withholding="NOT_INCOME"), "舊分類格式：NOT_INCOME"),
    # against the law, no written reason
    (lambda items: items["BASE"].update(nhi_employee_bonus=True), "BASE（已計入投保薪資，唔可以同時當二代健保獎金"),
    (lambda items: items["OFFSET_BALANCE"].update(nhi_employee_bonus=True), "OFFSET_BALANCE（扣繳填咗非應稅"),
    (lambda items: items["BASE"].update(withholding="NOT_TAXABLE"), "BASE（計入投保薪資嘅工資一定係應稅"),
    # a year-end bonus left unticked (用戶決定: stop unless a reason is written)
    (lambda items: items["BONUS"].update(nhi_employee_bonus=False), "BONUS（唔計級距嘅非經常性應稅項目通常係二代健保獎金"),
    (lambda items: items["PRIOR_PERIOD_ADJ"].pop("exception_reason"), "PRIOR_PERIOD_ADJ（唔計級距"),
])
def test_classification_errors(tmp_path, change, message):
    with pytest.raises(PayrollDataError, match=message):
        config_with(tmp_path, change)


def test_exception_with_reason_runs_and_is_listed(tmp_path):
    from payroll.classification import exceptions
    with pytest.raises(PayrollDataError, match="exception_reason"):
        config_with(tmp_path / "a", lambda items: items["BONUS"].update(insured=True, exception_reason="  "))
    cfg = config_with(tmp_path / "b", lambda items: items["BONUS"].update(
        insured=True, exception_reason="客戶律師意見：呢筆獎金屬工資"))
    assert exceptions(cfg)[0] == ("BONUS", "客戶律師意見：呢筆獎金屬工資")
    assert line(cfg, ("BONUS", 50000)).supplementary.premium > 0
    # demo: 前期調整唔係獎金; 免稅伙食費／加班費 are wages (insured) but not taxable
    assert sorted(code for code, _ in exceptions(load_config(CONFIG_PATH))) == [
        "MEAL_FREE", "OVERTIME_FREE", "PRIOR_PERIOD_ADJ"]


def test_valid_offset_row_passes(tmp_path):
    cfg = config_with(tmp_path, lambda items: None)
    assert cfg["pay_item_classification"]["items"]["OFFSET_BALANCE"] == {
        "insured": False, "withholding": "NOT_TAXABLE", "nhi_employee_bonus": False}
