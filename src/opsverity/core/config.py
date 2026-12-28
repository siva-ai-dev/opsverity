"""The opsverity.yaml file that connects an application."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Risk = Literal["low", "medium", "high"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KeyRule(Strict):
    type: Literal["int", "str"]
    min: int | None = None
    max: int | None = None
    pattern: str | None = None

    @model_validator(mode="after")
    def bounded(self):
        if self.type == "int" and (self.min is None or self.max is None):
            raise ValueError("an int setting needs min and max")
        if self.type == "str" and not self.pattern:
            raise ValueError("a str setting needs a pattern")
        return self


class Allowed(Strict):
    risk: Risk


class AllowedConfig(Allowed):
    keys: dict[str, KeyRule]


class Actions(Strict):
    start: Allowed | None = None
    rollback_image: Allowed | None = None
    set_config: AllowedConfig | None = None


class Service(Strict):
    actions: Actions = Actions()


class Check(Strict):
    name: str
    url: str = Field(pattern=r"^https?://")
    expect_status: int = 200
    contains: str | None = None
    timeout_seconds: int = Field(4, ge=1, le=30)


class Runtime(Strict):
    file: str
    project: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")


class Replica(Strict):
    boot_seconds: int = Field(25, ge=5, le=300)
    allow_secrets: list[str] = []
    env: dict[str, str] = {}  # replacement values used only in the replica


class AI(Strict):
    """Off by default, because it sends redacted logs and non-secret settings to the model provider."""

    enabled: bool = False
    runbooks: str | None = None  # a folder of Markdown files


class AppConfig(Strict):
    version: Literal[1]
    app: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    mode: Literal["observe", "approve", "auto"] = "approve"
    runtime: Runtime
    replica: Replica = Replica()
    ai: AI = AI()
    services: dict[str, Service]
    checks: list[Check] = Field(min_length=1)
    failures_to_open: int = Field(3, ge=2, le=100)  # raise it for an app that starts slowly
    watch_seconds: int = Field(120, ge=5, le=900)
    directory: Path = Path(".")

    @classmethod
    def load(cls, path: str | Path) -> "AppConfig":
        path = Path(path).resolve()
        config = cls.model_validate(yaml.safe_load(path.read_text()))
        config.directory = path.parent
        return config

    @property
    def compose_file(self) -> Path:
        return (self.directory / self.runtime.file).resolve()

    @property
    def override_file(self) -> Path:
        return self.directory / ".opsverity" / f"{self.runtime.project}.override.json"
