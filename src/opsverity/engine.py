"""Background loops: one watches the apps, one works on incidents."""

import logging
import threading
from dataclasses import asdict

from .agents.workflow import Workflow
from .core.config import AppConfig
from .db import Database, J
from .runner.docker import REPLICA_PREFIX, Runner, docker, remove_project

log = logging.getLogger("opsverity")


class Engine:
    def __init__(self, db: Database, configs: list[AppConfig], interval: float = 3, llm=None, knowledge=None):
        self.db, self.interval = db, interval
        self.apps = {c.app: c for c in configs}
        self.workflow = Workflow(db, self.apps, llm=llm, knowledge=knowledge)
        self.failures = dict.fromkeys(self.apps, 0)
        self.passes = dict.fromkeys(self.apps, 0)
        self.stop_event = threading.Event()
        self.threads: list[threading.Thread] = []
        for c in configs:
            db.run(
                """INSERT INTO apps (name, mode) VALUES (%s,%s)
                      ON CONFLICT (name) DO UPDATE SET mode=EXCLUDED.mode""",
                c.app,
                c.mode,
            )

    def start(self) -> None:
        self.remove_old_replicas()
        for target in (self._detect_loop, self._work_loop):
            t = threading.Thread(target=target, daemon=True, name=target.__name__)
            t.start()
            self.threads.append(t)

    def stop(self) -> None:
        self.stop_event.set()
        for t in self.threads:
            t.join(timeout=150)

    def remove_old_replicas(self) -> None:
        """A crash can leave a replica behind. Only replicas of our own apps are removed."""
        names = docker("ps", "-a", "--format", '{{.Label "com.docker.compose.project"}}').split()
        for p in set(names):
            if any(p.startswith(f"{REPLICA_PREFIX}{app}-") for app in self.apps):
                remove_project(p)

    # ---- Detector ----
    def _detect_loop(self) -> None:
        while not self.stop_event.is_set():
            for app in self.apps:
                try:
                    self.detect(app)
                except Exception:
                    log.exception("detector failed for %s", app)
            self.stop_event.wait(self.interval)

    def detect(self, app: str) -> None:
        runner = Runner(self.apps[app])
        before = runner.snapshot()
        results = runner.check_live()
        healthy = all(r.passed for r in results)
        checks = [asdict(r) for r in results]
        self.db.run(
            "UPDATE apps SET healthy=%s, checks=%s, checked_at=now() WHERE name=%s", healthy, J(checks), app
        )
        self.failures[app] = 0 if healthy else self.failures[app] + 1
        self.passes[app] = self.passes[app] + 1 if healthy else 0
        if healthy:
            if self.passes[app] >= 3:
                self._healthy(app, before, runner)
        elif self.failures[app] >= self.apps[app].failures_to_open:
            failing = ", ".join(f"{r.name} ({r.detail})" for r in results if not r.passed)
            # Look first: an insert that hits ON CONFLICT still uses up an incident number.
            row = self.db.one(
                """INSERT INTO incidents (app, title, failure) SELECT %s::text, %s::text, %s::jsonb
                                 WHERE NOT EXISTS (SELECT 1 FROM incidents WHERE app=%s AND closed_at IS NULL)
                                 ON CONFLICT (app) WHERE closed_at IS NULL DO NOTHING RETURNING id""",
                app,
                f"Failing checks: {failing}",
                J(checks),
                app,
            )
            if row:
                self.db.audit("Detector", f"Opened an incident. Failing checks: {failing}", app, row["id"])

    def _healthy(self, app: str, before: dict, runner: Runner) -> None:
        # Save this version only if it is really what is running and it did not change during the checks.
        if all(s["deployed"] and not s["stopped"] for s in before.values()) and runner.snapshot() == before:
            self.db.run(
                "UPDATE apps SET last_healthy=%s, last_healthy_at=now() WHERE name=%s", J(before), app
            )
        self.db.run(
            """UPDATE incidents SET decision='{"decision":"recovered","actor":"Detector"}'
                       WHERE app=%s AND state='awaiting_approval' AND decision IS NULL""",
            app,
        )
        done = self.db.one(
            """UPDATE incidents SET closed_at=now() WHERE app=%s AND state='escalated'
                              AND closed_at IS NULL RETURNING id""",
            app,
        )
        if done:
            self.db.audit("Detector", "The app is healthy again, so the incident is closed", app, done["id"])

    # ---- Coordinator ----
    def _work_loop(self) -> None:
        for i in self.db.all("""SELECT id FROM incidents WHERE closed_at IS NULL AND state IN
                                ('investigating','verifying','applying','watching') ORDER BY id"""):
            self._guard(i["id"], lambda i=i: self.workflow.resume(i["id"]))
        while not self.stop_event.is_set():
            self.work_once()
            self.stop_event.wait(1)

    def work_once(self) -> None:
        self.db.run("""UPDATE incidents SET decision='{"decision":"expired","actor":"Coordinator"}'
                       WHERE state='awaiting_approval' AND decision IS NULL AND expires_at < now()""")
        for i in self.db.all("""
            SELECT i.* FROM incidents i JOIN apps a ON a.name = i.app
            WHERE i.closed_at IS NULL
              AND ((i.state = 'detected' AND NOT a.paused)
                OR (i.state = 'awaiting_approval' AND i.decision IS NOT NULL))
            ORDER BY i.id"""):
            if i["app"] not in self.apps:
                continue
            if i["state"] == "detected":
                self._guard(i["id"], lambda i=i: self.workflow.start(i))
            else:
                self._guard(i["id"], lambda i=i: self.workflow.resume(i["id"], i["decision"]))

    def _guard(self, incident: int, work) -> None:
        try:
            work()
        except Exception as e:
            log.exception("incident %s failed", incident)
            self.db.run(
                "UPDATE incidents SET state='escalated', outcome=%s WHERE id=%s",
                f"OpsVerity had an internal error ({type(e).__name__}). Check its log",
                incident,
            )
            self.db.audit("Coordinator", f"Internal error: {type(e).__name__}", incident=incident)
