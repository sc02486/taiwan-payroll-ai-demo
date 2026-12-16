"""Shared test setup.

ZERO_PREMIUM_CONFIG: a copy of the demo client config whose statutory insurance
rates (labour and health), 二代健保 and withholding tax are all 0. Tests of leave,
payments and adjustments use it so their expected net pay is not mixed up with
insurance or tax.
NO_TAX_CONFIG: real labour insurance rates; health insurance, 二代健保 and
withholding tax 0 (for test_insurance.py).
test_withholding.py and test_health.py test the real figures with the real config.
"""

import json
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REAL_CONFIG = ROOT / "config" / "client_demo.json"


def _zero_premium_config() -> Path:
    folder = Path(tempfile.mkdtemp(prefix="zero_premium_config_"))
    shutil.copytree(REAL_CONFIG.parent / "calendars", folder / "calendars")
    shutil.copytree(REAL_CONFIG.parent / "statutory", folder / "statutory")
    path = folder / "statutory" / "tw_labor_insurance.json"
    st = json.loads(path.read_text(encoding="utf-8"))
    for e in st["labor_insurance"]:
        e["ordinary_rate"] = e["employment_rate"] = "0"
    for e in st["pension"]:
        e["employer_rate"] = "0"
    for e in st["wage_arrears_fund"]:
        e["rate"] = "0"
    for e in st["occupational_insurance"]["industry_rates"]:
        for i in e["industries"]:
            i["industry_rate_percent"] = i["commute_rate_percent"] = "0"
    # Zero rates apply to every year the older tests use (2025 to 2028).
    for entries in (st["labor_insurance"], st["pension"], st["wage_arrears_fund"],
                    st["occupational_insurance"]["grades"], st["occupational_insurance"]["industry_rates"]):
        entries[0]["effective_from"] = "2000-01-01"
        entries.append(dict(entries[-1], effective_from="2099-01-01"))
    path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    _zero_tax(folder)
    _zero_health(folder)
    _weekend_only_calendars(folder, (2024, 2028))
    shutil.copy(REAL_CONFIG, folder / "client_demo.json")
    return folder / "client_demo.json"


def _weekend_only_calendars(folder: Path, years) -> None:
    """Test-only calendars (weekends off, no holidays) for years the demo has no calendar for:
    the pay date needs the calendar (a pay day on a day off moves to the working day before)."""
    for year in years:
        path = folder / "calendars" / f"client_demo_{year}.csv"
        if not path.exists():
            path.write_text("date,type,name\n", encoding="utf-8")


def _zero_health(folder: Path) -> None:
    """Health insurance and 二代健保 at 0 in every year (2000 to 2099)."""
    path = folder / "statutory" / "tw_health_insurance.json"
    st = json.loads(path.read_text(encoding="utf-8"))
    for key, rate_keys in (("health_insurance", ("rate",)), ("supplementary", ("rate",))):
        entries = st[key]
        for e in entries:
            for k in rate_keys:
                e[k] = "0"
        entries[0]["effective_from"] = "2000-01-01"
        entries.append(dict(entries[-1], effective_from="2099-01-01"))
    path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def _zero_tax(folder: Path) -> None:
    """Withholding tax 0 in every year (2000 to 2099)."""
    path = folder / "statutory" / "tw_withholding.json"
    st = json.loads(path.read_text(encoding="utf-8"))
    year = dict(st["years"]["2026"])
    for key in ("flat_rate", "non_monthly_rate", "nonresident_rate", "nonresident_low_rate"):
        year[key] = "0"
    year["brackets"] = [{"up_to": None, "rate": "0", "progressive_difference": "0"}]
    year["table"] = [[1, 10 ** 9] + [0] * 12]
    st["years"] = {str(y): year for y in range(2000, 2100)}
    path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def _no_tax_config() -> Path:
    folder = Path(tempfile.mkdtemp(prefix="no_tax_config_"))
    shutil.copytree(REAL_CONFIG.parent / "calendars", folder / "calendars")
    shutil.copytree(REAL_CONFIG.parent / "statutory", folder / "statutory")
    _zero_tax(folder)
    _zero_health(folder)
    _weekend_only_calendars(folder, (2024, 2028))
    shutil.copy(REAL_CONFIG, folder / "client_demo.json")
    return folder / "client_demo.json"



ZERO_PREMIUM_CONFIG = _zero_premium_config()
NO_TAX_CONFIG = _no_tax_config()


def _real_config_copy() -> Path:
    """The real demo config without its version history: tests that close months write to
    the config history, so they use this copy instead of the repository's config folder."""
    folder = Path(tempfile.mkdtemp(prefix="real_config_"))
    shutil.copytree(REAL_CONFIG.parent, folder / "config", ignore=shutil.ignore_patterns("history"))
    return folder / "config" / REAL_CONFIG.name


REAL_CONFIG_COPY = _real_config_copy()
