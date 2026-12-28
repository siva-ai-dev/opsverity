"""Streamlit dashboard. It only calls the OpsVerity API: no database, no Docker.

Logs and error messages come from the watched app, so they are untrusted. Show them with st.text, st.code or
st.dataframe, which do not read Markdown. st.markdown could load a remote image that a log line asks for.
"""

import os
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import streamlit as st

API = os.environ.get("OPSVERITY_API_URL", "http://127.0.0.1:8400")
STATES = {
    "detected": ("Detected", "orange"),
    "investigating": ("Investigating", "orange"),
    "verifying": ("Testing the fix in the Replica Sandbox", "orange"),
    "awaiting_approval": ("Waiting for your approval", "orange"),
    "applying": ("Applying the fix", "orange"),
    "watching": ("Watching the live app", "orange"),
    "resolved": ("Resolved", "green"),
    "recovered": ("Recovered by itself", "green"),
    "escalated": ("Needs a person", "red"),
}


class SignedOut(Exception):
    pass


def call(path: str, body: dict | None = None) -> dict:
    """Each browser session has its own client, which holds that session's login cookie."""
    client = st.session_state.setdefault("client", httpx.Client(base_url=API, timeout=10, trust_env=False))
    r = client.get(f"/api/{path}") if body is None else client.post(f"/api/{path}", json=body)
    if r.status_code == 401 and path != "login":
        raise SignedOut
    if r.is_error:
        raise RuntimeError(
            r.json()["detail"] if "json" in r.headers.get("content-type", "") else "Request failed"
        )
    return r.json()


def act(path: str, body: dict) -> None:
    """Button callback. Its arguments are set when the button is drawn, so a click acts on what was shown."""
    try:
        call(path, body)
    except SignedOut:
        st.session_state.signed_in = False
    except (RuntimeError, httpx.HTTPError) as e:
        st.session_state.problem = str(e)


def clock(value: str | None) -> str:
    if not value:
        return "never"
    zone = st.context.timezone
    return (
        datetime.fromisoformat(value).astimezone(ZoneInfo(zone) if zone else None).strftime("%d %b, %H:%M:%S")
    )


def line(label: str, color: str, text: str) -> None:
    with st.container(horizontal=True, vertical_alignment="center"):
        st.badge(label, color=color)
        st.text(text)


def show_checks(checks: list | None) -> None:
    if not checks:
        st.caption("Not run")
    for c in checks or []:
        if c["passed"]:
            line("Pass", "green", c["name"])
        else:
            line("Fail", "red", f"{c['name']}: {c['detail']}")


def show_app(app: dict) -> None:
    with st.container(border=True):
        health = {True: ("Healthy", "green"), False: ("Failing", "red")}.get(
            app["healthy"], ("Checking", "gray")
        )
        line(*health, app["name"])
        show_checks(app["checks"])
        st.caption(f"Mode: {app['mode']}{', paused' if app['paused'] else ''}")
        st.button(
            "Resume" if app["paused"] else "Pause",
            key=f"pause-{app['name']}-{app['paused']}",
            on_click=act,
            args=(f"apps/{app['name']}/pause", {"paused": not app["paused"]}),
        )


def choose(incidents: list) -> int:
    """Keep the person's choice, but move to a new incident once the one on screen is closed."""
    ids = {i["id"]: i for i in incidents}
    current, newest = ids.get(st.session_state.get("incident")), incidents[0]["id"]
    if not current or (current["closed_at"] and newest > st.session_state.get("newest", 0)):
        st.session_state.incident = newest
    st.session_state.newest = newest
    return st.selectbox(
        "Incident",
        list(ids),
        key="incident",
        format_func=lambda i: f"#{i} {ids[i]['app']}, {clock(ids[i]['opened_at'])}",
    )


def show_decision(incident: dict) -> None:
    proven = [a for a in incident["attempts"] if a["verdict"] == "proven"]
    if incident["state"] != "awaiting_approval" or incident["decision"] or not proven:
        return
    fix = proven[-1]
    st.markdown("**Proven fix**")
    st.text(fix["description"])
    st.caption(f"Risk: {fix['risk']}. Expires {clock(incident['expires_at'])}.")
    with st.container(horizontal=True):
        for label, decision in (("Approve and apply", "approve"), ("Reject", "reject")):
            st.button(
                label,
                key=f"{decision}-{incident['id']}-{fix['plan_hash']}",
                on_click=act,
                type="primary" if decision == "approve" else "secondary",
                args=(
                    f"incidents/{incident['id']}/decision",
                    {"decision": decision, "plan_hash": fix["plan_hash"]},
                ),
            )


