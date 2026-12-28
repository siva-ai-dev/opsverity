"""The real Streamlit script against the real API and database, without a browser."""

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from streamlit.testing.v1 import AppTest

import opsverity
from opsverity.api.app import create_app
from opsverity.db import J

SCRIPT = str(Path(opsverity.__file__).parent / "ui" / "dashboard.py")
HOSTILE = "![x](https://evil.example/leak.png) <img src=x>"


@pytest.fixture
def page(db, monkeypatch):
    db.run(
        "INSERT INTO apps (name, mode, healthy, checks) VALUES ('shop','approve',false,%s)",
        J([{"name": "home", "passed": False, "detail": HOSTILE}]),
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(create_app(db, "pw"), host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    monkeypatch.setenv("OPSVERITY_API_URL", f"http://127.0.0.1:{port}")
    yield AppTest.from_file(SCRIPT, default_timeout=20).run()
    server.should_exit = True
    thread.join()


def incident(db):
    db.run(
        """INSERT INTO incidents (app,title,cause,failure,state,expires_at)
              VALUES ('shop',%s,%s,'[]','awaiting_approval', now() + interval '5 minutes')""",
        HOSTILE,
        HOSTILE,
    )
    db.run(
        """INSERT INTO attempts (incident_id,number,plan,description,plan_hash,risk,verdict,reason)
              VALUES (1,1,%s,%s,'good-hash','low','proven',%s)""",
        J({}),
        HOSTILE,
        HOSTILE,
    )
    db.run("INSERT INTO evidence (incident_id,kind,title,content) VALUES (1,'logs',%s,%s)", HOSTILE, HOSTILE)


def sign_in(page, password="pw"):
    page.text_input[0].set_value(password)
    page.button[0].click()
    return page.run()


def button(page, label):
    return next(b for b in page.button if b.label == label)


def test_wrong_password_shows_nothing(page):
    sign_in(page, "no")
    assert page.error[0].value == "Wrong password"
    assert not page.title


def test_quiet_page_and_pause(page, db):
    sign_in(page)
    assert "Everything is quiet" in [s.value for s in page.subheader]
    button(page, "Pause").click().run()
    assert db.one("SELECT paused FROM apps")["paused"] is True
    assert button(page, "Resume")


@pytest.mark.parametrize("label,decision", [("Approve and apply", "approve"), ("Reject", "reject")])
def test_decision(page, db, label, decision):
    incident(db)
    sign_in(page)
    button(page, label).click().run()
    assert not page.exception
    assert db.one("SELECT decision FROM incidents")["decision"] == {"decision": decision, "actor": "admin"}
    assert label not in [b.label for b in page.button]


def test_a_changed_fix_is_not_approved_by_an_old_button(page, db):
    incident(db)
    sign_in(page)
    db.run("UPDATE attempts SET plan_hash='new-hash'")
    button(page, "Approve and apply").click().run()
    assert db.one("SELECT decision FROM incidents")["decision"] is None


def test_app_text_is_never_read_as_markdown(page, db):
    incident(db)
    sign_in(page)
    assert not page.exception
    assert any(HOSTILE in t.value for t in page.text)
    for kind in ("markdown", "caption", "subheader", "title", "error", "warning", "info", "success"):
        assert not any("evil.example" in str(e.value) for e in page.get(kind))


def test_signs_out_when_the_session_ends(page):
    sign_in(page)
    page.session_state["client"].cookies.clear()
    page.run()
    assert page.text_input[0].label == "Password"
