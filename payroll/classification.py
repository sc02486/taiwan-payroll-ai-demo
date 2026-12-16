"""Pay item classification: one row per pay item, three settings (user decision, final review).

Client config section "pay_item_classification" -> "items" -> pay item code -> {
    "insured":            true / false (計入勞保、健保月薪資總額: the same total grades both),
    "withholding":        NOT_TAXABLE (非應稅) / MONTHLY (應稅・經常性：查表或 5%) /
                          NON_MONTHLY (應稅・非經常性：同一次出糧加埋，達起扣點扣 5%),
    "nhi_employee_bonus": true / false (二代健保僱員：計入累計獎金),
}
二代健保 employer 薪資總額 is every taxable item (MONTHLY or NON_MONTHLY): 健保署 counts the salary
income reported to the tax office (所得稅格式代號 50) — no separate setting.
Every enabled earning, and every enabled item entered on the payment instruction sheet, must have
all three settings; otherwise the run stops.

Settings that contradict the law stop the run, unless the item gives "exception_reason" (the
client's written reason; listed on every run for audit):
  - an item counted in the insured wage marked as an 二代健保 bonus (健保法 §31: only bonuses
    not counted in the insured amount);
  - a NOT_TAXABLE item marked as an 二代健保 bonus (二代健保 follows salary income);
  - an item counted in the insured wage marked NOT_TAXABLE (wages are salary income);
  - a taxable non-monthly item not counted in the insured wage and not an 二代健保 bonus: such an
    item is normally a bonus under 健保法 §31 (e.g. a year-end bonus left unticked), 用戶決定.
"""

from __future__ import annotations

from payroll.common import PayrollDataError

WITHHOLDING_CATEGORIES = {"MONTHLY", "NON_MONTHLY", "NOT_TAXABLE"}
TAXABLE = {"MONTHLY", "NON_MONTHLY"}
FIELDS = ["insured", "withholding", "nhi_employee_bonus"]
FIELD_LABELS = {"insured": "勞健保級距", "withholding": "扣繳（應稅／非應稅）", "nhi_employee_bonus": "二代健保僱員獎金"}
OLD_FIELDS = {"insured_wage": "勞保投保薪資類別", "nhi_employer_salary": "二代健保僱主薪資總額"}


def classified_items(config: dict) -> list[dict]:
    """Pay items that need a classification: enabled earnings and payment-instruction items."""
    return [i for i in config["pay_items"] if i.get("enabled")
            and (i.get("type") == "earning" or i.get("input") == "payment_instruction")]


def load_classification(config: dict) -> None:
    """Check the classification of every pay item."""
    section = config.get("pay_item_classification")
    if not isinstance(section, dict) or not isinstance(section.get("items"), dict):
        raise PayrollDataError("設定檔缺少 pay_item_classification.items（每個薪資項目嘅分類）")
    table = section["items"]
    problems = []
    for item in classified_items(config):
        code = item["code"]
        row = table.get(code)
        if not isinstance(row, dict):
            problems.append(f"{code}（未分類）")
            continue
        old = [label for f, label in OLD_FIELDS.items() if f in row]
        if old or row.get("withholding") == "NOT_INCOME":
            problems.append(f"{code}（舊分類格式：{'、'.join(old) or 'NOT_INCOME'} 已經取消，改用三格："
                            "insured 勞健保級距 是/否、withholding NOT_TAXABLE/MONTHLY/NON_MONTHLY、nhi_employee_bonus）")
            continue
        missing = [FIELD_LABELS[f] for f in FIELDS if f not in row]
        if missing:
            problems.append(f"{code}（未填：{'、'.join(missing)}）")
            continue
        if row["withholding"] not in WITHHOLDING_CATEGORIES:
            problems.append(f"{code}（扣繳類別 {row['withholding']} 不明，只可以係 "
                            f"{'、'.join(sorted(WITHHOLDING_CATEGORIES))}）")
            continue
        bad = [FIELD_LABELS[f] for f in ("insured", "nhi_employee_bonus") if not isinstance(row[f], bool)]
        if bad:
            problems.append(f"{code}（{'、'.join(bad)} 要填 true 或 false）")
            continue
        conflicts = legal_conflicts(row)
        reason = row.get("exception_reason")
        if conflicts and not (isinstance(reason, str) and reason.strip()):
            problems += [f"{code}（{c}；如果客戶確認係例外，請填 exception_reason 寫明原因）" for c in conflicts]
    unknown = sorted(set(table) - {i["code"] for i in config["pay_items"]})
    if unknown:
        problems.append(f"分類表有唔存在嘅薪資項目：{'、'.join(unknown)}")
    if problems:
        raise PayrollDataError("以下薪資項目分類有問題，請更新 pay_item_classification："
                               + "、".join(problems))


def legal_conflicts(row: dict) -> list[str]:
    """Settings of one pay item that contradict the law (see the module docstring)."""
    result = []
    not_taxable = row["withholding"] == "NOT_TAXABLE"
    if row["nhi_employee_bonus"] is True and row["insured"] is True:
        result.append("已計入投保薪資，唔可以同時當二代健保獎金（健保法第 31 條）")
    if not_taxable and row["nhi_employee_bonus"] is True:
        result.append("扣繳填咗非應稅，但當二代健保獎金（二代健保按薪資所得計）")
    if not_taxable and row["insured"] is True:
        result.append("計入投保薪資嘅工資一定係應稅薪資所得，扣繳唔可以填非應稅")
    if row["insured"] is False and row["withholding"] == "NON_MONTHLY" and row["nhi_employee_bonus"] is False:
        result.append("唔計級距嘅非經常性應稅項目通常係二代健保獎金（健保法第 31 條），但冇剔二代健保獎金")
    return result


def exceptions(config: dict) -> list[tuple[str, str]]:
    """(pay item, reason) for settings the client kept against the law with a written reason."""
    table = config["pay_item_classification"]["items"]
    return [(i["code"], table[i["code"]]["exception_reason"]) for i in classified_items(config)
            if table[i["code"]].get("exception_reason") and legal_conflicts(table[i["code"]])]


def setting(config: dict, code: str, field: str):
    row = config["pay_item_classification"]["items"].get(code)
    if row is None:
        raise PayrollDataError(f"薪資項目 {code} 未分類（pay_item_classification），請先填好再計")
    return row[field]


def is_insured(config: dict, code: str) -> bool:
    row = config["pay_item_classification"]["items"].get(code)
    return bool(row and row["insured"])


def withholding_category(config: dict, code: str) -> str:
    return setting(config, code, "withholding")


def is_taxable(config: dict, code: str) -> bool:
    return withholding_category(config, code) in TAXABLE


def is_nhi_bonus(config: dict, code: str) -> bool:
    row = config["pay_item_classification"]["items"].get(code)
    return bool(row and row["nhi_employee_bonus"])


def in_nhi_salary(config: dict, code: str) -> bool:
    """二代健保僱主薪資總額: every taxable item (健保署: 所得稅格式 50 薪資)."""
    row = config["pay_item_classification"]["items"].get(code)
    return bool(row and row["withholding"] in TAXABLE)