def show_analysis(incident: dict) -> None:
    if not incident["agent_runs"]:
        return
    st.subheader("AI analysis")
    titles = {e["id"]: e["title"] for e in incident["evidence"]}
    colors = {"high": "green", "medium": "orange", "low": "gray"}
    with st.container(border=True):
        for h in incident["hypotheses"]:
            line(f"{h['confidence'].capitalize()} confidence", colors[h["confidence"]], h["cause"])
            st.text("Based on: " + "; ".join(titles.get(i, "removed evidence") for i in h["evidence_ids"]))
        if not incident["hypotheses"]:
            st.caption("The model suggested no cause.")
        runs = incident["agent_runs"]
        st.text(
            f"{len(runs)} model calls, {sum(r['tokens'] for r in runs):,} tokens, "
            f"{sum(r['seconds'] for r in runs):.0f} seconds. Model: {runs[-1]['model']}"
        )


def show_incident(incident: dict) -> None:
    with st.container(border=True):
        label, color = STATES.get(incident["state"], (incident["state"], "gray"))
        st.badge(label, color=color)
        st.markdown("**What happened**")
        st.text(incident["title"])
        if incident["cause"]:
            st.markdown("**Cause**")
            st.text(incident["cause"])
        if incident["outcome"]:
            st.markdown("**Outcome**")
            st.text(incident["outcome"])
        show_decision(incident)
    show_analysis(incident)
    if incident["attempts"]:
        st.subheader("Replica Sandbox tests")
    for a in incident["attempts"]:
        with st.container(border=True):
            verdict = (a["verdict"] or "running").replace("_", " ").capitalize()
            line(verdict, {"proven": "green", None: "orange"}.get(a["verdict"], "red"), a["description"])
            before, after = st.columns(2)
            with before:
                st.caption("Before the fix")
                show_checks(a["before"])
            with after:
                st.caption("After the fix")
                show_checks(a["after"])
            if a["reason"]:
                st.text(a["reason"])
            if a["seconds"]:
                st.caption(f"Took {a['seconds']:.0f} seconds")
    st.subheader("Timeline")
    st.dataframe(
        [
            {"Time": clock(e["created_at"]), "Who": e["actor"], "What": e["message"]}
            for e in incident["events"]
        ],
        hide_index=True,
        width="stretch",
        column_config={
            "Time": st.column_config.TextColumn(width="small"),
            "Who": st.column_config.TextColumn(width="small"),
            "What": st.column_config.TextColumn(width="large"),
        },
    )
    if incident["evidence"]:
        st.subheader("Evidence")
    for e in incident["evidence"]:
        st.text(e["title"])
        st.code(e["content"], language=None, wrap_lines=True)


@st.fragment(run_every=2)
def live() -> None:
    if problem := st.session_state.pop("problem", None):
        st.toast(problem)
    try:
        if not st.session_state.get("signed_in"):
            raise SignedOut
        data = call("overview")
        left, right = st.columns([1, 2], gap="medium")
        with left:
            st.subheader("Apps")
            for app in data["apps"]:
                show_app(app)
        with right:
            if data["incidents"]:
                show_incident(call(f"incidents/{choose(data['incidents'])}"))
            else:
                st.subheader("Everything is quiet")
                st.text("When a check keeps failing, the incident appears here.")
    except SignedOut:
        st.session_state.signed_in = False
        st.rerun()
    except httpx.HTTPError:
        st.error("Cannot reach the OpsVerity API. Trying again every 2 seconds.")
    except RuntimeError as e:
        st.error("The OpsVerity API returned an error.")
        st.text(str(e))


def sign_in() -> None:
    _, middle, _ = st.columns([1, 1, 1])
    with middle, st.form("login"):
        st.subheader("Sign in to OpsVerity")
        password = st.text_input(
            "Password",
            type="password",
            autocomplete="current-password",
            help="The value after OPSVERITY_PASSWORD= in the .env file",
        )
        if st.form_submit_button("Sign in", type="primary"):
            try:
                call("login", {"password": password})
            except httpx.HTTPError:
                st.error("Cannot reach the OpsVerity API")
            except RuntimeError as e:
                st.error(str(e))
            else:
                st.session_state.signed_in = True
                st.rerun()


st.set_page_config(page_title="OpsVerity", layout="wide")
if st.session_state.get("signed_in"):
    st.title("OpsVerity")
    live()
else:
    sign_in()
