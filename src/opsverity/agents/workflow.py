"""The incident workflow. LangGraph saves the state after every step."""

import time
from dataclasses import asdict
from typing import TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ..core.config import AppConfig
from ..core.plans import Plan, check_safety
from ..core.redact import redact
from ..db import Database, J
from ..runner.docker import Runner, RunnerError, state_hash
from . import ai
from .investigator import find_causes, make_plans
from .llm import LLM, LLMError

MAX_ATTEMPTS = 2
APPROVAL_MINUTES = 15


class State(TypedDict, total=False):
    incident: int
    app: str
    failure: list
    healthy: dict | None
    now: dict
    state_hash: str
    causes: list  # found by rules
    suspects: list  # suggested by the model
    notes: list  # runbooks and past incidents
    plans: list
    attempt: int  # numbers every fix tested in this incident
    tries: int  # fixes tested since the last investigation
    investigations: int
    decision: str
    actor: str
    previous: dict | None
    outcome: str


class Workflow:
    def __init__(
        self,
        db: Database,
        apps: dict[str, AppConfig],
        watch_interval: float = 2,
        llm: LLM | None = None,
        knowledge=None,
    ):
        self.db, self.apps, self.watch_interval = db, apps, watch_interval
        self.llm, self.knowledge = llm, knowledge
        saver = PostgresSaver(db.pool)
        saver.setup()
        g = StateGraph(State)
        for name in (
            "investigate",
            "search",
            "plan",
            "verify",
            "approval",
            "recheck",
            "apply",
            "watch",
            "escalate",
        ):
            g.add_node(name, getattr(self, name))
        g.add_edge(START, "investigate")
        g.add_edge("escalate", END)
        self.graph = g.compile(checkpointer=saver)

    # ---- entry points ----
    def start(self, incident: dict) -> None:
        self._invoke(
            incident["id"],
            {
                "incident": incident["id"],
                "app": incident["app"],
                "failure": incident["failure"],
                "attempt": 0,
                "investigations": 0,
            },
        )

    def resume(self, incident_id: int, decision: dict | None = None) -> None:
        """Continue after a decision, or after a restart when there is no decision."""
        self._invoke(incident_id, Command(resume=decision) if decision else None)

    def _invoke(self, incident_id: int, value) -> None:
        self.graph.invoke(value, {"configurable": {"thread_id": f"incident-{incident_id}"}})

    # ---- helpers ----
    def _runner(self, s: State) -> Runner:
        return Runner(self.apps[s["app"]])

    def _state(self, s: State, state: str) -> None:
        self.db.run("UPDATE incidents SET state=%s WHERE id=%s", state, s["incident"])

    def _say(self, s: State, actor: str, message: str) -> None:
        self.db.audit(actor, message, s["app"], s["incident"])

    @staticmethod
    def _escalate(reason: str) -> Command:
        return Command(goto="escalate", update={"outcome": reason})

    def _use_ai(self, s: State) -> bool:
        return bool(self.llm and self.apps[s["app"]].ai.enabled)

    def _ask(self, s: State, agent: str, call):
        """Run one model step and record its cost. Return None if it fails, so the rules can go on."""
        started, tokens, error = time.monotonic(), 0, None
        try:
            *answer, tokens = call()
            return answer
        except LLMError as e:
            error = str(e)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            error = f"the answer did not fit the form ({type(e).__name__})"
        finally:
            self.db.run(
                """INSERT INTO agent_runs (incident_id, agent, model, tokens, seconds, error)
                           VALUES (%s,%s,%s,%s,%s,%s)""",
                s["incident"],
                agent,
                self.llm.model,
                tokens,
                round(time.monotonic() - started, 2),
                error,
            )
        self._say(s, agent, f"The AI step failed, so the rules continue alone: {error}")
        return None

    # ---- steps ----
    def investigate(self, s: State) -> Command:
        self._state(s, "investigating")
        config, runner, iid = self.apps[s["app"]], self._runner(s), s["incident"]
        # The failure can change after the incident opens, for example when an app was still starting.
        failure = [asdict(r) for r in runner.check_live()]
        if all(r["passed"] for r in failure):
            self._close(s, "recovered", "The app recovered before the investigation started")
            return Command(goto=END)
        s = s | {"failure": failure}
        self.db.run("UPDATE incidents SET failure=%s WHERE id=%s", J(failure), iid)
        healthy = self.db.one("SELECT last_healthy FROM apps WHERE name=%s", s["app"])["last_healthy"]
        now = runner.snapshot()
        causes = find_causes(now, healthy)
        self.db.run("DELETE FROM hypotheses WHERE incident_id=%s", iid)
        self.db.run("DELETE FROM evidence WHERE incident_id=%s", iid)
        for c in causes:
            self.db.run(
                "INSERT INTO evidence (incident_id, kind, title, content) VALUES (%s,'change',%s,%s)",
                iid,
                "Difference from the last healthy version",
                c["text"],
            )
        for service in {c["service"] for c in causes} or set(now):
            self.db.run(
                "INSERT INTO evidence (incident_id, kind, title, content) VALUES (%s,'logs',%s,%s)",
                iid,
                f"Recent logs: {service}",
                runner.logs(service) or "(no logs)",
            )
        suspects = self._suspects(s, now) if self._use_ai(s) else []
        cause = suspects[0]["cause"] if suspects else causes[0]["text"] if causes else None
        self.db.run("UPDATE incidents SET cause=%s WHERE id=%s", cause, iid)
        self._say(s, "Investigator", f"Likely cause: {cause}" if cause else "No likely cause was found")
        if not cause:
            return self._escalate("The cause is unclear: nothing changed since the app was last healthy")
        if config.mode == "observe":
            return self._escalate("Observe mode: OpsVerity explains failures but does not fix them")
        return Command(
            goto="search",
            update={
                "failure": failure,
                "healthy": healthy,
                "now": now,
                "state_hash": state_hash(now),
                "causes": causes,
                "suspects": suspects,
                "notes": [],
                "tries": 0,
                "investigations": s["investigations"] + 1,
            },
        )

    def _suspects(self, s: State, now: dict) -> list[dict]:
        rows = self.db.all(
            "SELECT id, title, content FROM evidence WHERE incident_id=%s ORDER BY id", s["incident"]
        )
        config = self.apps[s["app"]]
        answer = self._ask(
            s, "Investigator", lambda: ai.find_causes(self.llm, config, s["failure"], now, rows)
        )
        suspects = answer[0] if answer else []
        for c in suspects:
            c["cause"] = redact(c["cause"])
            self.db.run(
                """INSERT INTO hypotheses (incident_id, service, cause, confidence, evidence_ids)
                           VALUES (%s,%s,%s,%s,%s)""",
                s["incident"],
                c["service"],
                c["cause"],
                c["confidence"],
                c["evidence_ids"],
            )
        return suspects

    def search(self, s: State) -> Command:
        """Find runbooks and past incidents that match the symptoms and the likely causes."""
        notes = []
        if self.knowledge and self._use_ai(s):
            texts = [c["cause"] for c in s["suspects"]] or [c["text"] for c in s["causes"]]
            title = self.db.one("SELECT title FROM incidents WHERE id=%s", s["incident"])["title"]
            notes = self.knowledge.search(s["app"], "\n".join([title, *texts]))
            for n in notes:
                self.db.run(
                    "INSERT INTO evidence (incident_id, kind, title, content) VALUES (%s,'runbook',%s,%s)",
                    s["incident"],
                    n["title"],
                    n["content"],
                )
            if notes:
                self._say(s, "Knowledge", "Found: " + "; ".join(n["title"] for n in notes))
        return Command(
            goto="plan", update={"notes": [{k: n[k] for k in ("title", "content")} for n in notes]}
        )

    def plan(self, s: State) -> Command:
        """Test the model's plan first, then the plans made by rules. The replica decides which works."""
        config, plans, why = self.apps[s["app"]], [], ""
        if self._use_ai(s):
            texts = [c["cause"] for c in s["suspects"]] + [c["text"] for c in s["causes"]]
            answer = self._ask(
                s,
                "Fix planner",
                lambda: ai.propose(self.llm, config, s["now"], s["healthy"], texts, s["notes"]),
            )
            if answer and answer[0]:
                plans.append(answer[0])
            elif answer:
                why = redact(answer[1])
        seen = {p.digest() for p in plans}
        plans += [p for p in make_plans(s["causes"], config, s["healthy"]) if p.digest() not in seen]
        if not plans:
            return self._escalate("No allowed fix covers this cause" + (f". {why}" if why else ""))
        return Command(goto="verify", update={"plans": [p.model_dump() for p in plans]})

    def verify(self, s: State) -> Command:
        self._state(s, "verifying")
        config, number = self.apps[s["app"]], s["attempt"] + 1
        if not s["plans"] or s["tries"] >= MAX_ATTEMPTS:
            return self._escalate("No fix could be proven")
        plan = Plan.model_validate(s["plans"][0])
        rest = {"plans": s["plans"][1:], "attempt": number, "tries": s["tries"] + 1}
        allowed, reason, risk = check_safety(plan, config, s["healthy"])
        self.db.run(
            """INSERT INTO attempts (incident_id, number, plan, description, plan_hash, risk)
                       VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (incident_id, number) DO NOTHING""",
            s["incident"],
            number,
            J(plan.model_dump()),
            plan.describe(),
            plan.digest(),
            risk,
        )
        if not allowed:
            self._finish_attempt(s, number, {"verdict": "blocked", "reason": reason})
            self._say(s, "Safety", f"Blocked: {reason}")
            return Command(goto="verify", update=rest)
        self._say(s, "Fix planner", f"Proposed fix: {plan.describe()}")
        self._say(s, "Verifier", "Starting the Replica Sandbox")
        result = self._runner(s).prove(plan, s["failure"], f"{s['app']}-{s['incident']}-{number}")
        self._finish_attempt(s, number, result)
        self._say(s, "Verifier", f"{result['verdict'].replace('_', ' ').capitalize()}: {result['reason']}")
        if result["verdict"] != "proven":
            if result["verdict"] == "failed":
                return Command(goto="verify", update=rest)
            return self._escalate(f"Not proven. {result['reason']}")
        if config.mode == "auto" and risk == "low":
            return Command(goto="recheck", update=rest | {"decision": "approve", "actor": "Auto mode"})
        self.db.run(
            """UPDATE incidents SET state='awaiting_approval', decision=NULL,
                       expires_at=now() + make_interval(mins => %s) WHERE id=%s""",
            APPROVAL_MINUTES,
            s["incident"],
        )
        return Command(goto="approval", update=rest)

    def _finish_attempt(self, s: State, number: int, r: dict) -> None:
        self.db.run(
            """UPDATE attempts SET verdict=%s, reason=%s, before=%s, after=%s, seconds=%s
                       WHERE incident_id=%s AND number=%s""",
            r["verdict"],
            r["reason"],
            J(r.get("before", [])),
            J(r.get("after", [])),
            r.get("seconds"),
            s["incident"],
            number,
        )

    def approval(self, s: State) -> Command:
        d = interrupt("waiting for a person")
        if d["decision"] == "approve":
            return Command(goto="recheck", update={"decision": "approve", "actor": d["actor"]})
        if d["decision"] == "recovered":
            self._close(s, "recovered", "The app recovered without OpsVerity")
            return Command(goto=END)
        return self._escalate(
            {
                "reject": f"{d['actor']} rejected the fix",
                "expired": "Nobody answered before the approval expired",
            }[d["decision"]]
        )

    def recheck(self, s: State) -> Command:
        """Last gate before the live app changes."""
        self._state(s, "applying")
        runner, config = self._runner(s), self.apps[s["app"]]
        if self.db.one("SELECT paused FROM apps WHERE name=%s", s["app"])["paused"]:
            return self._escalate("Automation is paused for this app")
        if state_hash(runner.snapshot()) != s["state_hash"]:
            self._say(
                s, "Safety", "The app changed after the fix was proven, so the proof is no longer valid"
            )
            if s["investigations"] >= 2:
                return self._escalate("The app keeps changing")
            return Command(goto="investigate")
        allowed, reason, _ = check_safety(self._plan(s), config, s["healthy"])
        if not allowed:
            return self._escalate(f"Blocked: {reason}")
        return Command(goto="apply", update={"previous": runner.read_override()})

    def _plan(self, s: State) -> Plan:
        row = self.db.one(
            "SELECT plan FROM attempts WHERE incident_id=%s AND number=%s", s["incident"], s["attempt"]
        )
        return Plan.model_validate(row["plan"])

    def apply(self, s: State) -> Command:
        plan = self._plan(s)
        self._say(s, s["actor"], f"Applying to the live app: {plan.describe()}")
        try:
            self._runner(s).apply_live(plan, s["previous"])
        except RunnerError as e:
            return self._rollback(s, plan, f"The fix could not be applied: {e}")
        return Command(goto="watch")

    def watch(self, s: State) -> Command:

        self._state(s, "watching")
        config, runner, plan = self.apps[s["app"]], self._runner(s), self._plan(s)
        boot = time.monotonic() + config.replica.boot_seconds
        while not all(r.passed for r in runner.check_live()):
            if time.monotonic() > boot:
                return self._rollback(s, plan, "The live app did not recover")
            time.sleep(self.watch_interval)
        end, failures = time.monotonic() + config.watch_seconds, 0
        while time.monotonic() < end:
            failures = 0 if all(r.passed for r in runner.check_live()) else failures + 1
            if failures == 3:
                return self._rollback(s, plan, "The live app failed again after the fix")
            time.sleep(self.watch_interval)
        self._close(s, "resolved", f"Fixed: {plan.describe()}")
        if self.knowledge and self._use_ai(s):
            i = self.db.one("SELECT title, cause, outcome FROM incidents WHERE id=%s", s["incident"])
            self.knowledge.remember(s["app"], s["incident"], i["title"], i["cause"], i["outcome"])
        return Command(goto=END)

    def _rollback(self, s: State, plan: Plan, reason: str) -> Command:
        try:
            self._runner(s).rollback_live(plan, s["previous"])
            self._say(s, "Runner", f"Rolled back. {reason}")
            return self._escalate(f"{reason}. The change was rolled back")
        except RunnerError as e:
            self._say(s, "Runner", f"ROLLBACK FAILED: {e}")
            return self._escalate(f"{reason}. ROLLBACK ALSO FAILED, so act now")

    def escalate(self, s: State) -> dict:
        """The incident stays open until the app is healthy, so it is not opened again and again."""
        self.db.run(
            "UPDATE incidents SET state='escalated', outcome=%s WHERE id=%s", s["outcome"], s["incident"]
        )
        self._say(s, "Coordinator", f"Needs a person: {s['outcome']}")
        return {}

    def _close(self, s: State, state: str, outcome: str) -> None:
        self.db.run(
            "UPDATE incidents SET state=%s, outcome=%s, closed_at=now() WHERE id=%s",
            state,
            outcome,
            s["incident"],
        )
        self._say(s, "Coordinator", outcome)
