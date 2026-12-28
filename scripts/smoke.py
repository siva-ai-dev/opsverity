"""Check a running deployment from start to finish: break an app, approve the fix, and see it recover.

OPSVERITY_PASSWORD=... python scripts/smoke.py miniflux listen
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT = 240


def wait_for(what: str, check):
    started = time.monotonic()
    while time.monotonic() - started < TIMEOUT:
        if result := check():
            print(f"{what}: {time.monotonic() - started:.0f}s", flush=True)
            return result
        time.sleep(2)
    sys.exit(f"Timed out: {what}")


def main(app: str, failure: str) -> None:
    api = httpx.Client(base_url=os.environ.get("OPSVERITY_API_URL", "http://127.0.0.1:8400"), timeout=15)
    api.post("/api/login", json={"password": os.environ["OPSVERITY_PASSWORD"]}).raise_for_status()

    def overview():
        return api.get("/api/overview").raise_for_status().json()

    def ready():
        a = next(a for a in overview()["apps"] if a["name"] == app)
        return a["healthy"] and a["last_healthy_at"]

    def newest():
        return max((i["id"] for i in overview()["incidents"]), default=0)

    def incident(state):
        for i in overview()["incidents"]:
            if i["id"] > before and i["app"] == app:
                if i["state"] == "escalated":
                    sys.exit(f"OpsVerity asked for a person: {i['outcome']}")
                return i if i["state"] == state else None
        return None

    breaker = [sys.executable, str(ROOT / "examples" / app / "break.py")]
    wait_for("App healthy", ready)
    before = newest()
    subprocess.run([*breaker, failure], check=True)
    try:
        found = wait_for("Fix proven", lambda: incident("awaiting_approval"))
        attempt = api.get(f"/api/incidents/{found['id']}").json()["attempts"][-1]
        print(f"Cause: {found['cause']}\nFix: {attempt['description']}")
        api.post(
            f"/api/incidents/{found['id']}/decision",
            json={"decision": "approve", "plan_hash": attempt["plan_hash"]},
        ).raise_for_status()
        wait_for("App fixed", lambda: incident("resolved"))
    finally:
        subprocess.run([*breaker, "reset"], check=True)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(*sys.argv[1:])
