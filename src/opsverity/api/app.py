"""Web API. It reads and writes the database and never touches Docker."""

import hashlib
import hmac
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from ..db import Database

COOKIE, SESSION_SECONDS = "opsverity_session", 12 * 3600


class Login(BaseModel):
    password: str


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    plan_hash: str


class Pause(BaseModel):
    paused: bool


def create_app(db: Database, password: str, engine=None) -> FastAPI:
    key = secrets.token_bytes(32)  # sessions end when OpsVerity restarts
    failed: list[float] = []

    @asynccontextmanager
    async def lifespan(_):
        if engine:
            engine.start()
        yield
        if engine:
            engine.stop()

    app = FastAPI(title="OpsVerity", lifespan=lifespan)

    def sign(expires: str) -> str:
        return hmac.new(key, expires.encode(), hashlib.sha256).hexdigest()

    def user(request: Request) -> str:
        expires, _, signature = request.cookies.get(COOKIE, "").partition(".")
        if (
            not hmac.compare_digest(signature.encode(), sign(expires).encode())
            or float(expires or 0) < time.time()
        ):
            raise HTTPException(401, "Sign in first")
        return "admin"

    @app.middleware("http")
    async def headers(request: Request, call_next):
        # Browsers send Origin on cross-site posts; refuse any that is not this site.
        origin = request.headers.get("origin")
        if request.method != "GET" and origin and origin.split("://")[-1] != request.headers.get("host"):
            return Response("Wrong origin", 403)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/", include_in_schema=False)
    def dashboard():
        return RedirectResponse(os.environ.get("OPSVERITY_UI_URL", "http://127.0.0.1:8501"))

    @app.get("/healthz")
    def healthz():
        db.one("SELECT 1 AS ok")
        return {"ok": True}

    @app.post("/api/login")
    def login(body: Login, response: Response):
        failed[:] = [t for t in failed if t > time.time() - 60]
        if len(failed) >= 5:
            raise HTTPException(429, "Too many attempts. Wait a minute")
        if not hmac.compare_digest(body.password.encode(), password.encode()):
            failed.append(time.time())
            raise HTTPException(401, "Wrong password")
        expires = str(int(time.time()) + SESSION_SECONDS)
        response.set_cookie(
            COOKIE, f"{expires}.{sign(expires)}", max_age=SESSION_SECONDS, httponly=True, samesite="strict"
        )
        return {"ok": True}

    @app.get("/api/overview")
    def overview(_: str = Depends(user)):
        return {
            "apps": [
                a
                for a in db.all("""SELECT name, mode, paused, healthy, checks, checked_at, last_healthy_at
                                          FROM apps ORDER BY name""")
                if not engine or a["name"] in engine.apps
            ],
            "incidents": db.all("""SELECT id, app, state, title, cause, outcome, opened_at, closed_at
                                   FROM incidents ORDER BY id DESC LIMIT 50"""),
        }

    @app.get("/api/incidents/{incident_id}")
    def incident(incident_id: int, _: str = Depends(user)):
        row = db.one("SELECT * FROM incidents WHERE id=%s", incident_id)
        if not row:
            raise HTTPException(404, "No such incident")
        return row | {
            "hypotheses": db.all(
                """SELECT service, cause, confidence, evidence_ids FROM hypotheses
                                    WHERE incident_id=%s ORDER BY id""",
                incident_id,
            ),
            "agent_runs": db.all(
                """SELECT agent, model, tokens, seconds, error FROM agent_runs
                                    WHERE incident_id=%s ORDER BY id""",
                incident_id,
            ),
            "evidence": db.all(
                "SELECT id, kind, title, content FROM evidence WHERE incident_id=%s ORDER BY id", incident_id
            ),
            "attempts": db.all("SELECT * FROM attempts WHERE incident_id=%s ORDER BY number", incident_id),
            "events": db.all(
                "SELECT actor, message, created_at FROM audit_log WHERE incident_id=%s ORDER BY id",
                incident_id,
            ),
        }

    @app.post("/api/incidents/{incident_id}/decision")
    def decide(incident_id: int, body: Decision, who: str = Depends(user)):
        """The hash ties the decision to the exact fix that was on the screen."""
        done = db.one(
            """UPDATE incidents i SET decision=jsonb_build_object('decision', %s::text, 'actor', %s::text)
            WHERE id=%s AND state='awaiting_approval' AND decision IS NULL AND expires_at > now()
              AND %s = (SELECT plan_hash FROM attempts WHERE incident_id=i.id AND verdict='proven'
                        ORDER BY number DESC LIMIT 1) RETURNING app""",
            body.decision,
            who,
            incident_id,
            body.plan_hash,
        )
        if not done:
            raise HTTPException(409, "This fix is no longer waiting for a decision")
        db.audit(
            who,
            "Approved the fix" if body.decision == "approve" else "Rejected the fix",
            done["app"],
            incident_id,
        )
        return {"ok": True}

    @app.post("/api/apps/{name}/pause")
    def pause(name: str, body: Pause, who: str = Depends(user)):
        if not db.run("UPDATE apps SET paused=%s WHERE name=%s", body.paused, name):
            raise HTTPException(404, "No such app")
        db.audit(who, "Paused automation" if body.paused else "Resumed automation", name)
        return {"ok": True}

    return app
