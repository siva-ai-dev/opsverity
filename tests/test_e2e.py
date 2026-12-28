"""Real containers. Each test runs its own copy of Miniflux, so the tests can run in parallel."""

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from opsverity.agents.llm import LLM
from opsverity.core.config import AppConfig
from opsverity.engine import Engine
from opsverity.knowledge.store import Knowledge, local_embedder
from opsverity.runner.docker import Runner

pytestmark = pytest.mark.e2e
EXAMPLES = Path(__file__).parents[1] / "examples"
sys.path.insert(0, str(EXAMPLES))
from breaker import compose  # noqa: E402


def load_breaker(app):
    spec = importlib.util.spec_from_file_location(f"break_{app}", EXAMPLES / app / "break.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.APP


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120).stdout


class World:
    def __init__(self, db, folder: Path, mode: str, app: str):
        self.app, self.breaker = app, load_breaker(app)
        self.db, self.dir, self.project = db, folder, f"ov-e2e-{uuid.uuid4().hex[:8]}"
        for f in ("docker-compose.yml", "settings.env", "opsverity.yaml"):
            shutil.copy(EXAMPLES / app / f, folder / f)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            (folder / ".env").write_text(f"{app.upper()}_PORT={s.getsockname()[1]}\n")
        config = AppConfig.load(folder / "opsverity.yaml")
        config.app = config.runtime.project = self.project
        config.mode, config.watch_seconds = mode, 5
        if app == "miniflux":
            config.replica.boot_seconds = 15
        self.config, self.engine = config, Engine(db, [config])

    def up(self):
        compose(self.dir, self.project, "up", "-d", "--wait")
        for _ in range(60):  # the app needs a moment after its container starts
            if self.healthy():
                break
            time.sleep(1)
        for _ in range(3):
            self.engine.detect(self.project)
        assert self.db.one("SELECT last_healthy FROM apps")["last_healthy"], "no healthy version was saved"

    def fail(self, what):
        self.breaker.cause(what, self.dir, self.project)
        if self.app == "umami":
            time.sleep(15)  # let it start, so a slow start is not mistaken for the failure
        for _ in range(self.config.failures_to_open + 1):  # one extra must not open a second incident
            self.engine.detect(self.project)
        assert self.db.one("SELECT count(*) AS n FROM incidents")["n"] == 1

    def work(self):
        self.engine.work_once()
        return self.incident()

    def incident(self):
        return self.db.one("SELECT * FROM incidents")

    def attempts(self):
        return self.db.all("SELECT * FROM attempts ORDER BY number")

    def approve(self):
        self.db.run("""UPDATE incidents SET decision='{"decision":"approve","actor":"tester"}'""")
        return self.work()

    def healthy(self):
        return all(r.passed for r in Runner(self.config).check_live())

    def down(self):
        docker("rm", "-f", f"{self.project}-ov-probe")
        compose(self.dir, self.project, "down", "-v", "-t", "1")


@pytest.fixture
def world(db, tmp_path, request):
    w = World(db, tmp_path, *getattr(request, "param", ("approve", "miniflux")))
    try:
        w.up()
        yield w
        left = docker("ps", "-aq", "--filter", f"name=ov-replica-{w.project}")
        volumes = docker("volume", "ls", "-q", "--filter", f"name=ov-replica-{w.project}")
        assert not left and not volumes, "a replica was left behind"
    finally:
        w.down()


def test_bad_setting_is_proven_approved_and_fixed(world):
    world.fail("listen")
    i = world.work()
    assert i["state"] == "awaiting_approval", i["outcome"]
    assert "LISTEN_ADDR" in i["cause"] and not world.healthy()
    assert world.attempts()[0]["verdict"] == "proven"
    assert world.approve()["state"] == "resolved" and world.healthy()


def test_bad_release_is_rolled_back_to_the_last_image(world):
    world.fail("image")
    assert world.work()["state"] == "awaiting_approval", world.incident()["outcome"]
    assert world.approve()["state"] == "resolved" and world.healthy()


@pytest.mark.parametrize("world", [("auto", "miniflux")], indirect=True)
def test_auto_mode_starts_a_stopped_database(world):
    world.fail("database")
    assert world.work()["state"] == "resolved", world.incident()["outcome"]
    assert world.healthy()


def test_secret_change_is_escalated_without_leaking(world):
    world.fail("password")
    i = world.work()
    assert i["state"] == "escalated" and not world.attempts()
    stored = json.dumps(
        [world.db.all(f"SELECT * FROM {t}") for t in ("apps", "incidents", "evidence", "audit_log")],
        default=str,
    )
    assert "wrong-one" not in stored and "demo-only" not in stored


