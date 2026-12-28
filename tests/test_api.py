import psycopg
import pytest
from fastapi.testclient import TestClient

from opsverity.api.app import create_app
from opsverity.db import J


@pytest.fixture
def client(db):
    db.run("INSERT INTO apps (name, mode) VALUES ('a','approve')")
    db.run("""INSERT INTO incidents (app,title,failure,state,expires_at)
              VALUES ('a','t','[]','awaiting_approval', now() + interval '5 minutes')""")
    db.run(
        """INSERT INTO attempts (incident_id,number,plan,description,plan_hash,risk,verdict)
              VALUES (1,1,%s,'d','good-hash','low','proven')""",
        J({}),
    )
    return TestClient(create_app(db, "pw"))


def sign_in(client):
    assert client.post("/api/login", json={"password": "pw"}).status_code == 200


def decide(client, plan_hash="good-hash", **kw):
    return client.post(
        "/api/incidents/1/decision", json={"decision": "approve", "plan_hash": plan_hash}, **kw
    ).status_code


def test_everything_needs_a_login(client):
    assert client.get("/api/overview").status_code == 401
    assert client.get("/api/incidents/1").status_code == 401
    assert client.post("/api/apps/a/pause", json={"paused": True}).status_code == 401
    assert decide(client) == 401


def test_forged_cookie(client):
    client.cookies.set("opsverity_session", "9999999999.abc")
    assert client.get("/api/overview").status_code == 401


def test_password_guessing_is_limited(client):
    codes = [client.post("/api/login", json={"password": "no"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_approval_works_once_and_only_for_the_shown_fix(client):
    sign_in(client)
    assert decide(client, "other-hash") == 409
    assert decide(client, headers={"origin": "https://evil.example"}) == 403
    assert decide(client) == 200
    assert decide(client) == 409


def test_expired_approval(client, db):
    sign_in(client)
    db.run("UPDATE incidents SET expires_at = now() - interval '1 second'")
    assert decide(client) == 409


def test_audit_log_cannot_be_changed(client, db):
    db.audit("x", "y")
    for sql in ("UPDATE audit_log SET message='z'", "DELETE FROM audit_log"):
        with pytest.raises(psycopg.errors.RaiseException):
            db.run(sql)


def test_only_one_open_incident(client, db):
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.run("INSERT INTO incidents (app,title,failure) VALUES ('a','t','[]')")
