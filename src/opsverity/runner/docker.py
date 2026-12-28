"""The only module that talks to Docker.

It accepts typed plans, never command text. No shell is used.
"""

import copy
import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass

from ..core.config import AppConfig, Check
from ..core.plans import Plan, RollbackImage, SetConfig, digest
from ..core.redact import fingerprint, is_secret, redact, secret_values

PROBE_IMAGE = "curlimages/curl:latest"
REPLICA_PREFIX = "ov-replica-"
UNREACHABLE = {5, 6, 7, 28, 35, 52, 56}


class RunnerError(Exception):
    pass


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str  # "ok", "unreachable", "status 500", "wrong content"


def docker(*args: str, stdin: str | None = None, timeout: int = 60, ok_codes=(0,)) -> str:
    try:
        p = subprocess.run(["docker", *args], input=stdin, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise RunnerError(f"docker {args[0]} took longer than {timeout}s") from e
    if ok_codes is not None and p.returncode not in ok_codes:
        raise RunnerError(redact(p.stderr.strip()[-600:]) or f"docker {args[0]} failed")
    return p.stdout


def patch(document: dict, plan: Plan) -> dict:
    """Apply a plan to a Compose document. The live app and the replica both use this."""
    document = copy.deepcopy(document)
    services = document.setdefault("services", {})
    for a in plan.actions:
        service = services.setdefault(a.service, {})
        if isinstance(a, SetConfig):
            service.setdefault("environment", {})[a.key] = a.value.replace("$", "$$")
        elif isinstance(a, RollbackImage):
            service["image"] = a.image
    return document


def make_replica(live: dict, config: AppConfig) -> dict:
    """Turn the live Compose document into an isolated one with empty storage."""
    services, volumes = {}, {}
    for name, original in live["services"].items():
        s = copy.deepcopy(original)
        if (
            s.get("privileged")
            or s.get("network_mode")
            or s.get("pid")
            or s.get("devices")
            or s.get("cap_add")
        ):
            raise RunnerError(f"{name} uses host-level access, so it cannot be copied safely")
        for field in ("ports", "container_name", "build", "volumes_from", "external_links", "extra_hosts"):
            s.pop(field, None)
        env = {k: "" if v is None else str(v) for k, v in (s.get("environment") or {}).items()}
        for key, value in env.items():
            if key in config.replica.env:
                env[key] = config.replica.env[key]
            elif is_secret(key, value) and key not in config.replica.allow_secrets:
                raise RunnerError(
                    f"{key} looks like a secret; list it in replica.allow_secrets or replica.env"
                )
        s["environment"] = env
        mounts = []
        for i, m in enumerate(s.get("volumes") or []):
            if "docker.sock" in str(m.get("source", "")):
                raise RunnerError(f"{name} mounts the Docker socket, so it cannot be copied safely")
            if m["type"] == "bind" and m.get("read_only"):
                mounts.append(m)
            else:  # writable storage always starts empty, so live data is never used
                volume = f"{name}-{i}"
                volumes[volume] = {}
                mounts.append({"type": "volume", "source": volume, "target": m["target"]})
        s["volumes"] = mounts
        s["networks"] = {"default": None}
        # A replica has no outside DNS, so looking up a stopped service is retried for 5 seconds by default.
        # Give up after 1 second. The live app fails at once, and the replica must fail in the same way.
        s["dns_opt"] = ["timeout:1", "attempts:1"]
        s.setdefault("mem_limit", "512m")
        s.setdefault("cpus", 1)
        s["pull_policy"] = "never"
        services[name] = s
    replica = {"services": services, "volumes": volumes, "networks": {"default": {"internal": True}}}
    for kind in ("configs", "secrets"):
        if live.get(kind):
            raise RunnerError(f"Compose {kind} are not supported in a replica yet")
    return replica


def _plain(value) -> str:
    """Compose writes a dollar sign as $$ in its output."""
    return str(value).replace("$$", "$")


def is_deployed(service: dict, container: dict | None) -> bool:
    """Does the container run what the Compose file says? The file can change without a deployment.

    Compose has its own hash for this, but in version 2 it is wrong for services with an env_file.
    """
    if not container or service.get("image", container["image"]) != container["image"]:
        return False
    wanted = {f"{k}={_plain(v)}" for k, v in (service.get("environment") or {}).items() if v is not None}
    return wanted <= container["env"]


class Runner:
    def __init__(self, config: AppConfig):
        self.config = config
        self.project = config.runtime.project

    # ---- live application -------------------------------------------------
    def _live(self, *args, **kw) -> str:
        files = ["-f", str(self.config.compose_file)]
        if self.config.override_file.exists():
            files += ["-f", str(self.config.override_file)]
        return docker("compose", "-p", self.project, *files, *args, **kw)

    def compose_document(self) -> dict:
        return json.loads(self._live("config", "--format", "json"))

    def _containers(self) -> dict[str, dict]:
        ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}").split()
        found = {}
        for c in json.loads(docker("inspect", *ids)) if ids else []:
            service = (c["Config"]["Labels"] or {}).get("com.docker.compose.service")
            if service:
                found[service] = {
                    "state": c["State"]["Status"],
                    "image": c["Config"]["Image"],
                    "env": set(c["Config"]["Env"] or []),
                }
        return found

    def snapshot(self) -> dict:
        """What is running now: image, settings and state of each service. Secrets are hashed."""
        document, containers = self.compose_document(), self._containers()
        services = {}
        for name, s in document["services"].items():
            env = {k: "" if v is None else _plain(v) for k, v in (s.get("environment") or {}).items()}
            services[name] = {
                "image": s.get("image", ""),
                "env": {k: fingerprint(v) if is_secret(k, v) else v for k, v in sorted(env.items())},
                "stopped": containers.get(name, {}).get("state") in (None, "exited", "created", "dead"),
                "deployed": is_deployed(s, containers.get(name)),
            }
        return services

    def logs(self, service: str, lines: int = 40) -> str:
        known = set()
        for s in self.compose_document()["services"].values():
            known |= secret_values({k: _plain(v or "") for k, v in (s.get("environment") or {}).items()})
        text = self._live(
            "logs", "--no-color", "--no-log-prefix", "--tail", str(lines), service, ok_codes=None
        )
        return redact(text, known)[-6000:]

    def check_live(self) -> list[CheckResult]:
        return self._run_checks(self.project)

    def read_override(self) -> dict | None:
        f = self.config.override_file
        return json.loads(f.read_text()) if f.exists() else None

    def write_override(self, document: dict | None) -> None:
        f = self.config.override_file
        if not document or not document.get("services"):
            f.unlink(missing_ok=True)
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(document, indent=2))
        if os.getuid() == 0:  # in a container: leave the files to the owner of the app folder
            owner = self.config.directory.stat()
            for path in (f.parent, tmp):
                os.chown(path, owner.st_uid, owner.st_gid)
        os.replace(tmp, f)

    def apply_live(self, plan: Plan, previous: dict | None) -> None:
        changes = (
            Plan.model_validate({"actions": [a for a in plan.actions if a.kind != "start"]})
            if any(a.kind != "start" for a in plan.actions)
            else None
        )
        if changes:
            self.write_override(patch(previous or {}, changes))
        self._live("up", "-d", "--no-deps", *sorted({a.service for a in plan.actions}), timeout=120)

    def rollback_live(self, plan: Plan, previous: dict | None) -> None:
        self.write_override(previous)
        self._live("up", "-d", "--no-deps", *sorted({a.service for a in plan.actions}), timeout=120)

    # ---- checks ------------------------------------------------------------
    def _ensure_probe(self, project: str) -> str:
        """A small curl container on the app's own network, so service names work in URLs."""
        name = f"{project}-ov-probe"
        nets = docker(
            "network",
            "ls",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.Name}}",
        ).split()
        if not nets:
            raise RunnerError(f"{project} is not running")
        joined = docker(
            "inspect",
            name,
            "--format",
            "{{.State.Running}}{{range $k, $v := .NetworkSettings.Networks}} {{$k}}{{end}}",
            ok_codes=None,
        ).split()
        if joined[:1] == ["true"] and set(nets) <= set(joined[1:]):
            return name
        docker("rm", "-f", name, ok_codes=None)
        docker(
            "run",
            "-d",
            "--name",
            name,
            "--label",
            "opsverity.probe=1",
            "--network",
            nets[0],
            "--memory",
            "64m",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--entrypoint",
            "sleep",
            PROBE_IMAGE,
            "infinity",
        )
        for net in nets[1:]:
            docker("network", "connect", net, name)
        return name

    def _run_checks(self, project: str) -> list[CheckResult]:
        try:
            probe = self._ensure_probe(project)
        except RunnerError:
            return [CheckResult(c.name, False, "unreachable") for c in self.config.checks]
        return [self._check(probe, c) for c in self.config.checks]

    @staticmethod
    def _check(probe: str, c: Check) -> CheckResult:
        try:
            p = subprocess.run(
                [
                    "docker",
                    "exec",
                    probe,
                    "curl",
                    "-sS",
                    "-L",
                    "--max-redirs",
                    "3",
                    "--max-time",
                    str(c.timeout_seconds),
                    "-w",
                    "\n%{http_code}",
                    c.url,
                ],
                capture_output=True,
                timeout=c.timeout_seconds + 15,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(c.name, False, "unreachable")
        if p.returncode in UNREACHABLE:
            return CheckResult(c.name, False, "unreachable")
        if p.returncode:
            return CheckResult(c.name, False, f"probe error {p.returncode}")
        body, _, status = p.stdout.decode(errors="replace").rpartition("\n")
        if int(status) != c.expect_status:
            return CheckResult(c.name, False, f"status {status}")
        if c.contains and c.contains not in body:
            return CheckResult(c.name, False, "wrong content")
        return CheckResult(c.name, True, "ok")

    # ---- Replica Sandbox ---------------------------------------------------
    def prove(self, plan: Plan, live_failure: list[dict], replica_id: str) -> dict:
        """Show the failure in an isolated copy, apply the plan there, and check the recovery."""
        project = REPLICA_PREFIX + replica_id
        started = time.monotonic()
        result = {"verdict": "error", "reason": "", "before": [], "after": []}
        try:
            stopped = [n for n, s in self.snapshot().items() if s["stopped"]]
            document = make_replica(self.compose_document(), self.config)
            self._replica(project, document, "up", "-d")
            if stopped:
                self._settle(project)  # the live app had started before this service stopped
                self._replica(project, document, "stop", "-t", "3", *stopped)
            before = self._settle(project)
            result["before"] = [asdict(r) for r in before]
            if signature(result["before"]) != signature(live_failure):
                same = all(r.passed for r in before)
                result.update(
                    verdict="not_reproduced",
                    reason="The replica stayed healthy"
                    if same
                    else "The replica failed in a different way from the live app",
                )
                return result
            fixed = patch(document, plan)
            self._replica(project, fixed, "up", "-d", "--no-deps", *sorted({a.service for a in plan.actions}))
            after = self._settle(project)
            result["after"] = [asdict(r) for r in after]
            passed = all(r.passed for r in after)
            result.update(
                verdict="proven" if passed else "failed",
                reason="The failure appeared, and the fix removed it"
                if passed
                else "The checks still fail after the fix",
            )
        except RunnerError as e:
            result["reason"] = str(e)
        finally:
            remove_project(project)
            result["seconds"] = round(time.monotonic() - started, 1)
        return result

    @staticmethod
    def _replica(project: str, document: dict, *args: str) -> None:
        # A failed "up" is normal here: the replica is expected to contain the fault.
        docker(
            "compose", "-p", project, "-f", "-", *args, stdin=json.dumps(document), timeout=120, ok_codes=None
        )

    def _settle(self, project: str) -> list[CheckResult]:
        """Stop after three full passes in a row, or when the boot time is used up."""
        deadline, passes = time.monotonic() + self.config.replica.boot_seconds, 0
        while True:
            results = self._run_checks(project)
            passes = passes + 1 if all(r.passed for r in results) else 0
            if passes == 3 or time.monotonic() > deadline:
                if 0 < passes < 3:  # recovered at the very end: finish the three passes
                    deadline += 5
                    time.sleep(1)
                    continue
                return results
            time.sleep(1)


def remove_project(project: str) -> None:
    """Remove one replica. The prefix check means this can never remove a live app."""
    if not project.startswith(REPLICA_PREFIX):
        raise RunnerError("only a replica can be removed")
    docker("rm", "-f", f"{project}-ov-probe", ok_codes=None)
    docker("compose", "-p", project, "down", "-v", "--remove-orphans", "-t", "2", timeout=90, ok_codes=None)
    # "down" without a file keeps volumes it does not know about, so remove them by label.
    left = docker("volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}").split()
    if left:
        docker("volume", "rm", *left, ok_codes=None)


def signature(results: list[dict]) -> list:
    return sorted((r["name"], r["detail"]) for r in results if not r["passed"])


def state_hash(snapshot: dict) -> str:
    return digest(snapshot)
