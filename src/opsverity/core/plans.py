"""Fix plans, and the safety rules that every plan must pass."""

import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .config import AppConfig


class _Action(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    service: str


class Start(_Action):
    kind: Literal["start"] = "start"

    def describe(self):
        return f"Start the {self.service} service"


class RollbackImage(_Action):
    kind: Literal["rollback_image"] = "rollback_image"
    image: str

    def describe(self):
        return f"Return {self.service} to image {self.image}"


class SetConfig(_Action):
    kind: Literal["set_config"] = "set_config"
    key: str
    value: str

    def describe(self):
        return f"Set {self.key}={self.value} on {self.service}"


Action = Annotated[Start | RollbackImage | SetConfig, Field(discriminator="kind")]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actions: list[Action] = Field(min_length=1, max_length=5)

    def describe(self) -> str:
        return "; ".join(a.describe() for a in self.actions)

    def digest(self) -> str:
        return digest(self.model_dump())


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def check_safety(plan: Plan, config: AppConfig, last_healthy: dict | None) -> tuple[bool, str, str]:
    """Return (allowed, reason, highest risk). Anything not listed in the config is denied."""
    risks = []
    for a in plan.actions:
        service = config.services.get(a.service)
        rule = getattr(service.actions, a.kind, None) if service else None
        if rule is None:
            return False, f"{a.kind} is not allowed on {a.service}", "high"
        if isinstance(a, SetConfig):
            key = rule.keys.get(a.key)
            if key is None:
                return False, f"{a.key} is not an editable setting on {a.service}", "high"
            if key.type == "int":
                if not re.fullmatch(r"-?[0-9]{1,18}", a.value) or not key.min <= int(a.value) <= key.max:
                    return False, f"{a.key} must be a number from {key.min} to {key.max}", "high"
            elif not re.fullmatch(key.pattern, a.value):
                return False, f"{a.key} has a value outside the allowed pattern", "high"
        if isinstance(a, RollbackImage):
            known = ((last_healthy or {}).get(a.service) or {}).get("image")
            if a.image != known:
                return False, f"{a.image} is not the last healthy image of {a.service}", "high"
        risks.append(rule.risk)
    return True, "allowed", max(risks, key=["low", "medium", "high"].index)
