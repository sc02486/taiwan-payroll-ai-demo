"""Contract drafts filled by code from approved values (no AI writes contract text).

Only the templates listed in config/peopleops.json onboarding.templates exist; a case that fits none
of them goes to a person (see peopleops.onboarding). A draft is produced only after a human approved
the case (enforced by the approval step, step 4)."""

from __future__ import annotations

import string
from datetime import date
from decimal import Decimal
from pathlib import Path

from payroll.common import PayrollDataError
from peopleops.onboarding import OnboardingRules
from peopleops.settings import ROOT, Settings


def money(amount: Decimal) -> str:
    if amount != amount.to_integral_value():
        raise PayrollDataError(f"contract salary must be a whole amount: {amount}")
    return f"NT${int(amount):,}"


def render_contract(template_id: str, values: dict, *, settings: Settings, rules: OnboardingRules,
                    manager_name: str, root: Path = ROOT) -> str:
    spec = rules.templates.get(template_id)
    if spec is None:
        raise PayrollDataError(f"no contract template {template_id}")
    for key, expected in spec["when"].items():
        if values.get(key) != expected:
            raise PayrollDataError(f"template {template_id} needs {key} = {expected}, got {values.get(key)!r}")
    text = (root / spec["file"]).read_text(encoding="utf-8")
    fill = {k: (v.isoformat() if isinstance(v, date) else str(v)) for k, v in values.items()}
    fill["monthly_base_salary"] = money(values["monthly_base_salary"])
    fill["entity_name"] = settings.entities[values["legal_entity"]].name or values["legal_entity"]
    fill["manager_name"] = manager_name
    needed = {name for _, name, _, _ in string.Formatter().parse(text) if name}
    missing = sorted(n for n in needed if not fill.get(n))
    if missing:
        raise PayrollDataError(f"contract {template_id}: missing {', '.join(missing)}")
    return text.format(**fill)
