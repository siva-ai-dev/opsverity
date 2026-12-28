"""Shared code for the break.py scripts: cause a planned failure in a local example app, or reset it."""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path


def compose(here: Path, project: str, *args: str) -> None:
    subprocess.run(
        ["docker", "compose", "-p", project, "-f", str(here / "docker-compose.yml"), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )


@dataclass
class Breaker:
    name: str  # for example MINIFLUX, as in MINIFLUX_IMAGE and MINIFLUX_PORT
    settings: dict[str, str]  # failure name -> the bad line in local.env
    crash: str  # Dockerfile lines that make the image crash at startup

    @property
    def failures(self) -> list[str]:
        return [*self.settings, "image", "database", "reset"]

    def cause(self, what: str, here: Path, project: str) -> None:
        if what not in self.failures:
            raise SystemExit(f"Choose one of: {', '.join(self.failures)}")
        env = here / ".env"
        lines = env.read_text().splitlines() if env.exists() else []
        env.write_text("".join(f"{x}\n" for x in lines if x.startswith(f"{self.name}_PORT=")))
        (here / "local.env").unlink(missing_ok=True)
        (here / ".opsverity" / f"{project}.override.json").unlink(missing_ok=True)
        if what == "database":
            return compose(here, project, "stop", "db")
        if what in self.settings:
            (here / "local.env").write_text(self.settings[what] + "\n")
        elif what == "image":
            good = re.search(self.name + r"_IMAGE:-([^}]+)\}", (here / "docker-compose.yml").read_text())[1]
            bad = f"ov-{self.name.lower()}-bad:1"
            subprocess.run(
                ["docker", "build", "-q", "-t", bad, "-"],
                check=True,
                capture_output=True,
                text=True,
                input=f"FROM {good}\n{self.crash}\n",
            )
            with env.open("a") as f:
                f.write(f"{self.name}_IMAGE={bad}\n")
        compose(here, project, "up", "-d")