def test_wrong_fix_is_refused_and_live_app_is_untouched(world):
    world.fail("listen")
    before = Runner(world.config).snapshot()
    wrong = [
        {
            "actions": [
                {"kind": "set_config", "service": "miniflux", "key": "DATABASE_MAX_CONNS", "value": "10"}
            ]
        }
    ]
    import opsverity.agents.workflow as wf
    from opsverity.core.plans import Plan

    original, wf.make_plans = wf.make_plans, lambda *a: [Plan.model_validate(p) for p in wrong]
    try:
        i = world.work()
    finally:
        wf.make_plans = original
    assert i["state"] == "escalated" and world.attempts()[0]["verdict"] == "failed"
    assert Runner(world.config).snapshot() == before


def test_change_after_proof_cancels_the_approval(world):
    world.fail("listen")
    assert world.work()["state"] == "awaiting_approval"
    with (world.dir / "local.env").open("a") as f:
        f.write("DATABASE_MAX_CONNS=7\n")
    compose(world.dir, world.project, "up", "-d")
    i = world.approve()
    assert i["state"] == "awaiting_approval" and i["decision"] is None, "the old approval must not be used"
    assert [a["verdict"] for a in world.attempts()] == ["proven", "failed", "proven"]
    assert not world.config.override_file.exists()


def test_bad_live_result_is_rolled_back(world, monkeypatch):
    world.fail("listen")
    assert world.work()["state"] == "awaiting_approval"
    real = Runner.check_live
    monkeypatch.setattr(
        Runner, "check_live", lambda self: [type(r)(r.name, False, "status 500") for r in real(self)]
    )
    i = world.approve()
    assert i["state"] == "escalated" and "rolled back" in i["outcome"]
    assert not world.config.override_file.exists()


def test_restart_of_opsverity_continues_a_waiting_incident(world):
    world.fail("listen")
    assert world.work()["state"] == "awaiting_approval"
    world.engine = Engine(world.db, [world.config])
    assert world.approve()["state"] == "resolved"


@pytest.fixture
def ai_world(world):
    """The same world with the real model and the real search model."""
    llm = LLM.from_env(os.environ)
    if not llm:
        pytest.skip("no model key is set")
    knowledge = Knowledge(world.db, local_embedder())
    knowledge.load_runbooks(world.project, EXAMPLES / world.app / "runbooks")
    world.engine = Engine(world.db, [world.config], llm=llm, knowledge=knowledge)
    yield world
    print(
        json.dumps(
            {
                k: world.db.all(f"SELECT * FROM {k}")
                for k in ("hypotheses", "agent_runs", "attempts", "audit_log")
            },
            default=str,
            indent=1,
        )
    )


@pytest.mark.llm
def test_real_model_fixes_an_app_that_never_worked(ai_world):
    ai_world.fail("listen")
    ai_world.db.run("UPDATE apps SET last_healthy=NULL")  # nothing to compare with, so the rules cannot help
    i = ai_world.work()
    assert i["state"] == "awaiting_approval", i["outcome"]
    assert ai_world.approve()["state"] == "resolved" and ai_world.healthy()
    assert ai_world.db.one("SELECT count(*) AS n FROM knowledge WHERE source LIKE 'incident:%%'")["n"] == 1


@pytest.mark.llm
def test_real_model_asks_a_person_about_a_wrong_password(ai_world):
    ai_world.fail("password")
    i = ai_world.work()
    assert i["state"] == "escalated", i
    assert not ai_world.attempts() and not ai_world.db.all("SELECT 1 FROM agent_runs WHERE error IS NOT NULL")
    stored = json.dumps(
        [ai_world.db.all(f"SELECT * FROM {t}") for t in ("hypotheses", "evidence", "audit_log")], default=str
    )
    assert "wrong-one" not in stored and "demo-only" not in stored


UMAMI = pytest.mark.parametrize("world", [("approve", "umami")], indirect=True)


@UMAMI
@pytest.mark.parametrize("failure, word", [("port", "PORT"), ("image", "image"), ("database", "db")])
def test_umami_is_fixed_with_no_change_to_opsverity(world, failure, word):
    world.fail(failure)
    i = world.work()
    assert i["state"] == "awaiting_approval", (i["outcome"], i["title"], world.attempts())
    assert word in i["cause"]
    if failure == "database":  # the app's own heartbeat hides this failure
        assert i["title"] == "Failing checks: database (status 500)"
    assert world.approve()["state"] == "resolved" and world.healthy()


@UMAMI
@pytest.mark.llm
def test_real_model_fixes_umami_that_never_worked(ai_world):
    ai_world.fail("port")
    ai_world.db.run("UPDATE apps SET last_healthy=NULL")
    assert ai_world.work()["state"] == "awaiting_approval", ai_world.incident()["outcome"]
    assert ai_world.approve()["state"] == "resolved" and ai_world.healthy()
