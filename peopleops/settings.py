"""People Operations settings: config/peopleops.json plus the payroll client's cost centres (no client
setting is written in the code)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from payroll.common import PayrollDataError

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Entity:
    country: str
    currency: str
    pay_group: str
    national_id_required: bool = False
    name: str = ""
    name_zh: str = ""


@dataclass(frozen=True)
class Settings:
    entities: dict[str, Entity]
    payroll_entity: str
    approvers: tuple[str, ...]
    payroll_cost_centres: tuple[str, ...] | None = None  # None: any cost centre
    default_cost_centre: str = ""
    extra: dict = field(default_factory=dict)


def load_settings(path: Path | None = None, root: Path = ROOT) -> Settings:
    path = Path(path or root / "config" / "peopleops.json")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entities = {k: Entity(**v) for k, v in raw["entities"].items()}
        client = json.loads((root / raw["payroll_client_config"]).read_text(encoding="utf-8"))
        gl = client.get("gl", {})
        settings = Settings(entities=entities, payroll_entity=raw["payroll_entity"],
                            approvers=tuple(raw.get("approvers", [])),
                            payroll_cost_centres=tuple(gl["cost_centres"]) if gl.get("cost_centres") else None,
                            default_cost_centre=gl.get("default_cost_centre", ""))
    except (OSError, KeyError, TypeError, ValueError) as e:
        raise PayrollDataError(f"People Operations settings {path}: {e}")
    if settings.payroll_entity not in entities:
        raise PayrollDataError(f"{path}: payroll_entity {settings.payroll_entity} is not in entities")
    return settings
